"""Project overview cards table (`core_project_overview_cards`).

Revision ID: 0021_project_overview_cards
Create Date: 2026-12-21

与 0001–0020 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行 `CORE_SCHEMA_DDL`
（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是迁移链上的对齐节点，直接复用同一份
DDL，不另存副本（避免两处 DDL 漂移）。

项目概览的卡片集合（项目级、全员共享一张）：图表卡的定义清单按项目落一行，rev 是乐观锁
版本号；个人摆放（位置 / 尺寸 / 隐藏）仍在 `core_project_overview_layouts` 按用户一行。
"""

from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0021_project_overview_cards"
down_revision = "0020_project_secret_dbs"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes the project overview cards table)."""
    return CORE_SCHEMA_DDL
