"""Execution node metadata & credential hash store (PostgreSQL direct-write + memory-only fallback).

Follows the same fail-closed persistence contract as `NotificationStore`:
- Table `core_execution_nodes` is created idempotently by `CORE_SCHEMA_DDL` and never
  enters `DatabasePersistenceManager.SERVICE_NAMES` pickle snapshots.
- Only when explicitly configured with `:memory:` / `WHARTTEST_MEMORY_ONLY=1` (`_dsn is None`)
  does the store keep rows purely in memory. When PostgreSQL is configured, connectivity or
  query failures fail closed with `ServiceError("node_store_unavailable", ..., 503)` on
  management APIs instead of silently dropping state to memory.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from datetime import UTC, datetime
from typing import Any

from wharttest_contracts import ServiceError

from .item_scope import normalize_scope
from .oplogs import CoreOperationLogService
from .pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.nodes")

NODE_TABLE = "core_execution_nodes"

NODE_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "project_id",
    "name",
    "credential_hash",
    "os_name",
    "goos",
    "distro",
    "arch",
    "shells_json",
    "workdir",
    "allowed_roots_json",
    "read_only",
    "capabilities_json",
    "scope",
    "owner_user_id",
    "env_report_json",
    "created_at",
    "last_seen_at",
    "updated_at",
)

_PG_RETRY_BACKOFF_SECONDS = 30.0
_PG_CONNECT_TIMEOUT = 3.0
_PG_STATEMENT_TIMEOUT_MS = 5000

_is_infra_error = CoreOperationLogService._is_infra_error


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _json_rows(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Serialize rows in PostgreSQL via `row_to_json` so text fields never coerce to int."""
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


def _json_write(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Execute DML with RETURNING via CTE and return parsed JSON rows."""
    rows = conn.execute(
        f"WITH changed AS ({sql}) SELECT row_to_json(changed) AS payload FROM changed", params
    )
    out: list[dict[str, Any]] = []
    for item in rows:
        try:
            payload = json.loads(item["payload"])
        except (ValueError, TypeError, KeyError):
            continue
        if isinstance(payload, dict):
            out.append(payload)
    return out


def _decode_json_list(raw: Any, default: list[str] | None = None) -> list[str]:
    if isinstance(raw, list):
        return [str(v) for v in raw if str(v).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            return [str(v) for v in parsed if str(v).strip()]
    return list(default) if default is not None else []


def _decode_env_report(raw: Any) -> dict[str, Any] | None:
    """env_report_json 文本 → 快照 dict；损坏或未上报（空串）一律回 None，不抛错。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        if isinstance(parsed, dict):
            return parsed
    return None


def _normalize_node_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "nodeId": str(row.get("id") or ""),
        "tenantId": str(row.get("tenant_id") or "t-1"),
        "projectId": str(row.get("project_id") or ""),
        "name": str(row.get("name") or ""),
        "credentialHash": str(row.get("credential_hash") or ""),
        "osName": str(row.get("os_name") or "posix"),
        "goos": str(row.get("goos") or ""),
        "distro": str(row.get("distro") or ""),
        "arch": str(row.get("arch") or ""),
        "shells": _decode_json_list(row.get("shells_json")),
        "workdir": str(row.get("workdir") or ""),
        "allowedRoots": _decode_json_list(row.get("allowed_roots_json")),
        "readOnly": bool(row.get("read_only", 0)),
        "capabilities": _decode_json_list(row.get("capabilities_json"), ["shell", "fs"]),
        "scope": normalize_scope(row.get("scope")),
        # 环境探测快照（组件级 ✓/✗/版本），未上报过为 None；在线/离线都展示最后一次快照。
        "envReport": _decode_env_report(row.get("env_report_json")),
        # 对外统一走 ownerUserId；public 的 owner 由 item_scope_fields 归一为 None。
        "ownerUserId": str(row.get("owner_user_id") or row.get("ownerUserId") or ""),
        "createdAt": str(row.get("created_at") or ""),
        "lastSeenAt": str(row.get("last_seen_at") or ""),
        "updatedAt": str(row.get("updated_at") or ""),
    }


class NodeRegistryStore:
    """Thread-safe execution node persistence store."""

    def __init__(self) -> None:
        self._dsn: str | None = None
        self._lock = threading.Lock()
        self._conn: PostgresWireConnection | None = None
        self._conn_dsn: str | None = None
        self._write_retry_after: float = 0.0
        self._read_retry_after: float = 0.0
        self._mem_nodes: dict[str, dict[str, Any]] = {}
        self._status_snapshot: dict[str, Any] = {"backend": "memory", "degraded": False}

    @property
    def needs_io(self) -> bool:
        return bool(self._dsn)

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
            self._mem_nodes.clear()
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
            except Exception:  # noqa: BLE001
                pass

    def _connection(self) -> PostgresWireConnection:
        if self._conn is not None and self._conn_dsn == self._dsn:
            return self._conn
        self._close_connection()
        if not self._dsn:
            raise ServiceError(
                "node_store_unavailable", "节点存储未绑定 PostgreSQL。", http_status=503
            )
        conn = PostgresWireConnection(self._dsn, timeout=_PG_CONNECT_TIMEOUT)
        try:
            conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
        except Exception:
            conn.close()
            raise
        self._conn, self._conn_dsn = conn, self._dsn
        return conn

    def _run_locked(self, op: Any, *, retry: bool = True) -> Any:
        for attempt in (1, 2) if retry else (1,):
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
                "节点存储%s PostgreSQL 失败，%s 秒内不再重试：%s",
                "写入" if write else "读取",
                int(_PG_RETRY_BACKOFF_SECONDS),
                _short(exc),
            )
        else:
            logger.warning("节点存储%s失败：%s", "写入" if write else "读取", _short(exc))

    def _note_healthy_locked(self) -> None:
        self._write_retry_after = 0.0
        self._read_retry_after = 0.0

    def _read_pg(self, op: Any) -> Any:
        with self._lock:
            if time.monotonic() < self._read_retry_after:
                raise ServiceError(
                    "node_store_unavailable",
                    "节点存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                )
            try:
                result = self._run_locked(op)
            except ServiceError:
                raise
            except Exception as exc:
                self._classify_locked(exc, write=False)
                raise ServiceError(
                    "node_store_unavailable",
                    "节点存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                ) from exc
            self._note_healthy_locked()
            return result

    def _write_pg(self, op: Any, *, retry: bool = True) -> Any:
        with self._lock:
            if time.monotonic() < self._write_retry_after:
                raise ServiceError(
                    "node_store_unavailable",
                    "节点存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                )
            try:
                result = self._run_locked(op, retry=retry)
            except ServiceError:
                raise
            except Exception as exc:
                self._classify_locked(exc, write=True)
                raise ServiceError(
                    "node_store_unavailable",
                    "节点存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                ) from exc
            self._note_healthy_locked()
            return result

    def insert_node(self, record: dict[str, Any]) -> dict[str, Any]:
        now = str(record.get("created_at") or _now_iso())
        row = {
            "id": str(record["id"]),
            "tenant_id": str(record.get("tenant_id") or "t-1"),
            "project_id": str(record.get("project_id") or ""),
            "name": str(record.get("name") or record["id"]),
            "credential_hash": str(record["credential_hash"]),
            "os_name": str(record.get("os_name") or "posix"),
            "goos": str(record.get("goos") or ""),
            "distro": str(record.get("distro") or ""),
            "arch": str(record.get("arch") or ""),
            "shells_json": json.dumps(list(record.get("shells") or []), ensure_ascii=False),
            "workdir": str(record.get("workdir") or ""),
            "allowed_roots_json": json.dumps(
                list(record.get("allowed_roots") or []), ensure_ascii=False
            ),
            "read_only": 1 if record.get("read_only") else 0,
            "capabilities_json": json.dumps(
                list(record.get("capabilities") or ["shell", "fs"]),
                ensure_ascii=False,
            ),
            "scope": normalize_scope(record.get("scope")),
            "owner_user_id": str(record.get("owner_user_id") or record.get("ownerUserId") or ""),
            "env_report_json": "",
            "created_at": now,
            "last_seen_at": str(record.get("last_seen_at") or now),
            "updated_at": now,
        }
        if not self._dsn:
            with self._lock:
                self._mem_nodes[row["id"]] = dict(row)
            return _normalize_node_row(row)

        placeholders = ",".join("?" for _ in NODE_COLUMNS)
        # env_report_json 不进 update 集：同 id 重新注册（吊销后复用）不得抹掉上一份探测快照。
        updates = ", ".join(
            f"{col} = excluded.{col}"
            for col in NODE_COLUMNS
            if col not in ("id", "env_report_json")
        )
        sql = (
            f"INSERT INTO {NODE_TABLE} ({','.join(NODE_COLUMNS)}) VALUES ({placeholders}) "
            f"ON CONFLICT (id) DO UPDATE SET {updates}"
        )
        params = [row[col] for col in NODE_COLUMNS]
        self._write_pg(lambda conn: conn.execute(sql, params))
        return _normalize_node_row(row)

    def update_node_hello(
        self,
        node_id: str,
        *,
        name: str,
        os_name: str,
        goos: str,
        distro: str,
        arch: str,
        shells: list[str],
        workdir: str,
        allowed_roots: list[str],
        read_only: bool,
        capabilities: list[str],
        last_seen_at: str,
    ) -> dict[str, Any] | None:
        """落盘 hello 快照并返回更新后的归一行（节点已吊销 / 不存在回 None）。"""
        shells_json = json.dumps(list(shells), ensure_ascii=False)
        roots_json = json.dumps(list(allowed_roots), ensure_ascii=False)
        caps_json = json.dumps(list(capabilities), ensure_ascii=False)
        ro_int = 1 if read_only else 0
        if not self._dsn:
            with self._lock:
                rec = self._mem_nodes.get(node_id)
                if rec is None:
                    return None
                rec.update(
                    {
                        "name": name,
                        "os_name": os_name,
                        "goos": goos,
                        "distro": distro,
                        "arch": arch,
                        "shells_json": shells_json,
                        "workdir": workdir,
                        "allowed_roots_json": roots_json,
                        "read_only": ro_int,
                        "capabilities_json": caps_json,
                        "last_seen_at": last_seen_at,
                        "updated_at": last_seen_at,
                    }
                )
                return _normalize_node_row(rec)

        sql = (
            f"UPDATE {NODE_TABLE} SET name = ?, os_name = ?, goos = ?, distro = ?, arch = ?, "
            "shells_json = ?, workdir = ?, allowed_roots_json = ?, read_only = ?, "
            "capabilities_json = ?, last_seen_at = ?, updated_at = ? "
            "WHERE id = ? RETURNING *"
        )
        params = (
            name,
            os_name,
            goos,
            distro,
            arch,
            shells_json,
            workdir,
            roots_json,
            ro_int,
            caps_json,
            last_seen_at,
            last_seen_at,
            node_id,
        )
        rows = self._write_pg(lambda conn: _json_write(conn, sql, params))
        return _normalize_node_row(rows[0]) if rows else None

    def update_node_environment(
        self,
        node_id: str,
        env_report_json: str,
        *,
        last_seen_at: str,
    ) -> dict[str, Any] | None:
        """落盘环境探测快照（已规范化的 JSON 文本）并返回更新后的归一行；节点不存在 / 已吊销回 None。

        快照整体替换、不动其它列；顺带刷新 last_seen_at / updated_at，让「刚上报过环境」
        在列表时间线上可见。归一与白名单校验在网关层完成，这里只存文本。
        """
        payload = str(env_report_json or "")
        if not self._dsn:
            with self._lock:
                rec = self._mem_nodes.get(node_id)
                if rec is None:
                    return None
                rec.update(
                    {
                        "env_report_json": payload,
                        "last_seen_at": last_seen_at,
                        "updated_at": last_seen_at,
                    }
                )
                return _normalize_node_row(rec)

        sql = (
            f"UPDATE {NODE_TABLE} SET env_report_json = ?, last_seen_at = ?, updated_at = ? "
            "WHERE id = ? RETURNING *"
        )
        rows = self._write_pg(
            lambda conn: _json_write(conn, sql, (payload, last_seen_at, last_seen_at, node_id))
        )
        return _normalize_node_row(rows[0]) if rows else None

    def update_node_scope(
        self,
        node_id: str,
        scope: str,
        owner_user_id: str | None,
        *,
        tenant_id: str | None = None,
    ) -> dict[str, Any] | None:
        """只改可见范围两列（scope / owner_user_id，顺带 updated_at）并返回归一行；节点不存在回 None。

        PG 分支按 id（可再收窄到租户）UPDATE ... RETURNING，内存分支同步改同一行；可见性 / 归属的判权在网关层。
        """
        now = _now_iso()
        new_scope = normalize_scope(scope)
        new_owner = str(owner_user_id or "")
        if not self._dsn:
            with self._lock:
                rec = self._mem_nodes.get(node_id)
                if rec is None or (tenant_id and rec.get("tenant_id") != tenant_id):
                    return None
                rec.update({"scope": new_scope, "owner_user_id": new_owner, "updated_at": now})
                return _normalize_node_row(rec)

        sql = f"UPDATE {NODE_TABLE} SET scope = ?, owner_user_id = ?, updated_at = ? WHERE id = ?"
        params: tuple[Any, ...] = (new_scope, new_owner, now, node_id)
        if tenant_id:
            sql, params = f"{sql} AND tenant_id = ?", (*params, tenant_id)
        rows = self._write_pg(lambda conn: _json_write(conn, f"{sql} RETURNING *", params))
        return _normalize_node_row(rows[0]) if rows else None

    def touch_last_seen(self, node_id: str, last_seen_at: str) -> None:
        if not self._dsn:
            with self._lock:
                rec = self._mem_nodes.get(node_id)
                if rec is not None:
                    rec["last_seen_at"] = last_seen_at
                    rec["updated_at"] = last_seen_at
            return

        with self._lock:
            if time.monotonic() < self._write_retry_after:
                return
            try:
                self._run_locked(
                    lambda conn: conn.execute(
                        f"UPDATE {NODE_TABLE} SET last_seen_at = ?, updated_at = ? WHERE id = ?",
                        (last_seen_at, last_seen_at, node_id),
                    )
                )
            except Exception as exc:  # noqa: BLE001
                self._classify_locked(exc, write=True)
                return
            self._note_healthy_locked()

    def find_by_credential_hash(self, credential_hash: str) -> dict[str, Any] | None:
        if not self._dsn:
            with self._lock:
                for rec in self._mem_nodes.values():
                    if secrets.compare_digest(
                        str(rec.get("credential_hash") or ""), credential_hash
                    ):
                        return _normalize_node_row(rec)
                return None

        rows = self._read_pg(
            lambda conn: _json_rows(
                conn,
                f"SELECT * FROM {NODE_TABLE} WHERE credential_hash = ? LIMIT 1",
                (credential_hash,),
            )
        )
        if not rows:
            return None
        row = rows[0]
        if not secrets.compare_digest(str(row.get("credential_hash") or ""), credential_hash):
            return None
        return _normalize_node_row(row)

    def get_node(self, node_id: str, *, tenant_id: str | None = None) -> dict[str, Any] | None:
        if not self._dsn:
            with self._lock:
                rec = self._mem_nodes.get(node_id)
                if rec is None:
                    return None
                if tenant_id and rec.get("tenant_id") != tenant_id:
                    return None
                return _normalize_node_row(rec)

        if tenant_id:
            rows = self._read_pg(
                lambda conn: _json_rows(
                    conn,
                    f"SELECT * FROM {NODE_TABLE} WHERE id = ? AND tenant_id = ? LIMIT 1",
                    (node_id, tenant_id),
                )
            )
        else:
            rows = self._read_pg(
                lambda conn: _json_rows(
                    conn,
                    f"SELECT * FROM {NODE_TABLE} WHERE id = ? LIMIT 1",
                    (node_id,),
                )
            )
        return _normalize_node_row(rows[0]) if rows else None

    def list_nodes(self, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
        if not self._dsn:
            with self._lock:
                items = [
                    _normalize_node_row(rec)
                    for rec in self._mem_nodes.values()
                    if not tenant_id or rec.get("tenant_id") == tenant_id
                ]
            items.sort(key=lambda item: item["lastSeenAt"] or item["createdAt"], reverse=True)
            return items

        if tenant_id:
            rows = self._read_pg(
                lambda conn: _json_rows(
                    conn,
                    f"SELECT * FROM {NODE_TABLE} WHERE tenant_id = ? ORDER BY updated_at DESC",
                    (tenant_id,),
                )
            )
        else:
            rows = self._read_pg(
                lambda conn: _json_rows(
                    conn,
                    f"SELECT * FROM {NODE_TABLE} ORDER BY updated_at DESC",
                )
            )
        return [_normalize_node_row(row) for row in rows]

    def delete_node(self, node_id: str, *, tenant_id: str | None = None) -> bool:
        if not self._dsn:
            with self._lock:
                rec = self._mem_nodes.get(node_id)
                if rec is None:
                    return False
                if tenant_id and rec.get("tenant_id") != tenant_id:
                    return False
                self._mem_nodes.pop(node_id, None)
                return True

        if tenant_id:
            sql = f"DELETE FROM {NODE_TABLE} WHERE id = ? AND tenant_id = ? RETURNING id"
            params: tuple[Any, ...] = (node_id, tenant_id)
        else:
            sql = f"DELETE FROM {NODE_TABLE} WHERE id = ? RETURNING id"
            params = (node_id,)
        rows = self._write_pg(lambda conn: _json_write(conn, sql, params), retry=False)
        return bool(rows)
