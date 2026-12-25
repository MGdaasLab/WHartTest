"""Isolated per-plugin key-value store backed by PostgreSQL (`plugin_kv_store`).

Follows the fail-closed persistence contract shared by `NodeRegistryStore`:
- Table `plugin_kv_store` is created idempotently by `CORE_SCHEMA_DDL` and never
  enters `DatabasePersistenceManager.SERVICE_NAMES` pickle snapshots.
- Only when explicitly configured in memory-only mode (`_dsn is None`) does the
  store keep entries purely in memory. When PostgreSQL is configured, connection
  or query errors fail closed with `ServiceError("plugin_kv_unavailable", ..., 503)`
  instead of silently dropping data to memory.
- Every entry is strictly scoped by `(tenant_id, plugin_id, namespace, key)` with
  per-value byte limits and per-plugin key quotas.
- The cross-plugin shared scope (WHTEST-772) lives under the reserved owner
  `__shared__`; WHTEST-798 gives it quotas independent of any single plugin and
  of the shared pool as a whole — one participant filling one `shared:*`
  namespace must never block other participants — configurable via
  `WHARTTEST_PLUGIN_KV_SHARED_NS_MAX_KEYS` / `WHARTTEST_PLUGIN_KV_SHARED_TOTAL_MAX_KEYS`.
  Quota errors never leak the reserved owner id to plugin developers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from datetime import UTC, datetime
from typing import Any

from wharttest_contracts import ServiceError
from wharttest_kernel import DataStorePort

from .oplogs import CoreOperationLogService
from .pg_driver import PostgresWireConnection
from .plugin_kv_sharing import SHARED_OWNER_PLUGIN_ID

logger = logging.getLogger("wharttest.plugin_kv")

PLUGIN_KV_TABLE = "plugin_kv_store"
MAX_VALUE_BYTES = 64 * 1024
MAX_KEYS_PER_PLUGIN = 500
# WHTEST-798: the shared scope must not share a single per-plugin quota across all
# participants. Quotas are counted per shared namespace (sub-quota) plus an
# independent tenant-level shared pool cap, both overridable via env.
MAX_KEYS_SHARED_NAMESPACE = 500
MAX_KEYS_SHARED_TOTAL = 5000
SHARED_NS_QUOTA_ENV = "WHARTTEST_PLUGIN_KV_SHARED_NS_MAX_KEYS"
SHARED_POOL_QUOTA_ENV = "WHARTTEST_PLUGIN_KV_SHARED_TOTAL_MAX_KEYS"
MAX_NAMESPACE_LEN = 64
MAX_KEY_LEN = 128

_PG_RETRY_BACKOFF_SECONDS = 30.0
_PG_CONNECT_TIMEOUT = 3.0
_PG_STATEMENT_TIMEOUT_MS = 5000

_is_infra_error = CoreOperationLogService._is_infra_error


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _validate_scope(tenant_id: str, plugin_id: str) -> tuple[str, str]:
    t_id = str(tenant_id or "").strip()
    p_id = str(plugin_id or "").strip()
    if not t_id or not p_id:
        raise ValueError("tenant_id and plugin_id are required for data:store isolation")
    return t_id, p_id


def _quota_limit(explicit: int | None, env_name: str, default: int) -> int:
    """Resolve a key quota: explicit constructor value wins, then a positive env
    override, then the built-in default (invalid env values are ignored)."""
    if explicit is not None:
        return max(1, int(explicit))
    raw = os.environ.get(env_name, "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value > 0:
            return value
    return max(1, default)


def _validate_namespace(namespace: str) -> str:
    ns = str(namespace or "").strip()
    if not ns or len(ns) > MAX_NAMESPACE_LEN or "\x00" in ns:
        raise ServiceError(
            "plugin_kv_invalid_namespace",
            f"插件存储 namespace 必须为 1–{MAX_NAMESPACE_LEN} 个非空字符。",
            http_status=400,
        )
    return ns


def _validate_key(key: str) -> str:
    clean = str(key or "").strip()
    if not clean or len(clean) > MAX_KEY_LEN or "\x00" in clean:
        raise ServiceError(
            "plugin_kv_invalid_key",
            f"插件存储 key 必须为 1–{MAX_KEY_LEN} 个非空字符。",
            http_status=400,
        )
    return clean


def _encode_value(value: dict[str, Any]) -> tuple[str, int]:
    if not isinstance(value, dict):
        raise ServiceError(
            "plugin_kv_invalid_value",
            "插件存储值必须是 JSON 对象。",
            http_status=400,
        )
    try:
        serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ServiceError(
            "plugin_kv_invalid_value",
            f"插件存储值无法序列化为 JSON：{exc}",
            http_status=400,
        ) from exc
    size = len(serialized.encode("utf-8"))
    if size > MAX_VALUE_BYTES:
        raise ServiceError(
            "plugin_kv_value_too_large",
            f"单条插件存储值不能超过 {MAX_VALUE_BYTES // 1024} KB（当前 {size} 字节）。",
            http_status=413,
        )
    return serialized, size


def _json_rows(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    rows = conn.execute(f"SELECT row_to_json(x) AS payload FROM ({sql}) x", params)
    out: list[dict[str, Any]] = []
    for item in rows:
        try:
            payload = json.loads(item["payload"])
        except (ValueError, TypeError, KeyError):
            continue
        if isinstance(payload, dict):
            out.append(payload)
    return out


class PgPluginDataStore(DataStorePort):
    """Thread-safe, fail-closed PostgreSQL KV store implementing `DataStorePort`."""

    def __init__(
        self,
        *,
        max_keys_per_plugin: int = MAX_KEYS_PER_PLUGIN,
        max_value_bytes: int = MAX_VALUE_BYTES,
        max_keys_shared_namespace: int | None = None,
        max_keys_shared_total: int | None = None,
    ) -> None:
        self._dsn: str | None = None
        self._lock = threading.Lock()
        self._conn: PostgresWireConnection | None = None
        self._conn_dsn: str | None = None
        self._write_retry_after: float = 0.0
        self._read_retry_after: float = 0.0
        self._mem_store: dict[tuple[str, str, str, str], tuple[str, int, str]] = {}
        self._status_snapshot: dict[str, Any] = {"backend": "memory", "degraded": False}
        self._max_keys_per_plugin = max(1, int(max_keys_per_plugin))
        self._max_value_bytes = max(256, int(max_value_bytes))
        self._max_keys_shared_namespace = _quota_limit(
            max_keys_shared_namespace, SHARED_NS_QUOTA_ENV, MAX_KEYS_SHARED_NAMESPACE
        )
        self._max_keys_shared_total = _quota_limit(
            max_keys_shared_total, SHARED_POOL_QUOTA_ENV, MAX_KEYS_SHARED_TOTAL
        )

    def _shared_namespace_quota_error(self, ns: str) -> ServiceError:
        # WHTEST-798: never surface the reserved owner id `__shared__` to plugin
        # developers; name the shared namespace they wrote to instead.
        return ServiceError(
            "plugin_kv_quota_exceeded",
            f"共享存储命名空间 {ns} 写入键数量已达上限（{self._max_keys_shared_namespace}），"
            "请清理该命名空间中不再使用的键后重试。",
            http_status=400,
        )

    def _shared_pool_quota_error(self) -> ServiceError:
        return ServiceError(
            "plugin_kv_quota_exceeded",
            f"租户共享存储键总量已达上限（{self._max_keys_shared_total}），"
            "请清理不再使用的共享键后重试。",
            http_status=400,
        )

    @property
    def memory_only(self) -> bool:
        return not self._dsn

    def bind_persistence(self, manager: Any) -> None:
        dsn = getattr(manager, "dsn", None)
        if getattr(manager, "memory_only", False):
            dsn = None
        dsn = dsn if isinstance(dsn, str) and dsn else None
        with self._lock:
            if dsn == self._dsn:
                return
            self._close_connection()
            self._dsn = dsn
            self._write_retry_after = 0.0
            self._read_retry_after = 0.0
            self._mem_store.clear()
            self._status_snapshot = {
                "backend": "postgresql" if dsn else "memory",
                "degraded": False,
            }

    def status(self) -> dict[str, Any]:
        if self._lock.acquire(blocking=False):
            try:
                self._status_snapshot = {
                    "backend": "postgresql" if self._dsn else "memory",
                    "degraded": bool(self._dsn)
                    and time.monotonic() < max(self._write_retry_after, self._read_retry_after),
                }
            finally:
                self._lock.release()
        return dict(self._status_snapshot)

    def close(self) -> None:
        with self._lock:
            self._close_connection()

    def _close_connection(self) -> None:
        conn, self._conn, self._conn_dsn = self._conn, None, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - best-effort cleanup on shutdown/reconnect
                pass

    def _connection(self) -> PostgresWireConnection:
        if self._conn is not None and self._conn_dsn == self._dsn:
            return self._conn
        self._close_connection()
        if not self._dsn:
            raise ServiceError("plugin_kv_unavailable", "插件存储未绑定 PostgreSQL。", http_status=503)
        conn = PostgresWireConnection(self._dsn, timeout=_PG_CONNECT_TIMEOUT)
        try:
            conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
        except Exception:
            conn.close()
            raise
        self._conn, self._conn_dsn = conn, self._dsn
        return conn

    def _run_locked(self, op: Any, *, retry: bool = True) -> Any:
        for attempt in ((1, 2) if retry else (1,)):
            conn = self._connection()
            try:
                return op(conn)
            except Exception as exc:
                self._close_connection()
                if attempt == 2 or isinstance(exc, TimeoutError) or not _is_infra_error(exc):
                    raise
        return None

    def _classify_locked(self, exc: BaseException, *, write: bool) -> None:
        if _is_infra_error(exc):
            now = time.monotonic()
            if write:
                self._write_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
            self._read_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
            logger.warning(
                "插件存储%s PostgreSQL 失败，%s 秒内不再重试：%s",
                "写入" if write else "读取",
                int(_PG_RETRY_BACKOFF_SECONDS),
                _short(exc),
            )
        else:
            logger.warning("插件存储%s失败：%s", "写入" if write else "读取", _short(exc))

    def _note_healthy_locked(self) -> None:
        self._write_retry_after = 0.0
        self._read_retry_after = 0.0

    def _read_pg(self, op: Any) -> Any:
        with self._lock:
            if time.monotonic() < self._read_retry_after:
                raise ServiceError(
                    "plugin_kv_unavailable",
                    "插件存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                )
            try:
                result = self._run_locked(op)
            except ServiceError:
                raise
            except Exception as exc:
                self._classify_locked(exc, write=False)
                raise ServiceError(
                    "plugin_kv_unavailable",
                    "插件存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                ) from exc
            self._note_healthy_locked()
            return result

    def _write_pg(self, op: Any, *, retry: bool = True) -> Any:
        with self._lock:
            if time.monotonic() < self._write_retry_after:
                raise ServiceError(
                    "plugin_kv_unavailable",
                    "插件存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                )
            try:
                result = self._run_locked(op, retry=retry)
            except ServiceError:
                raise
            except Exception as exc:
                self._classify_locked(exc, write=True)
                raise ServiceError(
                    "plugin_kv_unavailable",
                    "插件存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                ) from exc
            self._note_healthy_locked()
            return result

    def reset(self) -> None:
        """Clear all stored plugin KV entries (used by `reset_to_clean_state`)."""
        if not self._dsn:
            with self._lock:
                self._mem_store.clear()
            return

        def _op(conn: PostgresWireConnection) -> None:
            conn.execute(f"DELETE FROM {PLUGIN_KV_TABLE}")

        try:
            self._write_pg(_op)
        except ServiceError:
            logger.warning("reset_to_clean_state 清理 plugin_kv_store 失败（PG 不可用）")

    def put(
        self,
        tenant_id: str,
        plugin_id: str,
        namespace: str,
        key: str,
        value: dict[str, Any],
    ) -> None:
        t_id, p_id = _validate_scope(tenant_id, plugin_id)
        ns = _validate_namespace(namespace)
        clean_key = _validate_key(key)
        serialized, size = _encode_value(value)
        if size > self._max_value_bytes:
            raise ServiceError(
                "plugin_kv_value_too_large",
                f"单条插件存储值不能超过 {self._max_value_bytes} 字节（当前 {size} 字节）。",
                http_status=413,
            )
        now = _now_iso()
        # WHTEST-798: all participants write the shared scope as the single
        # reserved owner, so its quota must be counted per shared namespace
        # (sub-quota) plus a tenant-level pool cap — never as one per-plugin pool.
        is_shared_scope = p_id == SHARED_OWNER_PLUGIN_ID

        if not self._dsn:
            with self._lock:
                full_key = (t_id, p_id, ns, clean_key)
                if full_key not in self._mem_store:
                    if is_shared_scope:
                        ns_count = sum(
                            1 for (t, _p, item_ns, _k) in self._mem_store
                            if t == t_id and item_ns == ns
                        )
                        if ns_count >= self._max_keys_shared_namespace:
                            raise self._shared_namespace_quota_error(ns)
                        pool_count = sum(
                            1 for (t, p, _ns, _k) in self._mem_store
                            if t == t_id and p == p_id
                        )
                        if pool_count >= self._max_keys_shared_total:
                            raise self._shared_pool_quota_error()
                    else:
                        existing_count = sum(
                            1 for (t, p, _ns, _k) in self._mem_store if t == t_id and p == p_id
                        )
                        if existing_count >= self._max_keys_per_plugin:
                            raise ServiceError(
                                "plugin_kv_quota_exceeded",
                                f"插件 {p_id} 存储键数量已达上限（{self._max_keys_per_plugin}）。",
                                http_status=400,
                            )
                self._mem_store[full_key] = (serialized, size, now)
            return

        def _op(conn: PostgresWireConnection) -> None:
            existing = _json_rows(
                conn,
                f"SELECT 1 AS hit FROM {PLUGIN_KV_TABLE} "
                "WHERE tenant_id = ? AND plugin_id = ? AND namespace = ? AND key = ?",
                (t_id, p_id, ns, clean_key),
            )
            if not existing:
                if is_shared_scope:
                    ns_counts = _json_rows(
                        conn,
                        f"SELECT COUNT(*)::int AS cnt FROM {PLUGIN_KV_TABLE} "
                        "WHERE tenant_id = ? AND plugin_id = ? AND namespace = ?",
                        (t_id, p_id, ns),
                    )
                    ns_current = int(ns_counts[0].get("cnt", 0)) if ns_counts else 0
                    if ns_current >= self._max_keys_shared_namespace:
                        raise self._shared_namespace_quota_error(ns)
                    pool_counts = _json_rows(
                        conn,
                        f"SELECT COUNT(*)::int AS cnt FROM {PLUGIN_KV_TABLE} "
                        "WHERE tenant_id = ? AND plugin_id = ?",
                        (t_id, p_id),
                    )
                    pool_current = int(pool_counts[0].get("cnt", 0)) if pool_counts else 0
                    if pool_current >= self._max_keys_shared_total:
                        raise self._shared_pool_quota_error()
                else:
                    counts = _json_rows(
                        conn,
                        f"SELECT COUNT(*)::int AS cnt FROM {PLUGIN_KV_TABLE} "
                        "WHERE tenant_id = ? AND plugin_id = ?",
                        (t_id, p_id),
                    )
                    current = int(counts[0].get("cnt", 0)) if counts else 0
                    if current >= self._max_keys_per_plugin:
                        raise ServiceError(
                            "plugin_kv_quota_exceeded",
                            f"插件 {p_id} 存储键数量已达上限（{self._max_keys_per_plugin}）。",
                            http_status=400,
                        )
            conn.execute(
                f"INSERT INTO {PLUGIN_KV_TABLE} "
                "(tenant_id, plugin_id, namespace, key, value_json, value_bytes, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (tenant_id, plugin_id, namespace, key) DO UPDATE SET "
                "value_json = EXCLUDED.value_json, "
                "value_bytes = EXCLUDED.value_bytes, "
                "updated_at = EXCLUDED.updated_at",
                (t_id, p_id, ns, clean_key, serialized, size, now),
            )

        self._write_pg(_op)

    def get(
        self,
        tenant_id: str,
        plugin_id: str,
        namespace: str,
        key: str,
    ) -> dict[str, Any] | None:
        t_id, p_id = _validate_scope(tenant_id, plugin_id)
        ns = _validate_namespace(namespace)
        clean_key = _validate_key(key)

        if not self._dsn:
            with self._lock:
                entry = self._mem_store.get((t_id, p_id, ns, clean_key))
            if entry is None:
                return None
            return json.loads(entry[0])

        def _op(conn: PostgresWireConnection) -> dict[str, Any] | None:
            rows = _json_rows(
                conn,
                f"SELECT value_json FROM {PLUGIN_KV_TABLE} "
                "WHERE tenant_id = ? AND plugin_id = ? AND namespace = ? AND key = ?",
                (t_id, p_id, ns, clean_key),
            )
            if not rows:
                return None
            parsed = json.loads(str(rows[0].get("value_json") or "{}"))
            return parsed if isinstance(parsed, dict) else None

        return self._read_pg(_op)

    def list_keys(self, tenant_id: str, plugin_id: str, namespace: str) -> list[str]:
        t_id, p_id = _validate_scope(tenant_id, plugin_id)
        ns = _validate_namespace(namespace)

        if not self._dsn:
            with self._lock:
                return sorted(
                    k
                    for (t, p, item_ns, k) in self._mem_store
                    if t == t_id and p == p_id and item_ns == ns
                )

        def _op(conn: PostgresWireConnection) -> list[str]:
            rows = _json_rows(
                conn,
                f"SELECT key FROM {PLUGIN_KV_TABLE} "
                "WHERE tenant_id = ? AND plugin_id = ? AND namespace = ? ORDER BY key ASC",
                (t_id, p_id, ns),
            )
            return [str(r["key"]) for r in rows if "key" in r]

        return self._read_pg(_op)

    def list_items(self, tenant_id: str, plugin_id: str, namespace: str) -> dict[str, dict[str, Any]]:
        t_id, p_id = _validate_scope(tenant_id, plugin_id)
        ns = _validate_namespace(namespace)

        if not self._dsn:
            with self._lock:
                raw_pairs = sorted(
                    (k, entry[0])
                    for (t, p, item_ns, k), entry in self._mem_store.items()
                    if t == t_id and p == p_id and item_ns == ns
                )
            out: dict[str, dict[str, Any]] = {}
            for k, serialized in raw_pairs:
                try:
                    parsed = json.loads(serialized)
                except (ValueError, TypeError):
                    continue
                if isinstance(parsed, dict):
                    out[k] = parsed
            return out

        def _op(conn: PostgresWireConnection) -> dict[str, dict[str, Any]]:
            rows = _json_rows(
                conn,
                f"SELECT key, value_json FROM {PLUGIN_KV_TABLE} "
                "WHERE tenant_id = ? AND plugin_id = ? AND namespace = ? ORDER BY key ASC",
                (t_id, p_id, ns),
            )
            out: dict[str, dict[str, Any]] = {}
            for row in rows:
                if "key" not in row:
                    continue
                try:
                    parsed = json.loads(str(row.get("value_json") or "{}"))
                except (ValueError, TypeError):
                    continue
                if isinstance(parsed, dict):
                    out[str(row["key"])] = parsed
            return out

        return self._read_pg(_op)

    def delete(self, tenant_id: str, plugin_id: str, namespace: str, key: str) -> bool:
        t_id, p_id = _validate_scope(tenant_id, plugin_id)
        ns = _validate_namespace(namespace)
        clean_key = _validate_key(key)

        if not self._dsn:
            with self._lock:
                return self._mem_store.pop((t_id, p_id, ns, clean_key), None) is not None

        def _op(conn: PostgresWireConnection) -> bool:
            rows = conn.execute(
                f"WITH deleted AS ("
                f"DELETE FROM {PLUGIN_KV_TABLE} "
                "WHERE tenant_id = ? AND plugin_id = ? AND namespace = ? AND key = ? "
                "RETURNING key"
                ") SELECT COUNT(*)::int AS cnt FROM deleted",
                (t_id, p_id, ns, clean_key),
            )
            return bool(rows and int(rows[0].get("cnt", 0)) > 0)

        return bool(self._write_pg(_op))

    def purge_plugin(self, plugin_id: str, tenant_id: str | None = None) -> int:
        p_id = str(plugin_id or "").strip()
        if not p_id:
            return 0

        if not self._dsn:
            with self._lock:
                to_delete = [
                    full_key
                    for full_key in self._mem_store
                    if full_key[1] == p_id and (tenant_id is None or full_key[0] == tenant_id)
                ]
                for k in to_delete:
                    del self._mem_store[k]
                return len(to_delete)

        def _op(conn: PostgresWireConnection) -> int:
            if tenant_id is None:
                rows = conn.execute(
                    f"WITH deleted AS (DELETE FROM {PLUGIN_KV_TABLE} WHERE plugin_id = ? RETURNING key) "
                    "SELECT COUNT(*)::int AS cnt FROM deleted",
                    (p_id,),
                )
            else:
                rows = conn.execute(
                    f"WITH deleted AS ("
                    f"DELETE FROM {PLUGIN_KV_TABLE} WHERE tenant_id = ? AND plugin_id = ? RETURNING key"
                    ") SELECT COUNT(*)::int AS cnt FROM deleted",
                    (tenant_id, p_id),
                )
            return int(rows[0].get("cnt", 0)) if rows else 0

        return int(self._write_pg(_op))

    def stats(self, tenant_id: str, plugin_id: str) -> dict[str, Any]:
        t_id, p_id = _validate_scope(tenant_id, plugin_id)

        if not self._dsn:
            with self._lock:
                entries = [
                    val
                    for (t, p, _ns, _k), val in self._mem_store.items()
                    if t == t_id and p == p_id
                ]
            return {
                "keyCount": len(entries),
                "totalBytes": sum(item[1] for item in entries),
                "maxKeys": self._max_keys_per_plugin,
                "maxValueBytes": self._max_value_bytes,
            }

        def _op(conn: PostgresWireConnection) -> dict[str, Any]:
            rows = _json_rows(
                conn,
                f"SELECT COUNT(*)::int AS cnt, COALESCE(SUM(value_bytes), 0)::int AS bytes "
                f"FROM {PLUGIN_KV_TABLE} WHERE tenant_id = ? AND plugin_id = ?",
                (t_id, p_id),
            )
            row = rows[0] if rows else {}
            return {
                "keyCount": int(row.get("cnt", 0)),
                "totalBytes": int(row.get("bytes", 0)),
                "maxKeys": self._max_keys_per_plugin,
                "maxValueBytes": self._max_value_bytes,
            }

        return self._read_pg(_op)

    async def put_async(
        self,
        tenant_id: str,
        plugin_id: str,
        namespace: str,
        key: str,
        value: dict[str, Any],
    ) -> None:
        await asyncio.to_thread(self.put, tenant_id, plugin_id, namespace, key, value)

    async def get_async(
        self,
        tenant_id: str,
        plugin_id: str,
        namespace: str,
        key: str,
    ) -> dict[str, Any] | None:
        return await asyncio.to_thread(self.get, tenant_id, plugin_id, namespace, key)

    async def list_keys_async(self, tenant_id: str, plugin_id: str, namespace: str) -> list[str]:
        return await asyncio.to_thread(self.list_keys, tenant_id, plugin_id, namespace)

    async def list_items_async(
        self,
        tenant_id: str,
        plugin_id: str,
        namespace: str,
    ) -> dict[str, dict[str, Any]]:
        return await asyncio.to_thread(self.list_items, tenant_id, plugin_id, namespace)

    async def delete_async(self, tenant_id: str, plugin_id: str, namespace: str, key: str) -> bool:
        return await asyncio.to_thread(self.delete, tenant_id, plugin_id, namespace, key)

    async def purge_plugin_async(self, plugin_id: str, tenant_id: str | None = None) -> int:
        return await asyncio.to_thread(self.purge_plugin, plugin_id, tenant_id)

    async def stats_async(self, tenant_id: str, plugin_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.stats, tenant_id, plugin_id)
