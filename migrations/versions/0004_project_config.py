"""Project config tables for the Project Config modules (项目配置：版本控制 / 代码仓库 / 凭据配置).

Revision ID: 0004_project_config
Create Date: 2026-11-26

与 0001–0003 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_project_secrets` / `core_project_repos` / `core_project_versions` 由
`wharttest_services.project_config` 的行存储直写，不经过 L1 pickle 快照。
"""
from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0004_project_config"
down_revision = "0003_notifications"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes core_project_*)."""
    return CORE_SCHEMA_DDL
