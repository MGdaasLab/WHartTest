"""Key-value secrets table for the Project Config module (项目配置：键值对类密文).

Revision ID: 0009_secret_kvs
Create Date: 2026-11-30

与 0001–0008 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_project_secret_kvs`（一个名称 + 若干「键 / 值」条目，条目整体加密存一列）
由 `wharttest_services.project_config` 的行存储直写，不经过 L1 pickle 快照。
"""
from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0009_secret_kvs"
down_revision = "0008_project_changesets"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes core_project_secret_kvs)."""
    return CORE_SCHEMA_DDL
