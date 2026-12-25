"""Platform notification policies table (`core_notification_policies`).

Revision ID: 0016_notification_policies
Create Date: 2026-12-04

与 0001–0015 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_notification_policies`（按事件关闭平台内置默认流转的策略行，docs/NOTIFICATIONS.md §15）
由 `CoreNotificationService` 直写，不经过 L1 pickle 快照。
"""

from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0016_notification_policies"
down_revision = "0015_notification_preferences"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes core_notification_policies)."""
    return CORE_SCHEMA_DDL
