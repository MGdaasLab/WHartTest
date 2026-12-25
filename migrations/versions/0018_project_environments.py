"""Project environments (项目配置：全局环境与环境条目).

Revision ID: 0018_project_environments
Create Date: 2026-12-08

与 0001–0017 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是迁移链上的
对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。

`core_project_environment_globals`（每项目至多一行全局变量 / 请求头）与
`core_project_environments`（环境 URL / 变量 / 请求头 / 函数 / 数据库密钥引用）由
`wharttest_services.project_config` 的行存储直写，不经过 L1 pickle 快照；数据库账号密码
只以键值对密钥 ID + 键名出现，运行时由服务层解出。
"""

from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0018_project_environments"
down_revision = "0017_version_hooks"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes project environment tables)."""
    return CORE_SCHEMA_DDL
