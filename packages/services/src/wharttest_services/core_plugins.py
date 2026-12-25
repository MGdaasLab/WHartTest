from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from wharttest_contracts import DataSpec, PluginManifest
from wharttest_kernel import OutboxBus, Plugin, PluginContext

from .ai_gateway import CoreAiGatewayService
from .chat import CoreChatService
from .chat.session_tasks import CoreChatSessionTasksService
from .chat.subagent_runs import CoreChatSubagentRunsService
from .files import CoreFileService
from .governance import CoreApprovalService, CoreAuditService
from .identity import CoreIdentityService
from .llm_logs import CoreLlmLogService
from .mcp_oauth_server import CoreMcpOAuthServerService
from .mcp_workspace_store import CoreMcpWorkspaceService
from .memory import CoreAgentMemoryService
from .model_pool import CoreModelPoolService
from .notifications import CoreNotificationService
from .oplogs import CoreOperationLogService
from .plugin_kv_store import PgPluginDataStore
from .project_config import CoreProjectConfigService
from .sops import CoreSopService
from .user_prefs import CoreUserUiPrefsService
from .wakeups import CoreAgentWakeupService


@dataclass
class CoreServicesContainer:
    """Holds the L1 core service singletons (`kind='core'`, `data.class='primary'`).
    Persists across module plugin reloads/disables so master data is never lost.

    A clean base ships only platform-level capabilities: identity & project
    governance, approvals/audit, the AI gateway, LLM chat, operation logs,
    notifications and the project configuration (secrets). Business domains
    (requirements/cases/executions/defects/files/ ...) were removed together
    with their HTTP routes.
    """

    outbox: OutboxBus
    data_store: PgPluginDataStore
    audit: CoreAuditService
    approvals: CoreApprovalService
    identity: CoreIdentityService
    ai_gateway: CoreAiGatewayService
    chat: CoreChatService
    oplogs: CoreOperationLogService
    llm_logs: CoreLlmLogService
    notifications: CoreNotificationService
    project_config: CoreProjectConfigService
    model_pool: CoreModelPoolService
    mcp_oauth: CoreMcpOAuthServerService
    mcp_workspaces: CoreMcpWorkspaceService
    agent_memory: CoreAgentMemoryService
    agent_wakeups: CoreAgentWakeupService
    sops: CoreSopService
    user_ui_prefs: CoreUserUiPrefsService
    chat_session_tasks: CoreChatSessionTasksService
    chat_subagent_runs: CoreChatSubagentRunsService
    # 基座统一文件管理（元数据 PG core_files + 字节落盘）：不进 L1 pickle 快照。
    files: CoreFileService

    def reset_to_clean_state(self) -> None:
        """Reset all services to a clean production state (zero demo records).
        Retains only the default tenant, built-in admin account, root organization, and built-in RBAC roles.
        """
        self.audit._events.clear()
        self.approvals._items.clear()
        self.approvals._tickets.clear()
        self.approvals._created_seq = 0
        self.oplogs.reset()
        self.llm_logs.reset()
        self.notifications.reset()
        self.project_config.reset()
        # 模型池只在内存模式清内存行；PG 表里的服务商 / 模型不动（与其它直写表一致）。
        # 经网关清：投影 _models 与池同步清空，不能留下「池空了、投影还是旧的」。
        self.ai_gateway.reset_model_pool_state()
        self.mcp_oauth.reset()
        self.mcp_workspaces.reset()
        self.agent_memory.reset()
        self.agent_wakeups.reset()
        self.sops.reset()
        self.user_ui_prefs.reset()
        self.chat_session_tasks.reset()
        self.chat_subagent_runs.reset()
        self.files.reset()
        self.data_store.reset()

        if "u-admin" in self.identity._users:
            admin_raw = self.identity._users["u-admin"]
            admin_raw["orgId"] = ""
            admin_raw["orgName"] = ""
            self.identity._users = {"u-admin": admin_raw}
        self.identity._user_seq = len(self.identity._users)
        self.identity._organizations.clear()
        self.identity._org_seq = 0
        self.identity._default_org_id = ""
        self.identity._projects.clear()
        self.identity._project_members.clear()
        self.identity._project_creators.clear()
        self.identity._project_policies.clear()
        self.identity._user_current_projects.clear()
        self.identity._default_current_project_id = ""
        self.identity._api_keys.clear()
        self.identity._api_key_seq = 0
        # PG 表里的密钥不动（与其它直写表一致）；清掉加载标记，下次使用重新对齐自增序号。
        self.identity._api_keys_loaded = False
        self.identity._sso_providers.clear()

        self.ai_gateway._external_mcp.clear()
        self.ai_gateway._skills.clear()
        # 模块路由回到「全部跟随默认」：只重置注册表里的基座模块，绝不新增历史模块。
        for row in self.ai_gateway._module_routing.values():
            row["selectedModel"] = None
            row["lastCalled"] = "暂无调用"
        for cfg in self.ai_gateway.iter_tool_approval_configs():
            for rule in cfg.get("rules", []):
                rule["lastCalled"] = "暂无调用"
                rule.pop("callCount", None)
        self.ai_gateway._tool_last_called = {}
        self.ai_gateway._tool_call_counts = {}
        self.ai_gateway._tool_total_calls = 0
        self.ai_gateway._ai_usage_stats = {
            "totalCalls": 0,
            "callsByModule": {},
            "totalTokens": 0,
            "inputTokens": 0,
            "outputTokens": 0,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "modelUsage": {},
        }
        self.ai_gateway._daily_activity = {}
        self.ai_gateway._daily_activity_details = {}

        self.chat._sessions.clear()
        self.chat._context_groups.clear()
        self.chat._context_state.clear()
        self.chat._memories.clear()
        self.chat._prompts.clear()
        self.chat._active_prompt_id = ""
        self.chat._session_seq = 1
        self.chat._mem_seq = 0
        self.chat._prompt_seq = 0

    @classmethod
    def create(cls) -> CoreServicesContainer:
        outbox = OutboxBus()
        data_store = PgPluginDataStore()
        audit = CoreAuditService()
        approvals = CoreApprovalService(audit=audit)
        identity = CoreIdentityService()
        ai_gateway = CoreAiGatewayService()
        chat = CoreChatService()
        oplogs = CoreOperationLogService()
        llm_logs = CoreLlmLogService()
        # 用户级 UI 偏好（侧栏菜单顺序等）直写 core_user_ui_prefs 表，不进 L1 pickle 快照。
        user_ui_prefs = CoreUserUiPrefsService()
        # 通知服务只读身份服务的通讯录（解析接收人、把 ID 换成名称），并读用户 UI 偏好取收件人
        # 的界面语言（默认流转按收件人语言渲染，WHTEST-2580）；两者都不在 SERVICE_NAMES 里，
        # 持有引用不会进入 L1 pickle 快照。
        notifications = CoreNotificationService(identity=identity, user_prefs=user_ui_prefs)
        # 项目配置（密钥）同样直写 PG 表、不在 SERVICE_NAMES：它持有互斥锁与主密钥对象。
        project_config = CoreProjectConfigService()
        # 平台模型池（服务商 → 模型）直写 core_ai_providers / core_ai_models，不进 L1 pickle 快照；
        # 网关持有同一个实例做门面，容器上再挂一份方便路由 / CLI 直接取用。
        model_pool = ai_gateway.model_pool
        # 平台 MCP OAuth 2.1 授权服务直写 core_mcp_oauth_* 表，不进 L1 pickle 快照。
        mcp_oauth = CoreMcpOAuthServerService()
        # 外部 MCP 会话级工作区绑定直写 core_mcp_session_projects 表，与 Web UI 当前项目解耦。
        mcp_workspaces = CoreMcpWorkspaceService()
        # Agent 长期记忆直写 core_agent_memories / core_agent_memory_prefs 表，不进 L1 pickle 快照。
        agent_memory = CoreAgentMemoryService()
        # Agent 主动唤醒直写 core_agent_wakeups / core_agent_wakeup_runs 表，不进 L1 pickle 快照。
        agent_wakeups = CoreAgentWakeupService()
        # 流程 SOP 定义直写 core_ai_sops 表，不进 L1 pickle 快照。
        sops = CoreSopService()
        # 会话级 AgentScope 任务看板直写 core_chat_session_tasks 表，不进 L1 pickle 快照。
        chat_session_tasks = CoreChatSessionTasksService()
        # 会话级子智能体运行记录与内部对话直写 core_chat_subagent_runs 表，不进 L1 pickle 快照。
        chat_subagent_runs = CoreChatSubagentRunsService()
        # 基座统一文件管理：元数据直写 core_files、字节落数据目录 files/，不进 L1 pickle 快照。
        files = CoreFileService()
        return cls(
            outbox=outbox,
            data_store=data_store,
            audit=audit,
            approvals=approvals,
            identity=identity,
            ai_gateway=ai_gateway,
            chat=chat,
            oplogs=oplogs,
            llm_logs=llm_logs,
            notifications=notifications,
            project_config=project_config,
            model_pool=model_pool,
            mcp_oauth=mcp_oauth,
            mcp_workspaces=mcp_workspaces,
            agent_memory=agent_memory,
            agent_wakeups=agent_wakeups,
            sops=sops,
            user_ui_prefs=user_ui_prefs,
            chat_session_tasks=chat_session_tasks,
            chat_subagent_runs=chat_subagent_runs,
            files=files,
        )


def build_core_plugins(container: CoreServicesContainer) -> dict[str, Plugin]:
    """Create the L1 `kind='core'` plugins wrapping the authoritative core services."""

    async def setup_identity(ctx: PluginContext, config: dict[str, Any]) -> None:
        ctx.provide("identity", container.identity)
        ctx.provide("projects", container.identity)
        ctx.contribute(
            "nav.item",
            id="projects.nav",
            label="项目",
            order=10,
            permission="project.view",
            contract="nav.item@1",
        )

        def render_projects_page(_host: Any) -> dict[str, Any]:
            items = container.identity.list()
            return {
                "title": "项目与治理",
                "subtitle": "L1 核心治理服务 (wharttest.core.identity)，承载租户/项目/RBAC",
                "blocks": [
                    {
                        "type": "stats",
                        "items": [
                            {"label": "当前租户项目数", "value": len(items)},
                            {"label": "用例总数", "value": sum(item["cases"] for item in items)},
                        ],
                    },
                    {
                        "type": "table",
                        "columns": [
                            {"key": "id", "label": "项目 ID"},
                            {"key": "name", "label": "项目名称"},
                            {"key": "cases", "label": "用例数"},
                        ],
                        "rows": items,
                    },
                ],
            }

        ctx.contribute(
            "page.route",
            id="projects.page",
            label="项目",
            order=10,
            permission="project.view",
            contract="page.route@1",
            data={"path": "/projects", "_render": render_projects_page},
        )

    async def setup_approvals_core(ctx: PluginContext, config: dict[str, Any]) -> None:
        ctx.provide("approvals", container.approvals)

    async def setup_audit_core(ctx: PluginContext, config: dict[str, Any]) -> None:
        ctx.provide("audit", container.audit)

    plugins = [
        Plugin(
            manifest=PluginManifest(
                id="wharttest.core.identity",
                name="身份与项目治理核心服务",
                version="3.0.0",
                kind="core",
                tier="T0",
                required=True,
                provides=["identity", "projects"],
                permissions=[
                    "project.view",
                    "project.write",
                    "project.member.manage",
                    "project.policy.manage",
                    "project.delete",
                ],
                capabilities=["db:schema:core_identity"],
                data=DataSpec(data_class="primary", schema_name="core_identity", retention="keep"),
            ),
            setup=setup_identity,
        ),
        Plugin(
            manifest=PluginManifest(
                id="wharttest.core.approvals",
                name="审批工作流核心服务",
                version="3.0.0",
                kind="core",
                tier="T0",
                required=True,
                provides=["approvals"],
                permissions=["approval.view", "approval.decide"],
                capabilities=["db:schema:core_platform"],
                data=DataSpec(data_class="primary", schema_name="core_platform", retention="keep"),
            ),
            setup=setup_approvals_core,
        ),
        Plugin(
            manifest=PluginManifest(
                id="wharttest.core.audit",
                name="强制审计核心服务",
                version="3.0.0",
                kind="core",
                tier="T0",
                required=True,
                provides=["audit"],
                permissions=["audit.view"],
                capabilities=["db:schema:core_platform"],
                data=DataSpec(data_class="primary", schema_name="core_platform", retention="keep"),
            ),
            setup=setup_audit_core,
        ),
    ]
    return {p.manifest.id: p for p in plugins}
