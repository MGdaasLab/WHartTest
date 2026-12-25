"""Agent 长期记忆存储：``core_agent_memories`` / ``core_agent_memory_prefs`` 的内存与 PG 实现。

设计要点（对齐 ``project_config/store_base.py`` 与 ``AGENTS.md`` §3.6）：
- 不进入 ``DatabasePersistenceManager.SERVICE_NAMES`` 与 L1 pickle 快照；
- 模式只看是否配置了 PG（``dsn`` 非空），PG 不可用时抛 ``MemoryStoreUnavailable``（503），绝不静默退回内存；
- 每次 PG 读写独立建连并经 ``row_to_json`` 读回，规避 ``pg_driver`` 的隐式类型转换。
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import uuid4

from ..pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.memory.store")

MEMORIES_TABLE = "core_agent_memories"
MEMORY_PREFS_TABLE = "core_agent_memory_prefs"

MEMORY_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "scope_type",
    "scope_id",
    "filename",
    "mem_type",
    "title",
    "description",
    "content",
    "source",
    "pinned",
    "recalls",
    "expires_at",
    "created_by",
    "created_at",
    "updated_at",
)

_PG_CONNECT_TIMEOUT = 3.0
_PG_STATEMENT_TIMEOUT_MS = 5000


class MemoryStoreUnavailable(RuntimeError):
    """PostgreSQL 长期记忆存储暂不可用，由服务层映射为 503 静态错误。"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _normalize_row(raw: dict[str, Any]) -> dict[str, Any]:
    row = dict(raw)
    row["pinned"] = 1 if int(row.get("pinned") or 0) else 0
    row["recalls"] = max(0, int(row.get("recalls") or 0))
    row["expires_at"] = row.get("expires_at") or None
    for key in (
        "id",
        "tenant_id",
        "scope_type",
        "scope_id",
        "filename",
        "mem_type",
        "title",
        "description",
        "content",
        "source",
        "created_by",
        "created_at",
        "updated_at",
    ):
        row[key] = str(row.get(key) or "")
    return row


class AgentMemoryStore(Protocol):
    """长期记忆行存储协议（同步、线程安全）。"""

    def list_scope_rows(
        self, tenant_id: str, scopes: list[tuple[str, str]]
    ) -> list[dict[str, Any]]: ...

    def get_row_by_id(
        self, tenant_id: str, scopes: list[tuple[str, str]], mem_id: str
    ) -> dict[str, Any] | None: ...

    def get_row_by_filename(
        self, tenant_id: str, scope_type: str, scope_id: str, filename: str
    ) -> dict[str, Any] | None: ...

    def count_scope_rows(self, tenant_id: str, scope_type: str, scope_id: str) -> int: ...

    def upsert_row(self, row: dict[str, Any]) -> dict[str, Any]: ...

    def update_row(
        self, tenant_id: str, scope_type: str, scope_id: str, mem_id: str, changes: dict[str, Any]
    ) -> dict[str, Any] | None: ...

    def delete_row(
        self, tenant_id: str, scope_type: str, scope_id: str, mem_id: str
    ) -> bool: ...

    def increment_recalls(self, tenant_id: str, mem_ids: list[str]) -> None: ...

    def get_auto_memory(self, tenant_id: str, user_id: str) -> bool: ...

    def set_auto_memory(self, tenant_id: str, user_id: str, enabled: bool) -> bool: ...

    def get_main_prompt(self, tenant_id: str, user_id: str) -> dict[str, Any] | None: ...

    def set_main_prompt(
        self, tenant_id: str, user_id: str, *, name: str, desc: str, content: str
    ) -> dict[str, Any]: ...

    def clear_main_prompt(self, tenant_id: str, user_id: str) -> None: ...

    def purge_project(self, tenant_id: str, project_id: str) -> int: ...

    def migrate_project_scope_to_authors(self) -> int: ...

    def purge_non_user_scope(self) -> int: ...

    def clear_all(self) -> None: ...


class InMemoryAgentMemoryStore:
    """显式内存模式（``WHARTTEST_MEMORY_ONLY=1`` / 单测）存储实现。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: list[dict[str, Any]] = []
        self._auto_memory: dict[tuple[str, str], bool] = {}
        self._main_prompts: dict[tuple[str, str], dict[str, Any]] = {}

    def list_scope_rows(
        self, tenant_id: str, scopes: list[tuple[str, str]]
    ) -> list[dict[str, Any]]:
        if not scopes:
            return []
        scope_set = set(scopes)
        with self._lock:
            out = [
                _normalize_row(r)
                for r in self._rows
                if r["tenant_id"] == tenant_id and (r["scope_type"], r["scope_id"]) in scope_set
            ]
        out.sort(key=lambda r: (r["pinned"], r["updated_at"], r["id"]), reverse=True)
        return out

    def get_row_by_id(
        self, tenant_id: str, scopes: list[tuple[str, str]], mem_id: str
    ) -> dict[str, Any] | None:
        if not scopes:
            return None
        scope_set = set(scopes)
        with self._lock:
            for r in self._rows:
                if (
                    r["id"] == mem_id
                    and r["tenant_id"] == tenant_id
                    and (r["scope_type"], r["scope_id"]) in scope_set
                ):
                    return _normalize_row(r)
        return None

    def get_row_by_filename(
        self, tenant_id: str, scope_type: str, scope_id: str, filename: str
    ) -> dict[str, Any] | None:
        target = filename.lower()
        with self._lock:
            for r in self._rows:
                if (
                    r["tenant_id"] == tenant_id
                    and r["scope_type"] == scope_type
                    and r["scope_id"] == scope_id
                    and r["filename"].lower() == target
                ):
                    return _normalize_row(r)
        return None

    def count_scope_rows(self, tenant_id: str, scope_type: str, scope_id: str) -> int:
        with self._lock:
            return sum(
                1
                for r in self._rows
                if r["tenant_id"] == tenant_id
                and r["scope_type"] == scope_type
                and r["scope_id"] == scope_id
            )

    def upsert_row(self, row: dict[str, Any]) -> dict[str, Any]:
        norm = _normalize_row(row)
        target_fn = norm["filename"].lower()
        with self._lock:
            for idx, existing in enumerate(self._rows):
                same_file = (
                    existing["tenant_id"] == norm["tenant_id"]
                    and existing["scope_type"] == norm["scope_type"]
                    and existing["scope_id"] == norm["scope_id"]
                    and existing["filename"].lower() == target_fn
                )
                same_id = existing["id"] == norm["id"]
                if same_file or same_id:
                    merged = dict(existing)
                    merged.update(
                        {
                            "filename": norm["filename"],
                            "mem_type": norm["mem_type"],
                            "title": norm["title"],
                            "description": norm["description"],
                            "content": norm["content"],
                            "source": norm["source"] or existing["source"],
                            "pinned": norm["pinned"],
                            "expires_at": norm["expires_at"],
                            "updated_at": norm["updated_at"],
                        }
                    )
                    self._rows[idx] = merged
                    return _normalize_row(merged)
            self._rows.append(norm)
            return _normalize_row(norm)

    def update_row(
        self, tenant_id: str, scope_type: str, scope_id: str, mem_id: str, changes: dict[str, Any]
    ) -> dict[str, Any] | None:
        with self._lock:
            for idx, existing in enumerate(self._rows):
                if (
                    existing["id"] == mem_id
                    and existing["tenant_id"] == tenant_id
                    and existing["scope_type"] == scope_type
                    and existing["scope_id"] == scope_id
                ):
                    merged = dict(existing)
                    merged.update(changes)
                    norm = _normalize_row(merged)
                    # 文件名变更时检查唯一性
                    if "filename" in changes:
                        new_fn = norm["filename"].lower()
                        for other in self._rows:
                            if (
                                other is not existing
                                and other["tenant_id"] == tenant_id
                                and other["scope_type"] == scope_type
                                and other["scope_id"] == scope_id
                                and other["filename"].lower() == new_fn
                            ):
                                raise ValueError("duplicate_memory_filename")
                    self._rows[idx] = norm
                    return _normalize_row(norm)
        return None

    def delete_row(self, tenant_id: str, scope_type: str, scope_id: str, mem_id: str) -> bool:
        with self._lock:
            before = len(self._rows)
            self._rows = [
                r
                for r in self._rows
                if not (
                    r["id"] == mem_id
                    and r["tenant_id"] == tenant_id
                    and r["scope_type"] == scope_type
                    and r["scope_id"] == scope_id
                )
            ]
            return len(self._rows) < before

    def increment_recalls(self, tenant_id: str, mem_ids: list[str]) -> None:
        wanted = set(mem_ids)
        if not wanted:
            return
        with self._lock:
            for r in self._rows:
                if r["tenant_id"] == tenant_id and r["id"] in wanted:
                    r["recalls"] = max(0, int(r.get("recalls") or 0)) + 1

    def get_auto_memory(self, tenant_id: str, user_id: str) -> bool:
        with self._lock:
            return self._auto_memory.get((tenant_id, user_id), True)

    def set_auto_memory(self, tenant_id: str, user_id: str, enabled: bool) -> bool:
        with self._lock:
            self._auto_memory[(tenant_id, user_id)] = bool(enabled)
            return bool(enabled)

    def get_main_prompt(self, tenant_id: str, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._main_prompts.get((tenant_id, user_id))
            return dict(entry) if entry else None

    def set_main_prompt(
        self, tenant_id: str, user_id: str, *, name: str, desc: str, content: str
    ) -> dict[str, Any]:
        record = {
            "name": name,
            "desc": desc,
            "content": content,
            "updated_at": _now_iso(),
        }
        with self._lock:
            self._main_prompts[(tenant_id, user_id)] = record
            return dict(record)

    def clear_main_prompt(self, tenant_id: str, user_id: str) -> None:
        with self._lock:
            self._main_prompts.pop((tenant_id, user_id), None)

    def purge_project(self, tenant_id: str, project_id: str) -> int:
        with self._lock:
            before = len(self._rows)
            self._rows = [
                r
                for r in self._rows
                if not (
                    r["tenant_id"] == tenant_id
                    and r["scope_type"] == "project"
                    and r["scope_id"] == project_id
                )
            ]
            return before - len(self._rows)

    def migrate_project_scope_to_authors(self) -> int:
        """把历史 project 行复制为作者个人行（WHTEST-1059）；同名冲突保留作者已有个人版本。"""
        with self._lock:
            existing = {
                (r["tenant_id"], r["scope_type"], r["scope_id"], str(r["filename"]).lower())
                for r in self._rows
            }
            migrated = 0
            for row in list(self._rows):
                if row["scope_type"] != "project":
                    continue
                author = str(row.get("created_by") or "").strip()
                if not author:
                    continue
                key = (row["tenant_id"], "user", author, str(row["filename"]).lower())
                if key in existing:
                    continue
                rehomed = dict(row)
                rehomed.update(
                    {"id": f"mem-{uuid4().hex}", "scope_type": "user", "scope_id": author}
                )
                self._rows.append(rehomed)
                existing.add(key)
                migrated += 1
            return migrated

    def purge_non_user_scope(self) -> int:
        with self._lock:
            before = len(self._rows)
            self._rows = [r for r in self._rows if r["scope_type"] == "user"]
            return before - len(self._rows)

    def clear_all(self) -> None:
        with self._lock:
            self._rows.clear()
            self._auto_memory.clear()
            self._main_prompts.clear()


class PgAgentMemoryStore:
    """PostgreSQL 16 长期记忆存储实现（每次操作独立连接，失败显式抛 ``MemoryStoreUnavailable``）。"""

    def __init__(self, dsn: str, *, connect_timeout: float = _PG_CONNECT_TIMEOUT) -> None:
        self._dsn = str(dsn or "").strip()
        if not self._dsn:
            raise ValueError("dsn 不能为空")
        self._connect_timeout = connect_timeout

    def _connect(self) -> PostgresWireConnection:
        return PostgresWireConnection(self._dsn, timeout=self._connect_timeout)

    def _query_json(self, sql: str, params: list[Any]) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(
                    f"SELECT row_to_json(x) AS payload FROM ({sql}) x",
                    tuple(params),
                )
        except Exception as exc:  # noqa: BLE001 - PG 故障统一转 MemoryStoreUnavailable
            logger.warning("读取长期记忆 PG 存储失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise MemoryStoreUnavailable("memory store unavailable") from exc
        out: list[dict[str, Any]] = []
        for item in rows:
            try:
                payload = json.loads(item["payload"])
            except (ValueError, TypeError, KeyError):
                continue
            if isinstance(payload, dict):
                out.append(_normalize_row(payload))
        return out

    def _write_json(self, sql: str, params: list[Any]) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(
                    f"WITH changed AS ({sql}) SELECT row_to_json(changed) AS payload FROM changed",
                    tuple(params),
                )
        except Exception as exc:  # noqa: BLE001 - PG 唯一冲突单独区分，其余转 503
            msg = str(exc)
            if "23505" in msg:
                raise ValueError("duplicate_memory_filename") from exc
            logger.warning("写入长期记忆 PG 存储失败: %s: %s", type(exc).__name__, msg[:200])
            raise MemoryStoreUnavailable("memory store unavailable") from exc
        out: list[dict[str, Any]] = []
        for item in rows:
            try:
                payload = json.loads(item["payload"])
            except (ValueError, TypeError, KeyError):
                continue
            if isinstance(payload, dict):
                out.append(_normalize_row(payload))
        return out

    def _exec(self, sql: str, params: list[Any]) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                return list(conn.execute(sql, tuple(params)))
        except Exception as exc:  # noqa: BLE001
            logger.warning("执行长期记忆 PG 操作失败: %s: %s", type(exc).__name__, str(exc)[:200])
            raise MemoryStoreUnavailable("memory store unavailable") from exc

    @staticmethod
    def _scope_clause(scopes: list[tuple[str, str]]) -> tuple[str, list[Any]]:
        parts: list[str] = []
        params: list[Any] = []
        for stype, sid in scopes:
            parts.append("(scope_type = ? AND scope_id = ?)")
            params.extend([stype, sid])
        return "(" + " OR ".join(parts) + ")", params

    def list_scope_rows(
        self, tenant_id: str, scopes: list[tuple[str, str]]
    ) -> list[dict[str, Any]]:
        if not scopes:
            return []
        clause, scope_params = self._scope_clause(scopes)
        sql = (
            f"SELECT * FROM {MEMORIES_TABLE} "
            f"WHERE tenant_id = ? AND {clause} "
            "ORDER BY pinned DESC, updated_at DESC, id DESC"
        )
        return self._query_json(sql, [tenant_id, *scope_params])

    def get_row_by_id(
        self, tenant_id: str, scopes: list[tuple[str, str]], mem_id: str
    ) -> dict[str, Any] | None:
        if not scopes:
            return None
        clause, scope_params = self._scope_clause(scopes)
        sql = f"SELECT * FROM {MEMORIES_TABLE} WHERE id = ? AND tenant_id = ? AND {clause}"
        rows = self._query_json(sql, [mem_id, tenant_id, *scope_params])
        return rows[0] if rows else None

    def get_row_by_filename(
        self, tenant_id: str, scope_type: str, scope_id: str, filename: str
    ) -> dict[str, Any] | None:
        sql = (
            f"SELECT * FROM {MEMORIES_TABLE} "
            "WHERE tenant_id = ? AND scope_type = ? AND scope_id = ? AND lower(filename) = lower(?)"
        )
        rows = self._query_json(sql, [tenant_id, scope_type, scope_id, filename])
        return rows[0] if rows else None

    def count_scope_rows(self, tenant_id: str, scope_type: str, scope_id: str) -> int:
        rows = self._exec(
            f"SELECT COUNT(*) AS cnt FROM {MEMORIES_TABLE} "
            "WHERE tenant_id = ? AND scope_type = ? AND scope_id = ?",
            [tenant_id, scope_type, scope_id],
        )
        return int(rows[0]["cnt"]) if rows else 0

    def upsert_row(self, row: dict[str, Any]) -> dict[str, Any]:
        norm = _normalize_row(row)
        cols = ", ".join(MEMORY_COLUMNS)
        placeholders = ", ".join("?" for _ in MEMORY_COLUMNS)
        sql = (
            f"INSERT INTO {MEMORIES_TABLE} ({cols}) VALUES ({placeholders}) "
            "ON CONFLICT (tenant_id, scope_type, scope_id, lower(filename)) DO UPDATE SET "
            "filename = excluded.filename, "
            "mem_type = excluded.mem_type, "
            "title = excluded.title, "
            "description = excluded.description, "
            "content = excluded.content, "
            "source = CASE WHEN excluded.source <> '' THEN excluded.source ELSE core_agent_memories.source END, "
            "pinned = excluded.pinned, "
            "expires_at = excluded.expires_at, "
            "updated_at = excluded.updated_at "
            "RETURNING *"
        )
        rows = self._write_json(sql, [norm[c] for c in MEMORY_COLUMNS])
        return rows[0]

    def update_row(
        self, tenant_id: str, scope_type: str, scope_id: str, mem_id: str, changes: dict[str, Any]
    ) -> dict[str, Any] | None:
        allowed = {
            "filename",
            "mem_type",
            "title",
            "description",
            "content",
            "source",
            "pinned",
            "expires_at",
            "updated_at",
        }
        filtered = {k: v for k, v in changes.items() if k in allowed}
        if not filtered:
            return self.get_row_by_id(tenant_id, [(scope_type, scope_id)], mem_id)
        sets = ", ".join(f"{col} = ?" for col in filtered)
        params = [
            *filtered.values(),
            mem_id,
            tenant_id,
            scope_type,
            scope_id,
        ]
        sql = (
            f"UPDATE {MEMORIES_TABLE} SET {sets} "
            "WHERE id = ? AND tenant_id = ? AND scope_type = ? AND scope_id = ? "
            "RETURNING *"
        )
        rows = self._write_json(sql, params)
        return rows[0] if rows else None

    def delete_row(self, tenant_id: str, scope_type: str, scope_id: str, mem_id: str) -> bool:
        rows = self._write_json(
            f"DELETE FROM {MEMORIES_TABLE} "
            "WHERE id = ? AND tenant_id = ? AND scope_type = ? AND scope_id = ? "
            "RETURNING id",
            [mem_id, tenant_id, scope_type, scope_id],
        )
        return bool(rows)

    def increment_recalls(self, tenant_id: str, mem_ids: list[str]) -> None:
        clean_ids = [str(mid).strip() for mid in mem_ids if str(mid).strip()]
        if not clean_ids:
            return
        placeholders = ", ".join("?" for _ in clean_ids)
        try:
            self._exec(
                f"UPDATE {MEMORIES_TABLE} SET recalls = recalls + 1 "
                f"WHERE tenant_id = ? AND id IN ({placeholders})",
                [tenant_id, *clean_ids],
            )
        except MemoryStoreUnavailable:
            # 召回计数属于观测指标，PG 抖动时不阻断主对话。
            pass

    def get_auto_memory(self, tenant_id: str, user_id: str) -> bool:
        rows = self._exec(
            f"SELECT auto_memory FROM {MEMORY_PREFS_TABLE} WHERE tenant_id = ? AND user_id = ?",
            [tenant_id, user_id],
        )
        if not rows:
            return True
        return bool(int(rows[0]["auto_memory"]))

    def set_auto_memory(self, tenant_id: str, user_id: str, enabled: bool) -> bool:
        val = 1 if enabled else 0
        self._exec(
            f"INSERT INTO {MEMORY_PREFS_TABLE} (tenant_id, user_id, auto_memory, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT (tenant_id, user_id) DO UPDATE SET "
            "auto_memory = excluded.auto_memory, updated_at = excluded.updated_at",
            [tenant_id, user_id, val, _now_iso()],
        )
        return bool(enabled)

    def get_main_prompt(self, tenant_id: str, user_id: str) -> dict[str, Any] | None:
        rows = self._exec(
            f"SELECT main_prompt_name, main_prompt_desc, main_prompt_content, updated_at "
            f"FROM {MEMORY_PREFS_TABLE} WHERE tenant_id = ? AND user_id = ?",
            [tenant_id, user_id],
        )
        if not rows:
            return None
        row = rows[0]
        content = str(row.get("main_prompt_content") or "").strip()
        if not content:
            return None
        return {
            "name": str(row.get("main_prompt_name") or "").strip(),
            "desc": str(row.get("main_prompt_desc") or "").strip(),
            "content": content,
            "updated_at": str(row.get("updated_at") or ""),
        }

    def set_main_prompt(
        self, tenant_id: str, user_id: str, *, name: str, desc: str, content: str
    ) -> dict[str, Any]:
        stamp = _now_iso()
        self._exec(
            f"INSERT INTO {MEMORY_PREFS_TABLE} "
            "(tenant_id, user_id, auto_memory, main_prompt_name, main_prompt_desc, main_prompt_content, updated_at) "
            "VALUES (?, ?, 1, ?, ?, ?, ?) "
            "ON CONFLICT (tenant_id, user_id) DO UPDATE SET "
            "main_prompt_name = excluded.main_prompt_name, "
            "main_prompt_desc = excluded.main_prompt_desc, "
            "main_prompt_content = excluded.main_prompt_content, "
            "updated_at = excluded.updated_at",
            [tenant_id, user_id, name, desc, content, stamp],
        )
        return {"name": name, "desc": desc, "content": content, "updated_at": stamp}

    def clear_main_prompt(self, tenant_id: str, user_id: str) -> None:
        self._exec(
            f"UPDATE {MEMORY_PREFS_TABLE} "
            "SET main_prompt_name = '', main_prompt_desc = '', main_prompt_content = '', updated_at = ? "
            "WHERE tenant_id = ? AND user_id = ?",
            [_now_iso(), tenant_id, user_id],
        )

    def purge_project(self, tenant_id: str, project_id: str) -> int:
        rows = self._write_json(
            f"DELETE FROM {MEMORIES_TABLE} "
            "WHERE tenant_id = ? AND scope_type = 'project' AND scope_id = ? "
            "RETURNING id",
            [tenant_id, project_id],
        )
        return len(rows)

    def migrate_project_scope_to_authors(self) -> int:
        """把历史 project 行迁回作者个人名下（WHTEST-1059）：INSERT…SELECT 复制为 ('user', created_by)。

        唯一索引 uq_core_agent_memories_file 上 ON CONFLICT DO NOTHING：作者已有同名个人记忆时
        跳过、保留个人版本；created_by 为空的行无法归属，留给 purge_non_user_scope 清理。
        新 id 用服务端 gen_random_uuid()，避免与既有主键冲突；迁移与后续 DELETE 分两步、各自幂等。
        """
        cols = ", ".join(MEMORY_COLUMNS)
        rows = self._write_json(
            f"INSERT INTO {MEMORIES_TABLE} ({cols}) "
            "SELECT 'mem-' || replace(gen_random_uuid()::text, '-', ''), "
            "tenant_id, 'user', btrim(created_by), filename, mem_type, title, description, "
            "content, source, pinned, recalls, expires_at, created_by, created_at, updated_at "
            f"FROM {MEMORIES_TABLE} "
            "WHERE scope_type = 'project' AND btrim(created_by) <> '' "
            "ON CONFLICT (tenant_id, scope_type, scope_id, lower(filename)) DO NOTHING "
            "RETURNING id",
            [],
        )
        return len(rows)

    def purge_non_user_scope(self) -> int:
        rows = self._write_json(
            f"DELETE FROM {MEMORIES_TABLE} WHERE scope_type <> 'user' RETURNING id", []
        )
        return len(rows)

    def clear_all(self) -> None:
        # 生产 PG 表不随内存 reset 清空（与 oplogs / notifications / project_config 同一口径）。
        return
