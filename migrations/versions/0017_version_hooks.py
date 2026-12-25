"""Version webhook table for the Project Config module (项目配置：版本 Webhook 同步).

Revision ID: 0017_version_hooks
Create Date: 2026-12-07

与 0001–0016 相同的交付口径：真实建表发生在启动期 `_init_pg_schema` 执行
`CORE_SCHEMA_DDL`（`CREATE TABLE / INDEX IF NOT EXISTS` 幂等），本文件只是
迁移链上的对齐节点，直接复用同一份 DDL，不另存副本（避免两处 DDL 漂移）。
`core_project_version_hooks`（「版本 × 仓库」各至多一条 Webhook 令牌的哈希）由
`wharttest_services.project_config` 的行存储直写，不经过 L1 pickle 快照。
它取代了 0007_repo_hooks 建过的仓库级旧表 `core_project_repo_hooks`：
该表留在存量库里不删、不参与功能读写（迁移链 forward-only，没有 DROP 通道），
启动期只读探测一次、行数非零时打一条迁移提醒；存量仓库 Webhook 的地址随之失效，
要到版本详情里重新开启。
"""

from __future__ import annotations

from wharttest_services.persistence import CORE_SCHEMA_DDL

revision = "0017_version_hooks"
down_revision = "0016_notification_policies"


def upgrade_sql() -> str:
    """Return forward-only DDL for the core schema (includes core_project_version_hooks)."""
    return CORE_SCHEMA_DDL
