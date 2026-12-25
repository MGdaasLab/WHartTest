"""Version changeset table for the Project Config module (项目配置：版本变更集).

Revision ID: 0008_project_changesets
Create Date: 2026-11-29

与 0001–0007 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_project_changesets`（每个版本至多一行：相对上一版的提交 / 文件 / 参与人）
由 `wharttest_services.project_config` 的行存储直写，不经过 L1 pickle 快照。
"""
from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0008_project_changesets"
down_revision = "0007_repo_hooks"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes core_project_changesets)."""
    return CORE_SCHEMA_DDL
