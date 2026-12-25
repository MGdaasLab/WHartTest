"""Operation logs table for the Security menu (安全 · 操作日志).

Revision ID: 0002_operation_logs
Create Date: 2026-11-23

与 0001 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_operation_logs` 由 `CoreOperationLogService.record()` 逐条直插，
不经过 L1 pickle 快照。
"""
from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0002_operation_logs"
down_revision = "0001_initial_core_schema"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes core_operation_logs)."""
    return CORE_SCHEMA_DDL
