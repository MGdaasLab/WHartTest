from __future__ import annotations

import json
import logging
import os
import pickle
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from wharttest_contracts import DEFAULT_ADMIN_DISPLAY_NAME, ServiceError

from .ai_gateway import filter_module_routing_state, upgrade_legacy_model_records
from .pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.persistence")

# 产品默认口径：没有任何显式配置时连接本机 PostgreSQL 16（与 docker-compose.yml /
# AGENTS.md 的本地开发口径一致）。绝不因为连不上就静默退回内存。
DEFAULT_POSTGRES_DSN = "postgresql://wharttest:wharttest@127.0.0.1:5432/wharttest"
MEMORY_SENTINEL = ":memory:"
MEMORY_ONLY_ENV = "WHARTTEST_MEMORY_ONLY"
DATABASE_URL_ENV = "DATABASE_URL"
_PG_SCHEMES = ("postgresql://", "postgresql+psycopg://", "postgres://")
_TRUTHY = frozenset({"1", "true", "yes", "on"})

CORE_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS core_tenants (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS core_projects (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    key TEXT NOT NULL,
    name TEXT NOT NULL,
    lead TEXT NOT NULL,
    status TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
-- 存量库：created_at 是后加的列（项目创建时间，t-1319）。历史行的真实创建时间不可考，
-- 统一回填各行的 updated_at（语义上「至少有值可排序」）；新项目由服务层创建路径写入真实时刻。
ALTER TABLE core_projects ADD COLUMN IF NOT EXISTS created_at TEXT NOT NULL DEFAULT '';
UPDATE core_projects SET created_at = updated_at WHERE created_at = '';

CREATE TABLE IF NOT EXISTS core_users (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    email TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS core_operation_logs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    actor_name TEXT NOT NULL DEFAULT '',
    module TEXT NOT NULL DEFAULT 'platform',
    action TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'success',
    status_code INTEGER,
    ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    trace_id TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_core_operation_logs_created_at ON core_operation_logs (created_at);
CREATE INDEX IF NOT EXISTS idx_core_operation_logs_tenant_created ON core_operation_logs (tenant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_core_operation_logs_actor ON core_operation_logs (actor);
CREATE INDEX IF NOT EXISTS idx_core_operation_logs_module ON core_operation_logs (module);

-- 大模型请求明细日志（系统管理 · 模型请求，llmlog.read）：逐次记录 AgentScope 发出的每次 LLM HTTP 请求
-- 的模型、推理强度、端点、调用来源、Token 构成（未缓存输入 / 输出 / 缓存命中 / 缓存写入）、首字延迟与输出 TPS。
-- 由 CoreLlmLogService 直写，不进入 L1 pickle 快照。
CREATE TABLE IF NOT EXISTS core_llm_request_logs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    model_name TEXT NOT NULL DEFAULT '',
    model_id TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    reasoning_level TEXT NOT NULL DEFAULT '',
    endpoint TEXT NOT NULL DEFAULT '',
    stream INTEGER NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'llm_chat',
    actor TEXT NOT NULL DEFAULT '',
    actor_name TEXT NOT NULL DEFAULT '',
    project_id TEXT NOT NULL DEFAULT '',
    project_name TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    reply_id TEXT NOT NULL DEFAULT '',
    agent_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    finish_reason TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    uncached_input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    ttft_ms INTEGER,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    output_tps DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_llm_req_logs_tenant_ts
    ON core_llm_request_logs (tenant_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_llm_req_logs_tenant_model
    ON core_llm_request_logs (tenant_id, model_name, ts DESC);
CREATE INDEX IF NOT EXISTS idx_llm_req_logs_tenant_source
    ON core_llm_request_logs (tenant_id, source, ts DESC);
CREATE INDEX IF NOT EXISTS idx_llm_req_logs_tenant_project
    ON core_llm_request_logs (tenant_id, project_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_llm_req_logs_tenant_session
    ON core_llm_request_logs (tenant_id, session_id, ts DESC);

CREATE TABLE IF NOT EXISTS core_notification_channels (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    builtin INTEGER NOT NULL DEFAULT 0,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS core_notification_rules (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    spec_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS core_notification_deliveries (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL DEFAULT '',
    rule_id TEXT NOT NULL DEFAULT '',
    rule_name TEXT NOT NULL DEFAULT '',
    event TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'info',
    channel_id TEXT NOT NULL,
    channel_kind TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    read_at TEXT NOT NULL DEFAULT '',
    repeat_count INTEGER NOT NULL DEFAULT 1,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    latency_ms INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    sent_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_core_notification_deliveries_inbox
    ON core_notification_deliveries (tenant_id, user_id, channel_kind, created_at);
CREATE INDEX IF NOT EXISTS idx_core_notification_deliveries_queue
    ON core_notification_deliveries (status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_core_notification_deliveries_log
    ON core_notification_deliveries (tenant_id, created_at);

CREATE TABLE IF NOT EXISTS core_notification_preferences (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    prefs_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_notification_preferences_user
    ON core_notification_preferences (tenant_id, user_id);

CREATE TABLE IF NOT EXISTS core_notification_policies (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_notification_policies_event
    ON core_notification_policies (tenant_id, event_key);

CREATE TABLE IF NOT EXISTS core_execution_nodes (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    credential_hash TEXT NOT NULL,
    os_name TEXT NOT NULL DEFAULT 'posix',
    goos TEXT NOT NULL DEFAULT '',
    distro TEXT NOT NULL DEFAULT '',
    arch TEXT NOT NULL DEFAULT '',
    shells_json TEXT NOT NULL DEFAULT '[]',
    workdir TEXT NOT NULL DEFAULT '',
    allowed_roots_json TEXT NOT NULL DEFAULT '[]',
    read_only INTEGER NOT NULL DEFAULT 0,
    capabilities_json TEXT NOT NULL DEFAULT '["shell","fs"]',
    scope TEXT NOT NULL DEFAULT 'public',
    owner_user_id TEXT NOT NULL DEFAULT '',
    env_report_json TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
-- 存量库：scope / owner_user_id 是后加的列（执行节点公共 / 私有），旧行按 public 处理，不迁移数据。
ALTER TABLE core_execution_nodes ADD COLUMN IF NOT EXISTS scope TEXT NOT NULL DEFAULT 'public';
ALTER TABLE core_execution_nodes ADD COLUMN IF NOT EXISTS owner_user_id TEXT NOT NULL DEFAULT '';
-- 存量库：env_report_json 是后加的列（节点环境探测快照），空串 = 尚未上报过，不迁移数据。
ALTER TABLE core_execution_nodes ADD COLUMN IF NOT EXISTS env_report_json TEXT NOT NULL DEFAULT '';
-- 存量库：goos 是后加的列（runtime.GOOS，环境初始化包的 os 精确匹配）；旧行空串按 osName 推导。
ALTER TABLE core_execution_nodes ADD COLUMN IF NOT EXISTS goos TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_core_execution_nodes_tenant
    ON core_execution_nodes (tenant_id, updated_at);

-- 节点环境初始化包库（离线派发切片一）：文件在 WHARTTEST_STORAGE_DIR/node-env-packages/，
-- 这里只登记 os + arch + component + version 维度的元数据与校验和；全局基础设施，不按项目分。
CREATE TABLE IF NOT EXISTS core_node_env_artifacts (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 't-1',
    component TEXT NOT NULL,
    os_name TEXT NOT NULL,
    arch TEXT NOT NULL,
    version TEXT NOT NULL,
    filename TEXT NOT NULL,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_core_node_env_artifacts_target
    ON core_node_env_artifacts (component, os_name, arch);

CREATE TABLE IF NOT EXISTS core_api_keys (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    name TEXT NOT NULL,
    token_prefix TEXT NOT NULL DEFAULT '',
    key_hash TEXT NOT NULL,
    scopes_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_used_at TEXT,
    status TEXT NOT NULL DEFAULT 'active'
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_core_api_keys_hash ON core_api_keys (key_hash);
CREATE INDEX IF NOT EXISTS idx_core_api_keys_owner ON core_api_keys (tenant_id, created_by, status);
-- 密钥 id（ak-NNN）的序号。撤销即删行：序号不能按表里现存的最大 id 回退（重启后会把已撤销密钥的 id 发给新密钥），
-- 由 SEQUENCE 只增不减地发放；首次使用时只向上对齐到表里已有的最大编号（旧快照导入、升级前发的行）。
CREATE SEQUENCE IF NOT EXISTS core_api_keys_id_seq;

CREATE TABLE IF NOT EXISTS core_project_secrets (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    secret_enc TEXT NOT NULL,
    expires_on TEXT,
    created_by TEXT NOT NULL,
    created_by_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_by_name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    -- core_project_repos 的复合外键引用这三列（密钥只在它自己的租户 + 项目内可被引用）
    CONSTRAINT uq_project_secrets_scope UNIQUE (tenant_id, project_id, id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_secrets_name
    ON core_project_secrets (tenant_id, project_id, lower(name));

-- 键值对类密文（数据库账号密码等）：条目整体是一个 JSON，加密后存 items_cipher 一列；不绑定仓库地址、不被仓库引用
-- （不建外键）。名称与令牌表合在一起唯一由服务层在互斥区内判定，数据库管不了跨表。
CREATE TABLE IF NOT EXISTS core_project_secret_kvs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    items_cipher TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_by_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_by_name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    rev INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_secret_kvs_name
    ON core_project_secret_kvs (tenant_id, project_id, lower(name));

-- 数据库登录凭据：用户名明文、密码只以密文 password_enc 落库（只写不读）；供项目环境 database_json 的
-- secretId 直接引用（usernameKey / passwordKey 只是旧键值对引用的兼容字段）。名称与令牌、键值对合在一起
-- 由服务层在互斥区内判定唯一，数据库管不了跨表。
CREATE TABLE IF NOT EXISTS core_project_secret_dbs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    username TEXT NOT NULL,
    password_enc TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_by_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_by_name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    rev INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_secret_dbs_name
    ON core_project_secret_dbs (tenant_id, project_id, lower(name));

CREATE TABLE IF NOT EXISTS core_project_repos (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    url TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    default_branch TEXT NOT NULL,
    secret_id TEXT,
    head_sha TEXT,
    sync_status TEXT NOT NULL DEFAULT 'ok',
    sync_error_json TEXT NOT NULL DEFAULT '',
    synced_at TEXT,
    rev INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    created_by_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_by_name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    -- 复合外键：仓库只能引用同一租户、同一项目内的密钥（只按 id 约束会放过跨项目 / 跨租户的 secret_id）
    CONSTRAINT fk_project_repos_secret FOREIGN KEY (tenant_id, project_id, secret_id)
        REFERENCES core_project_secrets (tenant_id, project_id, id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS ix_project_repos_project ON core_project_repos (tenant_id, project_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_repos_url
    ON core_project_repos (tenant_id, project_id, url);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_repos_name
    ON core_project_repos (tenant_id, project_id, lower(name));

CREATE TABLE IF NOT EXISTS core_project_versions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    anchors_json TEXT NOT NULL DEFAULT '[]',
    rev INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    created_by_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    locked_at TEXT,
    locked_by_name TEXT NOT NULL DEFAULT '',
    released_at TEXT,
    archived_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_project_versions_project ON core_project_versions (tenant_id, project_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_versions_name
    ON core_project_versions (tenant_id, project_id, lower(name));

CREATE TABLE IF NOT EXISTS core_project_overview_layouts (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    layout_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_overview_layouts_user
    ON core_project_overview_layouts (tenant_id, project_id, user_id);

-- 项目概览的卡片集合（项目级、全员共享一张）：底座两卡恒在、不落此表，cards_json 是图表卡的定义清单
-- （id / 指标 / 类型 / 样式）。(tenant_id, project_id) 至多一行；rev 是乐观锁版本号——GET 回给前端，
-- PUT 必须带上此刻读到的值，被别人改过即 409 cards_version_conflict（卡片集合是共享文档，最后写入胜会互相吞掉改动）。
CREATE TABLE IF NOT EXISTS core_project_overview_cards (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    cards_json TEXT NOT NULL,
    rev INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_overview_cards_project
    ON core_project_overview_cards (tenant_id, project_id);

-- 版本的 Webhook 主动同步（「版本 × 仓库」各一条）：id 是随机 32 位十六进制，同时就是公开入口地址里的标识；
-- 令牌只存 SHA-256（随机 256 位，无需慢哈希）。不对版本表 / 仓库表建外键：删除版本由 delete_version、
-- 解除关联由 unlink_repo 在同一次 execute() 里删掉。仓库级的旧表 core_project_repo_hooks 已由本表取代
-- （迁移节点 0017_version_hooks）；存量库里的旧表不删、不参与功能读写（迁移链 forward-only，没有 DROP 通道），
-- 启动期只读探测一次、行数非零时打一条迁移提醒（WHTEST-1086）。
CREATE TABLE IF NOT EXISTS core_project_version_hooks (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    repo_id TEXT NOT NULL,
    secret_hash TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_received_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_version_hooks_row
    ON core_project_version_hooks (tenant_id, project_id, version_id, repo_id);

-- 版本变更集：相对上一版（baseline_version_id）的提交 / 文件 / 参与人，一个版本至多一行（put_changeset 按
-- (tenant_id, project_id, version_id) upsert）。它只是取数结果的缓存：commits / files / contributors / failed /
-- without_baseline 都是 wire 形状的 JSON 字符串；extra_json 恒为 '{}'，留给插件补充（本片不写不读）。
-- 不对 core_project_versions 建外键：删版本时由 delete_version 同一次 execute() 删掉。
CREATE TABLE IF NOT EXISTS core_project_changesets (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    baseline_version_id TEXT,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    commits_json TEXT NOT NULL DEFAULT '[]',
    files_json TEXT NOT NULL DEFAULT '[]',
    contributors_json TEXT NOT NULL DEFAULT '[]',
    failed_json TEXT NOT NULL DEFAULT '[]',
    without_baseline_json TEXT NOT NULL DEFAULT '[]',
    truncated INTEGER NOT NULL DEFAULT 0,
    extra_json TEXT NOT NULL DEFAULT '{}',
    computed_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_changesets_version
    ON core_project_changesets (tenant_id, project_id, version_id);

-- 版本对比详情（显式起始版本 → 目标版本）的取数结果缓存：列同 core_project_changesets，baseline_version_id 换成
-- base_version_id（起始版本由调用方给定，不可空），多一列 reversed_json（按反向范围取到数的那几对，同样是 wire 形状）。
-- 一对版本至多一行（put_changeset_pair 按 (tenant_id, project_id, base_version_id, version_id) upsert）；
-- extra_json 恒为 '{}'。
-- 不对 core_project_versions 建外键：删版本时由 delete_version 同一次 execute() 删掉以它为起始版本或目标版本的行。
CREATE TABLE IF NOT EXISTS core_project_changeset_pairs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    base_version_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    commits_json TEXT NOT NULL DEFAULT '[]',
    files_json TEXT NOT NULL DEFAULT '[]',
    contributors_json TEXT NOT NULL DEFAULT '[]',
    failed_json TEXT NOT NULL DEFAULT '[]',
    without_baseline_json TEXT NOT NULL DEFAULT '[]',
    reversed_json TEXT NOT NULL DEFAULT '[]',
    truncated INTEGER NOT NULL DEFAULT 0,
    extra_json TEXT NOT NULL DEFAULT '{}',
    computed_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_changeset_pairs_pair
    ON core_project_changeset_pairs (tenant_id, project_id, base_version_id, version_id);

-- 版本差异说明的周段摘要（「仓库 × ISO 周」一段的功能点清单，由模型生成）：按内容寻址——cache_key 是
-- (仓库地址, 周, 段内提交 sha 列表, 模型, 提示词版本) 的哈希，与「比哪两个版本」无关，所以没有版本列；
-- 一个项目内每个 cache_key 至多一行（put_change_digest 按 (tenant_id, project_id, cache_key) upsert）。
-- 只在删项目时随 purge_project 清；不引用任何表；extra_json 恒为 '{}'。
CREATE TABLE IF NOT EXISTS core_project_change_digests (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    repo_url TEXT NOT NULL,
    week TEXT NOT NULL,
    commits_count INTEGER NOT NULL,
    digest_json TEXT NOT NULL,
    model_id TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    tokens_json TEXT NOT NULL DEFAULT '{}',
    extra_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_change_digests_key
    ON core_project_change_digests (tenant_id, project_id, cache_key);

-- 版本差异说明的文档：一对「起始版本 → 目标版本」× 语言至多一行（put_change_doc 按
-- (tenant_id, project_id, base_version_id, version_id, lang) upsert，重新生成整行换掉）。fingerprint 是这份文档
-- 全部输入的哈希（输入变了即过期），basis_json 是响应里 basis 的形状；extra_json 恒为 '{}'。
-- 不对 core_project_versions 建外键：删版本时由 delete_version 同一次 execute() 删掉以它为起始版本或目标版本的行。
CREATE TABLE IF NOT EXISTS core_project_change_docs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    base_version_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    lang TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    content TEXT NOT NULL,
    model_id TEXT NOT NULL,
    model_name TEXT NOT NULL,
    basis_json TEXT NOT NULL,
    tokens_json TEXT NOT NULL DEFAULT '{}',
    generated_by TEXT NOT NULL,
    generated_by_name TEXT NOT NULL DEFAULT '',
    generated_at TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_change_docs_doc
    ON core_project_change_docs (tenant_id, project_id, base_version_id, version_id, lang);

-- 项目私有自定义大模型：严格归属 (tenant_id, project_id)，不进入全局模型池与 L1 pickle 快照。
-- 敏感凭据（apiKey、customHeaders）经 SecretBox AES-256-GCM 加密后整体存 credentials_enc，
-- 非敏感参数存 config_json；同项目内名称不分大小写唯一；删项目时随 purge_project 原子清空。
CREATE TABLE IF NOT EXISTS core_project_models (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    model_type TEXT NOT NULL DEFAULT 'chat',
    enabled INTEGER NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL DEFAULT '{}',
    credentials_enc TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_by_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_by_name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    rev INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_project_models_project
    ON core_project_models (tenant_id, project_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_models_name
    ON core_project_models (tenant_id, project_id, lower(name));

-- 项目环境（项目配置的一级菜单）：全局变量 / 请求头按项目至多一行，环境各自保存 URL、变量、请求头、
-- 函数与数据库配置。数据库账号密码不落这张表：database_json 只存凭据 ID（core_project_secret_dbs，
-- 旧数据可为键值对密钥 core_project_secret_kvs 的 ID 与取值的键名），运行时由服务层解出。删项目时随 purge_project 原子清空。
CREATE TABLE IF NOT EXISTS core_project_environment_globals (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    variables_json TEXT NOT NULL DEFAULT '[]',
    headers_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL,
    created_by_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_by_name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    CONSTRAINT uq_project_environment_globals_scope UNIQUE (tenant_id, project_id)
);

CREATE TABLE IF NOT EXISTS core_project_environments (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL DEFAULT '',
    is_default INTEGER NOT NULL DEFAULT 0,
    variables_json TEXT NOT NULL DEFAULT '[]',
    headers_json TEXT NOT NULL DEFAULT '[]',
    functions_json TEXT NOT NULL DEFAULT '[]',
    database_json TEXT NOT NULL DEFAULT '{}',
    test_accounts_json TEXT NOT NULL DEFAULT '[]',
    insecure_skip_verify INTEGER NOT NULL DEFAULT 0,
    rev INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    created_by_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_by_name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_project_environments_project
    ON core_project_environments (tenant_id, project_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_project_environments_name
    ON core_project_environments (tenant_id, project_id, lower(name));
-- 存量库：test_accounts_json 是后加的列（环境的测试账号，账号 / 密码 / 角色），旧行按空清单处理，不迁移数据。
ALTER TABLE core_project_environments ADD COLUMN IF NOT EXISTS test_accounts_json TEXT NOT NULL DEFAULT '[]';
-- 存量库：insecure_skip_verify 是后加的列（跳过 TLS 证书校验，接口测试随环境统一管理），旧行按不跳过处理。
ALTER TABLE core_project_environments ADD COLUMN IF NOT EXISTS insecure_skip_verify INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS plugin_migration_ledger (
    plugin_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    checksum TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    applied_by TEXT NOT NULL,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    PRIMARY KEY (plugin_id, revision)
);

CREATE TABLE IF NOT EXISTS plugin_kv_store (
    tenant_id TEXT NOT NULL,
    plugin_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    value_bytes INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, plugin_id, namespace, key)
);
CREATE INDEX IF NOT EXISTS idx_plugin_kv_store_plugin
    ON plugin_kv_store (tenant_id, plugin_id, updated_at);

CREATE TABLE IF NOT EXISTS plugin_runtime_env_config (
    id TEXT PRIMARY KEY,
    index_url TEXT NOT NULL DEFAULT '',
    extra_index_url TEXT NOT NULL DEFAULT '',
    custom_packages_json TEXT NOT NULL DEFAULT '[]',
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plugin_runtime_env_jobs (
    id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    packages_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending',
    output_log TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_plugin_runtime_env_jobs_created
    ON plugin_runtime_env_jobs (created_at);

CREATE TABLE IF NOT EXISTS plugin_builder_drafts (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    plugin_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    version TEXT NOT NULL DEFAULT '0.1.0',
    tier TEXT NOT NULL DEFAULT 'T2',
    status TEXT NOT NULL DEFAULT 'draft',
    validation_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plugin_builder_drafts_owner
    ON plugin_builder_drafts (tenant_id, owner_user_id, updated_at);

CREATE TABLE IF NOT EXISTS plugin_nav_placements (
    tenant_id TEXT NOT NULL,
    plugin_id TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'platform',
    mode TEXT NOT NULL DEFAULT 'group',
    group_key TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    icon TEXT NOT NULL DEFAULT '',
    sort_order INTEGER,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, plugin_id)
);
CREATE INDEX IF NOT EXISTS idx_plugin_nav_placements_tenant
    ON plugin_nav_placements (tenant_id, updated_at);

-- 平台 MCP 服务器 OAuth 2.1（动态客户端注册、PKCE 授权码与用户授权列表，直写 PG 不进 L1 快照）。
-- 授权码、访问令牌与刷新令牌一律只存 SHA-256 哈希，不存明文。
CREATE TABLE IF NOT EXISTS core_mcp_oauth_clients (
    client_id TEXT PRIMARY KEY,
    client_name TEXT NOT NULL,
    redirect_uris_json TEXT NOT NULL,
    grant_types_json TEXT NOT NULL,
    token_endpoint_auth_method TEXT NOT NULL DEFAULT 'none',
    client_secret_hash TEXT NOT NULL DEFAULT '',
    client_uri TEXT NOT NULL DEFAULT '',
    software_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS core_mcp_oauth_codes (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    user_name TEXT NOT NULL DEFAULT '',
    user_email TEXT NOT NULL DEFAULT '',
    redirect_uri TEXT NOT NULL,
    scope TEXT NOT NULL,
    allowed_tools_json TEXT NOT NULL DEFAULT '[]',
    resource TEXT NOT NULL DEFAULT '',
    code_challenge TEXT NOT NULL,
    code_challenge_method TEXT NOT NULL DEFAULT 'S256',
    grant_ttl_days INTEGER NOT NULL DEFAULT 30,
    grant_id TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL,
    used_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mcp_oauth_codes_expires
    ON core_mcp_oauth_codes (expires_at);

CREATE TABLE IF NOT EXISTS core_mcp_oauth_grants (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    client_name TEXT NOT NULL,
    user_id TEXT NOT NULL,
    user_name TEXT NOT NULL DEFAULT '',
    user_email TEXT NOT NULL DEFAULT '',
    auth_type TEXT NOT NULL DEFAULT 'oauth',
    scope TEXT NOT NULL DEFAULT 'mcp:tools',
    allowed_tools_json TEXT NOT NULL DEFAULT '[]',
    resource TEXT NOT NULL DEFAULT '',
    access_token_hash TEXT NOT NULL DEFAULT '',
    access_token_prefix TEXT NOT NULL DEFAULT '',
    access_expires_at TEXT NOT NULL DEFAULT '',
    refresh_token_hash TEXT NOT NULL DEFAULT '',
    previous_refresh_token_hash TEXT NOT NULL DEFAULT '',
    refresh_expires_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL DEFAULT '',
    revoked_at TEXT NOT NULL DEFAULT '',
    revoked_by TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    client_ip TEXT NOT NULL DEFAULT ''
);
-- 存量库：`previous_refresh_token_hash` 是后加的列（WHTEST-810 旧 refresh_token 重用检测），
-- `CREATE TABLE IF NOT EXISTS` 不会给已有表补列，必须单独幂等追加。
ALTER TABLE core_mcp_oauth_grants
    ADD COLUMN IF NOT EXISTS previous_refresh_token_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE core_mcp_oauth_codes
    ADD COLUMN IF NOT EXISTS allowed_tools_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE core_mcp_oauth_grants
    ADD COLUMN IF NOT EXISTS allowed_tools_json TEXT NOT NULL DEFAULT '[]';
CREATE INDEX IF NOT EXISTS idx_mcp_oauth_grants_access_hash
    ON core_mcp_oauth_grants (access_token_hash);
CREATE INDEX IF NOT EXISTS idx_mcp_oauth_grants_refresh_hash
    ON core_mcp_oauth_grants (refresh_token_hash);
CREATE INDEX IF NOT EXISTS idx_mcp_oauth_grants_prev_refresh_hash
    ON core_mcp_oauth_grants (previous_refresh_token_hash);
CREATE INDEX IF NOT EXISTS idx_mcp_oauth_grants_user
    ON core_mcp_oauth_grants (tenant_id, user_id, created_at DESC);

-- 外部 MCP 会话级工作区绑定（与 Web UI 的 identity.current_project_id 彻底解耦）：
-- 由 CoreMcpWorkspaceService 直写，不进入 L1 pickle 快照；session_key 为 Mcp-Session-Id
-- （客户端未携带时为空串，仍独立于 Web UI 当前项目指针）。
CREATE TABLE IF NOT EXISTS core_mcp_session_projects (
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    session_key TEXT NOT NULL,
    project_id TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, user_id, session_key)
);
CREATE INDEX IF NOT EXISTS idx_mcp_session_projects_updated
    ON core_mcp_session_projects (updated_at);

-- Agent 长期记忆（主会话 / 跨会话沉淀）：严格按 (tenant_id, scope_type='user', scope_id=用户) 隔离，
-- 每个用户只能读写本人的记忆；历史「项目共享记忆」已下线（WHTEST-943，scope_type='project' 行由启动期清理）。
-- 由 CoreAgentMemoryService 直写，不进入 L1 pickle 快照。
CREATE TABLE IF NOT EXISTS core_agent_memories (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    scope_type TEXT NOT NULL DEFAULT 'user',
    scope_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    mem_type TEXT NOT NULL DEFAULT 'user',
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    pinned INTEGER NOT NULL DEFAULT 0,
    recalls INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_core_agent_memories_file
    ON core_agent_memories (tenant_id, scope_type, scope_id, lower(filename));
CREATE INDEX IF NOT EXISTS ix_core_agent_memories_scope_updated
    ON core_agent_memories (tenant_id, scope_type, scope_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS core_agent_memory_prefs (
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    auto_memory INTEGER NOT NULL DEFAULT 1,
    main_prompt_name TEXT NOT NULL DEFAULT '',
    main_prompt_desc TEXT NOT NULL DEFAULT '',
    main_prompt_content TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, user_id)
);
ALTER TABLE core_agent_memory_prefs ADD COLUMN IF NOT EXISTS main_prompt_name TEXT NOT NULL DEFAULT '';
ALTER TABLE core_agent_memory_prefs ADD COLUMN IF NOT EXISTS main_prompt_desc TEXT NOT NULL DEFAULT '';
ALTER TABLE core_agent_memory_prefs ADD COLUMN IF NOT EXISTS main_prompt_content TEXT NOT NULL DEFAULT '';

-- Agent 主动唤醒规则与执行历史：直写 PG 规范化表，不进入 L1 pickle 快照。
CREATE TABLE IF NOT EXISTS core_agent_wakeups (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    trigger_type TEXT NOT NULL,
    cron_expr TEXT NOT NULL DEFAULT '',
    timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    prompt TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    cooldown_seconds INTEGER NOT NULL DEFAULT 300,
    quiet_start TEXT NOT NULL DEFAULT '',
    quiet_end TEXT NOT NULL DEFAULT '',
    deliver_to_main INTEGER NOT NULL DEFAULT 1,
    execution_mode TEXT NOT NULL DEFAULT 'readonly',
    allowed_exec_tools TEXT NOT NULL DEFAULT '[]',
    target_environment_id TEXT NOT NULL DEFAULT '',
    target_node_id TEXT NOT NULL DEFAULT '',
    next_run_at TEXT,
    last_run_at TEXT,
    last_status TEXT NOT NULL DEFAULT '',
    last_summary TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
ALTER TABLE core_agent_wakeups ADD COLUMN IF NOT EXISTS execution_mode TEXT NOT NULL DEFAULT 'readonly';
ALTER TABLE core_agent_wakeups ADD COLUMN IF NOT EXISTS allowed_exec_tools TEXT NOT NULL DEFAULT '[]';
ALTER TABLE core_agent_wakeups ADD COLUMN IF NOT EXISTS target_environment_id TEXT NOT NULL DEFAULT '';
ALTER TABLE core_agent_wakeups ADD COLUMN IF NOT EXISTS target_node_id TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS ix_core_agent_wakeups_owner
    ON core_agent_wakeups (tenant_id, user_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS ix_core_agent_wakeups_due
    ON core_agent_wakeups (enabled, trigger_type, next_run_at);
CREATE INDEX IF NOT EXISTS ix_core_agent_wakeups_event
    ON core_agent_wakeups (tenant_id, project_id, trigger_type, enabled);

CREATE TABLE IF NOT EXISTS core_agent_wakeup_runs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    wakeup_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    trigger_type TEXT NOT NULL,
    trigger_source TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    message_id TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_core_agent_wakeup_runs_wakeup
    ON core_agent_wakeup_runs (tenant_id, wakeup_id, started_at DESC);
CREATE INDEX IF NOT EXISTS ix_core_agent_wakeup_runs_user
    ON core_agent_wakeup_runs (tenant_id, user_id, started_at DESC);

-- 流程 SOP 定义：直写 PG 规范化表，不进入 L1 pickle 快照。
-- 按租户隔离（WHTEST-949）：主键含 tenant_id，流程 ID 只需租户内唯一、默认流程按租户各自一份；
-- scope / owner_user_id 走 item_scope（公共：租户内所有人可见；私有：仅创建者可见），历史行按 public。
CREATE TABLE IF NOT EXISTS core_ai_sops (
    id TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 't-1',
    name TEXT NOT NULL,
    name_en TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    description_en TEXT NOT NULL DEFAULT '',
    instructions TEXT NOT NULL DEFAULT '',
    default_model_id TEXT NOT NULL DEFAULT '',
    steps_json TEXT NOT NULL DEFAULT '[]',
    is_default INTEGER NOT NULL DEFAULT 0,
    scope TEXT NOT NULL DEFAULT 'public',
    owner_user_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, id)
);
-- 旧库迁移：历史表以全局 id 为主键（跨租户撞名会互相覆盖），补列后仅当现主键不含 tenant_id 时重建。
ALTER TABLE core_ai_sops ADD COLUMN IF NOT EXISTS tenant_id TEXT NOT NULL DEFAULT 't-1';
ALTER TABLE core_ai_sops ADD COLUMN IF NOT EXISTS scope TEXT NOT NULL DEFAULT 'public';
ALTER TABLE core_ai_sops ADD COLUMN IF NOT EXISTS owner_user_id TEXT NOT NULL DEFAULT '';
DO $$
DECLARE
    legacy_pk text;
BEGIN
    SELECT c.conname INTO legacy_pk
    FROM pg_constraint c
    WHERE c.conrelid = 'core_ai_sops'::regclass
      AND c.contype = 'p'
      AND NOT EXISTS (
          SELECT 1
          FROM unnest(c.conkey) AS k(attnum)
          JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
          WHERE a.attname = 'tenant_id'
      );
    IF legacy_pk IS NOT NULL THEN
        EXECUTE format('ALTER TABLE core_ai_sops DROP CONSTRAINT %I', legacy_pk);
        ALTER TABLE core_ai_sops ADD PRIMARY KEY (tenant_id, id);
    END IF;
END
$$;
CREATE INDEX IF NOT EXISTS ix_core_ai_sops_default
    ON core_ai_sops (is_default DESC, updated_at DESC);
CREATE INDEX IF NOT EXISTS ix_core_ai_sops_tenant
    ON core_ai_sops (tenant_id, is_default DESC, updated_at DESC);

-- 用户级 UI 偏好（侧栏菜单顺序等纯界面记忆）：直写 PG 规范化表，不进 L1 pickle 快照。
-- 严格归属 (tenant_id, user_id)：只服务「本人自己的偏好」，登录即可读写、不需要权限点；
-- pref_key 是小写短键（如 nav-order），value 存 JSON 文本，行数极少、不建索引。
CREATE TABLE IF NOT EXISTS core_user_ui_prefs (
    tenant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    pref_key TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, user_id, pref_key)
);

-- 会话级 AgentScope 任务看板（TaskCreate / TaskUpdate）：直写 PG 规范化表，不进 L1 pickle 快照。
-- 按 (tenant_id, session_id) 存储 JSON 任务列表，跨轮、上下文压缩与重启后自动恢复。
CREATE TABLE IF NOT EXISTS core_chat_session_tasks (
    tenant_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    tasks_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, session_id)
);

-- 会话级子智能体运行记录与内部对话（wharttest__subagent_run）：直写 PG 规范化表，不进 L1 pickle 快照。
CREATE TABLE IF NOT EXISTS core_chat_subagent_runs (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    access TEXT NOT NULL DEFAULT 'readonly',
    status TEXT NOT NULL DEFAULT 'running',
    task TEXT NOT NULL DEFAULT '',
    final_output TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    events_json TEXT NOT NULL DEFAULT '[]',
    tool_call_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    max_steps INTEGER NOT NULL DEFAULT 6,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_subagent_runs_session
    ON core_chat_subagent_runs (tenant_id, session_id, started_at DESC);

-- 基座统一文件管理（插件上传文件 / 对话文档附件 / UI 自动化上传步骤素材）：元数据直写 PG 规范化表，
-- 字节落 <数据目录>/files/<tenant>/<id>（不进任何 pickle 快照）。project_id 非空 = 项目级文件（项目成员
-- 按项目可见性访问），为空 = 用户私有文件（仅 owner / 平台管理员可读）。
CREATE TABLE IF NOT EXISTS core_files (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    owner_user_id TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL DEFAULT 'general',
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size BIGINT NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    storage_path TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_core_files_project
    ON core_files (tenant_id, project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_core_files_owner
    ON core_files (tenant_id, owner_user_id, created_at DESC);

-- 平台模型池（服务商 → 模型）：平台级、不带 tenant_id（与平台模型本来就是全局的一致），
-- 直写 PG 规范化表，不进 L1 pickle 快照。密钥 / 自定义请求头只存 SecretBox AES-256-GCM 密文
-- （AAD = model-provider:<id>），key_fingerprint 仅用于迁移归组与同 Key 判定，绝不回显。
CREATE TABLE IF NOT EXISTS core_ai_providers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    provider_key TEXT NOT NULL DEFAULT 'custom',
    protocol TEXT NOT NULL DEFAULT 'openai-completions',
    base_url TEXT NOT NULL DEFAULT '',
    api_key_enc TEXT NOT NULL DEFAULT '',
    key_fingerprint TEXT NOT NULL DEFAULT '',
    custom_headers_enc TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    probe_status TEXT NOT NULL DEFAULT 'never',
    probe_at TEXT,
    probe_latency_ms INTEGER NOT NULL DEFAULT -1,
    probe_message TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '',
    created_by_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_by_name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    rev INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_providers_name
    ON core_ai_providers (lower(name));

-- 模型挂在服务商下：连接信息（协议 / Base URL / Key / 请求头）只在服务商上，模型只留自己的参数。
-- id 沿用旧模型 id（迁移不改名），新建用 amdl- 前缀；默认模型按 model_type 各一个。
CREATE TABLE IF NOT EXISTS core_ai_models (
    id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    model_id TEXT NOT NULL DEFAULT '',
    model_type TEXT NOT NULL DEFAULT 'chat',
    context_window TEXT NOT NULL DEFAULT '128K',
    max_output INTEGER NOT NULL DEFAULT 8192,
    reasoning_levels_json TEXT NOT NULL DEFAULT '[]',
    default_reasoning_level TEXT NOT NULL DEFAULT '',
    level_mapping_json TEXT NOT NULL DEFAULT '{}',
    supports_vision INTEGER NOT NULL DEFAULT 0,
    supports_tools INTEGER NOT NULL DEFAULT 1,
    temperature DOUBLE PRECISION NOT NULL DEFAULT 0.3,
    top_p DOUBLE PRECISION NOT NULL DEFAULT 0.95,
    max_iters INTEGER,
    timeout INTEGER NOT NULL DEFAULT 300,
    concurrency INTEGER NOT NULL DEFAULT 8,
    stream INTEGER NOT NULL DEFAULT 1,
    fallback_model_id TEXT,
    system_prompt TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    is_default INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '',
    created_by_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_by_name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    rev INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_ai_models_provider
    ON core_ai_models (provider_id);
-- 模型的唯一性按「服务商 × 模型 ID」判（WHTEST-1242）：同一个模型 ID、甚至同一个名称都可以挂在不同
-- 服务商下并存，名称只是展示名。服务层 CoreModelPoolService 在落笔前显式判重；这里再补一道部分唯一
-- 索引做跨进程兜底（WHTEST-1292）——服务层判重是「先 list 后 insert」的非原子序列，多进程 / 多副本
-- 并发创建同一「服务商 × 上游模型 ID」时可能各插一行。索引只约束非空的上游模型 ID（空 ID 行不参与
-- 唯一性，与服务层同口径），跨服务商同 ID 不受影响。
-- 这里曾按 lower(name) 建全局唯一索引 uq_ai_models_name，把「别的服务商下已有的模型」当成重名拦掉。
-- 本 DDL 每次启动都会执行，所以迁移只能写在这里且必须幂等：先删掉存量库里的旧索引，之后不再重建。
-- 注意回退：旧版本启动时仍会重建这个索引，库里已有跨服务商的同名模型时它建索引会失败（该节点以
-- 持久化不可用启动），回退旧版本前需先处理掉这些同名模型。
DROP INDEX IF EXISTS uq_ai_models_name;
-- 存量清洗（WHTEST-1292）：同一服务商下重复的上游模型 ID（旧写接口的按名 upsert 或并发写入留下的
-- 重复行）先收敛成一行——保留 (sort_order, id) 最前（即最早创建）的那条，其余重复行删除；不加这道
-- 清洗，下面的唯一索引在存量库上建不起来（该节点以持久化不可用启动）。空上游 ID 的行不参与。
DELETE FROM core_ai_models a
    USING core_ai_models b
  WHERE a.model_id <> ''
    AND b.model_id <> ''
    AND a.provider_id = b.provider_id
    AND lower(b.model_id) = lower(a.model_id)
    AND (b.sort_order, b.id) < (a.sort_order, a.id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_models_provider_upstream
    ON core_ai_models (provider_id, lower(model_id))
    WHERE model_id <> '';

-- 存量迁移标记（有完成行 = 旧快照 _models 已迁完，之后启动不再迁移；写入与模型行同一个事务，见
-- wharttest_services.model_pool.store.apply_migration）。
CREATE TABLE IF NOT EXISTS core_ai_pool_migrations (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'done',
    source TEXT NOT NULL DEFAULT 'snapshot',
    provider_count INTEGER NOT NULL DEFAULT 0,
    model_count INTEGER NOT NULL DEFAULT 0,
    warnings_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT ''
);

-- 迁移前整包备份（主键 = 内容摘要，同一份快照重试只有一行；迁移前回读校验通过才写模型行）。
-- 旧快照里有明文 API Key 与自定义请求头：与服务商表同一套密文纪律——payload_enc 只存 SecretBox 密文
-- （AAD = model-pool-backup:<id>）；payload_json 是修复前（WHTEST-1220）的明文列，封存行只在里面留一个
-- 非 JSON 的标记（旧版本 json.loads 即报错，不会把空对象当成备份还原），历史明文行在池加载时就地换成
-- 密文（CoreModelPoolService.reseal_plaintext_backups）。
-- 回滚：快照里的 _models 在池加载成功前始终是旧快照那一份，直接回退旧版本即可；
-- 也可用 `wharttest model-pool rollback --backup <id>` 用备份（解密后）还原 _models 快照后再回退旧版本。
CREATE TABLE IF NOT EXISTS core_ai_pool_migration_backups (
    id TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL DEFAULT '{}',
    payload_enc TEXT NOT NULL DEFAULT '',
    provider_count INTEGER NOT NULL DEFAULT 0,
    model_count INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
ALTER TABLE core_ai_pool_migration_backups
    ADD COLUMN IF NOT EXISTS payload_enc TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS core_domain_snapshots (
    namespace TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    state_blob BYTEA NOT NULL,
    state_summary_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 商业授权验签根 CA 锚点（公钥材料、不是密钥；WHTEST-1147）：直写独立规范化表，
-- 不进 core_domain_snapshots 的 L1 pickle（AGENTS §3.6 冻结红线）。单行固定主键，
-- 每次全量落盘按当前有效锚点 upsert、只增不删；恢复时直读。
CREATE TABLE IF NOT EXISTS core_license_anchors (
    id TEXT PRIMARY KEY,
    root_ca_pem BYTEA NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# 不进 L1 pickle 快照的服务实例属性：容器引用，以及已迁到规范化 PG 表的运行期状态
# （identity 的 API Key 索引 / 自增序号 / 加载标记，权威数据在 core_api_keys；存储句柄本身
# 放在 __slots__ 里，本来就不在 vars() 中）。
_SNAPSHOT_EXCLUDED_ATTRS: frozenset[str] = frozenset(
    {
        "_container",
        "_identity",
        "_outbox",
        "_idempotency",
        "_audit",
        "_api_keys",
        "_api_key_seq",
        "_api_keys_loaded",
        # 模型池：池服务句柄（含存储与锁）与进程内的加载状态都不进快照——事实源在
        # core_ai_providers / core_ai_models 两张表，「是否已从池加载」每个进程启动后自己确定，
        # 不能从上一个进程的快照里继承。_models 本身照常进快照（池的投影，回退旧版本时仍可读）。
        "_pool",
        "_pool_loaded",
        "_pool_loading",
        "_pool_retry_at",
        "_pool_error",
        "_pool_last_migration",
        "_pool_pending_legacy",
        "_pool_projection_ids",
    }
)


def is_postgres_url(url_or_path: str) -> bool:
    return url_or_path.startswith(_PG_SCHEMES)


def memory_only_requested() -> bool:
    """显式内存开关（仅测试 / 一次性演示用）。"""
    return os.environ.get(MEMORY_ONLY_ENV, "").strip().lower() in _TRUTHY


def resolve_database_url(database_url: str | None = None) -> str:
    """解析本次进程真正使用的持久化目标。

    优先级：显式参数 > `WHARTTEST_MEMORY_ONLY=1` > `DATABASE_URL` > 默认 PostgreSQL 16。
    只有前两者之一显式给出时才进入内存模式；默认永远是可落盘的 PostgreSQL。
    """
    if database_url is not None:
        explicit = str(database_url).strip()
        if explicit:
            return explicit
    if memory_only_requested():
        return MEMORY_SENTINEL
    env_url = os.environ.get(DATABASE_URL_ENV, "").strip()
    if env_url:
        return env_url
    return DEFAULT_POSTGRES_DSN


def redact_dsn(dsn: str) -> str:
    """打日志 / 暴露健康检查时隐藏连接串里的密码。"""
    try:
        parts = urlsplit(dsn)
    except ValueError:
        return "<invalid-dsn>"
    if not parts.scheme:
        return dsn
    host = parts.hostname or ""
    if ":" in host:  # IPv6
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port else ""
    user = parts.username or ""
    auth = f"{user}:***@" if user else ""
    return f"{parts.scheme}://{auth}{host}{port}{parts.path}"


# 行数统计里达到这个规模后改用规划器估算值的表：只增不改的日志表做 COUNT(*) 是全表扫描，
# 表大了以后一次统计就可能超过连接超时。
_ESTIMATED_COUNT_TABLES: frozenset[str] = frozenset({"core_operation_logs", "core_notification_deliveries"})
_EXACT_COUNT_MAX_ROWS = 200_000


# ----------------------------------------------------------------------
# 快照恢复的逐条兜底
#
# 快照反序列化出来的结构可能是旧版本写的、被外部工具改坏的，或引用了已下线的
# 契约字段。恢复一条脏数据绝不能让进程启动直接崩溃（启动即挂比丢一条界面补丁
# 严重得多），所以这里把每类状态拆成独立的小函数：逐条 try/except，坏值记一条
# 告警日志后跳过，其余条目照常还原。
# ----------------------------------------------------------------------
def _guarded_restore(label: str, restore: Callable[[], Any]) -> Any:
    """执行一段恢复逻辑；它自己出问题也只告警，不中断启动。"""
    try:
        return restore()
    except Exception as exc:  # noqa: BLE001 - 恢复期的任何异常都只降级这一项
        logger.warning("恢复 %s 失败，已跳过（%s: %s）", label, type(exc).__name__, exc)
        return None


def _restore_tenant_patches(raw: Any) -> dict[str, Any]:
    """把快照里的 tenant_patches 还原成 {tenant_id: Patch}，坏值只跳过。"""
    from wharttest_contracts import Patch

    restored: dict[str, Any] = {}
    if not isinstance(raw, dict):
        logger.warning("快照中的 tenant_patches 不是字典（%s），已跳过", type(raw).__name__)
        return restored
    for key, value in raw.items():
        try:
            restored[str(key)] = Patch.model_validate(value)
        except Exception as exc:  # noqa: BLE001 - 单条脏数据不能让整个启动失败
            logger.warning(
                "恢复租户界面补丁失败，已跳过 %s（%s: %s）", key, type(exc).__name__, exc
            )
    return restored


def _restore_project_patches(raw: Any) -> dict[tuple[str, str], Any]:
    """把快照里的 project_patches（[[project_id, plugin_id, patch]]）还原，坏值只跳过。"""
    from wharttest_contracts import Patch

    restored: dict[tuple[str, str], Any] = {}
    if not isinstance(raw, (list, tuple)):
        logger.warning("快照中的 project_patches 不是列表（%s），已跳过", type(raw).__name__)
        return restored
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            logger.warning(
                "恢复项目界面补丁失败，已跳过一条形状非法的记录（%s）", type(item).__name__
            )
            continue
        try:
            restored[(str(item[0]), str(item[1]))] = Patch.model_validate(item[2])
        except Exception as exc:  # noqa: BLE001 - 单条脏数据不能让整个启动失败
            logger.warning(
                "恢复项目界面补丁失败，已跳过 %s/%s（%s: %s）",
                item[0],
                item[1],
                type(exc).__name__,
                exc,
            )
    return restored


# 商业授权根 CA 缺配置时的可操作告警（WHTEST-996）：根 CA 是公钥材料、不是密钥，
# 随授权快照一起持久化后重启可复用；既没配环境变量也没有持久化锚点时按 fail-closed 跳过，
# 绝不放宽验签回落到开发 CA。
_LICENSE_ROOT_CA_UNCONFIGURED_HINT = (
    "未配置商业授权根 CA：请把 WHARTTEST_LICENSE_ROOT_CA_PEM 设为签发 .lic 的根 CA 公钥 PEM 后重启；"
    "缺配置期间已保存的商业插件授权按 fail-closed 跳过（不会放宽验签）。"
)


# WHTEST-1147：根 CA 锚点存独立规范化表 core_license_anchors（不进 L1 快照 pickle），单行固定主键。
_LICENSE_ANCHOR_ID = "default"


def _read_license_anchor_pem(rows: Any) -> bytes | None:
    """解析 core_license_anchors 的查询结果；缺行 / 坏行按未配置处理（fail-closed）。"""
    if not isinstance(rows, (list, tuple)) or not rows:
        return None
    first = rows[0]
    raw = first.get("root_ca_pem") if isinstance(first, dict) else None
    if isinstance(raw, (bytes, bytearray)) and raw:
        return bytes(raw)
    if isinstance(raw, str) and raw.strip():
        return raw.encode("utf-8")
    return None


def _effective_license_root_ca_pem(persisted: Any) -> bytes | None:
    """重启恢复时的有效根 CA：当前显式环境变量优先于持久化的锚点。

    环境变量优先保证运营方轮换根 CA 后旧锚点不会掩盖新配置（旧根签发的授权应被拒绝）；
    环境变量缺失时回落到导入当时持久化的根 CA 公钥（独立表 core_license_anchors，或旧快照
    键的一次性迁移读取），使已授权插件重启后仍可按同一锚点验签。

    注意运维语义（WHTEST-1147，详见 docs/LICENSE-FILE-SPEC.md §7.1）：移除环境变量只让
    恢复回落到持久化锚点，**不等于撤销旧锚点**；撤销已泄露 CA 必须轮换新根（upsert 覆盖
    锚点行）或手动清空该表。
    """
    from wharttest_licensing import resolve_license_root_ca_pem

    env_pem = resolve_license_root_ca_pem()
    if env_pem is not None:
        return env_pem
    if isinstance(persisted, (bytes, bytearray)) and persisted:
        return bytes(persisted)
    return None


def _capture_license_root_ca_pin(runtime: Any) -> bytes | None:
    """落盘时采集根 CA 锚点：当前环境变量，否则沿用本进程恢复时记下的锚点。"""
    from wharttest_licensing import resolve_license_root_ca_pem

    env_pem = resolve_license_root_ca_pem()
    if env_pem is not None:
        return env_pem
    carried = getattr(runtime, "license_root_ca_pem", None)
    return bytes(carried) if isinstance(carried, (bytes, bytearray)) and carried else None


def _verify_default_license_blob(
    raw: Any, runtime: Any, *, root_ca_pem: bytes | None = None
) -> bytes | None:
    """Validate default_lic_blob fail-closed against CMS signature and deployment fingerprint."""
    from wharttest_licensing import LicenseError, license_root_ca_configured, verify_lic_file

    if not isinstance(raw, (bytes, bytearray)):
        logger.warning("快照中的 default_lic_blob 不是字节串（%s），已跳过", type(raw).__name__)
        return None
    fingerprint = getattr(runtime, "deployment_fingerprint", None)
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        logger.error("运行时缺少 deployment_fingerprint，拒绝跳过指纹校验并跳过恢复 default_lic_blob")
        return None
    blob = bytes(raw)
    if root_ca_pem is None and not license_root_ca_configured():
        # WHTEST-996：根证书未配置且无持久化锚点时验签必失败，先给一条显式 ERROR，
        # 说明商业插件将不可用与补救办法，别让运维漏看（与 imported_lic_blobs 路径同口径）。
        logger.error(
            "未配置商业插件授权根证书（WHARTTEST_LICENSE_ROOT_CA_PEM 为空），"
            "快照中的 default_lic_blob 无法验证，商业插件将不可用；"
            "请按 docs/LICENSE-FILE-SPEC.md「部署配置与迁移」配置根证书后重启"
        )
    try:
        verify_lic_file(blob, root_ca_pem=root_ca_pem, expected_fingerprint=fingerprint)
    except LicenseError as exc:
        if exc.code == "license_root_ca_unconfigured":
            logger.error("恢复 default_lic_blob 失败：%s", _LICENSE_ROOT_CA_UNCONFIGURED_HINT)
        raise
    return blob


def _restore_license_blobs(
    raw: Any, runtime: Any, *, root_ca_pem: bytes | None = None
) -> list[bytes]:
    """重新验证并装载快照里保存的 .lic 授权，返回真正可用的 blob 列表。

    坏的 blob（不是字节串、证书链/签名不对、指纹不匹配）只告警跳过，既不影响其余
    授权，也不会让启动失败；不可用的 blob 不再回写进快照。

    ``root_ca_pem`` 是重启时解析出的有效根 CA 锚点（当前环境变量或导入当时持久化的
    根 CA 公钥，WHTEST-996）：验签与插件自校验管理器都用它，使已授权插件在部署未重新
    配置环境变量时重启后仍可按同一锚点验签；缺锚点且非开发模式时 fail-closed 跳过并告警。
    """
    from wharttest_licensing import (
        LicenseError,
        PluginSelfLicenseManager,
        license_root_ca_configured,
        verify_lic_file,
    )

    restored: list[bytes] = []
    if not isinstance(raw, (list, tuple)):
        logger.warning("快照中的 imported_lic_blobs 不是列表（%s），已跳过", type(raw).__name__)
        return restored
    licenses = getattr(runtime, "imported_licenses", None)
    managers = getattr(runtime, "plugin_license_managers", None)
    if not isinstance(licenses, dict) or not isinstance(managers, dict):
        logger.warning(
            "运行时缺少授权容器（imported_licenses / plugin_license_managers），已跳过 .lic 恢复"
        )
        return restored
    fingerprint = getattr(runtime, "deployment_fingerprint", None)
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        logger.error("运行时缺少 deployment_fingerprint，拒绝恢复 imported_lic_blobs")
        return restored
    unconfigured_hint_logged = False
    if raw and root_ca_pem is None and not license_root_ca_configured():
        # WHTEST-996：根证书未配置且无持久化锚点时每条验签都会失败并被逐条吞成告警；
        # 这里给一条显式 ERROR 说明商业插件将不可用与补救办法，别让运维漏看。
        logger.error(
            "未配置商业插件授权根证书（WHARTTEST_LICENSE_ROOT_CA_PEM 为空），"
            "快照中的 %s 条 .lic 授权无法验证，商业插件将不可用；"
            "请按 docs/LICENSE-FILE-SPEC.md「部署配置与迁移」配置根证书后重启",
            len(raw),
        )
    for index, raw_lic in enumerate(raw):
        if not isinstance(raw_lic, (bytes, bytearray)):
            logger.warning(
                "恢复已保存的 .lic 授权失败，已跳过第 %s 条（%s 不是字节串）",
                index,
                type(raw_lic).__name__,
            )
            continue
        blob = bytes(raw_lic)
        try:
            claims = verify_lic_file(blob, root_ca_pem=root_ca_pem, expected_fingerprint=fingerprint)
        except Exception as exc:  # noqa: BLE001 - 无效授权只跳过这一条
            if (
                isinstance(exc, LicenseError)
                and exc.code == "license_root_ca_unconfigured"
                and not unconfigured_hint_logged
            ):
                unconfigured_hint_logged = True
                logger.error("恢复 imported_lic_blobs 失败：%s", _LICENSE_ROOT_CA_UNCONFIGURED_HINT)
            else:
                logger.warning("恢复已保存的 .lic 授权失败，已跳过第 %s 条: %s", index, exc)
            continue
        licenses[claims.id] = claims
        for p_claim in claims.plugins:
            try:
                mgr = managers.setdefault(
                    p_claim.id,
                    PluginSelfLicenseManager(plugin_id=p_claim.id, root_ca_pem=root_ca_pem),
                )
                # 已存在的管理器若还没锚点，补上本次解析出的根 CA，保证运行期自校验同样可验签。
                if root_ca_pem is not None and mgr.root_ca_pem is None:
                    mgr.root_ca_pem = root_ca_pem
                mgr.import_lic(blob, expected_fingerprint=fingerprint)
            except Exception as exc:  # noqa: BLE001 - 单个插件席位恢复失败不影响其它插件
                logger.warning(
                    "恢复插件 %s 的自校验授权失败，已跳过（%s: %s）",
                    p_claim.id,
                    type(exc).__name__,
                    exc,
                )
        restored.append(blob)
    return restored


def _project_mirror_created_at(p_dict: dict[str, Any], now: str) -> str:
    """core_projects 镜像行的 created_at 取值（t-1319）。

    快照里的项目 dict 来自 ``Project.model_dump(by_alias=True)``（camelCase）。正常路径取
    ``createdAt``；旧代码落盘的存量快照没有该键，按「历史创建时间不可考、至少有值可排序」
    的口径回退 ``updatedAt``；两者皆缺才兜底本次快照时间。
    """
    value = str(p_dict.get("createdAt") or p_dict.get("created_at") or "").strip()
    if value:
        return value
    return str(p_dict.get("updatedAt") or p_dict.get("updated_at") or now or "").strip()


def _backfill_project_created_at(proj_obj: Any) -> bool:
    """给旧快照恢复出的项目对象补 created_at（t-1319），补了返回 True。

    存量 pickle 里的 ``Project`` 是旧类定义的实例，``__dict__`` 没有 created_at（访问按
    ``getattr`` 默认空串处理）：历史创建时间不可考，回填该行的 updated_at，保证
    「至少有值可排序」；``__pydantic_fields_set__`` 同步登记，下次落盘随快照持久化。
    """
    if not hasattr(proj_obj, "__dict__"):
        return False
    existing = str(getattr(proj_obj, "created_at", "") or "").strip()
    if existing:
        return False
    fallback = str(getattr(proj_obj, "updated_at", "") or "").strip()
    object.__setattr__(proj_obj, "created_at", fallback)
    fields_set = getattr(proj_obj, "__pydantic_fields_set__", None)
    if isinstance(fields_set, set):
        fields_set.add("created_at")
    return True


def _restore_migration_ledger(rows: Any, runtime: Any) -> list[Any]:
    """把 plugin_migration_ledger 的历史行还原成 MigrationRecord 列表，坏行只跳过。

    返回未在 ledger 中出现过的记录（调用方负责并入 runtime.migrations.ledger）。
    """
    from wharttest_kernel.migrations import MigrationRecord

    ledger = getattr(getattr(runtime, "migrations", None), "ledger", None)
    if ledger is None:
        return []
    if not isinstance(rows, (list, tuple)):
        logger.warning("迁移历史行不是列表（%s），已跳过", type(rows).__name__)
        return []
    restored: list[Any] = []
    existing: dict[tuple[Any, Any], str] = {
        (getattr(rec, "plugin_id", None), getattr(rec, "revision", None)): str(
            getattr(rec, "checksum", "") or ""
        )
        for rec in ledger
    }
    for row in rows:
        try:
            pid = str(row["plugin_id"])
            revision = str(row["revision"])
        except Exception as exc:  # noqa: BLE001 - 缺列 / 类型不对的坏行只跳过
            logger.warning(
                "恢复插件迁移历史失败，已跳过一条坏记录（%s: %s）", type(exc).__name__, exc
            )
            continue
        key = (pid, revision)
        if key in existing:
            # 同一 (plugin_id, revision) 已在内存 ledger 中：校验 checksum 一致性，
            # DB 行被篡改（checksum 不一致）时明确告警——只告警不中断启动。
            db_checksum = str(row.get("checksum") or "") if hasattr(row, "get") else ""
            if db_checksum and existing[key] and db_checksum != existing[key]:
                logger.warning(
                    "插件迁移 %s@%s 的 checksum 不一致（内存=%s, 数据库=%s），已保留内存 ledger 记录并跳过该数据库行",
                    pid,
                    revision,
                    existing[key],
                    db_checksum,
                )
            continue
        try:
            raw_duration = row.get("duration_ms") if hasattr(row, "get") else None
            try:
                safe_duration = max(0, int(raw_duration or 0))
            except (TypeError, ValueError):
                safe_duration = 0
            record = MigrationRecord(
                plugin_id=pid,
                schema_name=f"plugin_{pid.split('.')[-1].replace('-', '_')}",
                revision=revision,
                checksum=str(row["checksum"]),
                # SQL 正文不落库（ledger 只存历史摘要），恢复记录保留空串并在审计上
                # 如实反映；duration_ms 从 DB 行带回，避免跨重启后耗时统计恒为 0。
                sql="",
                applied_at=str(row["applied_at"]),
                applied_by=str(row["applied_by"]),
                status=str(row["status"]),
                duration_ms=safe_duration,
            )
        except Exception as exc:  # noqa: BLE001 - 单条坏行不能让整个启动失败
            logger.warning(
                "恢复插件迁移历史失败，已跳过 %s@%s（%s: %s）",
                pid,
                revision,
                type(exc).__name__,
                exc,
            )
            continue
        existing[key] = str(record.checksum)
        restored.append(record)
    return restored


class DatabasePersistenceManager:
    """Production relational persistence engine for WHartTest 3.0.

    只支持 **PostgreSQL 16**（`DATABASE_URL` 或显式 `database_url`）。产品默认连接
    :data:`DEFAULT_POSTGRES_DSN`；连接失败时会话不会被静默降级成内存，而是把
    `backend` 标成 `postgresql-unavailable`、`enabled=False` 并记录错误日志，
    `/api/health` 与 `/api/v1/system/database-status` 都能直接看到。

    内存模式仅由显式开关触发（`WHARTTEST_MEMORY_ONLY=1` 或 `database_url=":memory:"`），
    用于测试与一次性演示。

    持久化范围：L1 基座服务与控制面状态写入规范化表（`core_tenants`、`core_projects`、
    `core_users`、`core_operation_logs`、
    `plugin_migration_ledger`）与权威状态快照（`core_domain_snapshots`），保证所有用户写入
    在进程重启后仍然存在。其中 `core_operation_logs` 由 `CoreOperationLogService` 逐条直插、
    `core_notification_*`（渠道 / 规则 / 投递记录）由 `CoreNotificationService` 直写、
    `core_project_secrets` / `core_project_repos` / `core_project_versions`（项目密钥 / 仓库 / 版本）由
    `wharttest_services.project_config` 的行存储直写，`core_api_keys`（平台 API Key，只存哈希）由
    `ApiKeyStore` 直写，均不经过 L1 pickle 快照（密钥值只以 AES-256-GCM 密文落库，主密钥不进任何
    快照）。
    """

    SERVICE_NAMES: tuple[str, ...] = (
        "audit",
        "approvals",
        "identity",
        "ai_gateway",
        "chat",
    )

    _COUNTED_TABLES: tuple[str, ...] = (
        "core_tenants",
        "core_projects",
        "core_users",
        "core_operation_logs",
        "core_notification_deliveries",
        "core_execution_nodes",
        "core_agent_memories",
        "core_agent_wakeups",
        "core_ai_sops",
        "core_domain_snapshots",
    )

    def __init__(self, database_url: str | None = None) -> None:
        self.dsn: str | None = None
        self.error: str | None = None
        self.memory_only = False
        self.enabled = False
        self.backend: str = "memory"

        target = resolve_database_url(database_url)
        if target == MEMORY_SENTINEL:
            self.memory_only = True
            logger.warning(
                "持久化已关闭（显式内存模式 backend=memory）：数据只存在于当前进程，重启即丢失；"
                "仅用于测试/演示。去掉 WHARTTEST_MEMORY_ONLY 或将 DATABASE_URL 指向 PostgreSQL 16 才会落盘。"
            )
            return
        if not is_postgres_url(target):
            raise ValueError(
                f"Unsupported persistence target {redact_dsn(target)!r}: "
                "WHartTest 只支持 PostgreSQL 16 DSN（postgresql://...）；"
                "内存模式请显式设置 WHARTTEST_MEMORY_ONLY=1 或 database_url=':memory:'。"
            )

        self.dsn = target.replace("postgresql+psycopg://", "postgresql://")
        try:
            self._init_pg_schema()
        except Exception as exc:  # noqa: BLE001 - 启动期必须显式暴露，而不是静默退回内存
            self._mark_unavailable(exc, prefix="启动时无法连接 PostgreSQL")
            return
        self.enabled = True
        self.backend = "postgresql"

    # ------------------------------------------------------------------
    # 状态与连接
    # ------------------------------------------------------------------
    @property
    def display_target(self) -> str | None:
        """健康检查 / 日志展示用目标，绝不包含连接串密码。"""
        if self.memory_only or self.dsn is None:
            return None
        return redact_dsn(self.dsn)

    def _sanitize(self, message: str) -> str:
        if self.dsn is None:
            return message
        cleaned = message.replace(self.dsn, redact_dsn(self.dsn))
        parts = urlsplit(self.dsn)
        for secret in (parts.password,):
            if secret and len(secret) >= 3:
                cleaned = cleaned.replace(secret, "***")
        return cleaned

    def _mark_unavailable(self, exc: BaseException, *, prefix: str) -> None:
        self.enabled = False
        self.backend = "postgresql-unavailable"
        self.error = self._sanitize(f"{type(exc).__name__}: {exc}")
        logger.error(
            "%s（target=%s）：%s；backend=postgresql-unavailable，项目/模型配置/会话等数据不会落盘，"
            "重启后会丢失。请启动 PostgreSQL 16 并确认 DATABASE_URL 后重启服务。",
            prefix,
            self.display_target,
            self.error,
        )

    def _connect_pg(self) -> PostgresWireConnection:
        if not self.dsn:
            raise RuntimeError("PostgreSQL DSN is not configured")
        return PostgresWireConnection(self.dsn)

    def _init_pg_schema(self) -> None:
        with self._connect_pg() as conn:
            conn.executescript(CORE_SCHEMA_DDL)
            conn.execute(
                """
                INSERT INTO core_tenants (id, name, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT (id) DO NOTHING
                """,
                ("t-1", "WHartTest 默认租户", _now_iso()),
            )
            self._warn_legacy_repo_hooks(conn)

    @staticmethod
    def _warn_legacy_repo_hooks(conn: PostgresWireConnection) -> None:
        """仓库级 Webhook 已挪到「版本 × 仓库」（WHTEST-1086）：旧表留在存量库里不删、不参与任何功能读写，
        但升级后旧通知地址一律 404 且不会有人主动来问——启动期只读探测一次，行数非零就打一条迁移提醒，
        让部署方知道要去托管平台改地址（不迁移、不删除、不改表）。"""
        try:
            reg = conn.execute("SELECT to_regclass('core_project_repo_hooks') AS reg")
            if not reg or reg[0].get("reg") is None:
                return
            rows = conn.execute("SELECT COUNT(*)::int AS cnt FROM core_project_repo_hooks")
            count = int(rows[0].get("cnt", 0)) if rows else 0
        except RuntimeError as exc:  # 迁移提醒只是诊断：旧表读不出来不得让启动失败
            logger.debug("跳过旧版仓库 Webhook 存量检测（%s）", type(exc).__name__)
            return
        if count <= 0:
            return
        logger.warning(
            "检测到 %s 条已停用的仓库级 Webhook（core_project_repo_hooks）：该能力已改为按「版本 × 仓库」配置，"
            "旧通知地址升级后一律 404。请到代码托管平台删掉旧地址，并在对应版本详情的锚点表里重新开启。",
            count,
        )

    # ------------------------------------------------------------------
    # 快照读写
    # ------------------------------------------------------------------
    def load_into_runtime(self, runtime: Any) -> bool:
        """从 PostgreSQL 恢复 `CoreServicesContainer` 与 `PlatformRuntime` 状态。"""
        if not self.enabled:
            return False
        try:
            with self._connect_pg() as conn:
                rows = conn.execute("SELECT namespace, state_blob FROM core_domain_snapshots")
                ledger_rows = conn.execute(
                    "SELECT plugin_id, revision, checksum, applied_at, applied_by, "
                    "duration_ms, status FROM plugin_migration_ledger ORDER BY applied_at"
                )
                anchor_rows = conn.execute(
                    "SELECT root_ca_pem FROM core_license_anchors WHERE id = ?",
                    (_LICENSE_ANCHOR_ID,),
                )
        except Exception as exc:  # noqa: BLE001 - 启动期快照查询失败必须显式标记不可用而非崩溃或静默回退
            self._mark_unavailable(exc, prefix="读取持久化状态失败")
            return False

        # WHTEST-1147：根 CA 锚点直读独立规范化表（不再从 L1 快照 pickle 取）。
        table_anchor_pem = _read_license_anchor_pem(anchor_rows)
        legacy_anchor_migration: bytes | None = None
        restored_any = False
        state_sanitized = False
        for row in rows:
            ns = str(row["namespace"])
            if ns != "__runtime__" and ns not in self.SERVICE_NAMES:
                # 仅恢复 SERVICE_NAMES 允许的快照域：已迁至规范化 PG 表的服务（notifications / oplogs）
                # 与已下线业务域的历史快照必须跳过，防止旧 pickle 覆盖新表运行态。
                continue
            raw_blob = row["state_blob"]
            blob = raw_blob if isinstance(raw_blob, bytes) else bytes(raw_blob)
            try:
                state = pickle.loads(blob)
            except (
                pickle.UnpicklingError,
                ModuleNotFoundError,
                AttributeError,
                EOFError,
                ValueError,
                TypeError,
                IndexError,
            ) as exc:
                # 旧版本写入或损坏的快照无法反序列化时只告警跳过，不影响其余命名空间恢复。
                logger.warning("跳过无法反序列化的快照 %s（%s）", ns, type(exc).__name__)
                continue
            if not isinstance(state, dict):
                logger.warning(
                    "快照 %s 顶层类型异常（%s），已跳过", ns, type(state).__name__
                )
                continue
            if ns == "__runtime__":
                runtime.profile_name = state.get("profile_name", runtime.profile_name)
                if isinstance(state.get("runtime_overrides"), dict):
                    runtime.runtime_overrides = dict(state["runtime_overrides"])
                if isinstance(state.get("market_state"), dict):
                    runtime.market_state = dict(state["market_state"])
                if isinstance(state.get("market_snapshots"), dict):
                    runtime.market_snapshots = dict(state["market_snapshots"])
                if "market_last_sync" in state:
                    runtime.market_last_sync = state["market_last_sync"]
                if "ui_storage" in state and isinstance(state["ui_storage"], dict):
                    runtime.ui_storage = dict(state["ui_storage"])
                if "installed_packages" in state and isinstance(state["installed_packages"], dict):
                    restored_pkgs: dict[str, dict[str, Any]] = {}
                    for k, v in state["installed_packages"].items():
                        if isinstance(v, dict):
                            restored_pkgs[str(k)] = dict(v)
                        else:
                            logger.warning("快照 installed_packages.%s 不是字典（%s），已跳过", k, type(v).__name__)
                    runtime.installed_packages = restored_pkgs
                if "tenant_patches" in state and state["tenant_patches"] is not None:
                    raw_tenant_patches = state["tenant_patches"]
                    restored_tenant_patches = _guarded_restore(
                        "tenant_patches",
                        lambda raw=raw_tenant_patches: _restore_tenant_patches(raw),
                    )
                    if isinstance(restored_tenant_patches, dict):
                        runtime.tenant_patches = restored_tenant_patches
                if "project_patches" in state and state["project_patches"] is not None:
                    raw_project_patches = state["project_patches"]
                    restored_project_patches = _guarded_restore(
                        "project_patches",
                        lambda raw=raw_project_patches: _restore_project_patches(raw),
                    )
                    if isinstance(restored_project_patches, dict):
                        runtime.project_patches = restored_project_patches
                # WHTEST-996/1147：根 CA 锚点（公钥材料）持久化在独立规范化表 core_license_anchors；
                # 重启时当前环境变量优先，否则沿用持久化锚点，让已授权插件重启后仍可按同一根 CA
                # 验签。旧快照的 license_root_ca_pem 键只在这里被读取一次用于迁移，不再写回 pickle。
                legacy_anchor_pem = state.get("license_root_ca_pem")
                persisted_pin = (
                    table_anchor_pem if table_anchor_pem is not None else legacy_anchor_pem
                )
                lic_root_pin = _effective_license_root_ca_pem(persisted_pin)
                runtime.license_root_ca_pem = lic_root_pin
                if (
                    table_anchor_pem is None
                    and isinstance(legacy_anchor_pem, (bytes, bytearray))
                    and legacy_anchor_pem
                    and lic_root_pin == bytes(legacy_anchor_pem)
                ):
                    # 旧锚点确实被消费（无环境变量覆盖）：必须迁进独立表，否则下一次全量
                    # 落盘重建快照（不再带该键）后锚点就永久丢了。
                    legacy_anchor_migration = bytes(legacy_anchor_pem)
                if "default_lic_blob" in state and state["default_lic_blob"] is not None:
                    raw_default_lic = state["default_lic_blob"]
                    verified_default = _guarded_restore(
                        "default_lic_blob",
                        lambda raw=raw_default_lic, pin=lic_root_pin: _verify_default_license_blob(
                            raw, runtime, root_ca_pem=pin
                        ),
                    )
                    if verified_default is not None:
                        runtime.default_lic_blob = verified_default
                lic_blobs = state.get("imported_lic_blobs")
                if lic_blobs is not None:
                    restored_lic_blobs = _guarded_restore(
                        "imported_lic_blobs",
                        lambda raw=lic_blobs, pin=lic_root_pin: _restore_license_blobs(
                            raw, runtime, root_ca_pem=pin
                        ),
                    )
                    if isinstance(restored_lic_blobs, list):
                        runtime.imported_lic_blobs = restored_lic_blobs
                restored_any = True
            elif hasattr(runtime.core, ns):
                svc = getattr(runtime.core, ns)
                if isinstance(state, dict):
                    legacy_current_project_id: str | None = None
                    for k, v in state.items():
                        if k in (
                            "_container",
                            "_identity",
                            "_outbox",
                            "_idempotency",
                            "_audit",
                        ):
                            continue
                        if ns == "identity" and k == "current_project_id":
                            legacy_current_project_id = str(v or "").strip()
                            state_sanitized = True
                            continue
                        if ns == "ai_gateway" and k == "_models":
                            # 平台模型池的事实源是 core_ai_providers / core_ai_models 两张规范化表
                            # （AGENTS.md §3.6），运行态 _models 只是池的投影。旧快照里的 _models 仍先原样
                            # 回灌（与迁移前同一行为），再把同一份交给模型池当一次性迁移源：在池确认
                            # 加载成功之前 _models 一直是这一份，此后每次落盘写回快照的也还是它——
                            # 迁移失败或回退旧版本时，快照里的模型池不会被清空。
                            svc._models, models_upgraded = upgrade_legacy_model_records(v)
                            if models_upgraded:
                                state_sanitized = True  # 迁移结果立刻回写快照，库里的 60 不再与运行态不一致
                            if hasattr(svc, "stage_legacy_models"):
                                svc.stage_legacy_models(svc._models)
                            continue
                        if ns == "ai_gateway" and k in ("_agent_teams", "_default_team_id"):
                            # WHTEST-980: 智能团队功能已删除，旧快照里的团队数据（含成员
                            # systemPrompt）不得挂回服务对象再随每次落盘永久回写；标记清洗
                            # 让本轮恢复立即重写快照（与 identity 的 legacy_current_project_id
                            # 就地清洗同模式）。
                            state_sanitized = True
                            continue
                        if k == "_module_routing":
                            svc._module_routing = filter_module_routing_state(v)
                            continue
                        setattr(svc, k, v)
                    if ns == "identity":
                        from wharttest_contracts import ProjectPolicy

                        if not isinstance(getattr(svc, "_project_creators", None), dict):
                            svc._project_creators = {}
                            state_sanitized = True
                        if not isinstance(getattr(svc, "_project_policies", None), dict):
                            svc._project_policies = {}
                            state_sanitized = True
                        if not isinstance(getattr(svc, "_user_current_projects", None), dict):
                            svc._user_current_projects = {}
                        if not isinstance(getattr(svc, "_default_current_project_id", None), str):
                            svc._default_current_project_id = ""
                        if legacy_current_project_id is not None:
                            svc._default_current_project_id = legacy_current_project_id
                            if legacy_current_project_id:
                                def_tid = getattr(svc, "_default_tenant_id", "t-1")
                                def_uid = getattr(svc, "_default_user_id", "u-admin")
                                svc._user_current_projects.setdefault(
                                    (def_tid, def_uid),
                                    legacy_current_project_id,
                                )
                        policies_map = svc._project_policies
                        default_policy = ProjectPolicy()
                        for pid, proj_obj in getattr(svc, "_projects", {}).items():
                            # 存量快照的项目对象没有 created_at（t-1319 后加字段）：回填 updated_at。
                            if _backfill_project_created_at(proj_obj):
                                state_sanitized = True
                            if "policy" not in getattr(proj_obj, "__dict__", {}):
                                object.__setattr__(proj_obj, "policy", ProjectPolicy())
                                fields_set = getattr(proj_obj, "__pydantic_fields_set__", None)
                                if isinstance(fields_set, set):
                                    fields_set.add("policy")
                            elif pid not in policies_map and proj_obj.policy != default_policy:
                                policies_map[pid] = proj_obj.policy
                                state_sanitized = True
                        for member_list in getattr(svc, "_project_members", {}).values():
                            for member_obj in member_list:
                                if "user_id" not in getattr(member_obj, "__dict__", {}):
                                    object.__setattr__(member_obj, "user_id", "")
                                    fields_set = getattr(member_obj, "__pydantic_fields_set__", None)
                                    if isinstance(fields_set, set):
                                        fields_set.add("user_id")
                        if hasattr(svc, "sanitize_legacy_roles") and svc.sanitize_legacy_roles():
                            state_sanitized = True
                        if hasattr(svc, "sanitize_legacy_organizations") and svc.sanitize_legacy_organizations():
                            state_sanitized = True
                        elif hasattr(svc, "ensure_default_organization") and svc.ensure_default_organization():
                            state_sanitized = True
                        if hasattr(svc, "_sync_role_member_counts"):
                            svc._sync_role_member_counts()
                        if hasattr(svc, "_sync_org_member_counts"):
                            svc._sync_org_member_counts()
                    if ns == "chat" and hasattr(svc, "sanitize_legacy_seed_state"):
                        if svc.sanitize_legacy_seed_state():
                            state_sanitized = True
                    if ns == "ai_gateway":
                        if hasattr(svc, "sanitize_legacy_skill_state") and svc.sanitize_legacy_skill_state():
                            state_sanitized = True
                        if hasattr(svc, "sanitize_legacy_mcp_state") and svc.sanitize_legacy_mcp_state():
                            state_sanitized = True
                        if (
                            hasattr(svc, "sanitize_legacy_tool_approval_state")
                            and svc.sanitize_legacy_tool_approval_state()
                        ):
                            state_sanitized = True
                    restored_any = True
        if ledger_rows and hasattr(runtime, "migrations"):
            # 迁移历史同样是快照恢复的一部分：坏行（缺列 / 类型不对）只告警跳过，
            # 不能让一条脏记录把服务卡在启动阶段。
            restored_ledger_records = _guarded_restore(
                "plugin_migration_ledger",
                lambda rows=ledger_rows: _restore_migration_ledger(rows, runtime),
            )
            ledger = getattr(runtime.migrations, "ledger", None)
            if isinstance(restored_ledger_records, list) and isinstance(ledger, list):
                ledger.extend(restored_ledger_records)
        if legacy_anchor_migration is not None and not state_sanitized:
            # WHTEST-1147 一次性迁移：把旧快照里的根 CA 锚点写进独立表。state_sanitized 时
            # 紧随其后的整份回写已按正常路径 upsert 锚点，不必重复。失败只告警：旧键仍在
            # 快照里，下次启动还会再迁移一次，本轮验签照常按旧锚点走。
            try:
                with self._connect_pg() as conn:
                    conn.execute(
                        """
                        INSERT INTO core_license_anchors (id, root_ca_pem, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT (id) DO UPDATE SET
                            root_ca_pem = excluded.root_ca_pem,
                            updated_at = excluded.updated_at
                        """,
                        (_LICENSE_ANCHOR_ID, legacy_anchor_migration, _now_iso()),
                    )
            except Exception as exc:  # noqa: BLE001 - 迁移失败不阻断启动，下次启动重试
                logger.warning(
                    "旧快照根 CA 锚点迁移写入 core_license_anchors 失败（%s），下次启动将重试",
                    type(exc).__name__,
                )
        if state_sanitized:
            # 清洗结果立刻回写一次：否则脏快照会一直留在库里，每次重启都要重复清洗，
            # 而用户在没有写操作的情况下永远等不到下一次保存时机。放在整个恢复循环之后
            # 执行，确保其余命名空间都已恢复，不会用默认值覆盖它们。
            self.save_from_runtime(runtime)
        return restored_any

    def _validate_only_arg(self, only: str | None) -> None:
        if only is not None and only != "__runtime__" and only not in self.SERVICE_NAMES:
            raise ValueError(
                f"only 必须是 L1 快照命名空间之一（{', '.join(self.SERVICE_NAMES)} 或 __runtime__），收到 {only!r}"
            )

    def capture_runtime_snapshot(
        self,
        runtime: Any,
        *,
        only: str | None = None,
        tenant_id: str | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        """在锁保护/主线程内采集并序列化当前待落盘快照，避免工作线程遍历可变容器。"""
        self._validate_only_arg(only)
        eff_now = now or _now_iso()
        eff_tenant_id = tenant_id or getattr(runtime.core.identity, "current_tenant_id", "t-1")

        runtime_entry: tuple[bytes, str] | None = None
        license_root_ca_pin: bytes | None = None
        if only is None or only == "__runtime__":
            # WHTEST-1147：根 CA 锚点不进 rt_state pickle（AGENTS §3.6 冻结红线），
            # 单独采集后由 _write_snapshot_payload 直写独立表 core_license_anchors。
            license_root_ca_pin = _capture_license_root_ca_pin(runtime)
            rt_state = {
                "profile_name": runtime.profile_name,
                "runtime_overrides": dict(runtime.runtime_overrides),
                "market_state": dict(runtime.market_state),
                "market_snapshots": dict(runtime.market_snapshots),
                "market_last_sync": runtime.market_last_sync,
                "ui_storage": dict(getattr(runtime, "ui_storage", {})),
                "tenant_patches": {
                    k: v.model_dump() for k, v in getattr(runtime, "tenant_patches", {}).items()
                },
                "project_patches": [
                    [proj_id, pid, v.model_dump()]
                    for (proj_id, pid), v in getattr(runtime, "project_patches", {}).items()
                ],
                "installed_packages": dict(getattr(runtime, "installed_packages", {})),
                "default_lic_blob": getattr(runtime, "default_lic_blob", None),
                "imported_lic_blobs": list(getattr(runtime, "imported_lic_blobs", [])),
                # 根 CA 锚点不在此 pickle 中（WHTEST-1147）：旧快照若残留该键，恢复时只读
                # 一次并迁移到独立表，之后随快照重建自然消失。
            }
            runtime_entry = (
                pickle.dumps(rt_state),
                json.dumps({"profile": runtime.profile_name}, ensure_ascii=False),
            )

        service_entries: list[tuple[str, bytes, str]] = []
        for svc_name in self.SERVICE_NAMES:
            if only is not None and svc_name != only:
                continue
            svc = getattr(runtime.core, svc_name, None)
            if svc is None:
                continue
            serializable_dict = {
                k: v for k, v in vars(svc).items() if k not in _SNAPSHOT_EXCLUDED_ATTRS
            }
            if "_module_routing" in serializable_dict:
                # 只落盘模块注册表里的两个基座模块，其余历史残留一律不入库。
                serializable_dict["_module_routing"] = filter_module_routing_state(
                    serializable_dict["_module_routing"]
                )
            service_entries.append(
                (
                    svc_name,
                    pickle.dumps(serializable_dict),
                    json.dumps({"keys": list(serializable_dict.keys())}, ensure_ascii=False),
                )
            )

        projects: list[dict[str, Any]] = []
        users: list[dict[str, Any]] = []
        ledger_rows: list[tuple[str, str, str, str, str, int, str]] = []
        if only is None:
            for proj in runtime.core.identity.list_projects(tenant_id=eff_tenant_id, apply_scope=False):
                projects.append(
                    proj.model_dump(by_alias=True) if hasattr(proj, "model_dump") else dict(proj)
                )
            users_res = runtime.core.identity.list_users(tenant_id=eff_tenant_id, page=1, page_size=10_000)
            users = [dict(u) for u in users_res.get("items", [])]
            migrations = getattr(runtime, "migrations", None)
            for rec in getattr(migrations, "ledger", []):
                ledger_rows.append(
                    (
                        rec.plugin_id,
                        rec.revision,
                        rec.checksum,
                        rec.applied_at,
                        rec.applied_by,
                        max(0, int(getattr(rec, "duration_ms", 0) or 0)),
                        rec.status,
                    )
                )

        return {
            "only": only,
            "tenant_id": eff_tenant_id,
            "now": eff_now,
            "runtime_entry": runtime_entry,
            "service_entries": service_entries,
            "projects": projects,
            "users": users,
            "ledger_rows": ledger_rows,
            # 根 CA 锚点（WHTEST-1147）：独立字段随采集结果传递，只进 core_license_anchors，
            # 不进任何 pickle。
            "license_root_ca_pin": license_root_ca_pin,
        }

    def write_captured_snapshot(self, captured: dict[str, Any]) -> None:
        """在独立事务中把预先采集好的快照原子写入 PostgreSQL。

        运行期瞬时写入失败**绝不**将 `self.enabled` 永久置为 False，否则后续恢复正常后仍会
        静默丢数据；记录错误并向上抛 `ServiceError(http_status=503)`，成功后自动清除错误状态。
        """
        if not self.enabled:
            return
        try:
            with self._connect_pg() as conn:
                tx_ctx = conn.transaction() if hasattr(conn, "transaction") else nullcontext()
                with tx_ctx:
                    self._write_snapshot_payload(conn, captured)
        except Exception as exc:  # noqa: BLE001 - 运行期写入失败不永久停用持久化，但必须明确报错
            self.error = self._sanitize(f"{type(exc).__name__}: {exc}")
            logger.error(
                "写入持久化状态失败（target=%s）：%s",
                self.display_target,
                self.error,
            )
            raise ServiceError(
                "persistence_write_failed",
                "持久化状态写入失败，请检查数据库连接后重试",
                http_status=503,
            ) from exc
        self.error = None

    def save_from_runtime(self, runtime: Any, *, only: str | None = None) -> None:
        """把 `CoreServicesContainer`、`PlatformRuntime` 与规范化表写入 PostgreSQL。

        `only` 给定时只写这一个快照命名空间（`SERVICE_NAMES` 之一或 `__runtime__`）的那一行：其余命名空间与
        规范化表都不碰，给「不改任何 L1 服务状态、却有一条只靠快照落库的记录」的高频入口用（Webhook 通知入口
        只落 `audit`）。名字写错会一行都不写、调用方却以为已落盘，所以在连接之前就拒绝。
        """
        self._validate_only_arg(only)
        if not self.enabled:
            return
        captured = self.capture_runtime_snapshot(runtime, only=only)
        self.write_captured_snapshot(captured)

    def _save_all(
        self, conn: Any, runtime: Any, tenant_id: str, now: str, *, only: str | None = None
    ) -> None:
        captured = self.capture_runtime_snapshot(
            runtime, only=only, tenant_id=tenant_id, now=now
        )
        self._write_snapshot_payload(conn, captured)

    def _write_snapshot_payload(self, conn: Any, captured: dict[str, Any]) -> None:
        tenant_id: str = captured["tenant_id"]
        now: str = captured["now"]
        only: str | None = captured["only"]
        runtime_entry: tuple[bytes, str] | None = captured["runtime_entry"]
        if runtime_entry is not None:
            rt_blob, rt_summary = runtime_entry
            conn.execute(
                """
                INSERT INTO core_domain_snapshots (namespace, tenant_id, version, state_blob, state_summary_json, updated_at)
                VALUES (?, ?, 1, ?, ?, ?)
                ON CONFLICT(namespace) DO UPDATE SET
                    version = core_domain_snapshots.version + 1,
                    state_blob = excluded.state_blob,
                    state_summary_json = excluded.state_summary_json,
                    updated_at = excluded.updated_at
                """,
                ("__runtime__", tenant_id, rt_blob, rt_summary, now),
            )
            # WHTEST-1147：根 CA 锚点直写独立规范化表（不进快照 pickle）。只在有锚点时
            # upsert、永不删除：移除环境变量不会撤销旧锚点（运维语义见
            # docs/LICENSE-FILE-SPEC.md §7.1），撤销已泄露 CA 须轮换新根（覆盖本行）
            # 或手动清空 core_license_anchors。
            lic_pin = captured.get("license_root_ca_pin")
            if isinstance(lic_pin, (bytes, bytearray)) and lic_pin:
                conn.execute(
                    """
                    INSERT INTO core_license_anchors (id, root_ca_pem, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT (id) DO UPDATE SET
                        root_ca_pem = excluded.root_ca_pem,
                        updated_at = excluded.updated_at
                    """,
                    (_LICENSE_ANCHOR_ID, bytes(lic_pin), now),
                )

        for svc_name, svc_blob, svc_summary in captured["service_entries"]:
            conn.execute(
                """
                INSERT INTO core_domain_snapshots (namespace, tenant_id, version, state_blob, state_summary_json, updated_at)
                VALUES (?, ?, 1, ?, ?, ?)
                ON CONFLICT(namespace) DO UPDATE SET
                    version = core_domain_snapshots.version + 1,
                    state_blob = excluded.state_blob,
                    state_summary_json = excluded.state_summary_json,
                    updated_at = excluded.updated_at
                """,
                (svc_name, tenant_id, svc_blob, svc_summary, now),
            )

        if only is None:
            self._sync_relational_tables_from_snapshot(conn, captured)

    def _sync_relational_tables_from_snapshot(
        self,
        conn: Any,
        captured: dict[str, Any],
    ) -> None:
        tenant_id: str = captured["tenant_id"]
        now: str = captured["now"]
        # 1. Projects
        conn.execute("DELETE FROM core_projects WHERE tenant_id = ?", (tenant_id,))
        for p_dict in captured["projects"]:
            conn.execute(
                """
                INSERT INTO core_projects (id, tenant_id, key, name, lead, status, version, payload_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    key = excluded.key,
                    name = excluded.name,
                    lead = excluded.lead,
                    status = excluded.status,
                    version = excluded.version,
                    payload_json = excluded.payload_json,
                    created_at = excluded.created_at,
                    updated_at = excluded.updated_at
                """,
                (
                    str(p_dict.get("id")),
                    tenant_id,
                    str(p_dict.get("key") or p_dict.get("id")),
                    str(p_dict.get("name")),
                    str(p_dict.get("lead") or p_dict.get("owner") or DEFAULT_ADMIN_DISPLAY_NAME),
                    str(p_dict.get("status") or "active"),
                    int(p_dict.get("version") or 1),
                    json.dumps(p_dict, ensure_ascii=False),
                    _project_mirror_created_at(p_dict, now),
                    now,
                ),
            )

        # 2. Users
        conn.execute("DELETE FROM core_users WHERE tenant_id = ?", (tenant_id,))
        for u in captured["users"]:
            conn.execute(
                """
                INSERT INTO core_users (id, tenant_id, email, name, role, status, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    email = excluded.email,
                    name = excluded.name,
                    role = excluded.role,
                    status = excluded.status,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    str(u.get("id")),
                    tenant_id,
                    str(u.get("email") or ""),
                    str(u.get("name") or u.get("displayName") or ""),
                    str(u.get("role") or ""),
                    str(u.get("status") or "正常"),
                    json.dumps(u, ensure_ascii=False),
                    now,
                ),
            )

        # 3. Plugin migration ledger
        for row in captured["ledger_rows"]:
            conn.execute(
                """
                INSERT INTO plugin_migration_ledger
                    (plugin_id, revision, checksum, applied_at, applied_by, duration_ms, status)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (plugin_id, revision) DO NOTHING
                """,
                row,
            )

    def inspect_counts(self) -> dict[str, int]:
        """Return row counts across the normalized relational tables.

        只读统计：任何失败都只告警并缺省该项，**绝不**改变持久化引擎的 ``enabled`` 状态。
        统计慢了、某张表一时读不了，不应该让之后的所有写入都停止落盘。
        """
        if not self.enabled:
            return {}
        counts: dict[str, int] = {}
        for tbl in self._COUNTED_TABLES:
            try:
                counts[tbl] = self._count_table(tbl)
            except (OSError, EOFError) as exc:
                # 连接超时 / 中断：实例本身不可达，后面的表也不必再等一个超时周期。
                logger.warning(
                    "读取数据库表统计时连接失败，已停止统计（不影响持久化）：%s",
                    self._sanitize(f"{type(exc).__name__}: {exc}"),
                )
                break
            except Exception as exc:  # noqa: BLE001 - 单表统计失败只缺这一项
                logger.warning(
                    "读取表 %s 的行数统计失败（不影响持久化）：%s",
                    tbl,
                    self._sanitize(f"{type(exc).__name__}: {exc}"),
                )
        return counts

    def _count_table(self, tbl: str) -> int:
        """单表行数，每次用新连接：一张表的失败不会污染其它表的连接状态。

        只增不改的日志表做大到一定程度后用规划器的估算值：对它做 ``COUNT(*)`` 是全表扫描，
        表大了以后一次统计就可能超过连接超时。
        """
        with self._connect_pg() as conn:
            if tbl in _ESTIMATED_COUNT_TABLES:
                # reltuples 来自上一次 ANALYZE：-1 表示还没统计过；不大的表仍然精确计数。
                rows = conn.execute(
                    "SELECT reltuples::bigint AS estimate FROM pg_class WHERE relname = ? AND relkind = 'r'",
                    (tbl,),
                )
                estimate = int(rows[0]["estimate"]) if rows else -1
                if estimate >= _EXACT_COUNT_MAX_ROWS:
                    return estimate
            rows = conn.execute(f"SELECT COUNT(*) AS cnt FROM {tbl}")
            return int(rows[0]["cnt"]) if rows else 0
