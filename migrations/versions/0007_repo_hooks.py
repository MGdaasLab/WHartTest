"""Repository webhook table for the Project Config module (项目配置：代码仓库 Webhook 同步).

Revision ID: 0007_repo_hooks
Create Date: 2026-11-29

与 0001–0006 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
本节点历史上建过仓库级的 Webhook 表 `core_project_repo_hooks`；该能力已由
0017_version_hooks 取代（Webhook 挪到「版本 × 仓库」），旧表随本文件的说明一并
退役：迁移链 forward-only、存量库里的旧表不删也不参与功能读写（启动期只读探测一次、
行数非零时打迁移提醒），`CORE_SCHEMA_DDL` 里已不再包含它。
"""
from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0007_repo_hooks"
down_revision = "0006_api_keys"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (the retired repo-level hook table is gone from it)."""
    return CORE_SCHEMA_DDL
