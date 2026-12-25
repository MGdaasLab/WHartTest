"""项目配置行存储（``project_config/store*.py``）的 store 级用例：``PgConfigStore(dsn)`` + ``PostgresWireConnection``，不经 app。

- 「两个 store 语义一致」：同一组断言参数化跑 ``MemoryConfigStore`` 与 ``PgConfigStore``。
- PG 集成用例用 ``postgres_test_dsn`` 一次性库（无 PG 自动 skip），每个用例在空库上执行
  ``CORE_SCHEMA_DDL``；用例结束确认库上没有残留连接，一次性库才能被 DROP（不改 ``conftest.py``）。
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest
from wharttest_services import project_config
from wharttest_services.persistence import CORE_SCHEMA_DDL, DatabasePersistenceManager
from wharttest_services.pg_driver import PostgresWireConnection
from wharttest_services.project_config import service as service_module
from wharttest_services.project_config import store as store_module
from wharttest_services.project_config import store_base
from wharttest_services.project_config.secretbox import MasterKey, SecretBox, kid_of_key, secret_aad
from wharttest_services.project_config.store import (
    ConfigStore,
    MemoryConfigStore,
    PgConfigStore,
    RestrictViolation,
    StoreDataError,
    StoreUnavailable,
    UniqueConflict,
    pg_error_fields,
    translate_pg_error,
)

T, P = "t-1", "p-1"
TS = "2026-11-26T00:00:00+00:00"
TABLES = (
    "core_project_secrets",
    "core_project_repos",
    "core_project_versions",
    "core_project_overview_layouts",
    "core_project_version_hooks",
    "core_project_changesets",
    "core_project_secret_kvs",
    "core_project_secret_dbs",
    "core_project_changeset_pairs",
    "core_project_change_digests",
    "core_project_change_docs",
    "core_project_models",
    "core_project_environments",
    "core_project_environment_globals",
)
SECRET_DEFAULTS = {
    "description": "",
    "username": "",
    "expires_on": None,
    "created_by_name": "",
    "updated_by": "",
    "updated_by_name": "",
}
KV_DEFAULTS = {"created_by_name": "", "updated_by": "", "updated_by_name": "", "rev": 0}
_SqlStatement = tuple[str, list[Any]]


# ----------------------------------------------------------------------
# 夹具与工具
# ----------------------------------------------------------------------


def _admin_dsn(dsn: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, "/postgres", "", ""))


def _database_name(dsn: str) -> str:
    return urlsplit(dsn).path.lstrip("/")


def _rows(dsn: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with PostgresWireConnection(dsn) as conn:
        raw = conn.execute(f"SELECT row_to_json(x) AS payload FROM ({sql}) x", params)
    return [json.loads(row["payload"]) for row in raw]


def _counts(dsn: str, project_id: str = P) -> dict[str, int]:
    return {
        table: _rows(dsn, f"SELECT count(*) AS n FROM {table} WHERE project_id = ?", (project_id,))[0]["n"]
        for table in TABLES
    }


def _client_sessions(dsn: str) -> int:
    """连到维护库去数：一次性库上还有几个客户端连接。"""
    rows = _rows(
        _admin_dsn(dsn),
        "SELECT count(*) AS n FROM pg_stat_activity "
        "WHERE datname = ? AND backend_type = 'client backend'",
        (_database_name(dsn),),
    )
    return int(rows[0]["n"])


def _assert_no_open_sessions(dsn: str) -> None:
    """用例结束时库里不能有残留连接：``postgres_test_dsn`` 的 DROP DATABASE 失败会被夹具吞掉。"""
    deadline = time.monotonic() + 5.0
    while True:
        sessions = _client_sessions(dsn)
        if sessions == 0:
            return
        if time.monotonic() >= deadline:
            pytest.fail(f"一次性库 {_database_name(dsn)} 上仍有 {sessions} 个客户端连接，无法被 DROP")
        time.sleep(0.05)


@pytest.fixture
def pg_dsn(postgres_test_dsn: str) -> Iterator[str]:
    """空库上执行基座 DDL（这本身就是「三张表建成」的第一道检查）。"""
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
    yield postgres_test_dsn
    _assert_no_open_sessions(postgres_test_dsn)


@pytest.fixture(params=["memory", "pg"])
def store(request: pytest.FixtureRequest) -> ConfigStore:
    """两个 store 跑同一组断言；``memory`` 那一组不需要 PG。"""
    if request.param == "memory":
        return MemoryConfigStore()
    return PgConfigStore(request.getfixturevalue("pg_dsn"))


def secret_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "sec-1",
        "tenant_id": T,
        "project_id": P,
        "name": "prod",
        "origin": "https://gitlab.example.com",
        "secret_enc": "v1:0123abcd:AAAA:BBBB",
        "created_by": "u-1",
        "created_at": TS,
        "updated_at": TS,
    }
    row.update(overrides)
    return row


def secret_kv_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "skv-1",
        "tenant_id": T,
        "project_id": P,
        "name": "db",
        "items_cipher": "v1:0123abcd:AAAA:BBBB",
        "created_by": "u-1",
        "created_at": TS,
        "updated_at": TS,
    }
    row.update(overrides)
    return row


def secret_db_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "sdb-1",
        "tenant_id": T,
        "project_id": P,
        "name": "db",
        "username": "db-user",
        "password_enc": "v1:0123abcd:AAAA:BBBB",
        "created_by": "u-1",
        "created_at": TS,
        "updated_at": TS,
    }
    row.update(overrides)
    return row


def repo_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "repo-1",
        "tenant_id": T,
        "project_id": P,
        "url": "https://gitlab.example.com/group/api",
        "name": "api",
        "default_branch": "main",
        "created_by": "u-1",
        "created_at": TS,
        "updated_at": TS,
    }
    row.update(overrides)
    return row


def version_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "ver-1",
        "tenant_id": T,
        "project_id": P,
        "name": "v1.0",
        "created_by": "u-1",
        "created_at": TS,
        "updated_at": TS,
    }
    row.update(overrides)
    return row


def layout_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "pol-1",
        "tenant_id": T,
        "project_id": P,
        "user_id": "u-1",
        "layout_json": '{"items": [{"id": "versions", "w": 2}], "hidden": []}',
        "created_at": TS,
        "created_by": "u-1",
        "updated_at": TS,
    }
    row.update(overrides)
    return row


def cards_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "poc-1",
        "tenant_id": T,
        "project_id": P,
        "cards_json": '{"charts": [{"id": "chart-line", "type": "line", "metric": "system:versions-total"}]}',
        "rev": 1,
        "created_at": TS,
        "created_by": "u-1",
        "updated_at": TS,
    }
    row.update(overrides)
    return row


def hook_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "a" * 32,
        "tenant_id": T,
        "project_id": P,
        "version_id": "ver-1",
        "repo_id": "repo-1",
        "secret_hash": "f" * 64,
        "created_by": "u-1",
        "created_at": TS,
        "last_received_at": None,
    }
    row.update(overrides)
    return row


def changeset_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "chg-1",
        "tenant_id": T,
        "project_id": P,
        "version_id": "ver-1",
        "baseline_version_id": "ver-0",
        "fingerprint": "f" * 64,
        "status": "ready",
        "reason": None,
        "computed_at": TS,
    }
    row.update(overrides)
    return row


def changeset_pair_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "chp-1",
        "tenant_id": T,
        "project_id": P,
        "version_id": "ver-1",
        "base_version_id": "ver-0",
        "fingerprint": "f" * 64,
        "status": "ready",
        "reason": None,
        "computed_at": TS,
    }
    row.update(overrides)
    return row


def digest_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "dgt-1",
        "tenant_id": T,
        "project_id": P,
        "cache_key": "a" * 64,
        "repo_url": "https://gitlab.example.com/group/api",
        "week": "2026-W48",
        "commits_count": 3,
        "digest_json": '{"points": [{"category": "fixed", "title": "修 a b?", "shas": ["abc1234"]}]}',
        "model_id": "gpt-x",
        "prompt_version": "1",
        "created_at": TS,
    }
    row.update(overrides)
    return row


def doc_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "doc-1",
        "tenant_id": T,
        "project_id": P,
        "base_version_id": "ver-0",
        "version_id": "ver-1",
        "lang": "zh",
        "fingerprint": "e" * 64,
        "content": "## 概览\n多行\n文档 | '引号' \"双引号\" ?",
        "model_id": "gpt-x",
        "model_name": "Chat X",
        "basis_json": '{"commits": 3, "files": 1, "chunks": 1, "truncated": false, "repos": 1}',
        "generated_by": "u-1",
        "generated_at": TS,
    }
    row.update(overrides)
    return row


def model_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "pmdl-1",
        "tenant_id": T,
        "project_id": P,
        "name": "Project Private Model",
        "model_type": "chat",
        "enabled": 1,
        "config_json": '{"provider": "DeepSeek", "modelId": "deepseek-chat", "baseUrl": "https://api.deepseek.com/v1"}',
        "credentials_enc": "v1:deadbeef:nonce:cipher",
        "created_by": "u-1",
        "created_at": TS,
        "updated_at": TS,
    }
    row.update(overrides)
    return row


def environment_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "env-1",
        "tenant_id": T,
        "project_id": P,
        "name": "Env 1",
        "base_url": "https://api.example.com",
        "is_default": 1,
        "variables_json": '[{"key": "host", "value": "api"}]',
        "headers_json": '[{"key": "X-Trace", "value": "1"}]',
        "functions_json": '[{"name": "sign", "description": "", "code": "return 1"}]',
        "database_json": "{}",
        "rev": 0,
        "created_by": "u-1",
        "created_at": TS,
        "updated_at": TS,
    }
    row.update(overrides)
    return row


def environment_global_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "envg-1",
        "tenant_id": T,
        "project_id": P,
        "variables_json": '[{"key": "host", "value": "global"}]',
        "headers_json": '[{"key": "X-Trace", "value": "global"}]',
        "created_by": "u-1",
        "created_at": TS,
        "updated_at": TS,
    }
    row.update(overrides)
    return row


def _seed_project(store: ConfigStore, project_id: str) -> None:
    """一个项目一套密钥 / 键值对密文 / 私有模型 / 仓库 / 版本 / 布局 / Webhook / 变更集 / 对比详情 / 周段摘要 / 文档；
    主键全局唯一，所以 id 带项目后缀（p-1 → p1）。"""
    suffix = project_id.replace("-", "")
    store.insert_secret(secret_row(id=f"sec-{suffix}", project_id=project_id))
    store.insert_secret_kv(secret_kv_row(id=f"skv-{suffix}", project_id=project_id))
    store.insert_secret_db(secret_db_row(id=f"sdb-{suffix}", project_id=project_id))
    store.insert_model(model_row(id=f"pmdl-{suffix}", project_id=project_id, name=f"Model {suffix}"))
    store.insert_repo(
        repo_row(
            id=f"repo-{suffix}",
            project_id=project_id,
            url=f"https://gitlab.example.com/group/{suffix}",
            name=suffix,
            secret_id=f"sec-{suffix}",
        )
    )
    store.insert_version(version_row(id=f"ver-{suffix}", project_id=project_id))
    store.put_layout(layout_row(id=f"pol-{suffix}", project_id=project_id, user_id=f"u-{suffix}"))
    store.put_hook(
        hook_row(id=suffix * 16, project_id=project_id, version_id=f"ver-{suffix}", repo_id=f"repo-{suffix}")
    )
    store.put_changeset(changeset_row(id=f"chg-{suffix}", project_id=project_id, version_id=f"ver-{suffix}"))
    store.put_changeset_pair(
        changeset_pair_row(
            id=f"chp-{suffix}",
            project_id=project_id,
            base_version_id=f"ver-{suffix}",
            version_id=f"ver-{suffix}-2",
        )
    )
    store.put_change_digest(digest_row(id=f"dgt-{suffix}", project_id=project_id, cache_key=suffix[0] * 64))
    store.put_change_doc(
        doc_row(
            id=f"doc-{suffix}",
            project_id=project_id,
            base_version_id=f"ver-{suffix}",
            version_id=f"ver-{suffix}-2",
        )
    )
    store.insert_environment(
        environment_row(id=f"env-{suffix}", project_id=project_id, name=f"Env {suffix}")
    )
    store.put_environment_global(
        environment_global_row(id=f"envg-{suffix}", project_id=project_id)
    )


def _seed_two_projects(store: ConfigStore) -> None:
    for project_id in (P, "p-2"):
        _seed_project(store, project_id)


# ----------------------------------------------------------------------
# 表结构与接口形状
# ----------------------------------------------------------------------


def test_core_schema_ddl_creates_the_three_tables(pg_dsn: str) -> None:
    indexes = {
        row["indexname"]: row["indexdef"]
        for row in _rows(pg_dsn, "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'")
    }
    unique = "CREATE UNIQUE INDEX {name} ON public.{table} USING btree (tenant_id, project_id, {key})"
    plain = "CREATE INDEX {name} ON public.{table} USING btree (tenant_id, project_id)"
    assert indexes["uq_project_secrets_name"] == unique.format(
        name="uq_project_secrets_name", table="core_project_secrets", key="lower(name)"
    )
    assert indexes["uq_project_repos_url"] == unique.format(
        name="uq_project_repos_url", table="core_project_repos", key="url"
    )
    assert indexes["uq_project_repos_name"] == unique.format(
        name="uq_project_repos_name", table="core_project_repos", key="lower(name)"
    )
    assert indexes["uq_project_versions_name"] == unique.format(
        name="uq_project_versions_name", table="core_project_versions", key="lower(name)"
    )
    assert indexes["ix_project_repos_project"] == plain.format(
        name="ix_project_repos_project", table="core_project_repos"
    )
    assert indexes["ix_project_versions_project"] == plain.format(
        name="ix_project_versions_project", table="core_project_versions"
    )
    # 布局按 (租户, 项目, 用户) 至多一行：put_layout 的 ON CONFLICT 以这个唯一索引为准
    assert indexes["uq_project_overview_layouts_user"] == (
        "CREATE UNIQUE INDEX uq_project_overview_layouts_user ON public.core_project_overview_layouts "
        "USING btree (tenant_id, project_id, user_id)"
    )
    # Webhook 按 (租户, 项目, 版本, 仓库) 至多一行：put_hook 的 ON CONFLICT 以这个唯一索引为准
    assert indexes["uq_project_version_hooks_row"] == (
        "CREATE UNIQUE INDEX uq_project_version_hooks_row ON public.core_project_version_hooks "
        "USING btree (tenant_id, project_id, version_id, repo_id)"
    )
    # 变更集按 (租户, 项目, 版本) 至多一行：put_changeset 的 ON CONFLICT 以这个唯一索引为准
    assert indexes["uq_project_changesets_version"] == unique.format(
        name="uq_project_changesets_version", table="core_project_changesets", key="version_id"
    )
    # 键值对类密文：名称在项目内不分大小写唯一（与令牌表同一形态）；不被任何表引用，不建外键
    assert indexes["uq_project_secret_kvs_name"] == unique.format(
        name="uq_project_secret_kvs_name", table="core_project_secret_kvs", key="lower(name)"
    )
    assert indexes["uq_project_secret_dbs_name"] == unique.format(
        name="uq_project_secret_dbs_name", table="core_project_secret_dbs", key="lower(name)"
    )
    # 对比详情的记录按 (租户, 项目, 起始版本, 版本) 至多一行：put_changeset_pair 的 ON CONFLICT 以这个唯一索引为准
    assert indexes["uq_project_changeset_pairs_pair"] == (
        "CREATE UNIQUE INDEX uq_project_changeset_pairs_pair ON public.core_project_changeset_pairs "
        "USING btree (tenant_id, project_id, base_version_id, version_id)"
    )
    # 差异说明的周段摘要按 (租户, 项目, 缓存键) 至多一行：put_change_digest 的 ON CONFLICT 以这个唯一索引为准
    assert indexes["uq_project_change_digests_key"] == unique.format(
        name="uq_project_change_digests_key", table="core_project_change_digests", key="cache_key"
    )
    # 差异说明的文档按 (租户, 项目, 起始版本, 版本, 语言) 至多一行：put_change_doc 的 ON CONFLICT 以它为准
    assert indexes["uq_project_change_docs_doc"] == (
        "CREATE UNIQUE INDEX uq_project_change_docs_doc ON public.core_project_change_docs "
        "USING btree (tenant_id, project_id, base_version_id, version_id, lang)"
    )
    assert indexes["ix_project_models_project"] == plain.format(
        name="ix_project_models_project", table="core_project_models"
    )
    assert indexes["uq_project_models_name"] == unique.format(
        name="uq_project_models_name", table="core_project_models", key="lower(name)"
    )
    # 密钥被复合外键引用 → (tenant_id, project_id, id) 上必须有唯一约束；仓库对密钥的引用是带租户与项目的
    # 复合外键（只按 id 约束会放过跨项目 / 跨租户的 secret_id），ON DELETE RESTRICT。
    # 全部表只有这一个外键，都不对 core_projects 建外键（镜像表每次写请求都会被重插）。
    def _constraint(table: str, kind: str) -> dict[str, Any]:
        rows = _rows(
            pg_dsn,
            "SELECT conname, conkey, confkey, confrelid::regclass::text AS ref, confdeltype "
            "FROM pg_constraint WHERE contype = ? AND conrelid = ?::regclass",
            (kind, table),
        )
        assert len(rows) == 1, rows
        return rows[0]

    def _columns(table: str) -> list[str]:
        return [
            row["attname"]
            for row in _rows(
                pg_dsn,
                "SELECT attname FROM pg_attribute WHERE attrelid = ?::regclass AND attnum > 0 ORDER BY attnum",
                (table,),
            )
        ]

    repo_columns, secret_columns = _columns("core_project_repos"), _columns("core_project_secrets")
    foreign = _constraint("core_project_repos", "f")
    assert foreign["conname"] == "fk_project_repos_secret"
    assert foreign["ref"] == "core_project_secrets" and foreign["confdeltype"] == "r"
    assert [repo_columns[n - 1] for n in foreign["conkey"]] == ["tenant_id", "project_id", "secret_id"]
    assert [secret_columns[n - 1] for n in foreign["confkey"]] == ["tenant_id", "project_id", "id"]
    scope = _constraint("core_project_secrets", "u")
    assert scope["conname"] == "uq_project_secrets_scope"
    assert [secret_columns[n - 1] for n in scope["conkey"]] == ["tenant_id", "project_id", "id"]
    assert [
        row["conname"] for row in _rows(pg_dsn, "SELECT conname FROM pg_constraint WHERE contype = 'f'")
    ] == ["fk_project_repos_secret"]


def test_persistence_manager_bootstraps_the_tables_on_a_fresh_database(
    postgres_test_dsn: str,
) -> None:
    """生产路径：启动期 ``_init_pg_schema`` 执行同一份 DDL，之后 store 直接可用。"""
    manager = DatabasePersistenceManager(postgres_test_dsn)
    assert manager.enabled and manager.backend == "postgresql"
    assert PgConfigStore(postgres_test_dsn).count_secrets() == 0
    assert sorted(_counts(postgres_test_dsn)) == sorted(TABLES)
    _assert_no_open_sessions(postgres_test_dsn)


def test_persistence_manager_warns_about_legacy_repo_hooks(
    postgres_test_dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    """WHTEST-1086：旧版仓库级 Webhook 的存量行在启动期提醒一次（旧地址升级后 404），
    只读探测——行原样保留，不迁移、不删除。"""
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.execute("CREATE TABLE core_project_repo_hooks (id TEXT PRIMARY KEY, project_id TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO core_project_repo_hooks (id, project_id) VALUES (?, ?)", ("hook-1", P)
        )
    with caplog.at_level(logging.WARNING, logger="wharttest.persistence"):
        manager = DatabasePersistenceManager(postgres_test_dsn)
    assert manager.enabled
    messages = [
        record.getMessage() for record in caplog.records if "core_project_repo_hooks" in record.getMessage()
    ]
    assert len(messages) == 1
    assert "1 条" in messages[0] and "版本 × 仓库" in messages[0]
    assert _rows(postgres_test_dsn, "SELECT count(*) AS n FROM core_project_repo_hooks")[0]["n"] == 1
    _assert_no_open_sessions(postgres_test_dsn)


def test_persistence_manager_stays_quiet_without_legacy_repo_hooks(
    postgres_test_dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    """新库没有旧表：启动期不打迁移提醒。"""
    with caplog.at_level(logging.WARNING, logger="wharttest.persistence"):
        manager = DatabasePersistenceManager(postgres_test_dsn)
    assert manager.enabled
    assert not [record for record in caplog.records if "core_project_repo_hooks" in record.getMessage()]
    _assert_no_open_sessions(postgres_test_dsn)


def test_store_table_specs_mirror_the_database_schema(pg_dsn: str) -> None:
    """store 里的列、默认值、可空性是 CORE_SCHEMA_DDL 的镜像：改了 DDL 不改 store（或反过来）即失败。"""
    for table in store_base.TABLES:
        columns = _rows(
            pg_dsn,
            "SELECT column_name, is_nullable, column_default FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = ? ORDER BY ordinal_position",
            (table.name,),
        )
        assert [column["column_name"] for column in columns] == list(table.columns)
        assert {c["column_name"] for c in columns if c["is_nullable"] == "YES"} == set(table.nullable)
        assert {c["column_name"] for c in columns if c["column_default"] is not None} == set(table.defaults)


def _load_migration(name: str) -> Any:
    root = next(parent for parent in Path(store_module.__file__).resolve().parents if (parent / "migrations").is_dir())
    path = root / "migrations" / "versions" / f"{name}.py"
    assert path.is_file(), path
    spec = importlib.util.spec_from_file_location(f"migration_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_0004_is_an_alignment_node_on_the_chain() -> None:
    migration = _load_migration("0004_project_config")
    previous = _load_migration("0003_notifications")
    assert migration.revision == "0004_project_config"
    assert migration.down_revision == previous.revision == "0003_notifications"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    for table in TABLES[:3]:
        assert f"CREATE TABLE IF NOT EXISTS {table}" in CORE_SCHEMA_DDL


def test_migration_0005_is_an_alignment_node_on_the_chain() -> None:
    """项目概览布局表的对齐节点：接在 0004 之后，同样复用同一份 DDL。"""
    migration = _load_migration("0005_project_overview")
    previous = _load_migration("0004_project_config")
    assert migration.revision == "0005_project_overview"
    assert migration.down_revision == previous.revision == "0004_project_config"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_project_overview_layouts" in CORE_SCHEMA_DDL


def test_migration_0006_api_keys_is_an_alignment_node_on_the_chain() -> None:
    """平台 API Key 表的对齐节点：原为 0005（与 0005_project_overview 并行分叉），拉直后接在 0005 之后。"""
    migration = _load_migration("0006_api_keys")
    previous = _load_migration("0005_project_overview")
    assert migration.revision == "0006_api_keys"
    assert migration.down_revision == previous.revision == "0005_project_overview"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_api_keys" in CORE_SCHEMA_DDL


def test_migration_0007_is_an_alignment_node_on_the_chain() -> None:
    """仓库 Webhook 表的对齐节点：接在 0006 之后。它历史上建过仓库级的 ``core_project_repo_hooks``，
    该能力已由 0017_version_hooks 取代——旧表从 DDL 里退役（存量库里的旧表不删、不参与功能读写）。"""
    migration = _load_migration("0007_repo_hooks")
    previous = _load_migration("0006_api_keys")
    assert migration.revision == "0007_repo_hooks"
    assert migration.down_revision == previous.revision == "0006_api_keys"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_project_repo_hooks" not in CORE_SCHEMA_DDL


def test_migration_0017_is_an_alignment_node_on_the_chain() -> None:
    """版本 Webhook 表的对齐节点：接在 0016_notification_policies 之后，同样复用同一份 DDL。
    仓库级的旧表（0007）由它取代：Webhook 挪到「版本 × 仓库」。"""
    migration = _load_migration("0017_version_hooks")
    previous = _load_migration("0016_notification_policies")
    assert migration.revision == "0017_version_hooks"
    assert migration.down_revision == previous.revision == "0016_notification_policies"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_project_version_hooks" in CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_project_repo_hooks" not in CORE_SCHEMA_DDL


def test_migration_0008_is_an_alignment_node_on_the_chain() -> None:
    """版本变更集表的对齐节点：接在 0007_repo_hooks 之后，同样复用同一份 DDL。"""
    migration = _load_migration("0008_project_changesets")
    previous = _load_migration("0007_repo_hooks")
    assert migration.revision == "0008_project_changesets"
    assert migration.down_revision == previous.revision == "0007_repo_hooks"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_project_changesets" in CORE_SCHEMA_DDL


def test_migration_0009_is_an_alignment_node_on_the_chain() -> None:
    """键值对类密文表的对齐节点：接在 0008_project_changesets 之后，同样复用同一份 DDL。"""
    migration = _load_migration("0009_secret_kvs")
    previous = _load_migration("0008_project_changesets")
    assert migration.revision == "0009_secret_kvs"
    assert migration.down_revision == previous.revision == "0008_project_changesets"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_project_secret_kvs" in CORE_SCHEMA_DDL


def test_migration_0010_is_an_alignment_node_on_the_chain() -> None:
    """版本对比详情记录表的对齐节点：接在 0009_secret_kvs 之后，同样复用同一份 DDL。"""
    migration = _load_migration("0010_project_changeset_pairs")
    previous = _load_migration("0009_secret_kvs")
    assert migration.revision == "0010_project_changeset_pairs"
    assert migration.down_revision == previous.revision == "0009_secret_kvs"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_project_changeset_pairs" in CORE_SCHEMA_DDL


def test_migration_0011_is_an_alignment_node_on_the_chain() -> None:
    """版本差异说明两张表（周段摘要与文档）的对齐节点：接在 0010_project_changeset_pairs 之后，同样复用同一份 DDL。"""
    migration = _load_migration("0011_project_change_docs")
    previous = _load_migration("0010_project_changeset_pairs")
    assert migration.revision == "0011_project_change_docs"
    assert migration.down_revision == previous.revision == "0010_project_changeset_pairs"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_project_change_digests" in CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_project_change_docs" in CORE_SCHEMA_DDL


def test_migration_0014_is_an_alignment_node_on_the_chain() -> None:
    """项目私有自定义模型表（core_project_models）的对齐节点：接在 0013_llm_request_logs 之后，复用同一份 DDL。"""
    migration = _load_migration("0014_project_models")
    previous = _load_migration("0013_llm_request_logs")
    assert migration.revision == "0014_project_models"
    assert migration.down_revision == previous.revision == "0013_llm_request_logs"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_project_models" in CORE_SCHEMA_DDL


def _shape(method: Any) -> tuple[list[tuple[str, Any, Any, Any]], Any]:
    signature = inspect.signature(method)
    parameters = [
        (parameter.name, parameter.kind, parameter.default, parameter.annotation)
        for parameter in signature.parameters.values()
    ]
    return parameters, signature.return_annotation


def _arg(name: str, annotation: Any = "str") -> tuple[str, Any, Any, Any]:
    return (name, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.empty, annotation)


def _opt(name: str, annotation: str, default: Any) -> tuple[str, Any, Any, Any]:
    return (name, inspect.Parameter.KEYWORD_ONLY, default, annotation)


_SELF = _arg("self", inspect.Parameter.empty)


def test_config_store_signatures_match_the_spec_and_both_stores() -> None:
    """组间接口逐字对齐：参数名、关键字限定、默认值、返回标注；两个实现与协议一致（服务层按此调用）。"""
    d = "dict"
    expected: dict[str, tuple[list[tuple[Any, ...]], str]] = {
        "list_secrets": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_secret": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("secret_id")],
            "dict | None",
        ),
        "insert_secret": ([_SELF, _arg("row", d)], d),
        "update_secret": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("secret_id"), _arg("changes", d)],
            "dict | None",
        ),
        "delete_secret": ([_SELF, _arg("tenant_id"), _arg("project_id"), _arg("secret_id")], "bool"),
        "count_secrets": ([_SELF], "int"),
        "list_secret_kvs": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_secret_kv": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("secret_kv_id")],
            "dict | None",
        ),
        "insert_secret_kv": ([_SELF, _arg("row", d)], d),
        "update_secret_kv": (
            [
                _SELF,
                _arg("tenant_id"),
                _arg("project_id"),
                _arg("secret_kv_id"),
                _arg("changes", d),
            ],
            "dict | None",
        ),
        "delete_secret_kv": ([_SELF, _arg("tenant_id"), _arg("project_id"), _arg("secret_kv_id")], "bool"),
        "count_secret_kvs": ([_SELF], "int"),
        "list_secret_dbs": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_secret_db": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("secret_db_id")],
            "dict | None",
        ),
        "insert_secret_db": ([_SELF, _arg("row", d)], d),
        "update_secret_db": (
            [
                _SELF,
                _arg("tenant_id"),
                _arg("project_id"),
                _arg("secret_db_id"),
                _arg("changes", d),
            ],
            "dict | None",
        ),
        "delete_secret_db": ([_SELF, _arg("tenant_id"), _arg("project_id"), _arg("secret_db_id")], "bool"),
        "count_secret_dbs": ([_SELF], "int"),
        "list_models": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_model": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("model_id")],
            "dict | None",
        ),
        "insert_model": ([_SELF, _arg("row", d)], d),
        "update_model": (
            [
                _SELF,
                _arg("tenant_id"),
                _arg("project_id"),
                _arg("model_id"),
                _arg("changes", d),
            ],
            "dict | None",
        ),
        "delete_model": ([_SELF, _arg("tenant_id"), _arg("project_id"), _arg("model_id")], "bool"),
        "count_encrypted_models": ([_SELF], "int"),
        "list_environments": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_environment": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("environment_id")],
            "dict | None",
        ),
        "insert_environment": ([_SELF, _arg("row", d)], d),
        "update_environment": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("environment_id"), _arg("changes", d)],
            "dict | None",
        ),
        "delete_environment": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("environment_id")],
            "dict | None",
        ),
        "set_default_environment": (
            [
                _SELF,
                _arg("tenant_id"),
                _arg("project_id"),
                _arg("environment_id"),
                ("updated_at", inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.empty, "str"),
            ],
            "dict | None",
        ),
        "list_environment_globals": (
            [_SELF, _arg("tenant_id"), _arg("project_id")],
            "list[dict]",
        ),
        "get_environment_global": (
            [_SELF, _arg("tenant_id"), _arg("project_id")],
            "dict | None",
        ),
        "put_environment_global": ([_SELF, _arg("row", d)], d),
        "list_repos": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_repo": ([_SELF, _arg("tenant_id"), _arg("project_id"), _arg("repo_id")], "dict | None"),
        "insert_repo": ([_SELF, _arg("row", d)], d),
        "update_repo": (
            [
                _SELF,
                _arg("tenant_id"),
                _arg("project_id"),
                _arg("repo_id"),
                _arg("changes", d),
                _opt("expect_rev", "int | None", None),
            ],
            "dict | None",
        ),
        "list_versions": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_version": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("version_id")],
            "dict | None",
        ),
        "insert_version": ([_SELF, _arg("row", d)], d),
        "update_version": (
            [
                _SELF,
                _arg("tenant_id"),
                _arg("project_id"),
                _arg("version_id"),
                _arg("expect_rev", "int"),
                _arg("expect_status"),
                _arg("changes", d),
            ],
            "dict | None",
        ),
        "delete_version": ([_SELF, _arg("tenant_id"), _arg("project_id"), _arg("version_id")], "bool"),
        "update_version_prune_hooks": (
            [
                _SELF,
                _arg("tenant_id"),
                _arg("project_id"),
                _arg("version_id"),
                _arg("expect_rev", "int"),
                _arg("expect_status"),
                _arg("changes", d),
                _arg("keep_repo_ids", "list[str]"),
            ],
            "dict | None",
        ),
        "list_layouts": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_layout": ([_SELF, _arg("tenant_id"), _arg("project_id"), _arg("user_id")], "dict | None"),
        "put_layout": ([_SELF, _arg("row", d)], d),
        "list_cards": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_cards": ([_SELF, _arg("tenant_id"), _arg("project_id")], "dict | None"),
        "put_cards": ([_SELF, _arg("row", d)], d),
        "list_hooks": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "find_hook": ([_SELF, _arg("hook_id")], "dict | None"),
        "put_hook": ([_SELF, _arg("row", d)], d),
        "delete_hook": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("version_id"), _arg("repo_id")],
            "bool",
        ),
        "touch_hook": ([_SELF, _arg("hook_id"), _arg("received_at")], "bool"),
        "list_changesets": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_changeset": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("version_id")],
            "dict | None",
        ),
        "put_changeset": ([_SELF, _arg("row", d)], d),
        "list_changeset_pairs": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_changeset_pair": (
            [
                _SELF,
                _arg("tenant_id"),
                _arg("project_id"),
                _arg("base_version_id"),
                _arg("version_id"),
            ],
            "dict | None",
        ),
        "put_changeset_pair": ([_SELF, _arg("row", d)], d),
        "list_change_digests": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_change_digests": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("cache_keys", "list[str]")],
            "list[dict]",
        ),
        "put_change_digest": ([_SELF, _arg("row", d)], d),
        "list_change_docs": ([_SELF, _arg("tenant_id"), _arg("project_id")], "list[dict]"),
        "get_change_doc": (
            [
                _SELF,
                _arg("tenant_id"),
                _arg("project_id"),
                _arg("base_version_id"),
                _arg("version_id"),
                _arg("lang"),
            ],
            "dict | None",
        ),
        "put_change_doc": ([_SELF, _arg("row", d)], d),
        "unlink_repo": (
            [
                _SELF,
                _arg("tenant_id"),
                _arg("project_id"),
                _arg("repo_id"),
                _arg("version_updates", "list[dict]"),
            ],
            "list[str]",
        ),
        "purge_project": ([_SELF, _arg("tenant_id"), _arg("project_id")], "dict[str, list[dict]]"),
        "restore_project": (
            [_SELF, _arg("tenant_id"), _arg("project_id"), _arg("purged", "dict[str, list[dict]]")],
            "None",
        ),
    }
    protocol_methods = {
        name: member
        for name, member in vars(ConfigStore).items()
        if not name.startswith("_") and callable(member)
    }
    assert sorted(expected) == sorted(protocol_methods)
    for name, shape in expected.items():
        assert _shape(protocol_methods[name]) == shape, name
        for cls in (MemoryConfigStore, PgConfigStore):
            assert _shape(getattr(cls, name)) == shape, (cls.__name__, name)


def test_migration_0020_project_secret_dbs_is_an_alignment_node_on_the_chain() -> None:
    """数据库凭据表的对齐节点：接在 0019_model_pool 之后，同样复用同一份 DDL。"""
    migration = _load_migration("0020_project_secret_dbs")
    previous = _load_migration("0019_model_pool")
    assert migration.revision == "0020_project_secret_dbs"
    assert migration.down_revision == previous.revision == "0019_model_pool"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_project_secret_dbs" in CORE_SCHEMA_DDL


def test_store_facade_keeps_the_exported_surface() -> None:
    """服务层只从 ``project_config.store`` 导入：按表拆分后，门面上的名字必须原样可取，且与定义处是同一个对象。"""
    assert store_module.__all__ == [
        "REPOS_TABLE",
        "SECRETS_TABLE",
        "VERSIONS_TABLE",
        "ConfigStore",
        "MemoryConfigStore",
        "PgConfigStore",
        "RestrictViolation",
        "StoreDataError",
        "StoreUnavailable",
        "UniqueConflict",
        "pg_error_fields",
        "translate_pg_error",
    ]
    for name in store_module.__all__:
        assert getattr(store_module, name) is not None, name
    defined_in_base = (
        "REPOS_TABLE",
        "SECRETS_TABLE",
        "VERSIONS_TABLE",
        "RestrictViolation",
        "StoreDataError",
        "StoreUnavailable",
        "UniqueConflict",
        "pg_error_fields",
        "translate_pg_error",
    )
    for name in defined_in_base:
        assert getattr(store_module, name) is getattr(store_base, name), name
    # 包门面：三个存储名原样来自 store，服务门面 CoreProjectConfigService 来自 service（凭据配置切片接入）。
    assert project_config.__all__ == ["ConfigStore", "CoreProjectConfigService", "MemoryConfigStore", "PgConfigStore"]
    for name in ("ConfigStore", "MemoryConfigStore", "PgConfigStore"):
        assert getattr(project_config, name) is getattr(store_module, name), name
    assert project_config.CoreProjectConfigService is service_module.CoreProjectConfigService


# ----------------------------------------------------------------------
# 两个 store 语义一致
# ----------------------------------------------------------------------


def test_insert_returns_the_full_row_with_defaults(store: ConfigStore) -> None:
    secret = store.insert_secret(secret_row())
    assert list(secret) == list(store_base.SECRETS.columns)
    assert secret == secret_row() | SECRET_DEFAULTS

    kv = store.insert_secret_kv(secret_kv_row())
    assert list(kv) == list(store_base.SECRET_KVS.columns)
    assert kv == secret_kv_row() | KV_DEFAULTS

    repo = store.insert_repo(repo_row(secret_id=secret["id"]))
    assert list(repo) == list(store_base.REPOS.columns)
    assert repo == repo_row(secret_id="sec-1") | {
        "description": "",
        "secret_id": "sec-1",
        "head_sha": None,
        "sync_status": "ok",
        "sync_error_json": "",
        "synced_at": None,
        "rev": 0,
        "created_by_name": "",
        "updated_by": "",
        "updated_by_name": "",
    }

    version = store.insert_version(version_row())
    assert list(version) == list(store_base.VERSIONS.columns)
    assert version == version_row() | {
        "note": "",
        "status": "active",
        "anchors_json": "[]",
        "rev": 0,
        "created_by_name": "",
        "locked_at": None,
        "locked_by_name": "",
        "released_at": None,
        "archived_at": None,
    }


def test_get_and_list_are_scoped_to_tenant_and_project(store: ConfigStore) -> None:
    store.insert_secret(secret_row())
    store.insert_secret(secret_row(id="sec-2", project_id="p-2"))
    store.insert_secret(secret_row(id="sec-3", tenant_id="t-2"))
    assert [row["id"] for row in store.list_secrets(T, P)] == ["sec-1"]
    assert len(store.list_secrets(T, "p-2")) == 1 and len(store.list_secrets("t-2", P)) == 1
    assert store.get_secret(T, P, "sec-1") == secret_row() | SECRET_DEFAULTS
    assert store.get_secret(T, "p-2", "sec-1") is None  # 不区分「不存在」与「不在本项目」
    assert store.get_secret("t-2", P, "sec-1") is None
    assert store.get_secret(T, P, "sec-missing") is None


def test_secret_name_is_unique_ignoring_case(store: ConfigStore) -> None:
    store.insert_secret(secret_row(name="Prod"))
    with pytest.raises(UniqueConflict) as conflict:
        store.insert_secret(secret_row(id="sec-2", name="pRoD"))
    assert (conflict.value.entity, conflict.value.constraint) == ("secret", "name")
    assert store.get_secret(T, P, "sec-2") is None
    assert store.update_secret(T, P, "sec-1", {"name": "PROD"})["name"] == "PROD"  # 自身的大小写变体放行
    assert store.insert_secret(secret_row(id="sec-3", project_id="p-2", name="prod"))["name"] == "prod"
    store.insert_secret(secret_row(id="sec-4", name="ci"))
    with pytest.raises(UniqueConflict) as conflict:
        store.update_secret(T, P, "sec-4", {"name": "prod", "description": "must not persist"})
    assert conflict.value.constraint == "name"
    assert store.get_secret(T, P, "sec-4") == secret_row(id="sec-4", name="ci") | SECRET_DEFAULTS  # 一个字段都不落


def test_secret_kv_name_is_unique_ignoring_case_and_rev_bumps(store: ConfigStore) -> None:
    """键值对密文表的唯一索引只管自己这张表（跨表的名称唯一由服务层在互斥区内判）；每次更新 ``rev + 1``。"""
    store.insert_secret_kv(secret_kv_row(name="Prod"))
    # 与令牌表同名：数据库不管（服务层判）
    store.insert_secret(secret_row(name="prod"))
    with pytest.raises(UniqueConflict) as conflict:
        store.insert_secret_kv(secret_kv_row(id="skv-2", name="pRoD"))
    assert (conflict.value.entity, conflict.value.constraint) == ("secret_kv", "name")
    assert store.get_secret_kv(T, P, "skv-2") is None
    renamed = store.update_secret_kv(T, P, "skv-1", {"name": "PROD"})
    assert (renamed["name"], renamed["rev"]) == ("PROD", 1)
    assert store.insert_secret_kv(secret_kv_row(id="skv-3", project_id="p-2", name="prod"))["rev"] == 0
    store.insert_secret_kv(secret_kv_row(id="skv-4", name="ci"))
    with pytest.raises(UniqueConflict) as conflict:
        store.update_secret_kv(T, P, "skv-4", {"name": "PROD", "items_cipher": "must not persist"})
    assert conflict.value.constraint == "name"
    assert store.get_secret_kv(T, P, "skv-4") == secret_kv_row(id="skv-4", name="ci") | KV_DEFAULTS  # 一个字段都不落
    for bad in ({"rev": 1}, {"items_cipher": None}, {"nope": "x"}, {}):
        with pytest.raises(ValueError):
            store.update_secret_kv(T, P, "skv-1", bad)
    for bad in ({"id": "skv-x"}, secret_kv_row(rev="0"), secret_kv_row(items_cipher="a\x00b")):
        with pytest.raises(ValueError):
            store.insert_secret_kv(bad)
    assert store.delete_secret_kv(T, "p-2", "skv-1") is False
    assert store.delete_secret_kv(T, P, "skv-1") is True and store.get_secret_kv(T, P, "skv-1") is None
    assert [row["id"] for row in store.list_secret_kvs(T, P)] == ["skv-4"]
    assert [row["id"] for row in store.list_secret_kvs(T, "p-2")] == ["skv-3"]


def test_secret_db_name_is_unique_ignoring_case_and_rev_bumps(store: ConfigStore) -> None:
    """数据库凭据表的唯一索引只管自己这张表（跨表名称唯一由服务层在互斥区内判）；每次更新 ``rev + 1``。"""
    store.insert_secret_db(secret_db_row(name="Prod"))
    # 与令牌 / 键值对表同名：数据库不管（服务层判）
    store.insert_secret(secret_row(name="prod"))
    store.insert_secret_kv(secret_kv_row(name="prod"))
    with pytest.raises(UniqueConflict) as conflict:
        store.insert_secret_db(secret_db_row(id="sdb-2", name="pRoD"))
    assert (conflict.value.entity, conflict.value.constraint) == ("secret_db", "name")
    assert store.get_secret_db(T, P, "sdb-2") is None
    renamed = store.update_secret_db(T, P, "sdb-1", {"name": "PROD"})
    assert (renamed["name"], renamed["rev"]) == ("PROD", 1)
    assert store.insert_secret_db(secret_db_row(id="sdb-3", project_id="p-2", name="prod"))["rev"] == 0
    for bad in ({"rev": 1}, {"password_enc": None}, {"nope": "x"}, {}):
        with pytest.raises(ValueError):
            store.update_secret_db(T, P, "sdb-1", bad)
    for bad in ({"id": "sdb-x"}, secret_db_row(rev="0"), secret_db_row(password_enc="a\x00b")):
        with pytest.raises(ValueError):
            store.insert_secret_db(bad)
    assert store.delete_secret_db(T, "p-2", "sdb-1") is False
    assert store.delete_secret_db(T, P, "sdb-1") is True and store.get_secret_db(T, P, "sdb-1") is None


def test_repo_url_and_name_are_unique_per_project(store: ConfigStore) -> None:
    store.insert_repo(repo_row(id="repo-1", url="https://h/x", name="api"))
    with pytest.raises(UniqueConflict) as conflict:
        store.insert_repo(repo_row(id="repo-2", url="https://h/x", name="other"))
    assert (conflict.value.entity, conflict.value.constraint) == ("repo", "url")
    with pytest.raises(UniqueConflict) as conflict:
        store.insert_repo(repo_row(id="repo-3", url="https://h/y", name="API"))
    assert conflict.value.constraint == "name"
    store.insert_repo(repo_row(id="repo-4", url="http://h/x", name="web"))  # http 与 https 是两个仓库
    store.insert_repo(repo_row(id="repo-5", project_id="p-2", url="https://h/x", name="api"))
    with pytest.raises(UniqueConflict) as conflict:
        store.update_repo(T, P, "repo-4", {"url": "https://h/x", "description": "must not persist"})
    assert conflict.value.constraint == "url"
    assert store.get_repo(T, P, "repo-4")["url"] == "http://h/x"
    assert store.get_repo(T, P, "repo-4")["rev"] == 0


def test_version_name_is_unique_ignoring_case(store: ConfigStore) -> None:
    store.insert_version(version_row(name="Release-1"))
    with pytest.raises(UniqueConflict) as conflict:
        store.insert_version(version_row(id="ver-2", name="RELEASE-1"))
    assert (conflict.value.entity, conflict.value.constraint) == ("version", "name")
    assert store.update_version(T, P, "ver-1", 0, "active", {"name": "release-1"})["rev"] == 1


@pytest.mark.parametrize("entity", ["secret", "repo", "version"])
def test_duplicate_id_is_an_id_conflict(store: ConfigStore, entity: str) -> None:
    insert, row = {
        "secret": (store.insert_secret, secret_row),
        "repo": (store.insert_repo, repo_row),
        "version": (store.insert_version, version_row),
    }[entity]
    insert(row())
    with pytest.raises(UniqueConflict) as conflict:
        insert(row(project_id="p-2"))  # 主键全局唯一，跨项目也不行
    assert (conflict.value.entity, conflict.value.constraint) == (entity, "id")


def test_secret_reference_is_enforced_by_restrict(store: ConfigStore) -> None:
    def repo(index: int, **overrides: Any) -> dict[str, Any]:
        return repo_row(id=f"repo-{index}", url=f"https://h/{index}", name=f"r{index}", **overrides)

    with pytest.raises(RestrictViolation):
        store.insert_repo(repo(1, secret_id="sec-missing"))
    assert store.get_repo(T, P, "repo-1") is None
    secret = store.insert_secret(secret_row())
    store.insert_repo(repo(2))
    with pytest.raises(RestrictViolation):
        store.update_repo(T, P, "repo-2", {"secret_id": "sec-missing", "description": "must not persist"})
    assert store.get_repo(T, P, "repo-2")["rev"] == 0
    store.insert_repo(repo(3, secret_id=secret["id"]))
    with pytest.raises(RestrictViolation):
        store.delete_secret(T, P, "sec-1")
    assert store.get_secret(T, P, "sec-1") is not None
    assert store.update_repo(T, P, "repo-3", {"secret_id": None})["secret_id"] is None
    assert store.delete_secret(T, P, "sec-1") is True
    with pytest.raises(RestrictViolation):
        store.insert_repo(repo(4, secret_id="sec-1"))


def test_secret_reference_is_scoped_to_tenant_and_project(store: ConfigStore) -> None:
    """合并守护第 3 条：仓库只能引用同一租户、同一项目内的密钥（复合外键）；内存实现与 PG 一致。"""

    def repo(index: int, **overrides: Any) -> dict[str, Any]:
        return repo_row(id=f"repo-{index}", url=f"https://h/{index}", name=f"r{index}", **overrides)

    store.insert_secret(secret_row())  # (t-1, p-1) 的 sec-1
    store.insert_secret(secret_row(id="sec-2", project_id="p-2", name="other"))  # (t-1, p-2) 的 sec-2
    own = store.insert_repo(repo(2, project_id="p-2", secret_id="sec-2"))  # 本项目内的密钥：可以
    for other in (
        repo(3, project_id="p-2", secret_id="sec-1"),  # 跨项目
        repo(4, tenant_id="t-2", secret_id="sec-1"),  # 跨租户
        repo(5, tenant_id="t-2", project_id="p-2", secret_id="sec-2"),
    ):
        with pytest.raises(RestrictViolation):
            store.insert_repo(other)
        assert store.get_repo(other["tenant_id"], other["project_id"], other["id"]) is None
    with pytest.raises(RestrictViolation):
        store.update_repo(T, "p-2", "repo-2", {"secret_id": "sec-1", "description": "must not persist"})
    assert store.get_repo(T, "p-2", "repo-2") == own, "一个字段都不落"
    # 引用只在项目内生效：p-2 的仓库引用的是 p-2 的 sec-2，删 p-1 的 sec-1 不受它影响。
    assert store.delete_secret(T, P, "sec-1") is True
    with pytest.raises(RestrictViolation):
        store.delete_secret(T, "p-2", "sec-2")


def test_restore_project_rejects_a_repo_pointing_at_another_projects_secret(store: ConfigStore) -> None:
    """写回的仓库引用了别的项目的密钥：外键拒绝，整批回滚（内存路径先校验、一行不写）。"""
    store.insert_secret(secret_row(id="sec-2", project_id="p-2", name="other"))
    store.insert_secret(secret_row())
    purged = store.purge_project(T, P)
    dangling = {**purged, "repos": [repo_row(secret_id="sec-2")]}
    with pytest.raises(RestrictViolation):
        store.restore_project(T, P, dangling)
    assert _rows_by_table(store) == dict.fromkeys(ROW_SETS, [])
    store.restore_project(T, P, purged)
    assert _rows_by_table(store) == purged


def test_update_is_a_partial_merge_and_missing_rows_return_none(store: ConfigStore) -> None:
    store.insert_secret(secret_row(description="keep"))
    store.insert_repo(repo_row())
    store.insert_version(version_row(note="keep"))
    assert store.update_secret(T, P, "sec-1", {"name": "renamed"}) == (
        secret_row(name="renamed") | SECRET_DEFAULTS | {"description": "keep"}
    )
    assert store.update_repo(T, P, "repo-1", {"description": "d"})["default_branch"] == "main"
    assert store.update_version(T, P, "ver-1", 0, "active", {"name": "v2"})["note"] == "keep"
    missing: list[Callable[[], Any]] = [
        lambda: store.update_secret(T, P, "sec-x", {"name": "x"}),
        lambda: store.update_secret(T, "p-2", "sec-1", {"name": "x"}),
        lambda: store.update_repo(T, P, "repo-x", {"description": "x"}),
        lambda: store.update_repo(T, "p-2", "repo-1", {"description": "x"}, expect_rev=0),
        lambda: store.update_version(T, P, "ver-x", 0, "active", {"note": "x"}),
        lambda: store.update_version(T, "p-2", "ver-1", 0, "active", {"note": "x"}),
    ]
    for attempt in missing:
        assert attempt() is None
    assert store.get_secret(T, P, "sec-1")["name"] == "renamed"
    assert store.get_repo(T, P, "repo-1")["rev"] == 1
    assert store.get_version(T, P, "ver-1")["rev"] == 1
    assert store.get_version(T, P, "ver-1")["name"] == "v2"


def test_delete_reports_whether_a_row_was_removed(store: ConfigStore) -> None:
    store.insert_secret(secret_row())
    store.insert_version(version_row())
    assert store.delete_secret(T, "p-2", "sec-1") is False
    assert store.delete_version("t-2", P, "ver-1") is False
    assert store.delete_secret(T, P, "sec-1") is True
    assert store.delete_secret(T, P, "sec-1") is False
    assert store.delete_version(T, P, "ver-1") is True
    assert store.list_secrets(T, P) == [] and store.list_versions(T, P) == []


def test_returned_rows_are_copies(store: ConfigStore) -> None:
    inserted = store.insert_secret(secret_row())
    inserted["name"] = "mutated"
    assert store.get_secret(T, P, "sec-1")["name"] == "prod"
    listed = store.list_secrets(T, P)
    listed[0]["name"] = "mutated"
    listed.pop()
    assert store.get_secret(T, P, "sec-1")["name"] == "prod" and len(store.list_secrets(T, P)) == 1
    updated = store.update_secret(T, P, "sec-1", {"description": "d"})
    updated["description"] = "mutated"
    assert store.get_secret(T, P, "sec-1")["description"] == "d"


def test_repo_update_overwrites_fields_and_bumps_rev_without_cas(store: ConfigStore) -> None:
    store.insert_repo(repo_row())
    first = store.update_repo(T, P, "repo-1", {"description": "a"})
    second = store.update_repo(T, P, "repo-1", {"description": "b", "head_sha": "a" * 40})
    assert first["rev"] == 1 and second["rev"] == 2 and second["description"] == "b"
    assert store.get_repo(T, P, "repo-1") == second


def test_repo_sync_writeback_uses_rev_as_cas(store: ConfigStore) -> None:
    store.insert_repo(repo_row())
    assert store.update_repo(T, P, "repo-1", {"head_sha": "a" * 40}, expect_rev=0)["rev"] == 1
    assert store.update_repo(T, P, "repo-1", {"head_sha": "b" * 40}, expect_rev=0) is None  # 撞 rev
    assert store.get_repo(T, P, "repo-1")["head_sha"] == "a" * 40
    assert store.update_repo(T, P, "repo-1", {"head_sha": "b" * 40}, expect_rev=1)["rev"] == 2
    assert store.update_repo(T, P, "repo-x", {"head_sha": "c" * 40}, expect_rev=2) is None


def test_version_transition_is_a_cas_on_rev_and_status(store: ConfigStore) -> None:
    store.insert_version(version_row())
    locked = store.update_version(
        T, P, "ver-1", 0, "active", {"status": "locked", "locked_at": TS, "locked_by_name": "张三"}
    )
    assert locked["status"] == "locked" and locked["rev"] == 1 and locked["locked_by_name"] == "张三"
    assert store.update_version(T, P, "ver-1", 0, "active", {"status": "released"}) is None  # 旧 rev
    assert store.update_version(T, P, "ver-1", 1, "active", {"status": "released"}) is None  # 状态已变
    assert store.get_version(T, P, "ver-1") == locked
    released = store.update_version(T, P, "ver-1", 1, "locked", {"status": "released", "released_at": TS})
    assert released["status"] == "released" and released["rev"] == 2


def test_update_version_prune_hooks_updates_the_version_and_drops_unkept_hooks(store: ConfigStore) -> None:
    """编辑版本落库：版本 CAS 更新与「删掉这个版本上不再锚定的 Webhook」同一次完成；CAS 0 行时一行钩子都不删
    （失败的编辑不能顺手清掉钩子），别的版本上的钩子也不受影响。"""
    store.insert_repo(repo_row(id="repo-1"))
    store.insert_repo(repo_row(id="repo-2", url="https://h/two", name="two"))
    store.insert_version(version_row())
    store.insert_version(version_row(id="ver-2", name="v2"))
    store.put_hook(hook_row(id="a" * 32, repo_id="repo-1"))
    store.put_hook(hook_row(id="b" * 32, repo_id="repo-2"))
    store.put_hook(hook_row(id="c" * 32, version_id="ver-2", repo_id="repo-1"))
    kept = json.dumps([{"repoId": "repo-2", "ref": "refs/heads/main", "sha": "0" * 40}])
    updated = store.update_version_prune_hooks(
        T, P, "ver-1", 0, "active", {"anchors_json": kept, "updated_at": TS}, ["repo-2"]
    )
    assert updated["anchors_json"] == kept and updated["rev"] == 1 and updated["updated_at"] == TS
    assert {row["repo_id"] for row in store.list_hooks(T, P) if row["version_id"] == "ver-1"} == {"repo-2"}
    assert {row["version_id"] for row in store.list_hooks(T, P) if row["repo_id"] == "repo-1"} == {"ver-2"}
    # 撞 rev / 状态不符：0 行返回 None，版本与钩子都不动
    assert store.update_version_prune_hooks(T, P, "ver-1", 0, "active", {"anchors_json": "[]"}, []) is None
    assert store.update_version_prune_hooks(T, P, "ver-1", 1, "locked", {"anchors_json": "[]"}, []) is None
    assert store.get_version(T, P, "ver-1")["rev"] == 1
    assert {row["repo_id"] for row in store.list_hooks(T, P) if row["version_id"] == "ver-1"} == {"repo-2"}
    # 非法 changes 在落笔前就被挡下
    with pytest.raises(ValueError):
        store.update_version_prune_hooks(T, P, "ver-1", 1, "active", {"anchors_json": []}, [])
    assert store.get_version(T, P, "ver-1")["rev"] == 1
    # 空 keep：删掉这个版本的全部钩子
    empty = store.update_version_prune_hooks(T, P, "ver-1", 1, "active", {"anchors_json": "[]"}, [])
    assert empty["anchors_json"] == "[]" and empty["rev"] == 2
    assert [row["version_id"] for row in store.list_hooks(T, P)] == ["ver-2"]


def test_unlink_repo_updates_versions_and_removes_the_repo(store: ConfigStore) -> None:
    store.insert_repo(repo_row(id="repo-1"))
    store.insert_repo(repo_row(id="repo-2", url="https://h/two", name="two"))
    anchors = json.dumps([{"repoId": "repo-1", "ref": "refs/heads/main", "sha": "0" * 40}])
    store.insert_version(version_row(id="ver-1", name="V1", anchors_json=anchors))
    store.insert_version(version_row(id="ver-2", name="V2", anchors_json=anchors))
    updated = store.unlink_repo(
        T,
        P,
        "repo-1",
        [
            {"version_id": "ver-1", "anchors_json": "[]", "updated_at": "2026-11-27T00:00:00+00:00"},
            {"version_id": "ver-2", "anchors_json": "[]"},
            {"version_id": "ver-gone", "anchors_json": "[]"},
        ],
    )
    assert sorted(updated) == ["ver-1", "ver-2"]
    assert store.get_repo(T, P, "repo-1") is None and store.get_repo(T, P, "repo-2") is not None
    first, second = store.get_version(T, P, "ver-1"), store.get_version(T, P, "ver-2")
    assert first["anchors_json"] == "[]" and first["rev"] == 1 and first["name"] == "V1"
    assert first["updated_at"] == "2026-11-27T00:00:00+00:00"
    assert second["anchors_json"] == "[]" and second["rev"] == 1 and second["updated_at"] == TS
    assert store.unlink_repo(T, P, "repo-1", []) == []  # 仓库已不在：不报错，也不动版本
    assert store.get_version(T, P, "ver-1")["rev"] == 1
    invalid: list[list[dict[str, Any]]] = [
        [{"version_id": "ver-1", "anchors_json": "[]"}, {"version_id": "ver-2"}],  # 缺 anchors_json
        [{"version_id": "ver-1", "anchors_json": [], "rev": 9}],  # JSON 未序列化、rev 不可写
    ]
    for items in invalid:
        with pytest.raises(ValueError):
            store.unlink_repo(T, P, "repo-2", items)
    assert store.get_repo(T, P, "repo-2") is not None  # 校验失败时一个语句都不执行
    assert store.get_version(T, P, "ver-1")["rev"] == 1 and store.get_version(T, P, "ver-2")["rev"] == 1


def test_unlink_repo_skips_versions_whose_rev_moved_but_still_deletes_the_repo(store: ConfigStore) -> None:
    """每项可带 ``expect_rev``（解除关联按「读版本快照 → 写回」更新锚点）：版本自调用方读了快照之后被改写 → 这一项 0 行，
    不进返回值、对方的写入原样保留；rev 相等或没带条件的照常更新；仓库一律照删。"""
    store.insert_repo(repo_row(id="repo-1"))
    anchors = json.dumps([{"repoId": "repo-1", "ref": "refs/heads/main", "sha": "0" * 40}])
    for version_id in ("ver-same", "ver-moved", "ver-free"):
        store.insert_version(version_row(id=version_id, name=version_id, anchors_json=anchors))
    edited = json.dumps([{"repoId": "repo-1", "ref": "refs/heads/develop", "sha": "1" * 40}])
    assert store.update_version(T, P, "ver-moved", 0, "active", {"anchors_json": edited})["rev"] == 1

    updated = store.unlink_repo(
        T,
        P,
        "repo-1",
        [
            {"version_id": "ver-same", "anchors_json": "[]", "expect_rev": 0},
            {"version_id": "ver-moved", "anchors_json": "[]", "expect_rev": 0},  # 快照里的 rev 已过期
            {"version_id": "ver-gone", "anchors_json": "[]", "expect_rev": 0},  # 已不存在的版本
            {"version_id": "ver-free", "anchors_json": "[]"},  # 不带条件：照旧覆写
        ],
    )
    assert sorted(updated) == ["ver-free", "ver-same"]
    assert store.get_repo(T, P, "repo-1") is None  # 被跳过不算失败：仓库照删
    same, moved, free = (store.get_version(T, P, version_id) for version_id in ("ver-same", "ver-moved", "ver-free"))
    assert (same["anchors_json"], same["rev"], free["anchors_json"], free["rev"]) == ("[]", 1, "[]", 1)
    assert (moved["anchors_json"], moved["rev"]) == (edited, 1)  # 对方的写入没被旧快照覆盖

    for invalid in ("0", True):  # expect_rev 只收整数
        with pytest.raises(ValueError):
            store.unlink_repo(T, P, "repo-missing", [{"version_id": "ver-same", "anchors_json": "[]", "expect_rev": invalid}])
    assert store.get_version(T, P, "ver-same")["rev"] == 1


def test_purge_project_removes_only_that_project(store: ConfigStore) -> None:
    _seed_two_projects(store)
    store.purge_project(T, P)
    assert store.list_secrets(T, P) == []
    assert store.list_secret_kvs(T, P) == []
    assert store.list_secret_dbs(T, P) == []
    assert store.list_repos(T, P) == []
    assert store.list_versions(T, P) == []
    assert store.list_layouts(T, P) == [] and store.get_layout(T, P, "u-p1") is None
    assert store.list_hooks(T, P) == [] and store.find_hook("p1" * 16) is None
    assert store.list_changesets(T, P) == [] and store.get_changeset(T, P, "ver-p1") is None
    assert store.list_changeset_pairs(T, P) == [] and store.get_changeset_pair(T, P, "ver-p1", "ver-p1-2") is None
    assert store.list_change_digests(T, P) == [] and store.get_change_digests(T, P, ["p" * 64]) == []
    assert store.list_change_docs(T, P) == []
    assert store.get_change_doc(T, P, "ver-p1", "ver-p1-2", "zh") is None
    assert [row["id"] for row in store.list_secrets(T, "p-2")] == ["sec-p2"]
    assert [row["id"] for row in store.list_secret_kvs(T, "p-2")] == ["skv-p2"]
    assert [row["id"] for row in store.list_secret_dbs(T, "p-2")] == ["sdb-p2"]
    assert [row["id"] for row in store.list_repos(T, "p-2")] == ["repo-p2"]
    assert [row["id"] for row in store.list_versions(T, "p-2")] == ["ver-p2"]
    assert [row["id"] for row in store.list_layouts(T, "p-2")] == ["pol-p2"]
    assert [row["id"] for row in store.list_hooks(T, "p-2")] == ["p2" * 16]
    assert [row["id"] for row in store.list_changesets(T, "p-2")] == ["chg-p2"]
    assert [row["id"] for row in store.list_changeset_pairs(T, "p-2")] == ["chp-p2"]
    assert [row["id"] for row in store.list_change_digests(T, "p-2")] == ["dgt-p2"]
    assert [row["id"] for row in store.list_change_docs(T, "p-2")] == ["doc-p2"]
    store.purge_project(T, "p-missing")  # 空项目不报错
    _seed_project(store, P)  # 清掉之后主键可以复用
    assert store.get_repo(T, P, "repo-p1")["secret_id"] == "sec-p1"
    assert store.get_secret_kv(T, P, "skv-p1")["name"] == "db"
    assert store.get_secret_db(T, P, "sdb-p1")["name"] == "db"
    assert store.get_layout(T, P, "u-p1")["id"] == "pol-p1"
    assert store.find_hook("p1" * 16)["repo_id"] == "repo-p1"
    assert store.get_changeset(T, P, "ver-p1")["id"] == "chg-p1"
    assert store.get_changeset_pair(T, P, "ver-p1", "ver-p1-2")["id"] == "chp-p1"


ROW_SETS = (
    "secrets",
    "secret_kvs",
    "secret_dbs",
    "models",
    "repos",
    "versions",
    "layouts",
    "hooks",
    "changesets",
    "changeset_pairs",
    "change_digests",
    "change_docs",
    "environments",
    "environment_globals",
)


def _rows_by_table(store: ConfigStore, project_id: str = P) -> dict[str, list[dict[str, Any]]]:
    return {name: getattr(store, f"list_{name}")(T, project_id) for name in ROW_SETS}


def test_purge_project_returns_the_removed_rows_and_restore_writes_them_back(store: ConfigStore) -> None:
    """清表返回它删掉的整行；``restore_project`` 把它们逐列原样写回（含 ``rev``、可空列、非 ASCII、引号与 ``?``）。"""
    anchors = json.dumps([{"repoId": "repo-1", "repoName": "api", "repoUrl": "https://h/x", "ref": "refs/heads/main", "sha": "0" * 40}])
    store.insert_secret(
        secret_row(
            name="007\\a'b\"c?d", description="换行\n制表\t中文🔒", username="000123", expires_on=None
        )
    )
    store.insert_secret_kv(secret_kv_row(name="007\\a'b\"c?d"))
    store.update_secret_kv(T, P, "skv-1", {"items_cipher": "v1:0123abcd:AAAA?x'|\nBBBB"})  # rev 1
    store.insert_secret_db(secret_db_row(name="007\\a'b\"c?d", username="000123"))
    store.update_secret_db(T, P, "sdb-1", {"password_enc": "v1:0123abcd:AAAA?x'|\nBBBB"})  # rev 1
    store.insert_model(model_row(name="007\\a'b\"c?d"))
    store.update_model(T, P, "pmdl-1", {"enabled": 0})  # rev 1
    store.insert_repo(
        repo_row(secret_id="sec-1", url="https://h/'x'?a=1&b=2", name="123", head_sha="1" * 40, synced_at=TS)
    )
    store.update_repo(T, P, "repo-1", {"sync_error_json": "{}"})  # rev 1
    store.insert_version(version_row(note="多行\n备注", anchors_json=anchors))
    store.update_version(T, P, "ver-1", 0, "active", {"note": "改过"})  # rev 1
    store.put_layout(layout_row(layout_json='{"items": [{"id": "a b?", "w": 1}], "hidden": ["x"]}', user_id="u-1"))
    store.put_hook(hook_row(secret_hash="e" * 64, last_received_at=TS))
    store.put_changeset(
        changeset_row(status="unavailable", reason="remote_unreachable", truncated=1, commits_json='[{"sha": "a b?"}]')
    )
    rolled = '[{"repoId": null, "repoName": "a b?", "ref": "refs/heads/x | y"}]'
    store.put_changeset_pair(
        changeset_pair_row(status="unavailable", reason="changes_range_reversed", reversed_json=rolled)
    )
    store.put_change_digest(digest_row(commits_count=1234, tokens_json='{"input": 12, "output": 3}'))
    store.put_change_doc(doc_row(generated_by_name="张三 | 'x'?"))
    store.insert_environment(environment_row(name="007\\a'b\"c?d"))
    store.put_environment_global(environment_global_row(headers_json='[{"key": "X-Trace", "value": "a b?"}]'))
    _seed_project(store, "p-2")
    before = _rows_by_table(store)
    assert [len(rows) for rows in before.values()] == [1] * len(ROW_SETS)

    purged = store.purge_project(T, P)
    assert purged == before
    assert sorted(purged) == sorted(ROW_SETS)
    assert _rows_by_table(store) == dict.fromkeys(ROW_SETS, [])

    store.restore_project(T, P, purged)
    assert _rows_by_table(store) == before
    assert (store.get_repo(T, P, "repo-1")["rev"], store.get_version(T, P, "ver-1")["rev"]) == (1, 1)
    assert store.get_secret_kv(T, P, "skv-1")["rev"] == 1  # 键值对密文的 rev 同样原样写回
    assert store.get_secret_db(T, P, "sdb-1")["rev"] == 1  # 数据库凭据的 rev 同样原样写回
    assert (store.get_model(T, P, "pmdl-1")["rev"], store.get_model(T, P, "pmdl-1")["enabled"]) == (1, 0)
    assert store.find_hook("a" * 32)["last_received_at"] == TS
    assert store.get_changeset(T, P, "ver-1")["truncated"] == 1  # 整数列原样写回
    assert store.get_changeset_pair(T, P, "ver-0", "ver-1")["reversed_json"] == rolled
    assert store.get_change_digests(T, P, ["a" * 64])[0]["commits_count"] == 1234
    assert store.get_change_doc(T, P, "ver-0", "ver-1", "zh")["content"].startswith("## 概览\n多行")
    assert [[row["id"] for row in rows] for rows in _rows_by_table(store, "p-2").values()] == [
        ["sec-p2"],
        ["skv-p2"],
        ["sdb-p2"],
        ["pmdl-p2"],
        ["repo-p2"],
        ["ver-p2"],
        ["pol-p2"],
        ["p2" * 16],
        ["chg-p2"],
        ["chp-p2"],
        ["dgt-p2"],
        ["doc-p2"],
        ["env-p2"],
        ["envg-p2"],
    ]

    assert store.purge_project(T, P) == before  # 写回的行再清一次：返回的还是这些行
    assert _rows_by_table(store) == dict.fromkeys(ROW_SETS, [])
    empty = dict.fromkeys(ROW_SETS, [])
    assert store.purge_project(T, P) == empty  # 已经没有行：所有表都是空列表
    store.restore_project(T, P, empty)  # 没有行要写回：不报错、不建连
    assert _rows_by_table(store) == dict.fromkeys(ROW_SETS, [])


def test_restore_project_refuses_bad_input_before_writing_anything(store: ConfigStore) -> None:
    """写回的行必须属于给的作用域、列必须齐全：先全部校验再落笔，PG 下也不会留下半截。"""
    store.insert_secret(secret_row())
    purged = store.purge_project(T, P)
    assert [row["id"] for row in purged["secrets"]] == ["sec-1"]
    mixed = {**purged, "secrets": [*purged["secrets"], secret_row(id="sec-2", tenant_id="t-2")]}
    for tenant_id, project_id, rows in (
        (T, P, mixed),
        (T, "p-other", purged),
        ("t-2", P, purged),
        (T, P, {"nope": []}),
        (T, P, {"secrets": [{"id": "sec-9"}], "repos": [], "versions": []}),
        (T, P, {"secrets": "sec-1", "repos": [], "versions": []}),
    ):
        with pytest.raises(ValueError):
            store.restore_project(tenant_id, project_id, rows)
    assert _rows_by_table(store) == dict.fromkeys(ROW_SETS, [])
    store.restore_project(T, P, purged)
    assert _rows_by_table(store) == purged


def test_environment_default_switch_and_global_upsert(store: ConfigStore) -> None:
    store.insert_environment(environment_row(id="env-1", name="one", is_default=1))
    store.insert_environment(environment_row(id="env-2", name="two", is_default=0))
    # 目标不存在：不能先把现有默认清掉再报失败。
    assert store.set_default_environment(T, P, "env-missing", updated_at=TS) is None
    flags = {row["id"]: row["is_default"] for row in store.list_environments(T, P)}
    assert flags == {"env-1": 1, "env-2": 0}
    updated = store.set_default_environment(T, P, "env-2", updated_at="2026-12-08T00:00:00+00:00")
    assert updated is not None and updated["is_default"] == 1 and updated["rev"] == 1
    flags = {row["id"]: row["is_default"] for row in store.list_environments(T, P)}
    assert flags == {"env-1": 0, "env-2": 1}

    created = store.put_environment_global(environment_global_row())
    assert store.get_environment_global(T, P) == created
    merged = store.put_environment_global(
        environment_global_row(headers_json='[{"key": "X-New", "value": "1"}]', updated_at="2026-12-08T01:00:00+00:00")
    )
    assert merged["id"] == created["id"]
    assert merged["headers_json"] == '[{"key": "X-New", "value": "1"}]'
    assert merged["created_by"] == created["created_by"] and merged["updated_at"] == "2026-12-08T01:00:00+00:00"
    assert len(store.list_environment_globals(T, P)) == 1


def test_put_layout_upserts_per_user_and_scopes_by_tenant_project(store: ConfigStore) -> None:
    """布局按 (租户, 项目, 用户) 至多一行：``put_layout`` 第一次插入、之后只换 ``layout_json`` / ``updated_at``
    （``id`` / ``created_*`` 保持首次写入的值）；别的用户 / 项目 / 租户互不影响。"""
    assert store.put_layout(layout_row()) == layout_row()
    stamp = "2026-12-01T00:00:00+00:00"
    again = store.put_layout(
        layout_row(id="pol-other", layout_json='{"items": [], "hidden": ["a"]}', updated_at=stamp)
    )
    assert again == {**layout_row(), "layout_json": '{"items": [], "hidden": ["a"]}', "updated_at": stamp}
    assert store.get_layout(T, P, "u-1") == again
    assert store.get_layout(T, P, "u-2") is None
    store.put_layout(layout_row(id="pol-2", user_id="u-2"))
    store.put_layout(layout_row(id="pol-p2", project_id="p-2"))
    store.put_layout(layout_row(id="pol-t2", tenant_id="t-2"))
    assert [row["id"] for row in store.list_layouts(T, P)] == ["pol-1", "pol-2"]
    assert [row["id"] for row in store.list_layouts(T, "p-2")] == ["pol-p2"]
    assert [row["id"] for row in store.list_layouts("t-2", P)] == ["pol-t2"]
    with pytest.raises(UniqueConflict):  # 主键撞上别的用户的行
        store.put_layout(layout_row(id="pol-2", user_id="u-3"))
    assert store.get_layout(T, P, "u-3") is None
    # 行校验与其它的表一致：缺必填列 / 未知列 / 非字符串值都在落笔前拒绝
    for bad in ({"id": "pol-x"}, {**layout_row(), "rev": 1}, {**layout_row(), "user_id": None}):
        with pytest.raises(ValueError):
            store.put_layout(bad)


def test_put_cards_upserts_per_project_and_scopes_by_tenant_project(store: ConfigStore) -> None:
    """卡片集合按 (租户, 项目) 至多一行：``put_cards`` 第一次插入、之后只换 ``cards_json`` / ``rev`` / ``updated_at``
    （``id`` / ``created_*`` 保持首次写入的值，``rev`` 原样落库——推进由服务层负责）；别的项目 / 租户互不影响。"""
    assert store.put_cards(cards_row()) == cards_row()
    stamp = "2026-12-01T00:00:00+00:00"
    again = store.put_cards(
        cards_row(id="poc-other", cards_json='{"charts": []}', rev=2, updated_at=stamp)
    )
    assert again == {
        **cards_row(),
        "cards_json": '{"charts": []}',
        "rev": 2,
        "updated_at": stamp,
    }
    assert store.get_cards(T, P) == again
    assert store.get_cards(T, "p-2") is None
    store.put_cards(cards_row(id="poc-p2", project_id="p-2"))
    store.put_cards(cards_row(id="poc-t2", tenant_id="t-2"))
    assert [row["id"] for row in store.list_cards(T, P)] == ["poc-1"]
    assert [row["id"] for row in store.list_cards(T, "p-2")] == ["poc-p2"]
    assert [row["id"] for row in store.list_cards("t-2", P)] == ["poc-t2"]
    # 行校验与其它的表一致：缺必填列 / 未知列 / 整数列塞非整数都在落笔前拒绝
    for bad in ({"id": "poc-x"}, {**cards_row(), "user_id": "u-1"}, {**cards_row(), "rev": "2"}):
        with pytest.raises(ValueError):
            store.put_cards(bad)


def test_put_hook_upserts_per_anchor_and_scopes_by_tenant_project(store: ConfigStore) -> None:
    """Webhook 按 (租户, 项目, 版本, 仓库) 至多一条：``put_hook`` 第一次插入、再放同一「版本 × 仓库」的行则**整行换掉**
    （新的 ``id`` / ``secret_hash`` / ``created_*``，``last_received_at`` 清空）；``find_hook`` / ``touch_hook``
    按主键定位、不看租户与项目；``delete_hook`` 按版本 × 仓库删。别的项目 / 租户互不影响。"""
    assert store.put_hook(hook_row()) == hook_row()
    assert store.find_hook("a" * 32) == hook_row()
    regenerated = hook_row(id="b" * 32, secret_hash="0" * 64, created_by="u-2", last_received_at="2026-12-01T00:00:00+00:00")
    assert store.put_hook(regenerated) == regenerated
    assert [row["id"] for row in store.list_hooks(T, P)] == ["b" * 32]
    assert store.find_hook("a" * 32) is None and store.find_hook("b" * 32) == regenerated
    assert store.touch_hook("b" * 32, TS) is True
    assert store.find_hook("b" * 32)["last_received_at"] == TS
    assert store.touch_hook("a" * 32, TS) is False  # 已被换掉的旧 id：不动任何行
    with pytest.raises(ValueError):
        store.touch_hook("b" * 32, 123)
    store.put_hook(hook_row(id="c" * 32, version_id="ver-2"))  # 同一仓库的另一条（别的版本）
    store.put_hook(hook_row(id="d" * 32, project_id="p-2"))
    store.put_hook(hook_row(id="e" * 32, tenant_id="t-2"))
    assert sorted(row["id"] for row in store.list_hooks(T, P)) == ["b" * 32, "c" * 32]
    assert [row["id"] for row in store.list_hooks(T, "p-2")] == ["d" * 32]
    assert [row["id"] for row in store.list_hooks("t-2", P)] == ["e" * 32]
    with pytest.raises(UniqueConflict) as conflict:  # 新 id 撞上别的「版本 × 仓库」的行
        store.put_hook(hook_row(id="c" * 32))
    assert (conflict.value.entity, conflict.value.constraint) == ("hook", "id")
    assert store.find_hook("c" * 32)["version_id"] == "ver-2"  # 撞上后原行不动
    # 同一「版本 × 仓库」再放一行：整行换掉（新的 id / 哈希，旧行消失）
    replaced = hook_row(id="0" * 32, secret_hash="1" * 64)
    assert store.put_hook(replaced) == replaced
    assert store.find_hook("b" * 32) is None and store.find_hook("0" * 32) == replaced
    # 行校验与其它的表一致：缺必填列 / 未知列 / 可空列之外的 None 都在落笔前拒绝
    for bad in ({"id": "f" * 32}, {**hook_row(), "rev": 1}, {**hook_row(), "secret_hash": None}):
        with pytest.raises(ValueError):
            store.put_hook(bad)
    assert store.delete_hook(T, P, "ver-1", "repo-1") is True
    assert store.delete_hook(T, P, "ver-1", "repo-1") is False  # 幂等
    assert store.find_hook("0" * 32) is None and store.find_hook("c" * 32) is not None


def test_delete_version_cascades_its_hooks(store: ConfigStore) -> None:
    """删除版本连带删掉它的 Webhook（同一次 execute / 同一把锁）；别的版本 / 项目 / 租户不受影响。"""
    store.insert_version(version_row())
    store.insert_version(version_row(id="ver-2", name="v2"))
    store.put_hook(hook_row())  # ver-1 × repo-1
    store.put_hook(hook_row(id="b" * 32, version_id="ver-2"))  # ver-2 × repo-1：别的版本不受影响
    store.put_hook(hook_row(id="c" * 32, project_id="p-2"))
    store.put_hook(hook_row(id="d" * 32, tenant_id="t-2"))
    assert store.delete_version(T, P, "ver-1") is True
    assert [row["id"] for row in store.list_hooks(T, P)] == ["b" * 32]
    assert [row["id"] for row in store.list_hooks(T, "p-2")] == ["c" * 32]
    assert [row["id"] for row in store.list_hooks("t-2", P)] == ["d" * 32]
    assert store.delete_version(T, P, "ver-1") is False  # 版本已不在：不动任何行
    assert store.find_hook("a" * 32) is None


def test_put_changeset_upserts_per_version_and_delete_version_cascades(store: ConfigStore) -> None:
    """变更集按 (租户, 项目, 版本) 至多一行：``put_changeset`` 第一次插入、再放同版本的行则**整行换掉**（``id`` 不变）；
    ``delete_version`` 连带删掉该版本的变更集；别的项目 / 租户互不影响。"""
    defaults = {
        "commits_json": "[]",
        "files_json": "[]",
        "contributors_json": "[]",
        "failed_json": "[]",
        "without_baseline_json": "[]",
        "truncated": 0,
        "extra_json": "{}",
    }
    first = changeset_row()
    assert store.put_changeset(first) == {**defaults, **first}
    recomputed = changeset_row(id="chg-2", fingerprint="0" * 64, status="unavailable", reason="remote_busy", truncated=1)
    assert store.put_changeset(recomputed) == {**defaults, **recomputed, "id": "chg-1"}
    assert [row["id"] for row in store.list_changesets(T, P)] == ["chg-1"]  # id 保持首次写入的值
    assert store.get_changeset(T, P, "ver-1")["fingerprint"] == "0" * 64
    assert store.get_changeset(T, P, "ver-other") is None
    store.put_changeset(changeset_row(id="chg-p2", project_id="p-2", version_id="ver-p2"))
    store.put_changeset(changeset_row(id="chg-t2", tenant_id="t-2", version_id="ver-t2"))
    assert sorted(row["id"] for row in store.list_changesets(T, P)) == ["chg-1"]
    assert [row["id"] for row in store.list_changesets(T, "p-2")] == ["chg-p2"]
    assert [row["id"] for row in store.list_changesets("t-2", P)] == ["chg-t2"]
    with pytest.raises(UniqueConflict) as conflict:  # 新 id 撞上别的版本的行
        store.put_changeset(changeset_row(id="chg-p2", version_id="ver-9"))
    assert (conflict.value.entity, conflict.value.constraint) == ("changeset", "id")
    assert store.get_changeset(T, P, "ver-9") is None  # 撞上后原行不动
    # 行校验与其它的表一致：缺必填列 / 未知列 / 整数列给了字符串都在落笔前拒绝
    for bad in ({"id": "chg-x"}, {**changeset_row(), "rev": 1}, {**changeset_row(), "truncated": "1"}):
        with pytest.raises(ValueError):
            store.put_changeset(bad)
    # 删版本连带删变更集（同一次 execute / 同一把锁）；版本不在 → False、不动任何行
    store.insert_version(version_row())
    assert store.delete_version(T, P, "ver-missing") is False
    assert [row["id"] for row in store.list_changesets(T, P)] == ["chg-1"]
    assert store.delete_version(T, P, "ver-1") is True
    assert store.list_changesets(T, P) == []
    assert [row["id"] for row in store.list_changesets(T, "p-2")] == ["chg-p2"]


def test_put_changeset_pair_upserts_per_pair_and_delete_version_cascades(store: ConfigStore) -> None:
    """对比详情的记录按 (租户, 项目, 起始版本, 版本) 至多一行：``put_changeset_pair`` 第一次插入、再放同一对的行则**整行换掉**
    （``id`` 不变）；``delete_version`` 连带删掉以它为起始版本或目标版本的行；别的项目 / 租户互不影响。"""
    defaults = {
        "commits_json": "[]",
        "files_json": "[]",
        "contributors_json": "[]",
        "failed_json": "[]",
        "without_baseline_json": "[]",
        "reversed_json": "[]",
        "truncated": 0,
        "extra_json": "{}",
    }
    first = changeset_pair_row()
    assert store.put_changeset_pair(first) == {**defaults, **first}
    assert list(store.put_changeset_pair(first)) == list(store_base.CHANGESET_PAIRS.columns)
    rolled = '[{"repoId": "repo-1", "repoName": "api", "ref": "refs/heads/main"}]'
    recomputed = changeset_pair_row(id="chp-2", fingerprint="0" * 64, reversed_json=rolled, truncated=1)
    assert store.put_changeset_pair(recomputed) == {**defaults, **recomputed, "id": "chp-1"}
    assert [row["id"] for row in store.list_changeset_pairs(T, P)] == ["chp-1"]  # id 保持首次写入的值
    stored = store.get_changeset_pair(T, P, "ver-0", "ver-1")
    assert (stored["fingerprint"], stored["reversed_json"], stored["truncated"]) == ("0" * 64, rolled, 1)
    assert store.get_changeset_pair(T, P, "ver-0", "ver-other") is None  # 目标版本不同：另一对
    assert store.get_changeset_pair(T, P, "ver-other", "ver-1") is None  # 起始版本不同：另一对
    store.put_changeset_pair(changeset_pair_row(id="chp-p2", project_id="p-2"))
    store.put_changeset_pair(changeset_pair_row(id="chp-t2", tenant_id="t-2"))
    assert [row["id"] for row in store.list_changeset_pairs(T, P)] == ["chp-1"]
    assert [row["id"] for row in store.list_changeset_pairs(T, "p-2")] == ["chp-p2"]
    assert [row["id"] for row in store.list_changeset_pairs("t-2", P)] == ["chp-t2"]
    with pytest.raises(UniqueConflict) as conflict:  # 新 id 撞上别的对的行
        store.put_changeset_pair(changeset_pair_row(id="chp-p2", version_id="ver-9"))
    assert (conflict.value.entity, conflict.value.constraint) == ("changeset_pair", "id")
    assert store.get_changeset_pair(T, P, "ver-0", "ver-9") is None  # 撞上后原行不动
    # 行校验与其它的表一致：缺必填列 / 未知列 / 整数列给了字符串 / 不可空的列给了 None 都在落笔前拒绝
    for bad in (
        {"id": "chp-x"},
        {**changeset_pair_row(), "rev": 1},
        {**changeset_pair_row(), "truncated": "1"},
        {**changeset_pair_row(), "base_version_id": None},
        changeset_pair_row(fingerprint="f" * 64 + "\x00"),
    ):
        with pytest.raises(ValueError):
            store.put_changeset_pair(bad)
    # 删版本连带删对记录（同一次 execute / 同一把锁）：作为起始版本或目标版本命中都算；版本不在 → False、不动任何行
    store.insert_version(version_row(id="ver-0", name="V0"))
    store.insert_version(version_row())
    assert store.delete_version(T, P, "ver-missing") is False
    assert [row["id"] for row in store.list_changeset_pairs(T, P)] == ["chp-1"]
    store.put_changeset_pair(changeset_pair_row(id="chp-3", version_id="ver-2"))  # ver-0 → ver-2
    store.put_changeset_pair(changeset_pair_row(id="chp-4", base_version_id="ver-1"))  # ver-1 → ver-0
    assert store.delete_version(T, P, "ver-1") is True
    assert [row["id"] for row in store.list_changeset_pairs(T, P)] == ["chp-3"]  # chp-1（目标）与 chp-4（起始）都删
    assert store.delete_version(T, P, "ver-0") is True
    assert store.list_changeset_pairs(T, P) == []  # chp-3 以 ver-0 为起始版本
    assert [row["id"] for row in store.list_changeset_pairs(T, "p-2")] == ["chp-p2"]
    assert [row["id"] for row in store.list_changeset_pairs("t-2", P)] == ["chp-t2"]


def test_put_change_digest_upserts_per_key_and_reads_a_batch(store: ConfigStore) -> None:
    """周段摘要按 (租户, 项目, 缓存键) 至多一行：``put_change_digest`` 第一次插入、同一个键再放则**整行换掉**
    （``id`` 不变）；``get_change_digests`` 按一批键一次取回表里有的那几行，空列表不进存储；别的项目 / 租户互不影响。"""
    defaults = {"tokens_json": "{}", "extra_json": "{}"}
    first = digest_row()
    assert store.put_change_digest(first) == {**defaults, **first}
    assert list(store.put_change_digest(first)) == list(store_base.CHANGE_DIGESTS.columns)
    redone = digest_row(id="dgt-2", digest_json='{"points": []}', model_id="gpt-y", tokens_json='{"input": 9}')
    assert store.put_change_digest(redone) == {**defaults, **redone, "id": "dgt-1"}
    assert [row["id"] for row in store.list_change_digests(T, P)] == ["dgt-1"]  # id 保持首次写入的值
    stored = store.get_change_digests(T, P, ["a" * 64])[0]
    assert (stored["digest_json"], stored["model_id"], stored["tokens_json"]) == (
        '{"points": []}',
        "gpt-y",
        '{"input": 9}',
    )
    assert store.get_change_digests(T, P, ["f" * 64]) == []  # 表里没有的键：不出现在结果里
    assert store.get_change_digests(T, P, []) == []  # 空列表：不进存储
    store.put_change_digest(digest_row(id="dgt-3", cache_key="b" * 64))  # 同一项目的另一个键
    store.put_change_digest(digest_row(id="dgt-p2", project_id="p-2", cache_key="b" * 64))
    store.put_change_digest(digest_row(id="dgt-t2", tenant_id="t-2", cache_key="b" * 64))
    keys = ["a" * 64, "b" * 64, "c" * 64]
    assert sorted(row["cache_key"] for row in store.get_change_digests(T, P, keys)) == ["a" * 64, "b" * 64]
    assert [row["id"] for row in store.get_change_digests(T, "p-2", keys)] == ["dgt-p2"]
    assert [row["id"] for row in store.get_change_digests("t-2", P, keys)] == ["dgt-t2"]
    with pytest.raises(UniqueConflict) as conflict:  # 新 id 撞上别的键的行
        store.put_change_digest(digest_row(id="dgt-p2", cache_key="c" * 64))
    assert (conflict.value.entity, conflict.value.constraint) == ("change_digest", "id")
    assert store.get_change_digests(T, P, ["c" * 64]) == []  # 撞上后原行不动
    # 行校验与其它的表一致：缺必填列 / 未知列 / 整数列给了字符串 / 不可空的列给了 None / NUL 都在落笔前拒绝
    for bad in (
        {"id": "dgt-x"},
        {**digest_row(), "rev": 1},
        {**digest_row(), "commits_count": "3"},
        {**digest_row(), "week": None},
        digest_row(digest_json="{}\x00"),
    ):
        with pytest.raises(ValueError):
            store.put_change_digest(bad)
    assert sorted(row["id"] for row in store.list_change_digests(T, P)) == ["dgt-1", "dgt-3"]


def test_put_change_doc_upserts_per_pair_and_language_and_delete_version_cascades(store: ConfigStore) -> None:
    """差异说明的文档按 (租户, 项目, 起始版本, 版本, 语言) 至多一行：``put_change_doc`` 第一次插入、同一对同一语言再放
    则**整行换掉**（``id`` 不变）；``delete_version`` 连带删掉以它为起始版本或目标版本的行；别的项目 / 租户互不影响。"""
    defaults = {"tokens_json": "{}", "generated_by_name": "", "extra_json": "{}"}
    first = doc_row()
    assert store.put_change_doc(first) == {**defaults, **first}
    assert list(store.put_change_doc(first)) == list(store_base.CHANGE_DOCS.columns)
    redone = doc_row(id="doc-2", fingerprint="0" * 64, model_name="Chat Y", generated_by_name="李四")
    assert store.put_change_doc(redone) == {**defaults, **redone, "id": "doc-1"}
    assert [row["id"] for row in store.list_change_docs(T, P)] == ["doc-1"]  # id 保持首次写入的值
    stored = store.get_change_doc(T, P, "ver-0", "ver-1", "zh")
    assert (stored["fingerprint"], stored["model_name"], stored["generated_by_name"]) == ("0" * 64, "Chat Y", "李四")
    assert store.get_change_doc(T, P, "ver-0", "ver-1", "en") is None  # 语言不同：另一行
    assert store.get_change_doc(T, P, "ver-0", "ver-other", "zh") is None  # 目标版本不同
    assert store.get_change_doc(T, P, "ver-other", "ver-1", "zh") is None  # 起始版本不同
    store.put_change_doc(doc_row(id="doc-en", lang="en"))
    store.put_change_doc(doc_row(id="doc-p2", project_id="p-2"))
    store.put_change_doc(doc_row(id="doc-t2", tenant_id="t-2"))
    assert sorted(row["id"] for row in store.list_change_docs(T, P)) == ["doc-1", "doc-en"]
    assert [row["id"] for row in store.list_change_docs(T, "p-2")] == ["doc-p2"]
    assert [row["id"] for row in store.list_change_docs("t-2", P)] == ["doc-t2"]
    with pytest.raises(UniqueConflict) as conflict:  # 新 id 撞上别的对的行
        store.put_change_doc(doc_row(id="doc-p2", version_id="ver-9"))
    assert (conflict.value.entity, conflict.value.constraint) == ("change_doc", "id")
    assert store.get_change_doc(T, P, "ver-0", "ver-9", "zh") is None  # 撞上后原行不动
    for bad in (
        {"id": "doc-x"},
        {**doc_row(), "rev": 1},
        {**doc_row(), "lang": None},
        {**doc_row(), "content": "a\x00b"},
    ):
        with pytest.raises(ValueError):
            store.put_change_doc(bad)
    # 删版本连带删文档（同一次 execute / 同一把锁）：作为起始版本或目标版本命中都算；版本不在 → False、不动任何行
    store.insert_version(version_row(id="ver-0", name="V0"))
    store.insert_version(version_row())
    assert store.delete_version(T, P, "ver-missing") is False
    assert sorted(row["id"] for row in store.list_change_docs(T, P)) == ["doc-1", "doc-en"]
    store.put_change_doc(doc_row(id="doc-3", version_id="ver-2"))  # ver-0 → ver-2
    store.put_change_doc(doc_row(id="doc-4", base_version_id="ver-1"))  # ver-1 → ver-0
    assert store.delete_version(T, P, "ver-1") is True
    assert [row["id"] for row in store.list_change_docs(T, P)] == ["doc-3"]  # doc-1 / doc-en / doc-4 都删
    assert store.delete_version(T, P, "ver-0") is True
    assert store.list_change_docs(T, P) == []  # doc-3 以 ver-0 为起始版本
    assert [row["id"] for row in store.list_change_docs(T, "p-2")] == ["doc-p2"]
    assert [row["id"] for row in store.list_change_docs("t-2", P)] == ["doc-t2"]


def test_count_secrets_counts_every_tenant_and_project(store: ConfigStore) -> None:
    assert store.count_secrets() == 0 and store.count_secret_kvs() == 0
    store.insert_secret(secret_row())
    store.insert_secret(secret_row(id="sec-2", project_id="p-2"))
    store.insert_secret(secret_row(id="sec-3", tenant_id="t-2"))
    assert store.count_secrets() == 3 and store.count_secret_kvs() == 0  # 各数各的表
    store.insert_secret_kv(secret_kv_row())
    store.insert_secret_kv(secret_kv_row(id="skv-2", project_id="p-2"))
    assert store.count_secret_kvs() == 2
    assert store.delete_secret(T, P, "sec-1") is True
    assert store.count_secrets() == 2 and store.count_secret_kvs() == 2
    assert store.delete_secret_kv(T, P, "skv-1") is True
    assert store.count_secret_kvs() == 1


def test_json_columns_are_opaque_text_and_question_marks_are_values(store: ConfigStore) -> None:
    anchors = json.dumps([{"repoId": "repo-1", "ref": "refs/heads/main", "sha": "0" * 40}])
    note = "第一行\n第二行 | 含竖线 '引号' \"双引号\" \\反斜杠 ?"
    store.insert_version(version_row(anchors_json=anchors, note=note))
    assert store.get_version(T, P, "ver-1")["anchors_json"] == anchors
    assert store.get_version(T, P, "ver-1")["note"] == note
    error = json.dumps({"code": "remote_unreachable", "message": "x | y ? z"})
    store.insert_repo(repo_row(sync_error_json=error, sync_status="failed"))
    assert json.loads(store.get_repo(T, P, "repo-1")["sync_error_json"]) == {
        "code": "remote_unreachable",
        "message": "x | y ? z",
    }
    store.insert_secret(secret_row(name="为什么?"))  # 值里的 ? 不是占位符
    assert store.get_secret(T, P, "sec-1")["name"] == "为什么?"
    store.insert_secret_kv(secret_kv_row(name="为什么?", items_cipher="v1:abcd:?'\n|"))
    assert store.get_secret_kv(T, P, "skv-1")["items_cipher"] == "v1:abcd:?'\n|"  # 对存储是不透明文本


@pytest.mark.parametrize(
    "row",
    [
        "not a dict",
        secret_row(bogus="x"),
        {key: value for key, value in secret_row().items() if key != "origin"},
        secret_row(name=None),
        secret_row(name=123),
        secret_row(name="a\x00b"),
        secret_row(expires_on="2026-13-40\x00"),
    ],
)
def test_invalid_rows_are_rejected_before_touching_storage(store: ConfigStore, row: Any) -> None:
    with pytest.raises(ValueError):
        store.insert_secret(row)
    with pytest.raises(ValueError):
        store.insert_repo(repo_row(rev="0"))
    with pytest.raises(ValueError):
        store.insert_version(version_row(anchors_json=[]))
    assert store.list_secrets(T, P) == []
    assert store.list_repos(T, P) == [] and store.list_versions(T, P) == []


def test_invalid_changes_are_rejected_and_leave_rows_untouched(store: ConfigStore) -> None:
    store.insert_secret(secret_row())
    store.insert_repo(repo_row())
    store.insert_version(version_row())
    invalid: list[Callable[[], Any]] = [
        lambda: store.update_secret(T, P, "sec-1", {}),
        lambda: store.update_secret(T, P, "sec-1", {"nope": "x"}),
        lambda: store.update_secret(T, P, "sec-1", {"id": "sec-9"}),
        lambda: store.update_secret(T, P, "sec-1", {"tenant_id": "t-9"}),
        lambda: store.update_secret(T, P, "sec-1", {"name": None}),
        lambda: store.update_secret(T, P, "sec-1", {"name": "a\x00b"}),
        lambda: store.update_repo(T, P, "repo-1", {"rev": 5}),
        lambda: store.update_repo(T, P, "repo-1", {"secret_id": 5}),
        lambda: store.update_repo(T, P, "repo-1", {"head_sha": "a\x00b"}),
        lambda: store.update_repo(T, P, "repo-1", {"description": "x"}, expect_rev="0"),
        lambda: store.update_version(T, P, "ver-1", 0, "active", {"anchors_json": [{"repoId": "repo-1"}]}),
        lambda: store.update_version(T, P, "ver-1", 0, "active", {"project_id": "p-9"}),
        lambda: store.update_version(T, P, "ver-1", None, "active", {"note": "x"}),
        lambda: store.update_version(T, P, "ver-1", 0, None, {"note": "x"}),
    ]
    for attempt in invalid:
        with pytest.raises(ValueError):
            attempt()
    assert store.get_secret(T, P, "sec-1")["name"] == "prod"
    assert store.get_repo(T, P, "repo-1")["rev"] == 0
    assert store.get_version(T, P, "ver-1")["rev"] == 0


def test_memory_store_reset_clears_everything() -> None:
    memory = MemoryConfigStore()
    _seed_two_projects(memory)
    memory.reset()
    assert memory.count_secrets() == 0 and memory.count_secret_kvs() == 0
    assert memory.list_repos(T, P) == [] and memory.list_versions(T, P) == []
    assert memory.list_changeset_pairs(T, P) == []
    assert memory.list_change_digests(T, P) == [] and memory.list_change_docs(T, P) == []


def test_store_constructors_do_no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("构造 store 不得连接数据库")

    monkeypatch.setattr(store_base, "PostgresWireConnection", _boom)
    MemoryConfigStore()
    PgConfigStore("postgresql://user:pw@127.0.0.1:1/none", connect_timeout=0.5)
    with pytest.raises(ValueError):
        PgConfigStore("")


# ----------------------------------------------------------------------
# PG 特有：row_to_json、并发 CAS、多语句原子性、SQLSTATE
# ----------------------------------------------------------------------


def test_row_to_json_readback_is_lossless(pg_dsn: str) -> None:
    store = PgConfigStore(pg_dsn)
    key = bytes(range(32))
    box = SecretBox()
    box.bind(lambda: MasterKey(key, kid_of_key(key), "file"))
    blob = box.encrypt("dummy-token-0123456789abcdef", aad=secret_aad(T, P, "sec-1"))
    note = "x" * 10 + " | 'quoted' \"double\" \\backslash\\\nnext line"
    anchors = json.dumps([{"repoId": "repo-1", "sha": "0" * 40}], ensure_ascii=False)
    store.insert_secret(
        secret_row(
            name="007\\a'b\"c?d",
            description="换行\n制表\t中文🔒",
            username="000123",
            secret_enc=blob,
        )
    )
    store.insert_repo(repo_row(url="https://h/'x'?a=1&b=2", name="123", head_sha="1" * 40, sync_error_json="{}"))
    store.insert_version(version_row(note=note, anchors_json=anchors))
    # 逐列读会踩 pg_driver 的两个坑（纯数字 → int、\x 开头 → bytes）；经 row_to_json 读回必须原样。
    stored = store.get_secret(T, P, "sec-1")
    assert stored["name"] == "007\\a'b\"c?d" and stored["username"] == "000123"
    assert stored["description"] == "换行\n制表\t中文🔒" and stored["secret_enc"] == blob
    assert box.kid_of(blob) == box.kid and box.decrypt(blob, aad=secret_aad(T, P, "sec-1")) == "dummy-token-0123456789abcdef"
    repo = store.get_repo(T, P, "repo-1")
    assert repo["url"] == "https://h/'x'?a=1&b=2" and repo["name"] == "123"
    assert repo["head_sha"] == "1" * 40 and repo["sync_error_json"] == "{}" and repo["rev"] == 0
    version = store.get_version(T, P, "ver-1")
    assert version["note"] == note and version["anchors_json"] == anchors and version["rev"] == 0
    assert [row["secret_enc"] for row in store.list_secrets(T, P)] == [blob]


def test_update_version_cas_under_concurrency_lets_exactly_one_transition_win(pg_dsn: str) -> None:
    store = PgConfigStore(pg_dsn)
    store.insert_version(version_row())
    start = threading.Barrier(2)

    def _attempt(status: str) -> dict[str, Any] | None:
        start.wait(timeout=15)
        return store.update_version(T, P, "ver-1", 0, "active", {"status": status, "locked_at": TS})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_attempt, ["locked", "archived"]))
    assert sorted(result is None for result in results) == [False, True]
    winner = next(result for result in results if result is not None)
    final = store.get_version(T, P, "ver-1")
    assert final == winner and final["rev"] == 1 and final["status"] in ("locked", "archived")


def test_one_pg_store_instance_is_safe_to_share_across_threads(pg_dsn: str) -> None:
    store = PgConfigStore(pg_dsn)
    start = threading.Barrier(6)

    def _worker(index: int) -> None:
        start.wait(timeout=15)
        store.insert_secret(secret_row(id=f"sec-{index}", name=f"s-{index}"))
        store.insert_secret_kv(secret_kv_row(id=f"skv-{index}", name=f"s-{index}"))
        store.get_secret(T, P, f"sec-{index}")
        store.update_secret(T, P, f"sec-{index}", {"description": "d"})
        store.update_secret_kv(T, P, f"skv-{index}", {"name": f"s{index}"})
        assert len(store.list_secrets(T, P)) >= 1
        with pytest.raises(UniqueConflict):
            store.insert_secret(secret_row(id=f"sec-{index}", name=f"S-{index}"))

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_worker, range(6)))
    assert store.count_secrets() == 6 and store.count_secret_kvs() == 6
    assert sorted(row["description"] for row in store.list_secrets(T, P)) == ["d"] * 6
    assert sorted(row["rev"] for row in store.list_secret_kvs(T, P)) == [1] * 6


class _PurgeWithMissingTable(PgConfigStore):
    """在三条 DELETE 之后追加一条必然失败的语句。"""

    def _purge_statements(self, tenant_id: str, project_id: str) -> list[_SqlStatement]:
        return [
            *super()._purge_statements(tenant_id, project_id),
            ("DELETE FROM core_project_missing WHERE tenant_id = ?", [tenant_id]),
        ]


class _UnlinkWithFailingSecondStatement(PgConfigStore):
    """在第一条版本更新之后、删除仓库之前插入一条必然失败的语句（重复主键）。"""

    def _unlink_statements(
        self, tenant_id: str, project_id: str, repo_id: str, version_updates: list[dict]
    ) -> list[_SqlStatement]:
        statements = super()._unlink_statements(tenant_id, project_id, repo_id, version_updates)
        statements.insert(
            1,
            (
                "INSERT INTO core_project_versions "
                "(id, tenant_id, project_id, name, created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, 'dup', 'u-1', ?, ?)",
                ["ver-2", tenant_id, project_id, TS, TS],
            ),
        )
        return statements


class _RawStatements(PgConfigStore):
    """把任意语句放进 purge 的那条 Query 消息里（把真实 SQLSTATE 逼出来）。"""

    statements: list[_SqlStatement] = []

    def _purge_statements(self, tenant_id: str, project_id: str) -> list[_SqlStatement]:
        return list(self.statements)


def test_purge_project_rolls_back_every_statement_when_one_fails(pg_dsn: str) -> None:
    # 顺序由外键决定：仓库仍引用密钥时不能先删密钥（RESTRICT）。
    statements = PgConfigStore(pg_dsn)._purge_statements(T, P)  # noqa: SLF001
    assert [sql.split("FROM ", 1)[1].split(" ", 1)[0] for sql, _ in statements] == [
        "core_project_change_docs",
        "core_project_change_digests",
        "core_project_changeset_pairs",
        "core_project_changesets",
        "core_project_versions",
        "core_project_version_hooks",
        "core_project_repos",
        "core_project_secrets",
        "core_project_secret_kvs",
        "core_project_secret_dbs",
        "core_project_models",
        "core_project_overview_layouts",
        "core_project_environments",
        "core_project_environment_globals",
    ]
    store = PgConfigStore(pg_dsn)
    _seed_two_projects(store)
    with pytest.raises(StoreUnavailable):
        _PurgeWithMissingTable(pg_dsn).purge_project(T, P)
    assert _counts(pg_dsn, P) == dict.fromkeys(TABLES, 1)  # 前十三条 DELETE 全部回滚
    assert _counts(pg_dsn, "p-2") == dict.fromkeys(TABLES, 1)
    assert store.get_version(T, P, "ver-p1") is not None

    # 正常路径：差异说明的文档 → 周段摘要 → 对比详情的记录 → 变更集 → 版本 → Webhook → 仓库 → 密钥 → 键值对密文 → 布局
    store.purge_project(T, P)
    assert _counts(pg_dsn, P) == dict.fromkeys(TABLES, 0)
    assert _counts(pg_dsn, "p-2") == dict.fromkeys(TABLES, 1)


class _PurgeSecretsFirst(PgConfigStore):
    """把清表顺序改成 密钥 → 仓库 → 其余：密钥仍被本项目的仓库引用，撞上 RESTRICT。"""

    def _purge_statements(self, tenant_id: str, project_id: str) -> list[_SqlStatement]:
        docs, digests, pairs, changesets, versions, hooks, repos, secrets, kvs, dbs, models, layouts, envs, globals_ = (
            super()._purge_statements(tenant_id, project_id)
        )
        return [
            secrets,
            repos,
            docs,
            digests,
            pairs,
            changesets,
            versions,
            hooks,
            kvs,
            dbs,
            models,
            layouts,
            envs,
            globals_,
        ]


def test_pg_purge_hitting_restrict_rolls_back_every_statement(pg_dsn: str) -> None:
    """PG 的真实行为（内存实现要对齐它）：清表撞上外键 RESTRICT → RestrictViolation，三张表一行不删。"""
    store = PgConfigStore(pg_dsn)
    _seed_two_projects(store)
    with pytest.raises(RestrictViolation):
        _PurgeSecretsFirst(pg_dsn).purge_project(T, P)
    assert _counts(pg_dsn, P) == dict.fromkeys(TABLES, 1)
    assert _counts(pg_dsn, "p-2") == dict.fromkeys(TABLES, 1)
    store.purge_project(T, P)
    assert _counts(pg_dsn, P) == dict.fromkeys(TABLES, 0)


def test_memory_purge_honours_restrict_and_leaves_nothing_half_purged() -> None:
    """内存 purge 与 PG 的 ON DELETE RESTRICT 一致：将被清掉的密钥若仍被本项目之外的仓库引用 → RestrictViolation，
    一行不删。经公开接口造不出这种悬空引用（写入时就被拒）；这里直接往行表里塞一行，只为坐实兜底检查。"""
    store = MemoryConfigStore()
    _seed_two_projects(store)
    store._rows["core_project_repos"].append(  # noqa: SLF001
        repo_row(id="repo-x", project_id="p-2", url="https://h/x", name="x", secret_id="sec-p1")
    )
    with pytest.raises(RestrictViolation):
        store.purge_project(T, P)
    assert [[row["id"] for row in rows] for rows in _rows_by_table(store).values()] == [
        ["sec-p1"],
        ["skv-p1"],
        ["sdb-p1"],
        ["pmdl-p1"],
        ["repo-p1"],
        ["ver-p1"],
        ["pol-p1"],
        ["p1" * 16],
        ["chg-p1"],
        ["chp-p1"],
        ["dgt-p1"],
        ["doc-p1"],
        ["env-p1"],
        ["envg-p1"],
    ]
    assert [[row["id"] for row in rows] for rows in _rows_by_table(store, "p-2").values()] == [
        ["sec-p2"],
        ["skv-p2"],
        ["sdb-p2"],
        ["pmdl-p2"],
        ["repo-p2", "repo-x"],
        ["ver-p2"],
        ["pol-p2"],
        ["p2" * 16],
        ["chg-p2"],
        ["chp-p2"],
        ["dgt-p2"],
        ["doc-p2"],
        ["env-p2"],
        ["envg-p2"],
    ]
    store.purge_project(T, "p-2")  # 先清引用方项目，再清被引用的项目就不再受阻
    store.purge_project(T, P)
    assert (
        store.count_secrets() == 0
        and store.count_secret_kvs() == 0
        and store.count_secret_dbs() == 0
        and store.list_repos(T, P) == []
    )


class _RestoreWithFailingTail(PgConfigStore):
    """在全部 INSERT 之后追加一条必然失败的语句。"""

    def _restore_statements(
        self, tenant_id: str, project_id: str, purged: dict[str, list[dict[str, Any]]]
    ) -> list[_SqlStatement]:
        return [
            *super()._restore_statements(tenant_id, project_id, purged),
            ("DELETE FROM core_project_missing WHERE tenant_id = ?", [tenant_id]),
        ]


def test_restore_project_rolls_back_every_row_when_a_later_statement_fails(pg_dsn: str) -> None:
    store = PgConfigStore(pg_dsn)
    _seed_two_projects(store)
    purged = store.purge_project(T, P)
    assert [len(rows) for rows in purged.values()] == [1] * len(ROW_SETS)
    with pytest.raises(StoreUnavailable):
        _RestoreWithFailingTail(pg_dsn).restore_project(T, P, purged)
    assert _counts(pg_dsn, P) == dict.fromkeys(TABLES, 0)  # 十条 INSERT 全部回滚
    store.restore_project(T, P, purged)
    assert _counts(pg_dsn, P) == dict.fromkeys(TABLES, 1)


def test_unlink_repo_rolls_back_the_first_statement_when_a_later_one_fails(pg_dsn: str) -> None:
    store = PgConfigStore(pg_dsn)
    store.insert_repo(repo_row())
    anchors = json.dumps([{"repoId": "repo-1", "ref": "refs/heads/main", "sha": "0" * 40}])
    store.insert_version(version_row(id="ver-1", anchors_json=anchors))
    store.insert_version(version_row(id="ver-2", name="V2", anchors_json=anchors))
    store.put_hook(hook_row())  # 解除关联同时删掉仓库的 Webhook，与删仓库同一次 execute()
    with pytest.raises(UniqueConflict):  # 注入的重复主键（23505）
        _UnlinkWithFailingSecondStatement(pg_dsn).unlink_repo(
            T,
            P,
            "repo-1",
            [
                {"version_id": "ver-1", "anchors_json": "[]"},  # 第一条：本应成功
                {"version_id": "ver-2", "anchors_json": "[]"},  # 第三条：不应执行到
            ],
        )
    assert store.get_version(T, P, "ver-1")["rev"] == 0  # 第二条失败 → 第一条回滚
    assert store.get_version(T, P, "ver-1")["anchors_json"] == anchors
    assert store.get_version(T, P, "ver-2")["rev"] == 0
    assert store.get_version(T, P, "ver-2")["name"] == "V2"
    assert store.get_repo(T, P, "repo-1") is not None
    assert store.find_hook("a" * 32) is not None  # 整条 Query 回滚：Webhook 也还在
    assert store.unlink_repo(T, P, "repo-1", [{"version_id": "ver-1", "anchors_json": "[]"}]) == ["ver-1"]
    assert store.get_repo(T, P, "repo-1") is None and store.get_version(T, P, "ver-1")["rev"] == 1
    assert store.find_hook("a" * 32) is None and store.list_hooks(T, P) == []
    store.put_hook(hook_row())  # 仓库已不在仍能放进去（没有外键）：服务层不会这么调，这里只是确认表不设外键
    assert store.delete_hook(T, P, "ver-1", "repo-1") is True


_PREFIX = "PostgreSQL query error: "


def _pg_error(message: str) -> RuntimeError:
    return RuntimeError(_PREFIX + message)


@pytest.mark.parametrize(
    ("message", "entity", "expected", "attributes"),
    [
        (
            'ERROR | ERROR | 23505 | duplicate key value violates unique constraint "uq_project_repos_url" '
            "| Key (tenant_id, project_id, url)=(t-1, p-1, x) already exists. | public | core_project_repos "
            "| uq_project_repos_url | nbtinsert.c | 666 | _bt_check_unique",
            "repo",
            UniqueConflict,
            ("repo", "url"),
        ),
        (
            'ERROR | ERROR | 23505 | duplicate key value violates unique constraint "uq_project_secrets_name" '
            "| Key (tenant_id, project_id, lower(name))=(t-1, p-1, prod) already exists. | public | "
            "core_project_secrets | uq_project_secrets_name | nbtinsert.c | 666 | _bt_check_unique",
            "secret",
            UniqueConflict,
            ("secret", "name"),
        ),
        (
            'ERROR | ERROR | 23505 | duplicate key value violates unique constraint "uq_project_secret_kvs_name" '
            "| Key (tenant_id, project_id, lower(name))=(t-1, p-1, db) already exists. | public | "
            "core_project_secret_kvs | uq_project_secret_kvs_name | nbtinsert.c | 666 | _bt_check_unique",
            "secret_kv",
            UniqueConflict,
            ("secret_kv", "name"),
        ),
        # DETAIL 回显了别的约束名与 SQLSTATE：仍按第 3 个字段判，约束名只取主消息。
        (
            'ERROR | ERROR | 23505 | duplicate key value violates unique constraint "core_project_secrets_pkey" '
            "| Key (id)=(x) already exists. | public | core_project_secrets | core_project_secrets_pkey",
            "secret",
            UniqueConflict,
            ("secret", "id"),
        ),
        (
            'ERROR | ERROR | 23505 | 消息已本地化 "uq_project_repos_url" '
            "| Key (url)=(x | uq_project_repos_name | 23503 | z) already exists.",
            "repo",
            UniqueConflict,
            ("repo", "id"),
        ),
        (
            'ERROR | ERROR | 23503 | update or delete on table "core_project_secrets" violates foreign key '
            'constraint "fk_project_repos_secret" | Key (tenant_id, project_id, id)=(t-1, p-1, sec-1) is still '
            'referenced from table "core_project_repos". | public | core_project_repos | fk_project_repos_secret',
            "secret",
            RestrictViolation,
            None,
        ),
        (
            'ERROR | ERROR | 23502 | null value in column "name" of relation "t" violates not-null constraint',
            "secret",
            StoreDataError,
            None,
        ),
        (
            'ERROR | ERROR | 23514 | check constraint "c" of table "t" is violated by some row',
            "version",
            StoreDataError,
            None,
        ),
        ("ERROR | ERROR | 22001 | value too long for type character varying(10)", "repo", StoreDataError, None),
        ("ERROR | ERROR | 22012 | division by zero | int.c | 870 | int4div", "repo", StoreDataError, None),
        ('ERROR | ERROR | 22P02 | invalid text representation | Detail: token "23505"', "repo", StoreDataError, None),
        ('ERROR | ERROR | 42601 | syntax error at or near "FROM"', "repo", StoreUnavailable, None),
        ('ERROR | ERROR | 42P01 | relation "core_project_versions" does not exist', "repo", StoreUnavailable, None),
        ('ERROR | ERROR | 42501 | permission denied for table core_project_secrets', "repo", StoreUnavailable, None),
        ('ERROR | ERROR | 3D000 | database "x" does not exist', "repo", StoreUnavailable, None),
        ("ERROR | ERROR | 57014 | canceling statement due to statement timeout", "repo", StoreUnavailable, None),
        ("ERROR | ERROR | 40001 | could not serialize access due to concurrent update", "repo", StoreUnavailable, None),
        ("ERROR | ERROR | 08006 | connection failure", "repo", StoreUnavailable, None),
        ("ERROR | ERROR | 53300 | too many connections", "repo", StoreUnavailable, None),
        ("FATAL | FATAL | 57P01 | terminating connection due to administrator command", "repo", StoreUnavailable, None),
        ("not a field layout", "repo", StoreUnavailable, None),
        ("ERROR | ERROR | 23 | truncated", "repo", StoreUnavailable, None),
    ],
)
def test_translate_pg_error_maps_sqlstate_from_the_third_field(
    message: str, entity: str, expected: type[Exception], attributes: tuple[str, str] | None
) -> None:
    translated = translate_pg_error(_pg_error(message), entity=entity)
    assert type(translated) is expected, translated
    if attributes is not None:
        assert (translated.entity, translated.constraint) == attributes  # type: ignore[attr-defined]


def test_translate_pg_error_handles_connection_errors_and_foreign_exceptions() -> None:
    startup = RuntimeError(
        'PostgreSQL startup error: FATAL | FATAL | 28P01 | password authentication failed for user "wharttest"'
    )
    assert type(translate_pg_error(startup, entity="secret")) is StoreUnavailable
    for exc in (
        ConnectionError("PostgreSQL connection closed unexpectedly"),
        TimeoutError("timed out"),
        ConnectionRefusedError(10061, "refused"),
        EOFError(),
        RuntimeError("PostgreSQL SASL error: ERROR | ERROR | 28000 | | x"),
        RuntimeError("PostgreSQL query error: garbage"),
    ):
        assert type(translate_pg_error(exc, entity="repo")) is StoreUnavailable, exc
    foreign = ValueError("SQL placeholder count (1) != params (0)")
    assert translate_pg_error(foreign, entity="repo") is foreign
    key_error = KeyError("payload")
    assert translate_pg_error(key_error, entity="repo") is key_error
    assert isinstance(UniqueConflict("repo", "url"), StoreDataError)
    assert isinstance(RestrictViolation("x"), StoreDataError)
    conflict = UniqueConflict("repo", "url")
    assert conflict.entity == "repo" and conflict.constraint == "url"


def test_pg_error_fields_strips_the_driver_prefix() -> None:
    fields = pg_error_fields(_pg_error("ERROR | ERROR | 23505 | duplicate key | Detail: x | y"))
    assert fields == ["ERROR", "ERROR", "23505", "duplicate key", "Detail: x", "y"]
    assert pg_error_fields(RuntimeError("PostgreSQL query error: nonsense")) is None
    assert pg_error_fields(RuntimeError("PostgreSQL startup error: ERROR | ERROR | 23505 | x")) is None
    assert pg_error_fields(ConnectionError("x")) is None


def test_real_driver_errors_surface_as_store_exceptions(pg_dsn: str) -> None:
    store = PgConfigStore(pg_dsn)
    store.insert_secret(secret_row(name="uq_project_repos_url"))  # 名字伪装成约束名
    with pytest.raises(UniqueConflict) as conflict:
        store.insert_secret(secret_row(id="sec-2", name="UQ_PROJECT_REPOS_URL"))
    assert (conflict.value.entity, conflict.value.constraint) == ("secret", "name")
    cause = conflict.value.__cause__
    assert isinstance(cause, RuntimeError) and str(cause).startswith(
        f"{_PREFIX}ERROR | ERROR | 23505 | duplicate key value violates unique constraint "
        '"uq_project_secrets_name"'
    )
    with pytest.raises(RestrictViolation) as violation:
        store.insert_repo(repo_row(secret_id="sec-missing"))
    assert str(violation.value.__cause__).startswith(f"{_PREFIX}ERROR | ERROR | 23503 |")
    store.insert_repo(repo_row(secret_id="sec-1"))
    with pytest.raises(RestrictViolation):
        store.delete_secret(T, P, "sec-1")

    raw = _RawStatements(pg_dsn)
    for sql, expected in (
        ("SELECT 1/0", StoreDataError),  # 22012
        ("INSERT INTO core_project_versions (id) VALUES ('x')", StoreDataError),  # 23502
        ("DELETE FROM core_project_missing", StoreUnavailable),  # 42P01
        ("UPDATE core_project_versions SET rev = rev || 'x'", StoreUnavailable),  # 42883：类型不符
    ):
        raw.statements = [(sql, [])]
        with pytest.raises(expected) as failure:
            raw.purge_project(T, P)
        assert str(failure.value.__cause__).startswith(_PREFIX)
    assert store.get_secret(T, P, "sec-1") is not None and store.list_versions(T, P) == []


def test_pg_store_refuses_nul_in_scope_parameters_before_connecting(pg_dsn: str) -> None:
    """行校验管列值；作用域参数里的 NUL 在建连之前也要挡住，否则查询报文会被截断。"""
    store = PgConfigStore(pg_dsn)
    for attempt in (
        lambda: store.get_secret("t-1\x00", P, "sec-1"),
        lambda: store.get_secret_kv(T, "p-1\x00", "skv-1"),
        lambda: store.get_changeset_pair(T, "p-1\x00", "ver-0", "ver-1"),
        lambda: store.get_change_digests(T, "p-1\x00", ["a" * 64]),
        lambda: store.get_change_doc(T, "p-1\x00", "ver-0", "ver-1", "zh"),
        lambda: store.list_repos(T, "p-1\x00"),
        lambda: store.delete_version(T, P, "ver-1\x00"),
        lambda: store.update_version(T, P, "ver-1", 0, "active\x00", {"note": "x"}),
        lambda: store.unlink_repo(T, P, "repo-1\x00", []),
    ):
        with pytest.raises(ValueError):
            attempt()
    assert _client_sessions(pg_dsn) == 0


def test_pg_store_reports_unavailable_instead_of_falling_back(postgres_test_dsn: str) -> None:
    parts = urlsplit(postgres_test_dsn)
    assert parts.password
    missing_db = urlunsplit((parts.scheme, parts.netloc, "/wharttest_missing_db", "", ""))
    wrong_password = urlunsplit(
        (
            parts.scheme,
            f"{parts.username}:wrong-password@{parts.hostname}:{parts.port}",
            parts.path,
            "",
            "",
        )
    )
    for dsn in (missing_db, wrong_password):
        store = PgConfigStore(dsn)
        with pytest.raises(StoreUnavailable):
            store.list_secrets(T, P)
        with pytest.raises(StoreUnavailable):
            store.insert_secret(secret_row())
        with pytest.raises(StoreUnavailable):
            store.count_secrets()
        with pytest.raises(StoreUnavailable):
            store.count_secret_kvs()
        with pytest.raises(StoreUnavailable):
            store.list_secret_kvs(T, P)


def test_every_pg_operation_closes_its_connection(pg_dsn: str) -> None:
    store = PgConfigStore(pg_dsn)
    for index in range(5):
        store.insert_secret(secret_row(id=f"sec-{index}", name=f"s-{index}"))
        store.insert_secret_kv(secret_kv_row(id=f"skv-{index}", name=f"s-{index}"))
        store.get_secret(T, P, f"sec-{index}")
        store.get_secret_kv(T, P, f"skv-{index}")
        store.update_secret(T, P, f"sec-{index}", {"description": "d"})
        store.update_secret_kv(T, P, f"skv-{index}", {"name": f"s{index}"})
        store.list_secrets(T, P)
        store.list_secret_kvs(T, P)
    with pytest.raises(UniqueConflict):
        store.insert_secret_kv(secret_kv_row(id="skv-x", name="S0"))  # 与 skv-0 同名：失败的写操作同样要关连接
    with pytest.raises(ValueError):
        store.update_secret_kv(T, P, "skv-1", {})
    store.delete_secret_kv(T, P, "skv-0")
    store.insert_repo(repo_row(secret_id="sec-0"))
    store.insert_version(version_row())
    store.put_changeset_pair(changeset_pair_row())
    store.get_changeset_pair(T, P, "ver-0", "ver-1")
    store.list_changeset_pairs(T, P)
    store.put_change_digest(digest_row())
    store.get_change_digests(T, P, ["a" * 64])
    store.list_change_digests(T, P)
    store.put_change_doc(doc_row())
    store.get_change_doc(T, P, "ver-0", "ver-1", "zh")
    store.list_change_docs(T, P)
    store.delete_version(T, P, "ver-1")
    with pytest.raises(UniqueConflict):
        store.insert_secret(secret_row())  # 与 sec-0 同名：失败的写操作同样要关连接
    store.insert_version(version_row())  # 主键复用
    store.unlink_repo(T, P, "repo-1", [{"version_id": "ver-1", "anchors_json": "[]"}])
    store.purge_project(T, P)
    store.count_secrets()
    store.count_secret_kvs()
    assert _client_sessions(pg_dsn) == 0
