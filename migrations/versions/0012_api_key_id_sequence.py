"""API Key id sequence (平台 API Key：密钥 id `ak-NNN` 的序号 SEQUENCE).

Revision ID: 0012_api_key_id_sequence
Create Date: 2026-12-01

与 0001–0011 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX / SEQUENCE IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_api_keys_id_seq` 由 `wharttest_services.apikey_store.ApiKeyStore` 使用：
撤销即删行，序号不能再按表里现存的最大 id 回退（重启后会把已撤销密钥的 id 发给新密钥），
改由 SEQUENCE 只增不减地发放，首次使用时只向上对齐到表里已有的最大编号。
"""

from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0012_api_key_id_sequence"
down_revision = "0011_project_change_docs"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes the API Key id sequence)."""
    return CORE_SCHEMA_DDL
