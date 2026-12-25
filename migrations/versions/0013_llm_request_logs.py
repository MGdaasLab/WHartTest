"""LLM request telemetry logs table for the System -> Model Logs page (系统管理 · 模型请求).

Revision ID: 0013_llm_request_logs
Create Date: 2026-12-01

与 0001–0012 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_llm_request_logs` 由 `CoreLlmLogService.record()` 逐条直插，
不经过 L1 pickle 快照。
"""

from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0013_llm_request_logs"
down_revision = "0012_api_key_id_sequence"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes core_llm_request_logs)."""
    return CORE_SCHEMA_DDL
