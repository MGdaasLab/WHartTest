"""Platform API Key table (平台 API Key：只存令牌哈希与范围).

Revision ID: 0006_api_keys
Create Date: 2026-11-29

与 0001–0005 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_api_keys` 由 `wharttest_services.apikey_store.ApiKeyStore` 直写，
不经过 L1 pickle 快照（identity 的 `_api_keys` 字典只是运行期索引）。
"""

from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0006_api_keys"
down_revision = "0005_project_overview"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes core_api_keys)."""
    return CORE_SCHEMA_DDL
