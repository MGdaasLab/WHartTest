"""平台模型池的行存储：服务商（core_ai_providers）与模型（core_ai_models）。

表结构的唯一定义处在 wharttest_services.persistence.CORE_SCHEMA_DDL，本包不另存 DDL。

设计要点（对齐 project_config/store_base.py，但本域是平台级、不带 tenant_id）：

- 行是普通 dict，键 = 列名；读数一律经 SELECT row_to_json(x) AS payload FROM (...) x 包装，
  避免 pg_driver 把纯数字文本读成 int、把 \\x 开头的文本读成 bytes。
- 全部同步、线程安全；调用方按「纯存储调用」在工作线程里使用（PG 每次操作都要建连，是阻塞 IO）。
- 内存路径（MemoryPoolStore）一把锁护住全部行，显式内存模式与单测用；
  PG 路径（PgPoolStore）每次操作新开一个连接，无常驻连接、无锁。
- 读写失败即 PoolStoreUnavailable（服务层转 503），绝不静默退回内存。
- 密钥列（api_key_enc / custom_headers_enc）只存 SecretBox 密文；key_fingerprint 是密钥 SHA-256
  前 16 位，仅供迁移归组与「同 Key」判定，绝不回显。
- 迁移备份（core_ai_pool_migration_backups）同理：payload_enc 只存 SecretBox 密文（旧快照的明文 Key /
  请求头）；payload_json 是修复前的明文列，封存行只在里面留一个非 JSON 的标记（SEALED_BACKUP_MARKER），
  历史明文行由服务的 reseal_plaintext_backups 经 seal_backup 原子换成密文。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ..pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.model_pool.store")

PROVIDERS_TABLE = "core_ai_providers"
MODELS_TABLE = "core_ai_models"
MIGRATIONS_TABLE = "core_ai_pool_migrations"
BACKUPS_TABLE = "core_ai_pool_migration_backups"
# 封存备份在 payload_json 列里留的标记。故意不是 JSON：修复前的旧版本只会 json.loads 这一列，读到它在
# 解析处就报错、写不进快照——绝不会把空对象当成一份备份还原进去；明文只在 payload_enc 的密文里。
SEALED_BACKUP_MARKER = (
    "(sealed) the snapshot lives in payload_enc (AES-256-GCM); "
    "read it with: wharttest model-pool rollback --backup <id>"
)

_QUERY_ERROR_PREFIX = "PostgreSQL query error: "
_SQLSTATE_RE = re.compile(r"^\S+ \| \S+ \| (\w{5}) \|")
_UNIQUE_MESSAGE_RE = re.compile(r'^duplicate key value violates unique constraint "([A-Za-z0-9_]+)"$')
_CONSTRAINT_KINDS = {
    "uq_ai_providers_name": "name",
    # 模型的旧名称唯一索引（启动期 DDL 已幂等删除，只剩残留库会命中）：命中只说明名称撞了，按名称冲突回 409。
    "uq_ai_models_name": "name",
    # 「服务商 × 上游模型 ID」部分唯一索引（WHTEST-1292，服务层判重的跨进程兜底）：并发写入撞上时按上游 ID 冲突回 409。
    "uq_ai_models_provider_upstream": "upstream",
}


class PoolStoreUnavailable(Exception):
    """存储这一次没能完成读写（连接类故障、表缺失、语句被取消……）→ 503 model_pool_unavailable。

    异常文本可能带 PostgreSQL 回显的行数据，只供日志；服务层必须映射成静态文案。
    """


class PoolUniqueConflict(Exception):
    """唯一索引冲突（SQLSTATE 23505）→ 409；constraint 取 name（服务商名称 / 模型旧名称索引）/ id。"""

    def __init__(self, entity: str, constraint: str) -> None:
        super().__init__(f"{entity} 的唯一约束 {constraint} 冲突")
        self.entity = entity
        self.constraint = constraint


@dataclass(frozen=True)
class MigrationBatch:
    """一次存量迁移要落库的全部行：服务商、模型与完成标记。

    apply_migration 把它们当**一个事务**写入：要么全部可见，要么一行都不留。半截状态
    （只有服务商、只有完成标记……）会让下一次启动按「模型表非空 / 已迁移」误判，
    所以存储层不提供分步写的入口。
    """

    providers: tuple[dict[str, Any], ...]
    models: tuple[dict[str, Any], ...]
    marker: dict[str, Any]


# 存量迁移事务的咨询锁键（pg_advisory_xact_lock）：两个控制面同时首启时后到的一方等先到的提交，
# 再按「已有完成行」整批跳过，不会双方各写一份。
MIGRATION_ADVISORY_LOCK = 730041001


# 迁移批内每条写入都带这道闸：完成行一旦存在（本事务之前就有，或等锁期间被别的进程写上），整批成为空操作。
_DONE_GUARD_SQL = f"NOT EXISTS (SELECT 1 FROM {MIGRATIONS_TABLE} WHERE status = 'done')"


@dataclass(frozen=True)
class RowTable:
    name: str
    entity: str
    columns: tuple[str, ...]
    int_columns: frozenset[str]
    float_columns: frozenset[str]
    defaults: dict[str, Any] = field(default_factory=dict)
    nullable: frozenset[str] = frozenset()


PROVIDERS = RowTable(
    name=PROVIDERS_TABLE,
    entity="provider",
    columns=(
        "id",
        "name",
        "provider_key",
        "protocol",
        "base_url",
        "api_key_enc",
        "key_fingerprint",
        "custom_headers_enc",
        "enabled",
        "probe_status",
        "probe_at",
        "probe_latency_ms",
        "probe_message",
        "sort_order",
        "created_by",
        "created_by_name",
        "created_at",
        "updated_by",
        "updated_by_name",
        "updated_at",
        "rev",
    ),
    int_columns=frozenset({"enabled", "probe_latency_ms", "sort_order", "rev"}),
    float_columns=frozenset(),
    defaults={
        "api_key_enc": "",
        "key_fingerprint": "",
        "custom_headers_enc": "",
        "enabled": 1,
        "probe_status": "never",
        "probe_at": "",
        "probe_latency_ms": -1,
        "probe_message": "",
        "sort_order": 0,
        "created_by": "",
        "created_by_name": "",
        "updated_by": "",
        "updated_by_name": "",
        "rev": 0,
    },
    nullable=frozenset({"probe_at"}),
)

MODELS = RowTable(
    name=MODELS_TABLE,
    entity="model",
    columns=(
        "id",
        "provider_id",
        "name",
        "model_id",
        "model_type",
        "context_window",
        "max_output",
        "reasoning_levels_json",
        "default_reasoning_level",
        "level_mapping_json",
        "supports_vision",
        "supports_tools",
        "temperature",
        "top_p",
        "max_iters",
        "timeout",
        "concurrency",
        "stream",
        "fallback_model_id",
        "system_prompt",
        "enabled",
        "is_default",
        "sort_order",
        "created_by",
        "created_by_name",
        "created_at",
        "updated_by",
        "updated_by_name",
        "updated_at",
        "rev",
    ),
    int_columns=frozenset(
        {
            "max_output",
            "max_iters",
            "timeout",
            "concurrency",
            "supports_vision",
            "supports_tools",
            "stream",
            "enabled",
            "is_default",
            "sort_order",
            "rev",
        }
    ),
    float_columns=frozenset({"temperature", "top_p"}),
    defaults={
        "model_type": "chat",
        "context_window": "128K",
        "max_output": 8192,
        "reasoning_levels_json": "[]",
        "default_reasoning_level": "",
        "level_mapping_json": "{}",
        "supports_vision": 0,
        "supports_tools": 1,
        "temperature": 0.3,
        "top_p": 0.95,
        "max_iters": None,
        "timeout": 300,
        "concurrency": 8,
        "stream": 1,
        "fallback_model_id": None,
        "system_prompt": "",
        "enabled": 1,
        "is_default": 0,
        "sort_order": 0,
        "created_by": "",
        "created_by_name": "",
        "updated_by": "",
        "updated_by_name": "",
        "rev": 0,
    },
    nullable=frozenset({"max_iters", "fallback_model_id"}),
)


MIGRATIONS = RowTable(
    name=MIGRATIONS_TABLE,
    entity="migration",
    columns=(
        "id",
        "status",
        "source",
        "provider_count",
        "model_count",
        "warnings_json",
        "created_by",
        "created_at",
        "finished_at",
    ),
    int_columns=frozenset({"provider_count", "model_count"}),
    float_columns=frozenset(),
    defaults={
        "status": "done",
        "source": "snapshot",
        "provider_count": 0,
        "model_count": 0,
        "warnings_json": "[]",
        "created_by": "",
        "created_at": "",
        "finished_at": "",
    },
)

BACKUPS = RowTable(
    name=BACKUPS_TABLE,
    entity="backup",
    columns=(
        "id",
        "payload_json",
        "payload_enc",
        "provider_count",
        "model_count",
        "note",
        "created_by",
        "created_at",
    ),
    int_columns=frozenset({"provider_count", "model_count"}),
    float_columns=frozenset(),
    defaults={
        "payload_json": "{}",
        "payload_enc": "",
        "provider_count": 0,
        "model_count": 0,
        "note": "",
        "created_by": "",
        "created_at": "",
    },
)


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def translate_pg_error(exc: BaseException, *, entity: str) -> BaseException:
    """把 pg_driver 抛出的异常翻译成本包的异常；不属于 pg_driver 的异常原样返回。"""
    if not isinstance(exc, (OSError, EOFError, RuntimeError)):
        return exc
    text = str(exc)
    body = text[len(_QUERY_ERROR_PREFIX) :] if text.startswith(_QUERY_ERROR_PREFIX) else ""
    match = _SQLSTATE_RE.match(body)
    state = match.group(1) if match else ""
    fields = body.split(" | ")
    if state == "23505":
        unique = _UNIQUE_MESSAGE_RE.match(fields[3]) if len(fields) > 3 else None
        return PoolUniqueConflict(
            entity, _CONSTRAINT_KINDS.get(unique.group(1) if unique else "", "id")
        )
    logger.warning("模型池存储访问 PostgreSQL 失败：%s", _short(exc))
    return PoolStoreUnavailable(_short(exc))


def check_row(table: RowTable, row: dict[str, Any]) -> dict[str, Any]:
    """校验并补齐默认值，返回按列顺序排好的整行。"""
    if not isinstance(row, dict):
        raise ValueError(f"{table.name} 的行必须是 dict")
    unknown = sorted(set(row) - set(table.columns))
    if unknown:
        raise ValueError(f"{table.name} 没有列 {', '.join(unknown)}")
    full = {column: row.get(column, table.defaults.get(column)) for column in table.columns}
    for column, value in full.items():
        if column in table.int_columns:
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{table.name}.{column} 必须是整数")
            continue
        if column in table.float_columns:
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{table.name}.{column} 必须是数字")
            full[column] = float(value)
            continue
        if value is None:
            if column not in table.nullable:
                raise ValueError(f"{table.name}.{column} 不可为 NULL")
            continue
        if not isinstance(value, str):
            raise ValueError(f"{table.name}.{column} 必须是字符串")
        if "\x00" in value:
            raise ValueError(f"{table.name}.{column} 含 NUL 字符")
    return full


def check_changes(table: RowTable, changes: dict[str, Any]) -> None:
    """校验待更新的列：不可更新列、类型都要在落笔前挡住。"""
    if not isinstance(changes, dict) or not changes:
        raise ValueError(f"{table.name} 的 changes 不能为空")
    for column, value in changes.items():
        if column not in table.columns or column in ("id", "rev", "created_at", "created_by"):
            raise ValueError(f"{table.name} 不可更新列 {column!r}")
        _check_column(table, column, value)


def _check_column(table: RowTable, column: str, value: Any) -> None:
    if column in table.int_columns:
        if value is None:
            return
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{table.name}.{column} 必须是整数")
        return
    if column in table.float_columns:
        if value is None:
            return
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{table.name}.{column} 必须是数字")
        return
    if value is None:
        if column not in table.nullable:
            raise ValueError(f"{table.name}.{column} 不可为 NULL")
        return
    if not isinstance(value, str):
        raise ValueError(f"{table.name}.{column} 必须是字符串")
    if "\x00" in value:
        raise ValueError(f"{table.name}.{column} 含 NUL 字符")


class MemoryPoolStore:
    """内存路径：两张表各一个行列表，一把锁护住全部读写；显式内存模式与单测用。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._providers: dict[str, dict[str, Any]] = {}
        self._models: dict[str, dict[str, Any]] = {}
        self._migrations: list[dict[str, Any]] = []
        self._backups: list[dict[str, Any]] = []

    def reset(self) -> None:
        with self._lock:
            self._providers = {}
            self._models = {}
            self._migrations = []
            self._backups = []

    # -- providers -----------------------------------------------------
    def list_providers(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(r) for r in self._providers.values()]
        return sorted(rows, key=lambda r: (r["sort_order"], str(r["name"]).lower()))

    def get_provider(self, provider_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._providers.get(provider_id)
            return dict(row) if row is not None else None

    def insert_provider(self, row: dict[str, Any]) -> dict[str, Any]:
        full = check_row(PROVIDERS, row)
        with self._lock:
            conflict = self._provider_conflict(full["id"], full["name"])
            if conflict:
                raise PoolUniqueConflict("provider", conflict)
            self._providers[full["id"]] = dict(full)
        return dict(full)

    def update_provider(self, provider_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        check_changes(PROVIDERS, changes)
        with self._lock:
            current = self._providers.get(provider_id)
            if current is None:
                return None
            merged = {**current, **changes, "rev": current["rev"] + 1}
            conflict = self._provider_conflict(provider_id, merged["name"])
            if conflict:
                raise PoolUniqueConflict("provider", conflict)
            self._providers[provider_id] = merged
            return dict(merged)

    def delete_provider(self, provider_id: str) -> bool:
        with self._lock:
            return self._providers.pop(provider_id, None) is not None

    def delete_provider_cascade(
        self,
        provider_id: str,
        *,
        owned_model_ids: Sequence[str],
        clear_fallback_model_ids: Sequence[str],
        cleared_at: str = "",
    ) -> bool:
        """服务商 + 其全部模型 + 悬空备用引用清理在**同一把锁内**一次完成。

        KV3sQFeu（delete_provider 无事务）：先整体校验再落笔——任一待删模型已不存在
        （并发删除竞态）直接抛 PoolStoreUnavailable 且不写任何一行，绝不留下「删了
        一半模型」的中间态。内存路径的原子性靠锁 + 校验后成批突变保证。
        """
        with self._lock:
            if provider_id not in self._providers:
                return False
            missing = [model_id for model_id in owned_model_ids if model_id not in self._models]
            if missing:
                raise PoolStoreUnavailable(f"cascade delete: models already gone: {missing}")
            for model_id in clear_fallback_model_ids:
                row = self._models.get(model_id)
                if row is None:
                    continue
                merged = {**row, "fallback_model_id": None, "updated_at": cleared_at,
                          "rev": int(row.get("rev") or 0) + 1}
                self._models[model_id] = merged
            for model_id in owned_model_ids:
                self._models.pop(model_id, None)
            self._providers.pop(provider_id, None)
            return True

    def _provider_conflict(self, provider_id: str, name: str) -> str | None:
        for other_id, row in self._providers.items():
            if other_id == provider_id:
                continue
            if str(row["name"]).lower() == str(name).lower():
                return "name"
        return None

    # -- models --------------------------------------------------------
    def list_models(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(r) for r in self._models.values()]
        return sorted(rows, key=lambda r: (r["sort_order"], str(r["name"]).lower()))

    def get_model(self, model_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._models.get(model_id)
            return dict(row) if row is not None else None

    # 表上有「服务商 × 上游模型 ID」的部分唯一索引（WHTEST-1292 跨进程兜底，启动期 DDL 先清洗存量
    # 重复行再建索引；PG 路径由 uq_ai_models_provider_upstream 兜底）。内存路径按同一语义在落笔前把关，
    # 让显式内存模式与单测看到和 PG 一致的 409；名称只是展示名、可以重复。
    def insert_model(self, row: dict[str, Any]) -> dict[str, Any]:
        full = check_row(MODELS, row)
        with self._lock:
            conflict = self._model_upstream_conflict(full)
            if conflict:
                raise PoolUniqueConflict("model", conflict)
            self._models[full["id"]] = dict(full)
        return dict(full)

    def _model_upstream_conflict(self, full: dict[str, Any]) -> str | None:
        """同服务商下重复的非空上游模型 ID（与服务层 _reject_upstream_conflict / PG 部分唯一索引同口径）。"""
        upstream = str(full.get("model_id") or "").strip().lower()
        if not upstream:
            return None
        provider_id = str(full.get("provider_id") or "")
        for other in self._models.values():
            if str(other.get("provider_id") or "") != provider_id:
                continue
            if str(other.get("model_id") or "").strip().lower() == upstream:
                return "upstream"
        return None

    def update_model(self, model_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        check_changes(MODELS, changes)
        with self._lock:
            current = self._models.get(model_id)
            if current is None:
                return None
            merged = {**current, **changes, "rev": current["rev"] + 1}
            self._models[model_id] = merged
            return dict(merged)

    def delete_model(self, model_id: str) -> bool:
        with self._lock:
            return self._models.pop(model_id, None) is not None

    # -- 迁移标记与备份 -------------------------------------------------
    def list_migrations(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._migrations]

    def insert_migration(self, row: dict[str, Any]) -> None:
        with self._lock:
            self._migrations.append(dict(row))

    def insert_backup(self, row: dict[str, Any]) -> None:
        # 与 PG 路径同一语义：同 id 已存在时什么都不做（备份 id 由内容摘要决定，重试不产生重复行）。
        full = check_row(BACKUPS, row)
        with self._lock:
            if any(existing["id"] == full["id"] for existing in self._backups):
                return
            self._backups.append(dict(full))

    def list_backups(self) -> list[dict[str, Any]]:
        with self._lock:
            return sorted(
                (dict(r) for r in self._backups), key=lambda r: str(r.get("created_at") or ""), reverse=True
            )

    def get_backup(self, backup_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = next((r for r in self._backups if r["id"] == backup_id), None)
            return dict(row) if row is not None else None

    def seal_backup(self, backup_id: str, *, sealed: str, plaintext: str) -> bool:
        """明文备份换密文（锁内一步完成）：仅当这一行仍是这份明文时才改，返回是否改到。"""
        with self._lock:
            row = next((r for r in self._backups if r["id"] == backup_id), None)
            if row is None or str(row.get("payload_json") or "") != plaintext:
                return False
            row["payload_enc"] = sealed
            row["payload_json"] = SEALED_BACKUP_MARKER
            return True

    def apply_migration(self, batch: MigrationBatch) -> bool:
        """整批一次落库（校验先行，任何一行不合法整批不写）；已有完成行时整批跳过。"""
        providers = [check_row(PROVIDERS, row) for row in batch.providers]
        models = [check_row(MODELS, row) for row in batch.models]
        marker = check_row(MIGRATIONS, batch.marker)
        with self._lock:
            if any(str(row.get("status") or "") == "done" for row in self._migrations):
                return False
            for full in providers:
                self._providers.setdefault(full["id"], dict(full))
            for full in models:
                self._models.setdefault(full["id"], dict(full))
            self._migrations.append(dict(marker))
            return True


class PgPoolStore:
    """PG 路径：每次操作新开一个连接，无常驻连接、无锁；构造不做任何 IO。"""

    def __init__(self, dsn: str, *, connect_timeout: float = 5.0) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn 不能为空")
        self._dsn = dsn
        self._connect_timeout = connect_timeout

    def reset(self) -> None:
        """PG 路径没有内存态可清（表数据不受 reset_to_clean_state 影响）。"""

    # -- providers -----------------------------------------------------
    def list_providers(self) -> list[dict[str, Any]]:
        return self._read(
            f"SELECT * FROM {PROVIDERS_TABLE} ORDER BY sort_order, lower(name)", [], PROVIDERS
        )

    def get_provider(self, provider_id: str) -> dict[str, Any] | None:
        rows = self._read(f"SELECT * FROM {PROVIDERS_TABLE} WHERE id = ?", [provider_id], PROVIDERS)
        return rows[0] if rows else None

    def insert_provider(self, row: dict[str, Any]) -> dict[str, Any]:
        check_row(PROVIDERS, row)
        columns = tuple(row)
        placeholders = ", ".join("?" for _ in columns)
        rows = self._write(
            f"INSERT INTO {PROVIDERS_TABLE} ({', '.join(columns)}) "
            f"VALUES ({placeholders}) RETURNING *",
            list(row.values()),
            PROVIDERS,
        )
        return rows[0]

    def update_provider(self, provider_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        check_changes(PROVIDERS, changes)
        assignments = ", ".join(f"{column} = ?" for column in changes)
        rows = self._write(
            f"UPDATE {PROVIDERS_TABLE} SET {assignments}, rev = rev + 1 WHERE id = ? RETURNING *",
            [*changes.values(), provider_id],
            PROVIDERS,
        )
        return rows[0] if rows else None

    def delete_provider(self, provider_id: str) -> bool:
        rows = self._write(
            f"DELETE FROM {PROVIDERS_TABLE} WHERE id = ? RETURNING id", [provider_id], PROVIDERS
        )
        return bool(rows)

    def delete_provider_cascade(
        self,
        provider_id: str,
        *,
        owned_model_ids: Sequence[str],
        clear_fallback_model_ids: Sequence[str],
        cleared_at: str = "",
    ) -> bool:
        """服务商删除 + 模型级联 + 悬空备用引用清理在**同一个连接的隐式事务**里执行。

        与 apply_migration 同一报文口径：一条简单查询报文 = 一个隐式事务，任一语句
        出错 / 连接中断整批回滚（KV3sQFeu）：循环删模型中途失败不会留下「删了一半
        模型、服务商还在」的中间态，重试看到的是删除前的完整状态。
        """
        statements: list[tuple[str, list[Any]]] = []
        for model_id in clear_fallback_model_ids:
            statements.append(
                (
                    f"UPDATE {MODELS_TABLE} SET fallback_model_id = NULL, updated_at = ?, "
                    "rev = rev + 1 WHERE id = ?",
                    [cleared_at, model_id],
                )
            )
        for model_id in owned_model_ids:
            statements.append((f"DELETE FROM {MODELS_TABLE} WHERE id = ?", [model_id]))
        statements.append(
            (f"DELETE FROM {PROVIDERS_TABLE} WHERE id = ? RETURNING id", [provider_id])
        )
        sql = ";\n".join(text for text, _ in statements)
        params = [value for _, values in statements for value in values]
        if any(isinstance(v, str) and "\x00" in v for v in params):
            raise ValueError("存储参数含 NUL 字符")
        try:
            with PostgresWireConnection(self._dsn, timeout=self._connect_timeout) as conn:
                rows = conn.execute(sql, params)
        except (OSError, EOFError, RuntimeError) as exc:
            raise translate_pg_error(exc, entity=PROVIDERS.entity) from exc
        return any(isinstance(row, dict) and "id" in row for row in rows)

    # -- models --------------------------------------------------------
    def list_models(self) -> list[dict[str, Any]]:
        return self._read(
            f"SELECT * FROM {MODELS_TABLE} ORDER BY sort_order, lower(name)", [], MODELS
        )

    def get_model(self, model_id: str) -> dict[str, Any] | None:
        rows = self._read(f"SELECT * FROM {MODELS_TABLE} WHERE id = ?", [model_id], MODELS)
        return rows[0] if rows else None

    def insert_model(self, row: dict[str, Any]) -> dict[str, Any]:
        check_row(MODELS, row)
        columns = tuple(row)
        placeholders = ", ".join("?" for _ in columns)
        rows = self._write(
            f"INSERT INTO {MODELS_TABLE} ({', '.join(columns)}) "
            f"VALUES ({placeholders}) RETURNING *",
            list(row.values()),
            MODELS,
        )
        return rows[0]

    def update_model(self, model_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        check_changes(MODELS, changes)
        assignments = ", ".join(f"{column} = ?" for column in changes)
        rows = self._write(
            f"UPDATE {MODELS_TABLE} SET {assignments}, rev = rev + 1 WHERE id = ? RETURNING *",
            [*changes.values(), model_id],
            MODELS,
        )
        return rows[0] if rows else None

    def delete_model(self, model_id: str) -> bool:
        rows = self._write(f"DELETE FROM {MODELS_TABLE} WHERE id = ? RETURNING id", [model_id], MODELS)
        return bool(rows)

    # -- 迁移标记与备份 -------------------------------------------------
    def list_migrations(self) -> list[dict[str, Any]]:
        return self._read(
            f"SELECT * FROM {MIGRATIONS_TABLE} ORDER BY created_at", [], MIGRATIONS
        )

    def insert_migration(self, row: dict[str, Any]) -> None:
        full = check_row(MIGRATIONS, row)
        columns = tuple(full)
        placeholders = ", ".join("?" for _ in columns)
        self._write(
            f"INSERT INTO {MIGRATIONS_TABLE} ({', '.join(columns)}) VALUES ({placeholders}) "
            f"ON CONFLICT (id) DO NOTHING RETURNING id",
            list(full.values()),
            MIGRATIONS,
        )

    def insert_backup(self, row: dict[str, Any]) -> None:
        full = check_row(BACKUPS, row)
        columns = tuple(full)
        placeholders = ", ".join("?" for _ in columns)
        self._write(
            f"INSERT INTO {BACKUPS_TABLE} ({', '.join(columns)}) VALUES ({placeholders}) "
            f"ON CONFLICT (id) DO NOTHING RETURNING id",
            list(full.values()),
            BACKUPS,
        )

    def list_backups(self) -> list[dict[str, Any]]:
        return self._read(f"SELECT * FROM {BACKUPS_TABLE} ORDER BY created_at DESC", [], BACKUPS)

    def get_backup(self, backup_id: str) -> dict[str, Any] | None:
        rows = self._read(f"SELECT * FROM {BACKUPS_TABLE} WHERE id = ?", [backup_id], BACKUPS)
        return rows[0] if rows else None

    def seal_backup(self, backup_id: str, *, sealed: str, plaintext: str) -> bool:
        """明文备份换密文（单条语句 = 原子替换）：仅当这一行仍是这份明文时才改，返回是否改到。

        并发的另一路（另一个控制面进程）先改掉时本路匹配 0 行，不会用旧明文覆盖它换好的密文。
        """
        rows = self._write(
            f"UPDATE {BACKUPS_TABLE} SET payload_json = ?, payload_enc = ? "
            "WHERE id = ? AND payload_json = ? RETURNING id",
            [SEALED_BACKUP_MARKER, sealed, backup_id, plaintext],
            BACKUPS,
        )
        return bool(rows)

    def apply_migration(self, batch: MigrationBatch) -> bool:
        """服务商、模型、完成标记在**同一个事务**里写入（一条简单查询报文 = 一个隐式事务）。

        - 首句取事务级咨询锁：并发的另一路迁移等到本事务结束后才继续；
        - 每条写入都带「没有完成行」闸门，后到的一方整批空转，不会写出第二份；
        - 任一语句出错 / 连接中断，整批回滚：表里不会留下「只有服务商」之类的半截状态；
          调用方超时后重试时按主键 DO NOTHING，已提交的那一份原样复用。

        返回完成标记是否由本次写入（False = 已有完成行，整批跳过）。
        """
        statements: list[tuple[str, list[Any]]] = [
            (f"SELECT pg_advisory_xact_lock({MIGRATION_ADVISORY_LOCK})", [])
        ]
        for table, rows in ((PROVIDERS, batch.providers), (MODELS, batch.models)):
            for row in rows:
                full = check_row(table, row)
                columns = ", ".join(full)
                selects = ", ".join("?" for _ in full)
                statements.append(
                    (
                        f"INSERT INTO {table.name} ({columns}) "
                        f"SELECT {selects} WHERE {_DONE_GUARD_SQL} "
                        f"ON CONFLICT (id) DO NOTHING",
                        list(full.values()),
                    )
                )
        marker = check_row(MIGRATIONS, batch.marker)
        marker_columns = ", ".join(marker)
        marker_selects = ", ".join("?" for _ in marker)
        statements.append(
            (
                f"INSERT INTO {MIGRATIONS_TABLE} ({marker_columns}) "
                f"SELECT {marker_selects} WHERE {_DONE_GUARD_SQL} "
                f"ON CONFLICT (id) DO NOTHING RETURNING id",
                list(marker.values()),
            )
        )
        sql = ";\n".join(text for text, _ in statements)
        params = [value for _, values in statements for value in values]
        if any(isinstance(v, str) and "\x00" in v for v in params):
            raise ValueError("存储参数含 NUL 字符")
        try:
            with PostgresWireConnection(self._dsn, timeout=self._connect_timeout) as conn:
                # 结果行只有两种：咨询锁的空行、完成标记 RETURNING id（已被别的进程抢先时没有这一行）。
                rows = conn.execute(sql, params)
        except (OSError, EOFError, RuntimeError) as exc:
            raise translate_pg_error(exc, entity=MIGRATIONS.entity) from exc
        return any(isinstance(row, dict) and "id" in row for row in rows)

    # -- 底层 ----------------------------------------------------------
    def _read(self, sql: str, params: list[Any], table: RowTable) -> list[dict]:
        return self._run([(f"SELECT row_to_json(x) AS payload FROM ({sql}) x", params)], table)

    def _write(self, sql: str, params: list[Any], table: RowTable) -> list[dict]:
        statement = f"WITH changed AS ({sql}) SELECT row_to_json(changed) AS payload FROM changed"
        return self._run([(statement, params)], table)

    def _run(self, statements: list[tuple[str, list[Any]]], table: RowTable) -> list[dict]:
        sql = ";\n".join(text for text, _ in statements)
        params = [value for _, values in statements for value in values]
        if any(isinstance(v, str) and "\x00" in v for v in params):
            raise ValueError("存储参数含 NUL 字符")
        try:
            with PostgresWireConnection(self._dsn, timeout=self._connect_timeout) as conn:
                rows = conn.execute(sql, params)
        except (OSError, EOFError, RuntimeError) as exc:
            raise translate_pg_error(exc, entity=table.entity) from exc
        return [json.loads(row["payload"]) for row in rows]


__all__ = [
    "BACKUPS_TABLE",
    "MIGRATION_ADVISORY_LOCK",
    "MIGRATIONS_TABLE",
    "MigrationBatch",
    "MODELS",
    "MODELS_TABLE",
    "MemoryPoolStore",
    "PgPoolStore",
    "PoolStoreUnavailable",
    "PoolUniqueConflict",
    "PROVIDERS",
    "PROVIDERS_TABLE",
    "SEALED_BACKUP_MARKER",
]
