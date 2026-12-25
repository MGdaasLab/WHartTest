"""外部 MCP 会话级工作区（当前项目绑定）存储（InMemory + PostgreSQL 16 直写）。

职责边界：
- 把外部 MCP 客户端的工作区指针与 Web UI 的 ``identity.current_project_id`` 彻底解耦：
  MCP 的 ``wharttest__projects_switch`` 只写本表，Web 端浏览 / 聚焦标签页触发的
  ``POST /api/v1/projects/{id}/select`` 永不干扰已绑定的 MCP 会话。
- 主键 ``(tenant_id, user_id, session_key)``：
  - 客户端携带 ``Mcp-Session-Id`` 请求头时，``session_key`` 为该会话 ID，多客户端并行互不覆盖；
  - 客户端未携带 ``Mcp-Session-Id`` 时，``session_key`` 为空串（按用户独立于 Web UI 的 MCP 缺省指针）。
- 直写规范化 PG 表 ``core_mcp_session_projects``，不进入 L1 pickle 快照；
  PG 不可用时显式 fail-closed 抛 503，仅 ``WHARTTEST_MEMORY_ONLY=1`` 使用内存实现。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from wharttest_contracts import ServiceError

from .pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.mcp_workspace_store")

TABLE_NAME = "core_mcp_session_projects"
DEFAULT_TTL_DAYS = 30
_MAX_SESSION_KEY_LEN = 128
_MAX_PROJECT_ID_LEN = 80
_PURGE_INTERVAL_SECONDS = 300.0
_PG_CONNECT_TIMEOUT = 5.0
_PG_STATEMENT_TIMEOUT_MS = 5000


class McpWorkspaceStoreUnavailable(RuntimeError):
    """PostgreSQL 不可达或发生存储错误时抛出，由服务层转成 503 fail-closed。"""


def _now() -> datetime:
    return datetime.now(UTC)


def _now_iso() -> str:
    return _now().isoformat()


def _cutoff_iso(ttl_days: int = DEFAULT_TTL_DAYS) -> str:
    return (_now() - timedelta(days=max(1, int(ttl_days)))).isoformat()


def _normalize_key(tenant_id: str, user_id: str, session_key: str) -> tuple[str, str, str]:
    tid = str(tenant_id or "").strip() or "t-1"
    uid = str(user_id or "").strip()
    if not uid:
        raise ServiceError("invalid_mcp_identity", "缺少有效的 MCP 调用者身份", http_status=401)
    skey = str(session_key or "").strip()[:_MAX_SESSION_KEY_LEN]
    return tid, uid, skey


class McpWorkspaceStore(Protocol):
    def get_binding(self, tenant_id: str, user_id: str, session_key: str) -> str: ...

    def set_binding(
        self, tenant_id: str, user_id: str, session_key: str, project_id: str, updated_at: str
    ) -> None: ...

    def delete_binding(self, tenant_id: str, user_id: str, session_key: str) -> None: ...

    def purge_expired(self, cutoff_iso: str) -> int: ...

    def reset(self) -> None: ...


class InMemoryMcpWorkspaceStore:
    """显式内存模式存储（测试/演示用），与 PG 版保持完全相同的语义。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._bindings: dict[tuple[str, str, str], tuple[str, str]] = {}

    def get_binding(self, tenant_id: str, user_id: str, session_key: str) -> str:
        cutoff = _cutoff_iso()
        with self._lock:
            entry = self._bindings.get((tenant_id, user_id, session_key))
            if entry is None:
                return ""
            project_id, updated_at = entry
            if updated_at and updated_at < cutoff:
                self._bindings.pop((tenant_id, user_id, session_key), None)
                return ""
            return project_id

    def set_binding(
        self, tenant_id: str, user_id: str, session_key: str, project_id: str, updated_at: str
    ) -> None:
        with self._lock:
            self._bindings[(tenant_id, user_id, session_key)] = (project_id, updated_at)

    def delete_binding(self, tenant_id: str, user_id: str, session_key: str) -> None:
        with self._lock:
            self._bindings.pop((tenant_id, user_id, session_key), None)

    def purge_expired(self, cutoff_iso: str) -> int:
        with self._lock:
            expired = [k for k, (_pid, ts) in self._bindings.items() if ts and ts < cutoff_iso]
            for key in expired:
                self._bindings.pop(key, None)
            return len(expired)

    def reset(self) -> None:
        with self._lock:
            self._bindings.clear()


class PgMcpWorkspaceStore:
    """PostgreSQL 16 直写存储：每次操作按需建短连接，异常统一转 503。"""

    def __init__(self, dsn: str, *, connect_timeout: float = _PG_CONNECT_TIMEOUT) -> None:
        self._dsn = str(dsn or "").strip()
        if not self._dsn:
            raise ValueError("dsn 不能为空")
        self._connect_timeout = float(connect_timeout)

    def _connect(self) -> PostgresWireConnection:
        return PostgresWireConnection(self._dsn, timeout=self._connect_timeout)

    def get_binding(self, tenant_id: str, user_id: str, session_key: str) -> str:
        cutoff = _cutoff_iso()
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(
                    f"SELECT project_id, updated_at FROM {TABLE_NAME} "
                    "WHERE tenant_id = ? AND user_id = ? AND session_key = ?",
                    (tenant_id, user_id, session_key),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 MCP 会话项目绑定失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise McpWorkspaceStoreUnavailable("mcp workspace store unavailable") from exc
        if not rows:
            return ""
        row = rows[0]
        updated_at = str(row.get("updated_at") or "")
        if updated_at and updated_at < cutoff:
            return ""
        return str(row.get("project_id") or "").strip()

    def set_binding(
        self, tenant_id: str, user_id: str, session_key: str, project_id: str, updated_at: str
    ) -> None:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                conn.execute(
                    f"INSERT INTO {TABLE_NAME} (tenant_id, user_id, session_key, project_id, updated_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (tenant_id, user_id, session_key) "
                    "DO UPDATE SET project_id = EXCLUDED.project_id, updated_at = EXCLUDED.updated_at",
                    (tenant_id, user_id, session_key, project_id, updated_at),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入 MCP 会话项目绑定失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise McpWorkspaceStoreUnavailable("mcp workspace store unavailable") from exc

    def delete_binding(self, tenant_id: str, user_id: str, session_key: str) -> None:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                conn.execute(
                    f"DELETE FROM {TABLE_NAME} "
                    "WHERE tenant_id = ? AND user_id = ? AND session_key = ?",
                    (tenant_id, user_id, session_key),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("删除 MCP 会话项目绑定失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise McpWorkspaceStoreUnavailable("mcp workspace store unavailable") from exc

    def purge_expired(self, cutoff_iso: str) -> int:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(
                    f"DELETE FROM {TABLE_NAME} WHERE updated_at < ? RETURNING session_key",
                    (cutoff_iso,),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理过期 MCP 会话项目绑定失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise McpWorkspaceStoreUnavailable("mcp workspace store unavailable") from exc
        return len(rows)

    def reset(self) -> None:
        return None


class CoreMcpWorkspaceService:
    """外部 MCP 会话项目绑定的单一收口：与 Web UI 当前项目指针完全独立。"""

    def __init__(self, store: McpWorkspaceStore | None = None) -> None:
        self._store: McpWorkspaceStore = store or InMemoryMcpWorkspaceStore()
        self._pg_unavailable_error: str | None = None
        self._last_purge_at: float = 0.0

    def bind_persistence(self, persistence: Any) -> None:
        self._pg_unavailable_error = None
        if getattr(persistence, "memory_only", False):
            self._store = InMemoryMcpWorkspaceStore()
            return
        dsn = getattr(persistence, "dsn", None)
        if dsn:
            self._store = PgMcpWorkspaceStore(dsn)
            return
        self._pg_unavailable_error = str(
            getattr(persistence, "error", None) or "PostgreSQL 持久化未就绪"
        )

    def _require_store(self) -> McpWorkspaceStore:
        if self._pg_unavailable_error:
            raise ServiceError(
                "mcp_workspace_store_unavailable",
                f"MCP 工作区存储不可用：{self._pg_unavailable_error}",
                http_status=503,
            )
        return self._store

    @staticmethod
    def _wrap_error(exc: Exception) -> ServiceError:
        if isinstance(exc, ServiceError):
            return exc
        if isinstance(exc, McpWorkspaceStoreUnavailable):
            return ServiceError("mcp_workspace_store_unavailable", str(exc), http_status=503)
        return ServiceError("mcp_workspace_store_error", str(exc), http_status=500)

    def reset(self) -> None:
        self._last_purge_at = 0.0
        self._store.reset()

    async def start(self) -> None:
        if self._pg_unavailable_error:
            return
        try:
            purged = await asyncio.to_thread(self._store.purge_expired, _cutoff_iso())
            self._last_purge_at = time.monotonic()
            if purged:
                logger.info("启动清理 %d 条过期 MCP 会话项目绑定", purged)
        except Exception as exc:  # noqa: BLE001 - 过期清理失败不得阻断启动
            logger.warning("启动清理过期 MCP 会话项目绑定失败: %s", type(exc).__name__)

    async def get_binding_async(self, tenant_id: str, user_id: str, session_key: str) -> str:
        tid, uid, skey = _normalize_key(tenant_id, user_id, session_key)
        store = self._require_store()
        try:
            return await asyncio.to_thread(store.get_binding, tid, uid, skey)
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_error(exc) from exc

    async def set_binding_async(
        self, tenant_id: str, user_id: str, session_key: str, project_id: str
    ) -> None:
        tid, uid, skey = _normalize_key(tenant_id, user_id, session_key)
        pid = str(project_id or "").strip()[:_MAX_PROJECT_ID_LEN]
        if not pid:
            await self.delete_binding_async(tid, uid, skey)
            return
        store = self._require_store()
        now_iso = _now_iso()
        try:
            await asyncio.to_thread(store.set_binding, tid, uid, skey, pid, now_iso)
            now_mono = time.monotonic()
            if now_mono - self._last_purge_at >= _PURGE_INTERVAL_SECONDS:
                self._last_purge_at = now_mono
                try:
                    await asyncio.to_thread(store.purge_expired, _cutoff_iso())
                except Exception:  # noqa: BLE001 - 顺带清理失败不影响本次写入
                    pass
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_error(exc) from exc

    async def delete_binding_async(self, tenant_id: str, user_id: str, session_key: str) -> None:
        tid, uid, skey = _normalize_key(tenant_id, user_id, session_key)
        store = self._require_store()
        try:
            await asyncio.to_thread(store.delete_binding, tid, uid, skey)
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_error(exc) from exc
