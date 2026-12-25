"""Notification tables for the Services menu (服务 · 通知管理).

Revision ID: 0003_notifications
Create Date: 2026-11-24

与 0001 / 0002 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_notification_channels` / `core_notification_rules` / `core_notification_deliveries`
由 `CoreNotificationService` 直写，不经过 L1 pickle 快照。
"""
from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0003_notifications"
down_revision = "0002_operation_logs"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes core_notification_*)."""
    return CORE_SCHEMA_DDL
