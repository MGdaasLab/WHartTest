"""项目配置行存储的公共底座：异常、表规格、行校验、SQLSTATE 翻译与两个实现的表无关核心。

行是普通 ``dict``，键 = 列名（``CORE_SCHEMA_DDL`` 里十一张 ``core_project_*`` 表的列：密钥 / 仓库 / 版本 / 项目概览布局 /
版本 Webhook / 版本变更集 / 键值对类密文 / 版本对比详情的记录 / 版本差异说明的周段摘要 / 版本差异说明的文档 / 项目私有自定义模型）。
``store_secrets`` / ``store_repos`` / ``store_versions`` / ``store_layouts`` / ``store_version_hooks`` /
``store_changesets`` / ``store_secret_kvs`` / ``store_changeset_pairs`` / ``store_change_docs``
在这两个核心之上实现各表的读写，
``store`` 把它们组合成对外的 ``MemoryConfigStore`` / ``PgConfigStore``；
两个实现语义一致：带默认值的列可以缺省、名称唯一性不分大小写、仓库的 ``secret_id`` 受复合外键 RESTRICT 约束
（只能引用同一租户、同一项目内的密钥）、仓库与版本的每次写都让 ``rev`` 自增、布局按 ``(租户, 项目, 用户)`` 至多一行、
版本 Webhook 按 ``(租户, 项目, 版本, 仓库)`` 至多一行、变更集按 ``(租户, 项目, 版本)`` 至多一行、对比详情的记录按
``(租户, 项目, 起始版本, 版本)`` 至多一行、周段摘要按 ``(租户, 项目, 缓存键)`` 至多一行、差异说明的文档按
``(租户, 项目, 起始版本, 版本, 语言)`` 至多一行。
表结构的唯一定义处在 ``wharttest_services.persistence.CORE_SCHEMA_DDL``，本包不另存 DDL。

设计要点（``docs/PROJECT-CONFIG.md``）：

- 全部同步、线程安全；调用方按「纯存储调用」在工作线程里使用（PG 每次操作都要建连，是阻塞 IO）。
- 不进 pickle 快照：三张表由行存储直写，密钥值只以密文（``secret_enc``）落库。
- 内存路径（``MemoryStoreCore``）：显式内存模式（``WHARTTEST_MEMORY_ONLY=1``）与测试用，一把锁护住全部行。
- PG 路径（``PgStoreCore``）：**每次操作新开一个连接**，无常驻连接、无锁、无退避，线程安全靠「一线程一连接」。
  读写失败即 ``StoreUnavailable``（服务层转 503），绝不静默退回内存。

pg_driver 的坑与规避（``wharttest_services.pg_driver``）：

- 读回一律用 ``SELECT row_to_json(x) AS payload FROM (...) x`` 包装，否则纯数字文本会变 ``int``、
  ``\\x`` 开头的文本会变 ``bytes``。
- SQL 文本里的 ``?`` 一律是占位符：本包的 SQL（含 CTE 与字面量）不出现字面 ``?``；列名只取自
  白名单（三张表的列），值一律走参数。
- 无事务 API：需要原子性的操作（``unlink_repo`` / ``purge_project`` / ``restore_project``）把多条语句放进**同一次**
  ``execute()``。简单查询协议里一条 Query 消息内的多条语句是同一个隐式事务，任一失败整体回滚。
- ``purge_project`` 返回它删掉的整行，``restore_project`` 把这些行逐列原样写回：服务层删除项目时，清表之后
  「从 identity 删除项目」万一失败，靠这一对把刚清掉的行放回去（补偿）。
- SQLSTATE 取错误文本的第 3 个字段（去掉固定前缀后按位置匹配，不用子串——DETAIL 会回显用户输入）：
  23505 → ``UniqueConflict``；23503 → ``RestrictViolation``；其余 22 / 23 类 → ``StoreDataError``；
  连接类与其余 → ``StoreUnavailable``。映射见 :func:`translate_pg_error`。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from typing import Any

from ..pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.project_config.store")

SECRETS_TABLE = "core_project_secrets"
SECRET_KVS_TABLE = "core_project_secret_kvs"
SECRET_DBS_TABLE = "core_project_secret_dbs"
REPOS_TABLE = "core_project_repos"
VERSIONS_TABLE = "core_project_versions"
LAYOUTS_TABLE = "core_project_overview_layouts"
CARDS_TABLE = "core_project_overview_cards"
HOOKS_TABLE = "core_project_version_hooks"
CHANGESETS_TABLE = "core_project_changesets"
CHANGESET_PAIRS_TABLE = "core_project_changeset_pairs"
CHANGE_DIGESTS_TABLE = "core_project_change_digests"
CHANGE_DOCS_TABLE = "core_project_change_docs"
MODELS_TABLE = "core_project_models"
ENVIRONMENT_GLOBALS_TABLE = "core_project_environment_globals"
ENVIRONMENTS_TABLE = "core_project_environments"


class StoreUnavailable(Exception):
    """存储这一次没能完成读写（连接类故障、表缺失、语句被取消……）→ 503 ``project_config_unavailable``。

    异常文本可能带 PostgreSQL 回显的行数据，只供日志；服务层必须映射成静态文案。
    """


class StoreDataError(Exception):
    """数据级 SQL 错误（SQLSTATE 22 / 23 类里除唯一冲突、外键冲突以外的情形）→ 400 ``project_config_invalid``。

    调用方先接住 ``UniqueConflict`` / ``RestrictViolation`` 两个子类，再把本类映射成 400。
    异常文本可能带 PostgreSQL 回显的行数据，只供日志；服务层必须映射成静态文案。
    """


class UniqueConflict(StoreDataError):
    """唯一索引冲突（SQLSTATE 23505）。"""

    # 表的实体名：secret / secret_kv / repo / version / layout / hook / changeset / changeset_pair /
    # change_digest / change_doc
    entity: str
    # 命中哪个唯一索引：name / url / user / row / version / pair / key / doc；主键冲突为 "id"
    constraint: str

    def __init__(self, entity: str, constraint: str) -> None:
        super().__init__(f"{entity} 的唯一约束 {constraint} 冲突")
        self.entity = entity
        self.constraint = constraint


class RestrictViolation(StoreDataError):
    """外键 RESTRICT 冲突（SQLSTATE 23503）：删除被仓库引用的密钥，或写入 / 写回的仓库引用了不存在、
    或属于别的租户 / 项目的密钥。"""


# ----------------------------------------------------------------------
# 表规格：列、默认值、可空性逐项对应 CORE_SCHEMA_DDL 里的十张表
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class TableSpec:
    name: str
    entity: str
    columns: tuple[str, ...]
    defaults: dict[str, Any]  # DDL 里带 DEFAULT 的列
    nullable: frozenset[str]  # DDL 里可空的列
    unique_indexes: dict[str, str]  # 唯一索引名 → UniqueConflict.constraint


SECRETS = TableSpec(
    name=SECRETS_TABLE,
    entity="secret",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "name",
        "description",
        "origin",
        "username",
        "secret_enc",
        "expires_on",
        "created_by",
        "created_by_name",
        "created_at",
        "updated_by",
        "updated_by_name",
        "updated_at",
    ),
    defaults={
        "description": "",
        "username": "",
        "created_by_name": "",
        "updated_by": "",
        "updated_by_name": "",
    },
    nullable=frozenset({"expires_on"}),
    unique_indexes={"uq_project_secrets_name": "name"},
)
REPOS = TableSpec(
    name=REPOS_TABLE,
    entity="repo",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "url",
        "name",
        "description",
        "default_branch",
        "secret_id",
        "head_sha",
        "sync_status",
        "sync_error_json",
        "synced_at",
        "rev",
        "created_by",
        "created_by_name",
        "created_at",
        "updated_by",
        "updated_by_name",
        "updated_at",
    ),
    defaults={
        "description": "",
        "sync_status": "ok",
        "sync_error_json": "",
        "rev": 0,
        "created_by_name": "",
        "updated_by": "",
        "updated_by_name": "",
    },
    nullable=frozenset({"secret_id", "head_sha", "synced_at"}),
    unique_indexes={"uq_project_repos_url": "url", "uq_project_repos_name": "name"},
)
VERSIONS = TableSpec(
    name=VERSIONS_TABLE,
    entity="version",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "name",
        "note",
        "status",
        "anchors_json",
        "rev",
        "created_by",
        "created_by_name",
        "created_at",
        "updated_at",
        "locked_at",
        "locked_by_name",
        "released_at",
        "archived_at",
    ),
    defaults={
        "note": "",
        "status": "active",
        "anchors_json": "[]",
        "rev": 0,
        "created_by_name": "",
        "locked_by_name": "",
    },
    nullable=frozenset({"locked_at", "released_at", "archived_at"}),
    unique_indexes={"uq_project_versions_name": "name"},
)
LAYOUTS = TableSpec(
    name=LAYOUTS_TABLE,
    entity="layout",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "user_id",
        "layout_json",
        "created_at",
        "created_by",
        "updated_at",
    ),
    defaults={},
    nullable=frozenset(),
    unique_indexes={"uq_project_overview_layouts_user": "user"},
)
# 卡片集合（项目级、全员共享一张）：rev 是乐观锁版本号，由服务层读写（GET 回给前端、PUT 必须带上）。
CARDS = TableSpec(
    name=CARDS_TABLE,
    entity="card",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "cards_json",
        "rev",
        "created_at",
        "created_by",
        "updated_at",
    ),
    defaults={"rev": 0},
    nullable=frozenset(),
    unique_indexes={"uq_project_overview_cards_project": "project"},
)
HOOKS = TableSpec(
    name=HOOKS_TABLE,
    entity="hook",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "version_id",
        "repo_id",
        "secret_hash",
        "created_by",
        "created_at",
        "last_received_at",
    ),
    defaults={},
    nullable=frozenset({"last_received_at"}),
    unique_indexes={"uq_project_version_hooks_row": "row"},
)
CHANGESETS = TableSpec(
    name=CHANGESETS_TABLE,
    entity="changeset",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "version_id",
        "baseline_version_id",
        "fingerprint",
        "status",
        "reason",
        "commits_json",
        "files_json",
        "contributors_json",
        "failed_json",
        "without_baseline_json",
        "truncated",
        "extra_json",
        "computed_at",
    ),
    defaults={
        "commits_json": "[]",
        "files_json": "[]",
        "contributors_json": "[]",
        "failed_json": "[]",
        "without_baseline_json": "[]",
        "truncated": 0,
        "extra_json": "{}",
    },
    nullable=frozenset({"baseline_version_id", "reason"}),
    unique_indexes={"uq_project_changesets_version": "version"},
)
# 版本对比详情的记录（显式起始版本 → 目标版本）：列同变更集，``baseline_version_id`` 换成 ``base_version_id``（起始版本由
# 调用方给定、不可空），多一列 ``reversed_json``（按反向范围取到数的那几对）。同样不引用任何表。
CHANGESET_PAIRS = TableSpec(
    name=CHANGESET_PAIRS_TABLE,
    entity="changeset_pair",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "version_id",
        "base_version_id",
        "fingerprint",
        "status",
        "reason",
        "commits_json",
        "files_json",
        "contributors_json",
        "failed_json",
        "without_baseline_json",
        "reversed_json",
        "truncated",
        "extra_json",
        "computed_at",
    ),
    defaults={
        "commits_json": "[]",
        "files_json": "[]",
        "contributors_json": "[]",
        "failed_json": "[]",
        "without_baseline_json": "[]",
        "reversed_json": "[]",
        "truncated": 0,
        "extra_json": "{}",
    },
    nullable=frozenset({"reason"}),
    unique_indexes={"uq_project_changeset_pairs_pair": "pair"},
)
# 键值对类密文：条目整体是一个 JSON，加密后存 ``items_cipher``；不引用任何表、也不被引用（没有外键）。
SECRET_KVS = TableSpec(
    name=SECRET_KVS_TABLE,
    entity="secret_kv",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "name",
        "items_cipher",
        "created_by",
        "created_by_name",
        "created_at",
        "updated_by",
        "updated_by_name",
        "updated_at",
        "rev",
    ),
    defaults={"created_by_name": "", "updated_by": "", "updated_by_name": "", "rev": 0},
    nullable=frozenset(),
    unique_indexes={"uq_project_secret_kvs_name": "name"},
)
# 数据库登录凭据：用户名明文、密码只存密文 password_enc；不引用任何表、也不被引用（环境按 id 引用、服务层检查）。
SECRET_DBS = TableSpec(
    name=SECRET_DBS_TABLE,
    entity="secret_db",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "name",
        "username",
        "password_enc",
        "created_by",
        "created_by_name",
        "created_at",
        "updated_by",
        "updated_by_name",
        "updated_at",
        "rev",
    ),
    defaults={"created_by_name": "", "updated_by": "", "updated_by_name": "", "rev": 0},
    nullable=frozenset(),
    unique_indexes={"uq_project_secret_dbs_name": "name"},
)
# 版本差异说明的周段摘要：按内容寻址（cache_key = 仓库地址 + ISO 周 + 段内提交 sha + 模型 + 提示词版本的哈希），与「比哪两个
# 版本」无关，所以不带版本列。digest_json 是功能点清单；extra_json 恒为 '{}'。不引用任何表。
CHANGE_DIGESTS = TableSpec(
    name=CHANGE_DIGESTS_TABLE,
    entity="change_digest",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "cache_key",
        "repo_url",
        "week",
        "commits_count",
        "digest_json",
        "model_id",
        "prompt_version",
        "tokens_json",
        "extra_json",
        "created_at",
    ),
    defaults={"tokens_json": "{}", "extra_json": "{}"},
    nullable=frozenset(),
    unique_indexes={"uq_project_change_digests_key": "key"},
)
# 版本差异说明的文档：一对「起始版本 → 目标版本」× 语言至多一行。fingerprint 是这份文档全部输入的哈希（过期判定）；
# basis_json 是响应里 basis 的形状。不对 core_project_versions 建外键：删版本时由 delete_version 连带删掉。
CHANGE_DOCS = TableSpec(
    name=CHANGE_DOCS_TABLE,
    entity="change_doc",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "base_version_id",
        "version_id",
        "lang",
        "fingerprint",
        "content",
        "model_id",
        "model_name",
        "basis_json",
        "tokens_json",
        "generated_by",
        "generated_by_name",
        "generated_at",
        "extra_json",
    ),
    defaults={"tokens_json": "{}", "generated_by_name": "", "extra_json": "{}"},
    nullable=frozenset(),
    unique_indexes={"uq_project_change_docs_doc": "doc"},
)
# 项目私有自定义模型：非敏感参数 JSON 存 config_json，敏感凭据（apiKey/customHeaders）加密存 credentials_enc。
# 不引用任何表、也不被引用（没有外键）。
MODELS = TableSpec(
    name=MODELS_TABLE,
    entity="model",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "name",
        "model_type",
        "enabled",
        "config_json",
        "credentials_enc",
        "created_by",
        "created_by_name",
        "created_at",
        "updated_by",
        "updated_by_name",
        "updated_at",
        "rev",
    ),
    defaults={
        "model_type": "chat",
        "enabled": 1,
        "config_json": "{}",
        "credentials_enc": "",
        "created_by_name": "",
        "updated_by": "",
        "updated_by_name": "",
        "rev": 0,
    },
    nullable=frozenset(),
    unique_indexes={"uq_project_models_name": "name"},
)
# 项目环境：全局变量 / 请求头（每个项目至多一行）与环境条目（URL / 变量 / 请求头 / 函数 / 数据库密钥引用 / 测试账号）。
# 数据库账号密码不在这里：database_json 只存密钥 ID 与键名，运行时由服务层解出；
# 测试账号（账号 / 密码 / 角色）是有意明文的低敏感测试凭据（docs/PROJECT-CONFIG.md §15），供 AI 生成与插件执行取用。
ENVIRONMENT_GLOBALS = TableSpec(
    name=ENVIRONMENT_GLOBALS_TABLE,
    entity="environment_global",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "variables_json",
        "headers_json",
        "created_by",
        "created_by_name",
        "created_at",
        "updated_by",
        "updated_by_name",
        "updated_at",
    ),
    defaults={
        "variables_json": "[]",
        "headers_json": "[]",
        "created_by_name": "",
        "updated_by": "",
        "updated_by_name": "",
    },
    nullable=frozenset(),
    unique_indexes={"uq_project_environment_globals_scope": "project"},
)
ENVIRONMENTS = TableSpec(
    name=ENVIRONMENTS_TABLE,
    entity="environment",
    columns=(
        "id",
        "tenant_id",
        "project_id",
        "name",
        "base_url",
        "is_default",
        "variables_json",
        "headers_json",
        "functions_json",
        "database_json",
        "test_accounts_json",
        "insecure_skip_verify",
        "rev",
        "created_by",
        "created_by_name",
        "created_at",
        "updated_by",
        "updated_by_name",
        "updated_at",
    ),
    defaults={
        "base_url": "",
        "is_default": 0,
        "variables_json": "[]",
        "headers_json": "[]",
        "functions_json": "[]",
        "database_json": "{}",
        "test_accounts_json": "[]",
        "insecure_skip_verify": 0,
        "rev": 0,
        "created_by_name": "",
        "updated_by": "",
        "updated_by_name": "",
    },
    nullable=frozenset(),
    unique_indexes={"uq_project_environments_name": "name"},
)
TABLES = (
    SECRETS,
    REPOS,
    VERSIONS,
    LAYOUTS,
    CARDS,
    HOOKS,
    CHANGESETS,
    SECRET_KVS,
    SECRET_DBS,
    CHANGESET_PAIRS,
    CHANGE_DIGESTS,
    CHANGE_DOCS,
    MODELS,
    ENVIRONMENT_GLOBALS,
    ENVIRONMENTS,
)
TABLE_BY_NAME = {table.name: table for table in TABLES}
# purge 的删除顺序：外键 RESTRICT 要求仓库先于密钥消失，锚点与 Webhook 都挂在仓库上 → 差异说明的文档 → 周段摘要
# → 对比详情的记录 → 变更集 → 版本 → Webhook → 仓库 → 密钥 → 键值对密文 → 项目自定义模型（不引用任何表）→ 布局 → 卡片集合。
PURGE_ORDER = (
    CHANGE_DOCS,
    CHANGE_DIGESTS,
    CHANGESET_PAIRS,
    CHANGESETS,
    VERSIONS,
    HOOKS,
    REPOS,
    SECRETS,
    SECRET_KVS,
    SECRET_DBS,
    MODELS,
    LAYOUTS,
    CARDS,
    ENVIRONMENTS,
    ENVIRONMENT_GLOBALS,
)
# 写回顺序：仓库引用的密钥必须先回来。purge / restore 结果的键是 ``list_<键>`` 的那一段。
RESTORE_ORDER = (
    LAYOUTS,
    CARDS,
    MODELS,
    ENVIRONMENTS,
    ENVIRONMENT_GLOBALS,
    SECRET_DBS,
    SECRET_KVS,
    SECRETS,
    REPOS,
    HOOKS,
    VERSIONS,
    CHANGESETS,
    CHANGESET_PAIRS,
    CHANGE_DIGESTS,
    CHANGE_DOCS,
)


def rows_key(table: TableSpec) -> str:
    return f"{table.entity}s"


# 定位列与并发版本号永不出现在 changes 里：作用域由方法参数决定，rev 由存储自己维护。
_IMMUTABLE = frozenset({"id", "tenant_id", "project_id", "rev"})
# 整数列（其余列一律是字符串或 NULL）：rev 由存储自增；变更集的 truncated 是 0 / 1；周段摘要的 commits_count 是提交条数；模型的 enabled 与环境的 is_default / insecure_skip_verify 是 0 / 1。
_INT_COLUMNS = frozenset({"rev", "truncated", "commits_count", "enabled", "is_default", "insecure_skip_verify"})

Statement = tuple[str, list[Any]]


# ----------------------------------------------------------------------
# 行校验（两个 store 共用：先全部校验再落笔，内存路径因此不会留下半截状态）
# ----------------------------------------------------------------------


def check_value(table: TableSpec, column: str, value: Any) -> None:
    if column in _INT_COLUMNS and column in table.columns:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{table.name}.{column} 必须是整数")
        return
    if value is None:
        if column not in table.nullable:
            raise ValueError(f"{table.name}.{column} 不可为 NULL")
        return
    if not isinstance(value, str):
        raise ValueError(f"{table.name}.{column} 必须是字符串（JSON 列请先 json.dumps）")
    if "\x00" in value:
        # NUL 进不了 PostgreSQL 的 TEXT，还会把简单查询协议的报文从中间截断。
        raise ValueError(f"{table.name}.{column} 含 NUL 字符")


def full_row(table: TableSpec, row: dict[str, Any]) -> dict[str, Any]:
    """校验待插入的行并补齐默认值，返回按列顺序排好的整行（内存路径直接存它）。"""
    if not isinstance(row, dict):
        raise ValueError(f"{table.name} 的行必须是 dict")
    unknown = sorted(set(row) - set(table.columns))
    if unknown:
        raise ValueError(f"{table.name} 没有列 {', '.join(unknown)}")
    for column in table.columns:
        if column not in row and column not in table.defaults and column not in table.nullable:
            raise ValueError(f"{table.name}.{column} 缺失")
    full = {column: row.get(column, table.defaults.get(column)) for column in table.columns}
    for column, value in full.items():
        check_value(table, column, value)
    return full


def check_changes(table: TableSpec, changes: dict[str, Any]) -> None:
    if not isinstance(changes, dict) or not changes:
        raise ValueError(f"{table.name} 的 changes 不能为空")
    for column, value in changes.items():
        if column not in table.columns or column in _IMMUTABLE:
            raise ValueError(f"{table.name} 不可更新列 {column!r}")
        check_value(table, column, value)


def check_int(value: Any, label: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise ValueError(f"{label} 必须是整数")


def check_text(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是字符串")
    return value


def version_update_item(item: Any) -> tuple[str, dict[str, Any], int | None]:
    """``unlink_repo`` 的单个版本更新：``{version_id, anchors_json, …可选的其它可更新列[, expect_rev]}``。

    ``expect_rev``（可省略）是该项的 CAS 条件：版本自调用方读了快照之后被改写（或已不存在）→ 这一项 0 行，
    只是不进返回值。``rev`` 本身由存储维护，照旧不可写。
    """
    if not isinstance(item, dict) or "anchors_json" not in item:
        raise ValueError("version_updates 的每一项必须是含 anchors_json 的 dict")
    version_id = check_text(item.get("version_id"), "version_updates.version_id")
    expect_rev = item.get("expect_rev")
    if expect_rev is not None:
        expect_rev = check_int(expect_rev, "version_updates.expect_rev")
    changes = {column: value for column, value in item.items() if column not in ("version_id", "expect_rev")}
    check_changes(VERSIONS, changes)
    return version_id, changes, expect_rev


# ----------------------------------------------------------------------
# SQLSTATE → store 异常
# ----------------------------------------------------------------------

_QUERY_ERROR_PREFIX = "PostgreSQL query error: "
# 固定前缀之后：severity | severity(未本地化) | SQLSTATE | message | detail | …。按位置取第 3 个字段。
_SQLSTATE_RE = re.compile(r"^\S+ \| \S+ \| (\w{5}) \|")
# 主消息恒为此形态，且排在 DETAIL 之前；约束名只从这里取，DETAIL 会回显用户输入。
_UNIQUE_MESSAGE_RE = re.compile(r'^duplicate key value violates unique constraint "([A-Za-z0-9_]+)"$')
_CONSTRAINT_KINDS = {
    "uq_project_secrets_name": "name",
    "uq_project_secret_kvs_name": "name",
    "uq_project_secret_dbs_name": "name",
    "uq_project_repos_url": "url",
    "uq_project_repos_name": "name",
    "uq_project_versions_name": "name",
    "uq_project_overview_layouts_user": "user",
    "uq_project_overview_cards_project": "project",
    "uq_project_version_hooks_row": "row",
    "uq_project_changesets_version": "version",
    "uq_project_changeset_pairs_pair": "pair",
    "uq_project_change_digests_key": "key",
    "uq_project_change_docs_doc": "doc",
    "uq_project_models_name": "name",
    "uq_project_environment_globals_scope": "project",
    "uq_project_environments_name": "name",
}


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def pg_error_fields(exc: BaseException) -> list[str] | None:
    """pg_driver 查询错误的字段列表（已去掉固定前缀）；不是查询错误或格式认不出时返回 ``None``。"""
    text = str(exc)
    if not text.startswith(_QUERY_ERROR_PREFIX):
        return None
    body = text[len(_QUERY_ERROR_PREFIX) :]
    if _SQLSTATE_RE.match(body) is None:
        return None
    return body.split(" | ")


def translate_pg_error(exc: BaseException, *, entity: str) -> BaseException:
    """把 pg_driver 抛出的异常翻译成本包的异常；不属于 pg_driver 的异常（调用方的编程错误）原样返回。

    - ``23505`` → ``UniqueConflict(entity, constraint)``：``constraint`` 取自主消息里的索引名
      （``name`` / ``url``），认不出（主键冲突、消息被本地化）时为 ``"id"``；
    - ``23503`` → ``RestrictViolation``；
    - 其余 22 / 23 类 → ``StoreDataError``；
    - 连接类与其余（建连 / 认证失败、超时、表缺失、语句被取消……）→ ``StoreUnavailable``。
    """
    if not isinstance(exc, (OSError, EOFError, RuntimeError)):
        return exc
    fields = pg_error_fields(exc)
    state = fields[2] if fields is not None else ""
    if state == "23505":
        match = _UNIQUE_MESSAGE_RE.match(fields[3]) if len(fields) > 3 else None
        return UniqueConflict(entity, _CONSTRAINT_KINDS.get(match.group(1) if match else "", "id"))
    if state == "23503":
        return RestrictViolation(_short(exc))
    if state[:2] in ("22", "23"):
        logger.warning("项目配置存储遇到数据级 SQL 错误：%s", _short(exc))
        return StoreDataError(_short(exc))
    logger.warning("项目配置存储访问 PostgreSQL 失败：%s", _short(exc))
    return StoreUnavailable(_short(exc))


# ----------------------------------------------------------------------
# 内存路径的约束检查（对应 PostgreSQL 的主键、lower(name) / url / (tenant_id, project_id, user_id) / (tenant_id, project_id, version_id, repo_id) 唯一索引、外键 RESTRICT）
# ----------------------------------------------------------------------


def in_scope(row: dict[str, Any], tenant_id: str, project_id: str) -> bool:
    return row["tenant_id"] == tenant_id and row["project_id"] == project_id


def find_row(
    rows: list[dict[str, Any]], row_id: str, tenant_id: str, project_id: str
) -> dict[str, Any] | None:
    for row in rows:
        if row["id"] == row_id and in_scope(row, tenant_id, project_id):
            return row
    return None


def unique_conflict(
    table: TableSpec, rows: list[dict[str, Any]], candidate: dict[str, Any], *, self_id: str | None
) -> str | None:
    for row in rows:
        if row["id"] == self_id:
            continue
        if row["id"] == candidate["id"]:
            return "id"
        if not in_scope(row, candidate["tenant_id"], candidate["project_id"]):
            continue
        if table is LAYOUTS:
            if row["user_id"] == candidate["user_id"]:
                return "user"
        elif table is CARDS:
            # 项目级唯一：作用域内已有任何一行（同一张卡集合）即冲突。
            return "project"
        elif table is HOOKS:
            if (row["version_id"], row["repo_id"]) == (candidate["version_id"], candidate["repo_id"]):
                return "row"
        elif table is CHANGESETS:
            if row["version_id"] == candidate["version_id"]:
                return "version"
        elif table is CHANGESET_PAIRS:
            if (row["base_version_id"], row["version_id"]) == (
                candidate["base_version_id"],
                candidate["version_id"],
            ):
                return "pair"
        elif table is CHANGE_DIGESTS:
            if row["cache_key"] == candidate["cache_key"]:
                return "key"
        elif table is CHANGE_DOCS:
            if (row["base_version_id"], row["version_id"], row["lang"]) == (
                candidate["base_version_id"],
                candidate["version_id"],
                candidate["lang"],
            ):
                return "doc"
        elif table is ENVIRONMENT_GLOBALS:
            return "project"  # 同一项目至多一行；in_scope 已保证同租户 + 同项目
        elif row["name"].lower() == candidate["name"].lower():
            return "name"
        elif table is REPOS and row["url"] == candidate["url"]:
            return "url"
    return None


def check_secret_reference(secrets: list[dict[str, Any]], repo: dict[str, Any]) -> None:
    """仓库引用的密钥必须与它同租户、同项目（复合外键 ``(tenant_id, project_id, secret_id)``）。"""
    secret_id = repo["secret_id"]
    if secret_id is not None and find_row(secrets, secret_id, repo["tenant_id"], repo["project_id"]) is None:
        raise RestrictViolation("仓库引用的密钥不存在")


def check_repo_reference(repos: list[dict[str, Any]], secret: dict[str, Any]) -> None:
    """``ON DELETE RESTRICT``：同一租户 + 项目内仍被仓库引用的密钥不可删除。"""
    if any(
        row["secret_id"] == secret["id"] and in_scope(row, secret["tenant_id"], secret["project_id"])
        for row in repos
    ):
        raise RestrictViolation("密钥仍被仓库引用")


def check_purge_allowed(
    repos: list[dict[str, Any]], secrets: list[dict[str, Any]], tenant_id: str, project_id: str
) -> None:
    """``purge_project`` 的 RESTRICT 检查（与 PG 一致）：将被清掉的密钥若仍被**不在本次清理范围内**的仓库引用
    → ``RestrictViolation``，调用方因此一行不删。"""
    doomed = {row["id"] for row in secrets if in_scope(row, tenant_id, project_id)}
    if any(row["secret_id"] in doomed and not in_scope(row, tenant_id, project_id) for row in repos):
        raise RestrictViolation("密钥仍被其它租户 / 项目的仓库引用")


def empty_purged() -> dict[str, list[dict[str, Any]]]:
    return {rows_key(table): [] for table in TABLES}


def plan_restore(
    tenant_id: str, project_id: str, purged: dict[str, list[dict[str, Any]]]
) -> list[tuple[TableSpec, dict[str, Any]]]:
    """``restore_project`` 的写回计划：先全部校验再落笔——任一行不合法即 ``ValueError``，一行不写。

    返回 ``(表, 补齐默认值后的整行)``，顺序 布局 → 键值对密文 → 密钥 → 仓库 → Webhook → 版本 → 变更集 → 对比详情的记录
    → 周段摘要 → 差异说明的文档（外键 RESTRICT 要求被引用的密钥先回来）。
    每一行都必须属于给的作用域：写回的是「这个项目刚被清掉的行」，不是任意行。
    """
    if not isinstance(purged, dict) or set(purged) - {rows_key(table) for table in TABLES}:
        raise ValueError(
            "purged 必须是只含 secrets / secret_kvs / repos / versions / layouts / cards / hooks / changesets / "
            "changeset_pairs / change_digests / change_docs / models / environment_globals / environments 的 dict"
        )
    plan: list[tuple[TableSpec, dict[str, Any]]] = []
    for table in RESTORE_ORDER:
        rows = purged.get(rows_key(table), [])
        if not isinstance(rows, list):
            raise ValueError(f"purged.{rows_key(table)} 必须是行的列表")
        for row in rows:
            full = full_row(table, row)
            if full["tenant_id"] != tenant_id or full["project_id"] != project_id:
                raise ValueError(f"{table.name} 的行不属于这个租户 / 项目")
            plan.append((table, full))
    return plan


class MemoryStoreCore:
    """内存路径的表无关核心：十张表各一个行列表，一把锁护住全部读写。

    以下通用方法按 :class:`TableSpec` 工作，返回的行都是副本；各表的读写（``list_secrets`` 等）在
    ``store_secrets`` / ``store_secret_kvs`` / ``store_repos`` / ``store_versions`` / ``store_layouts`` / ``store_version_hooks`` /
    ``store_changesets`` / ``store_changeset_pairs`` / ``store_change_docs`` 的 mixin 里，
    它们调用这些方法。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: dict[str, list[dict[str, Any]]] = {table.name: [] for table in TABLES}

    def reset(self) -> None:
        """清空全部行（``reset_to_clean_state`` / 测试用）。"""
        with self._lock:
            for rows in self._rows.values():
                rows.clear()

    def _list(self, table: TableSpec, tenant_id: str, project_id: str) -> list[dict]:
        with self._lock:
            return [
                dict(row) for row in self._rows[table.name] if in_scope(row, tenant_id, project_id)
            ]

    def _get(self, table: TableSpec, tenant_id: str, project_id: str, row_id: str) -> dict | None:
        with self._lock:
            row = find_row(self._rows[table.name], row_id, tenant_id, project_id)
            return dict(row) if row is not None else None

    def _insert(self, table: TableSpec, row: dict[str, Any]) -> dict[str, Any]:
        full = full_row(table, row)
        with self._lock:
            conflict = unique_conflict(table, self._rows[table.name], full, self_id=None)
            if conflict is not None:
                raise UniqueConflict(table.entity, conflict)
            if table is REPOS:
                check_secret_reference(self._rows[SECRETS_TABLE], full)
            self._rows[table.name].append(dict(full))
        return full

    def _update(
        self,
        table: TableSpec,
        tenant_id: str,
        project_id: str,
        row_id: str,
        changes: dict[str, Any],
        expect: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """部分合并并 ``rev + 1``；行不存在、或 ``expect`` 里的列当前值不等（CAS 失败）返回 ``None``。"""
        check_changes(table, changes)
        with self._lock:
            current = find_row(self._rows[table.name], row_id, tenant_id, project_id)
            if current is None or any(current[key] != value for key, value in (expect or {}).items()):
                return None
            return self._merge(table, current, changes)

    def _merge(
        self, table: TableSpec, current: dict[str, Any], changes: dict[str, Any]
    ) -> dict[str, Any]:
        """校验合并后的整行，通过了才原地替换存储里的那一行；返回它的副本。"""
        merged = {**current, **changes}
        if "rev" in table.columns:
            merged["rev"] = current["rev"] + 1
        conflict = unique_conflict(table, self._rows[table.name], merged, self_id=current["id"])
        if conflict is not None:
            raise UniqueConflict(table.entity, conflict)
        if table is REPOS:
            check_secret_reference(self._rows[SECRETS_TABLE], merged)
        current.clear()
        current.update(merged)
        return dict(merged)

    def _delete(self, table: TableSpec, current: dict[str, Any]) -> bool:
        rows = self._rows[table.name]
        rows[:] = [row for row in rows if row is not current]
        return True


class PgStoreCore:
    """PG 路径的表无关核心：每次操作新开一个连接，无常驻连接、无锁、无退避；构造不做任何 IO。

    所有失败都翻译成 ``StoreUnavailable`` / ``StoreDataError`` 及其子类（见 :func:`translate_pg_error`）；
    唯一性与外键交给数据库的唯一索引与外键约束判定，内存实现用等价的应用层检查。
    """

    def __init__(self, dsn: str, *, connect_timeout: float = 3.0) -> None:
        self._dsn = check_text(dsn, "dsn")
        if not self._dsn:
            raise ValueError("dsn 不能为空")
        self._connect_timeout = connect_timeout

    _SCOPE = "id = ? AND tenant_id = ? AND project_id = ?"

    def _list(self, table: TableSpec, tenant_id: str, project_id: str) -> list[dict]:
        return self._read(
            f"SELECT * FROM {table.name} WHERE tenant_id = ? AND project_id = ?",
            [tenant_id, project_id],
            table,
        )

    def _get(self, table: TableSpec, tenant_id: str, project_id: str, row_id: str) -> dict | None:
        rows = self._read(
            f"SELECT * FROM {table.name} WHERE {self._SCOPE}",
            [row_id, tenant_id, project_id],
            table,
        )
        return rows[0] if rows else None

    def _insert(self, table: TableSpec, row: dict[str, Any]) -> dict[str, Any]:
        full_row(table, row)  # 只校验：缺省的列交给数据库默认值
        columns = tuple(row)
        placeholders = ", ".join("?" for _ in columns)
        rows = self._write(
            f"INSERT INTO {table.name} ({', '.join(columns)}) VALUES ({placeholders}) RETURNING *",
            list(row.values()),
            table,
        )
        return rows[0]

    def _update(
        self,
        table: TableSpec,
        tenant_id: str,
        project_id: str,
        row_id: str,
        changes: dict[str, Any],
        expect: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """部分合并并 ``rev = rev + 1``；``expect`` 是额外的 CAS 条件（列 = 当前值），0 行返回 ``None``。"""
        check_changes(table, changes)
        assignments = [f"{column} = ?" for column in changes]
        if "rev" in table.columns:
            assignments.append("rev = rev + 1")
        conditions = "".join(f" AND {column} = ?" for column in expect or {})
        rows = self._write(
            f"UPDATE {table.name} SET {', '.join(assignments)} "
            f"WHERE {self._SCOPE}{conditions} RETURNING *",
            [*changes.values(), row_id, tenant_id, project_id, *(expect or {}).values()],
            table,
        )
        return rows[0] if rows else None

    def _delete(self, table: TableSpec, tenant_id: str, project_id: str, row_id: str) -> bool:
        rows = self._write(
            f"DELETE FROM {table.name} WHERE {self._SCOPE} RETURNING id",
            [row_id, tenant_id, project_id],
            table,
        )
        return bool(rows)

    def _read(self, sql: str, params: list[Any], table: TableSpec) -> list[dict]:
        return self._run([(f"SELECT row_to_json(x) AS payload FROM ({sql}) x", params)], table)

    def _write(self, sql: str, params: list[Any], table: TableSpec) -> list[dict]:
        # 数据修改语句只能放在顶层 WITH 子句里，不能套进 FROM 子查询。
        statement = f"WITH changed AS ({sql}) SELECT row_to_json(changed) AS payload FROM changed"
        return self._run([(statement, params)], table)

    def _run(self, statements: list[Statement], table: TableSpec) -> list[dict]:
        """新开一个连接，把全部语句放进同一次 ``execute()``（同一条 Query 消息 = 同一个隐式事务）。"""
        sql = ";\n".join(text for text, _ in statements)
        params = [value for _, values in statements for value in values]
        # NUL 会把简单查询协议的报文从中间截断：行校验已挡住列值，这里兜住作用域参数。
        if any(isinstance(value, str) and "\x00" in value for value in params):
            raise ValueError("存储参数含 NUL 字符")
        try:
            with PostgresWireConnection(self._dsn, timeout=self._connect_timeout) as conn:
                rows = conn.execute(sql, params)
        except (OSError, EOFError, RuntimeError) as exc:
            raise translate_pg_error(exc, entity=table.entity) from exc
        return [json.loads(row["payload"]) for row in rows]
