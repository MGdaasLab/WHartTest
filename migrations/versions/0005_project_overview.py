"""Project overview layout table for the Project Config module (项目配置：项目概览).

Revision ID: 0005_project_overview
Create Date: 2026-11-29

与 0001–0004 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_project_overview_layouts`（每个用户 × 项目一份概览卡片布局）由
`wharttest_services.project_config` 的行存储直写，不经过 L1 pickle 快照。
"""
from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0005_project_overview"
down_revision = "0004_project_config"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes core_project_overview_layouts)."""
    return CORE_SCHEMA_DDL
