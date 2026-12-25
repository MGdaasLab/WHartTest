"""Project database credentials table (`core_project_secret_dbs`).

Revision ID: 0020_project_secret_dbs
Create Date: 2026-12-18

与 0001–0019 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行 `CORE_SCHEMA_DDL`
（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是迁移链上的对齐节点，直接复用同一份
DDL，不另存副本（避免两处 DDL 漂移）。

数据库凭据（用户名 + 密码）只以 AES-256-GCM 密文密码列落库，值只写不读；项目环境
database_json 的 secretId 可直接引用它（旧键值对引用继续兼容）。
"""

from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0020_project_secret_dbs"
down_revision = "0019_model_pool"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes the project database credentials table)."""
    return CORE_SCHEMA_DDL
