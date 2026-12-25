"""用户级 UI 偏好服务（InMemory + PostgreSQL 16 直写，不进 pickle 快照）。

只承载「本人自己的纯界面记忆」（侧栏菜单顺序、外观与语言等）：登录即可读写自己的偏好，不需要权限点；
严格归属 ``(tenant_id, user_id)``，任何人（包括管理员）都只能读写自己名下的行。
PG 不可用时显式 fail-closed 返回 503，绝不静默回退到内存（显式内存模式除外）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from datetime import UTC, datetime
from typing import Any, Protocol

from wharttest_contracts import ServiceError

from .pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.user_prefs")

_PG_CONNECT_TIMEOUT = 5.0
_PG_STATEMENT_TIMEOUT_MS = 5000

#: 偏好键：小写开头、只含小写字母数字与 ``. _ -``，长度 ≤ 64（前端按域取键，如 ``nav-order``）。
PREF_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")

#: 单条偏好值的字节上限（UTF-8）：菜单顺序这类界面记忆远小于此，超限直接拒绝。
MAX_PREF_VALUE_BYTES = 16_384


class UserPrefsStoreUnavailable(RuntimeError):
    """PostgreSQL 不可达或发生存储错误时抛出，由服务层转成 503 fail-closed。"""


def validate_pref_key(pref_key: str) -> str:
    key = str(pref_key or "").strip()
    if not PREF_KEY_PATTERN.match(key):
        raise ServiceError(
            "invalid_pref_key",
            "偏好键只能由小写字母开头的小写字母、数字与 . _ - 组成，长度不超过 64",
            http_status=400,
        )
    return key


class UserUiPrefsStore(Protocol):
    def get_pref(self, tenant_id: str, user_id: str, pref_key: str) -> str | None: ...

    def put_pref(self, tenant_id: str, user_id: str, pref_key: str, value: str, updated_at: str) -> str: ...

    def reset(self) -> None: ...


class InMemoryUserUiPrefsStore:
    """显式内存模式存储（测试/演示用），与 PG 版保持完全相同的语义。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._prefs: dict[tuple[str, str, str], str] = {}

    def get_pref(self, tenant_id: str, user_id: str, pref_key: str) -> str | None:
        with self._lock:
            value = self._prefs.get((tenant_id, user_id, pref_key))
            return str(value) if value is not None else None

    def put_pref(
        self, tenant_id: str, user_id: str, pref_key: str, value: str, updated_at: str
    ) -> str:
        with self._lock:
            self._prefs[(tenant_id, user_id, pref_key)] = str(value)
            return str(value)

    def reset(self) -> None:
        with self._lock:
            self._prefs.clear()


class PgUserUiPrefsStore:
    """PostgreSQL 16 直写存储：每次操作按需建短连接，异常统一转 503。"""

    def __init__(self, dsn: str, *, connect_timeout: float = _PG_CONNECT_TIMEOUT) -> None:
        self._dsn = str(dsn or "").strip()
        if not self._dsn:
            raise ValueError("dsn 不能为空")
        self._connect_timeout = float(connect_timeout)

    def _connect(self) -> PostgresWireConnection:
        return PostgresWireConnection(self._dsn, timeout=self._connect_timeout)

    def get_pref(self, tenant_id: str, user_id: str, pref_key: str) -> str | None:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(
                    "SELECT value FROM core_user_ui_prefs "
                    "WHERE tenant_id = ? AND user_id = ? AND pref_key = ?",
                    (tenant_id, user_id, pref_key),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取用户 UI 偏好失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise UserPrefsStoreUnavailable("user ui prefs store unavailable") from exc
        if not rows:
            return None
        raw = rows[0].get("value")
        return None if raw is None else str(raw)

    def put_pref(
        self, tenant_id: str, user_id: str, pref_key: str, value: str, updated_at: str
    ) -> str:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(
                    "INSERT INTO core_user_ui_prefs (tenant_id, user_id, pref_key, value, updated_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (tenant_id, user_id, pref_key) "
                    "DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at "
                    "RETURNING value",
                    (tenant_id, user_id, pref_key, str(value), updated_at),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入用户 UI 偏好失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise UserPrefsStoreUnavailable("user ui prefs store unavailable") from exc
        if rows and rows[0].get("value") is not None:
            return str(rows[0]["value"])
        return str(value)

    def reset(self) -> None:
        return None


class CoreUserUiPrefsService:
    """用户级 UI 偏好的单一领域收口：键校验、大小上限、按用户隔离与存储绑定都在这里。"""

    def __init__(self, store: UserUiPrefsStore | None = None) -> None:
        self._store: UserUiPrefsStore = store or InMemoryUserUiPrefsStore()
        self._pg_unavailable_error: str | None = None

    def bind_persistence(self, persistence: Any) -> None:
        self._pg_unavailable_error = None
        if getattr(persistence, "memory_only", False):
            self._store = InMemoryUserUiPrefsStore()
            return
        dsn = getattr(persistence, "dsn", None)
        if dsn:
            self._store = PgUserUiPrefsStore(dsn)
            return
        self._pg_unavailable_error = str(
            getattr(persistence, "error", None) or "PostgreSQL 持久化未就绪"
        )

    def _require_store(self) -> UserUiPrefsStore:
        if self._pg_unavailable_error:
            raise ServiceError(
                "user_prefs_store_unavailable",
                f"用户偏好存储不可用：{self._pg_unavailable_error}",
                http_status=503,
            )
        return self._store

    @staticmethod
    def _wrap_error(exc: Exception) -> ServiceError:
        if isinstance(exc, ServiceError):
            return exc
        if isinstance(exc, UserPrefsStoreUnavailable):
            return ServiceError("user_prefs_store_unavailable", str(exc), http_status=503)
        return ServiceError("user_prefs_store_error", str(exc), http_status=500)

    def reset(self) -> None:
        self._store.reset()

    async def get_pref_async(self, tenant_id: str, user_id: str, pref_key: str) -> str | None:
        key = validate_pref_key(pref_key)
        store = self._require_store()
        try:
            return await asyncio.to_thread(store.get_pref, tenant_id, user_id, key)
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_error(exc) from exc

    def get_pref_sync(self, tenant_id: str, user_id: str, pref_key: str) -> str | None:
        """同步读偏好：仅供已经身处工作线程的旁路服务调用（如通知分发取收件人语言，WHTEST-2580）。

        存储不可用 / 读取失败按原样抛错，由调用方自行兜底——通知分发把取不到语言当成
        「回落平台语言」，绝不能让旁路读取打断主流程。
        """
        key = validate_pref_key(pref_key)
        return self._require_store().get_pref(tenant_id, user_id, key)

    async def put_pref_async(
        self, tenant_id: str, user_id: str, pref_key: str, value: Any
    ) -> str:
        key = validate_pref_key(pref_key)
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise ServiceError(
                "invalid_pref_value", "偏好值必须是可序列化的 JSON", http_status=400
            ) from exc
        if len(text.encode("utf-8")) > MAX_PREF_VALUE_BYTES:
            raise ServiceError(
                "pref_value_too_large",
                f"偏好值不能超过 {MAX_PREF_VALUE_BYTES} 字节",
                http_status=400,
            )
        store = self._require_store()
        try:
            return await asyncio.to_thread(store.put_pref, tenant_id, user_id, key, text, _now_iso())
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_error(exc) from exc


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()
