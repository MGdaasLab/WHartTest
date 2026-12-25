"""Platform model pool tables (`core_ai_providers` / `core_ai_models` + migration markers).

Revision ID: 0019_model_pool
Create Date: 2026-12-08

与 0001–0018 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是迁移链上的
对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。

四张表（docs/PROPOSAL-model-providers.md §3）：服务商、模型、存量迁移标记、迁移前整包备份。
服务商密钥与自定义请求头只存 SecretBox AES-256-GCM 密文（AAD = `model-provider:<id>`）；
模型池是平台级数据，不带 `tenant_id`，也不进 L1 pickle 快照。

旧快照 ai_gateway._models 的存量迁移由 wharttest_services.model_pool 在启动期完成
（先备份并回读校验，再把服务商、模型、完成标记放进一个事务；可重复执行）；
本文件只是迁移链上的对齐节点，不承担数据搬迁。
"""

from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0019_model_pool"
down_revision = "0018_project_environments"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes the model pool tables)."""
    return CORE_SCHEMA_DDL
