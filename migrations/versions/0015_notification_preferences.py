"""Personal notification preferences table (`core_notification_preferences`).

Revision ID: 0015_notification_preferences
Create Date: 2026-12-04

与 0001–0014 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_notification_preferences`（每成员一行的个人通知偏好，docs/NOTIFICATIONS.md §12.3）
由 `CoreNotificationService` 直写，不经过 L1 pickle 快照。
"""

from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0015_notification_preferences"
down_revision = "0014_project_models"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes core_notification_preferences)."""
    return CORE_SCHEMA_DDL
