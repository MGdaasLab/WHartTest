"""Project change docs tables for the Project Config module (项目配置：版本差异说明的周段摘要与文档).

Revision ID: 0011_project_change_docs
Create Date: 2026-12-01

与 0001–0010 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
两张表同一个节点：`core_project_change_digests`（周段摘要，按内容寻址，与「比哪两个版本」无关）
与 `core_project_change_docs`（差异说明的文档，一对「起始版本 → 目标版本」× 语言至多一行），
由 `wharttest_services.project_config` 的行存储直写，不经过 L1 pickle 快照。
"""
from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0011_project_change_docs"
down_revision = "0010_project_changeset_pairs"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes the two change-doc tables)."""
    return CORE_SCHEMA_DDL
