"""主动唤醒规则与执行历史存储层（InMemory + PostgreSQL 16 直写，不进 pickle 快照）。"""

from __future__ import annotations

import copy
import json
import logging
import threading
from typing import Any, Protocol

from ..pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.wakeups.store")

_PG_CONNECT_TIMEOUT = 5.0
_PG_STATEMENT_TIMEOUT_MS = 5000

WAKEUP_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "user_id",
    "project_id",
    "name",
    "trigger_type",
    "cron_expr",
    "timezone",
    "prompt",
    "enabled",
    "cooldown_seconds",
    "quiet_start",
    "quiet_end",
    "deliver_to_main",
    "execution_mode",
    "allowed_exec_tools",
    "target_environment_id",
    "target_node_id",
    "next_run_at",
    "last_run_at",
    "last_status",
    "last_summary",
    "last_error",
    "created_at",
    "updated_at",
)

RUN_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "wakeup_id",
    "user_id",
    "project_id",
    "trigger_type",
    "trigger_source",
    "status",
    "message_id",
    "summary",
    "error_message",
    "started_at",
    "finished_at",
)


class WakeupStoreUnavailable(RuntimeError):
    """PostgreSQL 不可达或发生存储错误时抛出，由服务层转成 503 fail-closed。"""


def _normalize_wakeup_row(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(raw.get("id") or ""),
        "tenant_id": str(raw.get("tenant_id") or "t-1"),
        "user_id": str(raw.get("user_id") or ""),
        "project_id": str(raw.get("project_id") or ""),
        "name": str(raw.get("name") or ""),
        "trigger_type": str(raw.get("trigger_type") or "cron"),
        "cron_expr": str(raw.get("cron_expr") or ""),
        "timezone": str(raw.get("timezone") or "Asia/Shanghai"),
        "prompt": str(raw.get("prompt") or ""),
        "enabled": 1 if int(raw.get("enabled") or 0) else 0,
        "cooldown_seconds": max(0, int(raw.get("cooldown_seconds") or 0)),
        "quiet_start": str(raw.get("quiet_start") or ""),
        "quiet_end": str(raw.get("quiet_end") or ""),
        "deliver_to_main": (
            1
            if int(raw.get("deliver_to_main") if raw.get("deliver_to_main") is not None else 1)
            else 0
        ),
        "execution_mode": str(raw.get("execution_mode") or "readonly").strip() or "readonly",
        "allowed_exec_tools": (
            raw.get("allowed_exec_tools")
            if isinstance(raw.get("allowed_exec_tools"), str)
            else json.dumps(list(raw.get("allowed_exec_tools") or []), ensure_ascii=False)
        ),
        "target_environment_id": str(raw.get("target_environment_id") or "").strip(),
        "target_node_id": str(raw.get("target_node_id") or "").strip(),
        "next_run_at": raw.get("next_run_at") or None,
        "last_run_at": raw.get("last_run_at") or None,
        "last_status": str(raw.get("last_status") or ""),
        "last_summary": str(raw.get("last_summary") or ""),
        "last_error": str(raw.get("last_error") or ""),
        "created_at": str(raw.get("created_at") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
    }


def _normalize_run_row(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(raw.get("id") or ""),
        "tenant_id": str(raw.get("tenant_id") or "t-1"),
        "wakeup_id": str(raw.get("wakeup_id") or ""),
        "user_id": str(raw.get("user_id") or ""),
        "project_id": str(raw.get("project_id") or ""),
        "trigger_type": str(raw.get("trigger_type") or ""),
        "trigger_source": str(raw.get("trigger_source") or ""),
        "status": str(raw.get("status") or ""),
        "message_id": str(raw.get("message_id") or ""),
        "summary": str(raw.get("summary") or ""),
        "error_message": str(raw.get("error_message") or ""),
        "started_at": str(raw.get("started_at") or ""),
        "finished_at": raw.get("finished_at") or None,
    }


class AgentWakeupStore(Protocol):
    def list_user_wakeups(
        self, tenant_id: str, user_id: str, *, project_id: str = ""
    ) -> list[dict[str, Any]]: ...

    def get_wakeup(
        self, tenant_id: str, user_id: str, wakeup_id: str
    ) -> dict[str, Any] | None: ...

    def get_wakeup_any_owner(
        self, tenant_id: str, wakeup_id: str
    ) -> dict[str, Any] | None: ...

    def upsert_wakeup(self, row: dict[str, Any]) -> dict[str, Any]: ...

    def delete_wakeup(self, tenant_id: str, user_id: str, wakeup_id: str) -> bool: ...

    def list_due_cron_wakeups(self, now_iso: str, *, limit: int = 32) -> list[dict[str, Any]]: ...

    def list_event_wakeups(
        self, tenant_id: str, trigger_type: str, *, project_id: str = ""
    ) -> list[dict[str, Any]]: ...

    def update_wakeup_schedule_state(
        self,
        tenant_id: str,
        wakeup_id: str,
        *,
        next_run_at: str | None = None,
        update_next_run: bool = False,
        enabled: int | None = None,
        last_run_at: str | None = None,
        last_status: str | None = None,
        last_summary: str | None = None,
        last_error: str | None = None,
        updated_at: str,
    ) -> dict[str, Any] | None: ...

    def insert_run(self, row: dict[str, Any]) -> dict[str, Any]: ...

    def finish_run(
        self,
        tenant_id: str,
        run_id: str,
        *,
        status: str,
        message_id: str = "",
        summary: str = "",
        error_message: str = "",
        finished_at: str,
    ) -> dict[str, Any] | None: ...

    def list_runs(
        self, tenant_id: str, user_id: str, wakeup_id: str, *, limit: int = 20
    ) -> list[dict[str, Any]]: ...

    def purge_project(self, tenant_id: str, project_id: str) -> int: ...

    def reset(self) -> None: ...


class InMemoryAgentWakeupStore:
    """显式内存模式存储（测试/演示用），与 PG 版保持完全相同的语义。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._wakeups: dict[str, dict[str, Any]] = {}
        self._runs: dict[str, dict[str, Any]] = {}

    def list_user_wakeups(
        self, tenant_id: str, user_id: str, *, project_id: str = ""
    ) -> list[dict[str, Any]]:
        with self._lock:
            out = [
                copy.deepcopy(r)
                for r in self._wakeups.values()
                if r["tenant_id"] == tenant_id
                and r["user_id"] == user_id
                and (not project_id or not r.get("project_id") or r.get("project_id") == project_id)
            ]
        out.sort(key=lambda r: (str(r.get("updated_at") or ""), str(r.get("id") or "")), reverse=True)
        return out

    def get_wakeup(
        self, tenant_id: str, user_id: str, wakeup_id: str
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._wakeups.get(wakeup_id)
            if row and row["tenant_id"] == tenant_id and row["user_id"] == user_id:
                return copy.deepcopy(row)
            return None

    def get_wakeup_any_owner(
        self, tenant_id: str, wakeup_id: str
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._wakeups.get(wakeup_id)
            if row and row["tenant_id"] == tenant_id:
                return copy.deepcopy(row)
            return None

    def upsert_wakeup(self, row: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            saved = _normalize_wakeup_row(row)
            self._wakeups[saved["id"]] = saved
            return copy.deepcopy(saved)

    def delete_wakeup(self, tenant_id: str, user_id: str, wakeup_id: str) -> bool:
        with self._lock:
            row = self._wakeups.get(wakeup_id)
            if not row or row["tenant_id"] != tenant_id or row["user_id"] != user_id:
                return False
            self._wakeups.pop(wakeup_id, None)
            for rid in [
                k
                for k, r in self._runs.items()
                if r["tenant_id"] == tenant_id and r["wakeup_id"] == wakeup_id
            ]:
                self._runs.pop(rid, None)
            return True

    def list_due_cron_wakeups(self, now_iso: str, *, limit: int = 32) -> list[dict[str, Any]]:
        with self._lock:
            due = [
                copy.deepcopy(r)
                for r in self._wakeups.values()
                if int(r.get("enabled") or 0) == 1
                and r.get("trigger_type") in ("cron", "once")
                and r.get("next_run_at")
                and str(r["next_run_at"]) <= now_iso
            ]
        due.sort(key=lambda r: str(r.get("next_run_at") or ""))
        return due[: max(1, int(limit))]

    def list_event_wakeups(
        self, tenant_id: str, trigger_type: str, *, project_id: str = ""
    ) -> list[dict[str, Any]]:
        with self._lock:
            matched = [
                copy.deepcopy(r)
                for r in self._wakeups.values()
                if r["tenant_id"] == tenant_id
                and int(r.get("enabled") or 0) == 1
                and r.get("trigger_type") == trigger_type
                and (not r.get("project_id") or r.get("project_id") == project_id)
            ]
        matched.sort(key=lambda r: str(r.get("created_at") or ""))
        return matched

    def update_wakeup_schedule_state(
        self,
        tenant_id: str,
        wakeup_id: str,
        *,
        next_run_at: str | None = None,
        update_next_run: bool = False,
        enabled: int | None = None,
        last_run_at: str | None = None,
        last_status: str | None = None,
        last_summary: str | None = None,
        last_error: str | None = None,
        updated_at: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._wakeups.get(wakeup_id)
            if not row or row["tenant_id"] != tenant_id:
                return None
            if update_next_run:
                row["next_run_at"] = next_run_at
            if enabled is not None:
                row["enabled"] = 1 if int(enabled) else 0
            if last_run_at is not None:
                row["last_run_at"] = last_run_at
            if last_status is not None:
                row["last_status"] = last_status
            if last_summary is not None:
                row["last_summary"] = last_summary
            if last_error is not None:
                row["last_error"] = last_error
            row["updated_at"] = updated_at
            return copy.deepcopy(row)

    def insert_run(self, row: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            saved = _normalize_run_row(row)
            self._runs[saved["id"]] = saved
            return copy.deepcopy(saved)

    def finish_run(
        self,
        tenant_id: str,
        run_id: str,
        *,
        status: str,
        message_id: str = "",
        summary: str = "",
        error_message: str = "",
        finished_at: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._runs.get(run_id)
            if not row or row["tenant_id"] != tenant_id:
                return None
            row["status"] = status
            row["message_id"] = message_id
            row["summary"] = summary
            row["error_message"] = error_message
            row["finished_at"] = finished_at
            return copy.deepcopy(row)

    def list_runs(
        self, tenant_id: str, user_id: str, wakeup_id: str, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                copy.deepcopy(r)
                for r in self._runs.values()
                if r["tenant_id"] == tenant_id
                and r["user_id"] == user_id
                and r["wakeup_id"] == wakeup_id
            ]
        rows.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
        return rows[: max(1, int(limit))]

    def purge_project(self, tenant_id: str, project_id: str) -> int:
        if not project_id:
            return 0
        with self._lock:
            ids = [
                k
                for k, r in self._wakeups.items()
                if r["tenant_id"] == tenant_id and r.get("project_id") == project_id
            ]
            for wid in ids:
                self._wakeups.pop(wid, None)
            run_ids = [
                k
                for k, r in self._runs.items()
                if r["tenant_id"] == tenant_id
                and (r.get("project_id") == project_id or r.get("wakeup_id") in ids)
            ]
            for rid in run_ids:
                self._runs.pop(rid, None)
            return len(ids)

    def reset(self) -> None:
        with self._lock:
            self._wakeups.clear()
            self._runs.clear()


class PgAgentWakeupStore:
    """PostgreSQL 16 直写存储：每次操作按需建短连接并经 row_to_json 读回，异常统一转 503。"""

    def __init__(self, dsn: str, *, connect_timeout: float = _PG_CONNECT_TIMEOUT) -> None:
        self._dsn = str(dsn or "").strip()
        if not self._dsn:
            raise ValueError("dsn 不能为空")
        self._connect_timeout = float(connect_timeout)

    def _connect(self) -> PostgresWireConnection:
        return PostgresWireConnection(self._dsn, timeout=self._connect_timeout)

    def _query_json(
        self, sql: str, params: list[Any], normalizer: Any
    ) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(
                    f"SELECT row_to_json(x) AS payload FROM ({sql}) x",
                    tuple(params),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取主动唤醒 PG 存储失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise WakeupStoreUnavailable("wakeup store unavailable") from exc
        out: list[dict[str, Any]] = []
        for item in rows:
            try:
                payload = json.loads(item["payload"])
            except (ValueError, TypeError, KeyError):
                continue
            if isinstance(payload, dict):
                out.append(normalizer(payload))
        return out

    def _write_json(
        self, sql: str, params: list[Any], normalizer: Any
    ) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(
                    f"WITH changed AS ({sql}) SELECT row_to_json(changed) AS payload FROM changed",
                    tuple(params),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入主动唤醒 PG 存储失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise WakeupStoreUnavailable("wakeup store unavailable") from exc
        out: list[dict[str, Any]] = []
        for item in rows:
            try:
                payload = json.loads(item["payload"])
            except (ValueError, TypeError, KeyError):
                continue
            if isinstance(payload, dict):
                out.append(normalizer(payload))
        return out

    def _exec(self, sql: str, params: list[Any]) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                return list(conn.execute(sql, tuple(params)))
        except Exception as exc:  # noqa: BLE001
            logger.warning("执行主动唤醒 PG 操作失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise WakeupStoreUnavailable("wakeup store unavailable") from exc

    def list_user_wakeups(
        self, tenant_id: str, user_id: str, *, project_id: str = ""
    ) -> list[dict[str, Any]]:
        cols = ", ".join(WAKEUP_COLUMNS)
        if project_id:
            return self._query_json(
                f"SELECT {cols} FROM core_agent_wakeups "
                "WHERE tenant_id = ? AND user_id = ? AND (project_id = '' OR project_id = ?) "
                "ORDER BY updated_at DESC, id DESC",
                [tenant_id, user_id, project_id],
                _normalize_wakeup_row,
            )
        return self._query_json(
            f"SELECT {cols} FROM core_agent_wakeups "
            "WHERE tenant_id = ? AND user_id = ? "
            "ORDER BY updated_at DESC, id DESC",
            [tenant_id, user_id],
            _normalize_wakeup_row,
        )

    def get_wakeup(
        self, tenant_id: str, user_id: str, wakeup_id: str
    ) -> dict[str, Any] | None:
        cols = ", ".join(WAKEUP_COLUMNS)
        rows = self._query_json(
            f"SELECT {cols} FROM core_agent_wakeups "
            "WHERE tenant_id = ? AND user_id = ? AND id = ?",
            [tenant_id, user_id, wakeup_id],
            _normalize_wakeup_row,
        )
        return rows[0] if rows else None

    def get_wakeup_any_owner(
        self, tenant_id: str, wakeup_id: str
    ) -> dict[str, Any] | None:
        cols = ", ".join(WAKEUP_COLUMNS)
        rows = self._query_json(
            f"SELECT {cols} FROM core_agent_wakeups WHERE tenant_id = ? AND id = ?",
            [tenant_id, wakeup_id],
            _normalize_wakeup_row,
        )
        return rows[0] if rows else None

    def upsert_wakeup(self, row: dict[str, Any]) -> dict[str, Any]:
        norm = _normalize_wakeup_row(row)
        cols = ", ".join(WAKEUP_COLUMNS)
        placeholders = ", ".join("?" for _ in WAKEUP_COLUMNS)
        update_cols = [c for c in WAKEUP_COLUMNS if c not in ("id", "tenant_id", "user_id", "created_at")]
        set_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in update_cols)
        params = [norm.get(c) for c in WAKEUP_COLUMNS]
        rows = self._write_json(
            f"INSERT INTO core_agent_wakeups ({cols}) VALUES ({placeholders}) "
            f"ON CONFLICT (id) DO UPDATE SET {set_clause} RETURNING {cols}",
            params,
            _normalize_wakeup_row,
        )
        return rows[0] if rows else norm

    def delete_wakeup(self, tenant_id: str, user_id: str, wakeup_id: str) -> bool:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                deleted = conn.execute(
                    "DELETE FROM core_agent_wakeups "
                    "WHERE tenant_id = ? AND user_id = ? AND id = ? RETURNING id",
                    (tenant_id, user_id, wakeup_id),
                )
                if deleted:
                    conn.execute(
                        "DELETE FROM core_agent_wakeup_runs "
                        "WHERE tenant_id = ? AND wakeup_id = ?",
                        (tenant_id, wakeup_id),
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("删除主动唤醒 PG 记录失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise WakeupStoreUnavailable("wakeup store unavailable") from exc
        return bool(deleted)

    def list_due_cron_wakeups(self, now_iso: str, *, limit: int = 32) -> list[dict[str, Any]]:
        cols = ", ".join(WAKEUP_COLUMNS)
        return self._query_json(
            f"SELECT {cols} FROM core_agent_wakeups "
            "WHERE enabled = 1 AND trigger_type IN ('cron', 'once') "
            "AND next_run_at IS NOT NULL AND next_run_at <= ? "
            "ORDER BY next_run_at ASC LIMIT ?",
            [now_iso, max(1, int(limit))],
            _normalize_wakeup_row,
        )

    def list_event_wakeups(
        self, tenant_id: str, trigger_type: str, *, project_id: str = ""
    ) -> list[dict[str, Any]]:
        cols = ", ".join(WAKEUP_COLUMNS)
        return self._query_json(
            f"SELECT {cols} FROM core_agent_wakeups "
            "WHERE tenant_id = ? AND enabled = 1 AND trigger_type = ? "
            "AND (project_id = '' OR project_id = ?) "
            "ORDER BY created_at ASC",
            [tenant_id, trigger_type, project_id],
            _normalize_wakeup_row,
        )

    def update_wakeup_schedule_state(
        self,
        tenant_id: str,
        wakeup_id: str,
        *,
        next_run_at: str | None = None,
        update_next_run: bool = False,
        enabled: int | None = None,
        last_run_at: str | None = None,
        last_status: str | None = None,
        last_summary: str | None = None,
        last_error: str | None = None,
        updated_at: str,
    ) -> dict[str, Any] | None:
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [updated_at]
        if update_next_run:
            sets.append("next_run_at = ?")
            params.append(next_run_at)
        if enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if int(enabled) else 0)
        if last_run_at is not None:
            sets.append("last_run_at = ?")
            params.append(last_run_at)
        if last_status is not None:
            sets.append("last_status = ?")
            params.append(last_status)
        if last_summary is not None:
            sets.append("last_summary = ?")
            params.append(last_summary)
        if last_error is not None:
            sets.append("last_error = ?")
            params.append(last_error)
        params.extend([tenant_id, wakeup_id])
        cols = ", ".join(WAKEUP_COLUMNS)
        rows = self._write_json(
            f"UPDATE core_agent_wakeups SET {', '.join(sets)} "
            f"WHERE tenant_id = ? AND id = ? RETURNING {cols}",
            params,
            _normalize_wakeup_row,
        )
        return rows[0] if rows else None

    def insert_run(self, row: dict[str, Any]) -> dict[str, Any]:
        norm = _normalize_run_row(row)
        cols = ", ".join(RUN_COLUMNS)
        placeholders = ", ".join("?" for _ in RUN_COLUMNS)
        params = [norm.get(c) for c in RUN_COLUMNS]
        rows = self._write_json(
            f"INSERT INTO core_agent_wakeup_runs ({cols}) VALUES ({placeholders}) RETURNING {cols}",
            params,
            _normalize_run_row,
        )
        return rows[0] if rows else norm

    def finish_run(
        self,
        tenant_id: str,
        run_id: str,
        *,
        status: str,
        message_id: str = "",
        summary: str = "",
        error_message: str = "",
        finished_at: str,
    ) -> dict[str, Any] | None:
        cols = ", ".join(RUN_COLUMNS)
        rows = self._write_json(
            "UPDATE core_agent_wakeup_runs "
            "SET status = ?, message_id = ?, summary = ?, error_message = ?, finished_at = ? "
            f"WHERE tenant_id = ? AND id = ? RETURNING {cols}",
            [status, message_id, summary, error_message, finished_at, tenant_id, run_id],
            _normalize_run_row,
        )
        return rows[0] if rows else None

    def list_runs(
        self, tenant_id: str, user_id: str, wakeup_id: str, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        cols = ", ".join(RUN_COLUMNS)
        return self._query_json(
            f"SELECT {cols} FROM core_agent_wakeup_runs "
            "WHERE tenant_id = ? AND user_id = ? AND wakeup_id = ? "
            "ORDER BY started_at DESC LIMIT ?",
            [tenant_id, user_id, wakeup_id, max(1, int(limit))],
            _normalize_run_row,
        )

    def purge_project(self, tenant_id: str, project_id: str) -> int:
        if not project_id:
            return 0
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                deleted = conn.execute(
                    "DELETE FROM core_agent_wakeups "
                    "WHERE tenant_id = ? AND project_id = ? RETURNING id",
                    (tenant_id, project_id),
                )
                conn.execute(
                    "DELETE FROM core_agent_wakeup_runs "
                    "WHERE tenant_id = ? AND project_id = ?",
                    (tenant_id, project_id),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理项目主动唤醒 PG 记录失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise WakeupStoreUnavailable("wakeup store unavailable") from exc
        return len(deleted)

    def reset(self) -> None:
        return None
