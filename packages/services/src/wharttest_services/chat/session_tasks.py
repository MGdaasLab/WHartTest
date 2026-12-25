"""会话级 AgentScope 任务看板持久化服务（InMemory + PostgreSQL 16 直写，不进 pickle 快照）。

按 ``(tenant_id, session_id)`` 存储会话任务看板（``TaskCreate / TaskUpdate`` 维护的 JSON 列表）：
- 跨对话回合、上下文压缩与服务端重启后自动恢复，避免长程探索任务中途丢失；
- 直写 ``core_chat_session_tasks``，不进入 ``core_domain_snapshots`` pickle；
- PG 不可用时记录告警并返回空/False（不打断主对话流程）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import UTC, datetime
from typing import Any, Protocol

from ..pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.chat_session_tasks")

_PG_CONNECT_TIMEOUT = 5.0
_PG_STATEMENT_TIMEOUT_MS = 5000
MAX_SESSION_TASKS = 500


class ChatSessionTasksStore(Protocol):
    def get_tasks(self, tenant_id: str, session_id: str) -> list[dict[str, Any]]: ...

    def put_tasks(
        self, tenant_id: str, session_id: str, tasks: list[dict[str, Any]], updated_at: str
    ) -> list[dict[str, Any]]: ...

    def delete_tasks(self, tenant_id: str, session_id: str) -> None: ...

    def reset(self) -> None: ...


class InMemoryChatSessionTasksStore:
    """显式内存模式存储（测试/演示用），与 PG 版语义一致。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._rows: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def get_tasks(self, tenant_id: str, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            items = self._rows.get((tenant_id, session_id)) or []
            return [dict(item) for item in items if isinstance(item, dict)]

    def put_tasks(
        self, tenant_id: str, session_id: str, tasks: list[dict[str, Any]], updated_at: str
    ) -> list[dict[str, Any]]:
        _ = updated_at
        cleaned = [dict(item) for item in tasks[:MAX_SESSION_TASKS] if isinstance(item, dict)]
        with self._lock:
            if cleaned:
                self._rows[(tenant_id, session_id)] = cleaned
            else:
                self._rows.pop((tenant_id, session_id), None)
            return [dict(item) for item in cleaned]

    def delete_tasks(self, tenant_id: str, session_id: str) -> None:
        with self._lock:
            self._rows.pop((tenant_id, session_id), None)

    def reset(self) -> None:
        with self._lock:
            self._rows.clear()


class PgChatSessionTasksStore:
    """PostgreSQL 16 直写存储（``core_chat_session_tasks``）。"""

    def __init__(self, dsn: str, *, connect_timeout: float = _PG_CONNECT_TIMEOUT) -> None:
        self._dsn = str(dsn or "").strip()
        if not self._dsn:
            raise ValueError("dsn 不能为空")
        self._connect_timeout = float(connect_timeout)

    def _connect(self) -> PostgresWireConnection:
        return PostgresWireConnection(self._dsn, timeout=self._connect_timeout)

    def get_tasks(self, tenant_id: str, session_id: str) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(
                    "SELECT tasks_json FROM core_chat_session_tasks "
                    "WHERE tenant_id = ? AND session_id = ?",
                    (tenant_id, session_id),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取会话任务看板失败: %s: %s", type(exc).__name__, str(exc)[:200])
            return []
        if not rows:
            return []
        raw = rows[0].get("tasks_json")
        if not raw:
            return []
        try:
            parsed = json.loads(str(raw))
        except Exception:  # noqa: BLE001
            return []
        if not isinstance(parsed, list):
            return []
        return [dict(item) for item in parsed[:MAX_SESSION_TASKS] if isinstance(item, dict)]

    def put_tasks(
        self, tenant_id: str, session_id: str, tasks: list[dict[str, Any]], updated_at: str
    ) -> list[dict[str, Any]]:
        cleaned = [dict(item) for item in tasks[:MAX_SESSION_TASKS] if isinstance(item, dict)]
        if not cleaned:
            self.delete_tasks(tenant_id, session_id)
            return []
        payload = json.dumps(cleaned, ensure_ascii=False)
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                conn.execute(
                    "INSERT INTO core_chat_session_tasks (tenant_id, session_id, tasks_json, updated_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (tenant_id, session_id) "
                    "DO UPDATE SET tasks_json = EXCLUDED.tasks_json, updated_at = EXCLUDED.updated_at",
                    (tenant_id, session_id, payload, updated_at),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("保存会话任务看板失败: %s: %s", type(exc).__name__, str(exc)[:200])
        return cleaned

    def delete_tasks(self, tenant_id: str, session_id: str) -> None:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                conn.execute(
                    "DELETE FROM core_chat_session_tasks WHERE tenant_id = ? AND session_id = ?",
                    (tenant_id, session_id),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("删除会话任务看板失败: %s: %s", type(exc).__name__, str(exc)[:200])

    def reset(self) -> None:
        return None


class CoreChatSessionTasksService:
    """Facade managing InMemory / PG-backed session task-board persistence."""

    def __init__(self, store: ChatSessionTasksStore | None = None) -> None:
        self._store: ChatSessionTasksStore = store or InMemoryChatSessionTasksStore()

    def bind_persistence(self, persistence: Any) -> None:
        dsn = str(getattr(persistence, "dsn", "") or "").strip() if persistence is not None else ""
        if dsn and not getattr(persistence, "memory_only", False):
            self._store = PgChatSessionTasksStore(dsn)
        else:
            self._store = InMemoryChatSessionTasksStore()

    def reset(self) -> None:
        self._store.reset()

    def get_tasks(self, tenant_id: str, session_id: str) -> list[dict[str, Any]]:
        tid = str(tenant_id or "").strip() or "t-1"
        sid = str(session_id or "").strip()
        if not sid:
            return []
        return self._store.get_tasks(tid, sid)

    def put_tasks(
        self, tenant_id: str, session_id: str, tasks: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        tid = str(tenant_id or "").strip() or "t-1"
        sid = str(session_id or "").strip()
        if not sid:
            return []
        updated_at = datetime.now(UTC).isoformat()
        return self._store.put_tasks(tid, sid, list(tasks or []), updated_at)

    def delete_tasks(self, tenant_id: str, session_id: str) -> None:
        tid = str(tenant_id or "").strip() or "t-1"
        sid = str(session_id or "").strip()
        if not sid:
            return
        self._store.delete_tasks(tid, sid)

    async def get_tasks_async(self, tenant_id: str, session_id: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.get_tasks, tenant_id, session_id)

    async def put_tasks_async(
        self, tenant_id: str, session_id: str, tasks: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.put_tasks, tenant_id, session_id, tasks)

    async def delete_tasks_async(self, tenant_id: str, session_id: str) -> None:
        await asyncio.to_thread(self.delete_tasks, tenant_id, session_id)
