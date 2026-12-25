"""Project-scoped private custom LLM models table (`core_project_models`).

Revision ID: 0014_project_models
Create Date: 2026-12-02

与 0001–0013 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_project_models` 由 `wharttest_services.project_config` 行存储直写，
凭据经 SecretBox AES-256-GCM 加密落库，不进 L1 pickle 快照。
"""

from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0014_project_models"
down_revision = "0013_llm_request_logs"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes core_project_models)."""
    return CORE_SCHEMA_DDL
