"""通知事件目录：把平台的写操作映射为语言无关的操作事件键（服务 · 通知管理）。

设计要点：
- 事件键是稳定契约（规则以它引用事件），形如 ``user.invited`` / ``plugin.enabled``；
- 一条路由绑定 = (HTTP 方法, 路由模板, 事件键[, 请求体断言])。``ForcedAuditMiddleware`` 在写请求
  成功后用路由模板查这张表，命中才进入通知服务——没有规则订阅的写请求不产生任何 IO；
- 认证类公开端点（登录）没有请求级身份上下文，由登录路由显式触发 ``auth.*`` 事件；
- 对话工具审批（``tool_approval.decided``）同样由审批路由显式触发：它挂在流式响应上，不能等请求结束；
- 标签 / 动词 / 事实字段的中英文案集中维护在这里，服务端按平台语言渲染标题与正文；
- 事件声明当事人（``subject``）与个人设置栏位（``scope``）：有当事人的事件走默认流转（零配置即发），
  ``none`` 的事件只由管理员规则驱动（NOTIFICATIONS.md §3）；
- T1 插件在清单里声明的事件（``notification.event@1``）由宿主在 worker 启停时登记 / 注销进目录（§11）；
- 只有成功（``< 400``）的写操作产生事件；失败的操作由操作日志与审计留痕。

新增可通知的操作：在 ``EVENTS`` 里登记事件，再在 ``ROUTE_BINDINGS`` 里加一条绑定；
``tests/test_notifications.py`` 会校验每条绑定的路由模板真实存在于控制面。
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import unquote

from wharttest_contracts import PluginNotificationEventSpec
from wharttest_contracts.manifest import MAX_PLUGIN_NOTIFICATION_EVENTS

LEVELS: tuple[str, ...] = ("info", "warning", "critical")

CHANNEL_INAPP = "inapp"
CHANNEL_KINDS: tuple[str, ...] = ("inapp", "email", "webhook")

# 当事人（默认受众）与个人设置的栏位（docs/NOTIFICATIONS.md §3）。
SUBJECTS: tuple[str, ...] = ("actor", "target_user", "project_members", "none")
SCOPES: tuple[str, ...] = ("platform", "project")


@dataclass(frozen=True)
class EventGroup:
    key: str
    label_zh: str
    label_en: str


@dataclass(frozen=True)
class EventSpec:
    """一个可订阅的操作事件。"""

    key: str
    group: str
    label_zh: str
    label_en: str
    """动词短语：正文固定渲染为「{操作人} {动词} {对象}」。"""
    verb_zh: str
    verb_en: str
    level: str = "info"
    """点击通知后跳转的站内路径（空表示没有对应页面）。"""
    link: str = ""
    """正文里要带出的事实字段（语言无关的键，标签见 ``FACT_LABELS``）。"""
    facts: tuple[str, ...] = ()
    """对象类型：决定从哪里取对象 ID / 名称，以及能否把 ID 解析成名称。"""
    target: str = ""
    # 当事人（默认受众）：actor 发起人 / target_user 被操作的成员 / project_members 项目当时的成员 /
    # none 没有具体的人（只走管理员规则）。
    subject: str = "none"
    # 出现在个人设置哪一栏。只对平台自己的事件有意义；插件事件落在哪一栏由宿主按租户算。
    scope: str = "platform"
    # 当事人视角的短文案（个人设置的行名、默认流转通知的标题前缀）；没有默认受众的事件留空。
    self_zh: str = ""
    self_en: str = ""
    """上报事件的插件 id（插件事件才有）。"""
    plugin_id: str = ""
    """事实字段的中英文标签：插件事件按清单声明；没有的键回退显示键名。"""
    fact_labels: dict[str, tuple[str, str]] = field(default_factory=dict)

    @property
    def has_default_audience(self) -> bool:
        return self.subject != "none"


@dataclass(frozen=True)
class RouteBinding:
    method: str
    template: str
    event: str
    """同一模板按请求体区分不同事件时的断言；``None`` 表示无条件命中（排在带断言的绑定之后）。"""
    when: Callable[[dict[str, Any]], bool] | None = None


GROUPS: tuple[EventGroup, ...] = (
    EventGroup("auth", "认证与账号", "Sign-in & account"),
    EventGroup("identity", "用户与组织", "Users & organizations"),
    EventGroup("project", "项目", "Projects"),
    EventGroup("ai", "AI 网关", "AI gateway"),
    EventGroup("approval", "审批", "Approvals"),
    EventGroup("plugin", "插件与授权", "Plugins & licensing"),
    EventGroup("system", "系统配置", "System"),
)

_LINK_USERS = "/app/settings/users"
_LINK_PROJECTS = "/app/projects"
_LINK_MODELS = "/app/settings/models"
_LINK_SOPS = "/app/settings/sops"
_LINK_QUICKCHAT = "/app/settings/quickchat"
_LINK_MCP = "/app/settings/mcp"
_LINK_SKILLS = "/app/settings/skills"
_LINK_APPROVALS = "/app/settings/approvals"
_LINK_PLUGINS = "/app/plugin-market"
# 系统配置事件落到「系统管理 → 存储与数据」（系统配置在那里查看 / 重置）；
# 旧落点 /app/settings/appearance 已只是个人配置弹层的深链入口，不再代表系统配置。
_LINK_SYSTEM = "/app/settings/storage"


def _e(
    key: str,
    group: str,
    label_zh: str,
    label_en: str,
    verb_zh: str,
    verb_en: str,
    *,
    level: str = "info",
    link: str = "",
    facts: tuple[str, ...] = (),
    target: str = "",
    subject: str = "none",
    scope: str = "platform",
    self_zh: str = "",
    self_en: str = "",
) -> EventSpec:
    return EventSpec(
        key=key,
        group=group,
        label_zh=label_zh,
        label_en=label_en,
        verb_zh=verb_zh,
        verb_en=verb_en,
        level=level,
        link=link,
        facts=facts,
        target=target,
        subject=subject,
        scope=scope,
        self_zh=self_zh,
        self_en=self_en,
    )


EVENTS: tuple[EventSpec, ...] = (
    # ---- 认证与账号 ----
    _e("auth.login", "auth", "登录成功", "Signed in", "登录了平台", "signed in", facts=("ip",)),
    _e(
        "auth.login_failed",
        "auth",
        "登录失败",
        "Sign-in failed",
        "登录失败",
        "failed to sign in",
        level="warning",
        facts=("ip",),
    ),
    _e(
        "auth.account_locked",
        "auth",
        "账号被锁定",
        "Account locked",
        "连续登录失败，账号已被锁定",
        "was locked after repeated sign-in failures",
        level="critical",
        facts=("ip",),
    ),
    _e(
        "auth.password_changed",
        "auth",
        "修改密码",
        "Password changed",
        "修改了登录密码",
        "changed their password",
    ),
    _e(
        "user.password_reset",
        "auth",
        "重置成员密码",
        "Member password reset",
        "重置了成员密码",
        "reset the password of member",
        level="warning",
        link=_LINK_USERS,
        target="user",
        subject="target_user",
        self_zh="密码已被重置",
        self_en="Password reset",
    ),
    _e(
        "apikey.created",
        "auth",
        "创建 API Key",
        "API key created",
        "创建了 API Key",
        "created API key",
        target="apikey",
    ),
    _e(
        "apikey.revoked",
        "auth",
        "吊销 API Key",
        "API key revoked",
        "吊销了 API Key",
        "revoked API key",
        level="warning",
        target="apikey",
    ),
    # ---- 用户与组织 ----
    _e(
        "user.invited",
        "identity",
        "新建成员",
        "Member created",
        "新建了成员",
        "created member",
        link=_LINK_USERS,
        facts=("email", "role", "orgName"),
        target="user",
    ),
    _e(
        "user.updated",
        "identity",
        "更新成员",
        "Member updated",
        "更新了成员信息",
        "updated member",
        link=_LINK_USERS,
        target="user",
        subject="target_user",
        self_zh="成员信息已更新",
        self_en="Profile updated",
    ),
    _e(
        "user.role_changed",
        "identity",
        "变更成员角色",
        "Member role changed",
        "变更了成员角色",
        "changed the role of member",
        level="warning",
        link=_LINK_USERS,
        facts=("role",),
        target="user",
        subject="target_user",
        self_zh="角色已变更",
        self_en="Role changed",
    ),
    _e(
        "user.disabled",
        "identity",
        "停用成员",
        "Member disabled",
        "停用了成员",
        "disabled member",
        level="warning",
        link=_LINK_USERS,
        target="user",
    ),
    _e(
        "user.deleted",
        "identity",
        "删除成员",
        "Member deleted",
        "删除了成员",
        "deleted member",
        level="critical",
        link=_LINK_USERS,
        target="user",
    ),
    _e(
        "org.created",
        "identity",
        "创建组织",
        "Organization created",
        "创建了组织",
        "created organization",
        target="org",
    ),
    _e(
        "org.updated",
        "identity",
        "更新组织",
        "Organization updated",
        "更新了组织",
        "updated organization",
        target="org",
    ),
    _e(
        "org.deleted",
        "identity",
        "删除组织",
        "Organization deleted",
        "删除了组织",
        "deleted organization",
        level="critical",
        target="org",
    ),
    _e(
        "role.created",
        "identity",
        "创建角色",
        "Role created",
        "创建了角色",
        "created role",
        link=_LINK_USERS,
        target="role",
    ),
    _e(
        "role.updated",
        "identity",
        "更新角色",
        "Role updated",
        "更新了角色",
        "updated role",
        link=_LINK_USERS,
        target="role",
    ),
    _e(
        "role.permissions_changed",
        "identity",
        "变更角色权限",
        "Role permissions changed",
        "变更了角色权限",
        "changed the permissions of role",
        level="warning",
        link=_LINK_USERS,
        target="role",
    ),
    _e(
        "role.deleted",
        "identity",
        "删除角色",
        "Role deleted",
        "删除了角色",
        "deleted role",
        level="warning",
        link=_LINK_USERS,
        target="role",
    ),
    # ---- 项目 ----
    _e(
        "project.created",
        "project",
        "创建项目",
        "Project created",
        "创建了项目",
        "created project",
        link=_LINK_PROJECTS,
        target="project",
    ),
    _e(
        "project.updated",
        "project",
        "更新项目",
        "Project updated",
        "更新了项目",
        "updated project",
        link=_LINK_PROJECTS,
        target="project",
    ),
    _e(
        "project.policy_updated",
        "project",
        "更新项目策略",
        "Project policy updated",
        "更新了项目策略",
        "updated the project policy",
        link=_LINK_PROJECTS,
        target="project",
    ),
    _e(
        "project.members_updated",
        "project",
        "更新项目成员",
        "Project members updated",
        "更新了项目成员",
        "updated members of project",
        link=_LINK_PROJECTS,
        target="project",
    ),
    _e(
        "project.archived",
        "project",
        "归档项目",
        "Project archived",
        "归档了项目",
        "archived project",
        level="warning",
        link=_LINK_PROJECTS,
        target="project",
        subject="project_members",
        scope="project",
        self_zh="项目已归档",
        self_en="Project archived",
    ),
    _e(
        "project.restored",
        "project",
        "恢复项目",
        "Project restored",
        "恢复了项目",
        "restored project",
        link=_LINK_PROJECTS,
        target="project",
        subject="project_members",
        scope="project",
        self_zh="项目已恢复",
        self_en="Project restored",
    ),
    _e(
        "project.deleted",
        "project",
        "删除项目",
        "Project deleted",
        "删除了项目",
        "deleted project",
        level="critical",
        link=_LINK_PROJECTS,
        target="project",
        subject="project_members",
        scope="project",
        self_zh="项目已删除",
        self_en="Project deleted",
    ),
    _e(
        "project.member_added",
        "project",
        "添加项目成员",
        "Project member added",
        "添加了项目成员",
        "added project member",
        link=_LINK_PROJECTS,
        target="member",
        subject="target_user",
        scope="project",
        self_zh="被加入项目",
        self_en="Added to project",
    ),
    _e(
        "project.member_removed",
        "project",
        "移除项目成员",
        "Project member removed",
        "移除了项目成员",
        "removed project member",
        link=_LINK_PROJECTS,
        target="member",
        subject="target_user",
        scope="project",
        self_zh="被移出项目",
        self_en="Removed from project",
    ),
    _e(
        "project.member_role_changed",
        "project",
        "变更项目成员角色",
        "Project member role changed",
        "变更了项目成员角色",
        "changed the role of a project member",
        level="warning",
        link=_LINK_PROJECTS,
        facts=("role",),
        target="member",
        subject="target_user",
        scope="project",
        self_zh="项目角色已变更",
        self_en="Project role changed",
    ),
    _e(
        "project.owner_changed",
        "project",
        "变更项目负责人",
        "Project owner changed",
        "变更了项目负责人",
        "changed the owner of project",
        link=_LINK_PROJECTS,
        target="member",
        subject="target_user",
        scope="project",
        self_zh="成为项目负责人",
        self_en="Made project owner",
    ),
    # ---- AI 网关 ----
    _e(
        "ai_model.created",
        "ai",
        "新增模型",
        "Model added",
        "在模型池新增了模型",
        "added model",
        link=_LINK_MODELS,
        facts=("provider", "modelId"),
        target="model",
    ),
    _e(
        "ai_model.updated",
        "ai",
        "更新模型",
        "Model updated",
        "更新了模型配置",
        "updated model",
        link=_LINK_MODELS,
        facts=("provider", "modelId"),
        target="model",
    ),
    _e(
        "ai_model.deleted",
        "ai",
        "删除模型",
        "Model deleted",
        "删除了模型",
        "deleted model",
        level="warning",
        link=_LINK_MODELS,
        target="model",
    ),
    _e(
        "ai_routing.changed",
        "ai",
        "变更模块路由",
        "Module routing changed",
        "变更了按模块分配的模型",
        "changed module routing",
        link=_LINK_MODELS,
    ),
    _e(
        "ai_sop.created",
        "ai",
        "创建流程 SOP",
        "Workflow SOP created",
        "创建了流程 SOP",
        "created workflow SOP",
        link=_LINK_SOPS,
        target="sop",
    ),
    _e(
        "ai_sop.updated",
        "ai",
        "更新流程 SOP",
        "Workflow SOP updated",
        "更新了流程 SOP",
        "updated workflow SOP",
        link=_LINK_SOPS,
        target="sop",
    ),
    _e(
        "ai_sop.deleted",
        "ai",
        "删除流程 SOP",
        "Workflow SOP deleted",
        "删除了流程 SOP",
        "deleted workflow SOP",
        level="warning",
        link=_LINK_SOPS,
        target="sop",
    ),
    _e(
        "ai_sop.default_changed",
        "ai",
        "切换默认流程 SOP",
        "Default workflow SOP changed",
        "切换了默认流程 SOP",
        "changed the default workflow SOP",
        link=_LINK_SOPS,
        target="sop",
    ),
    _e(
        "quickchat.changed",
        "ai",
        "变更快捷对话配置",
        "Quick chat config changed",
        "变更了快捷对话配置",
        "changed the quick chat configuration",
        link=_LINK_QUICKCHAT,
    ),
    _e(
        "mcp_server.created",
        "ai",
        "添加 MCP 服务",
        "MCP server added",
        "添加了 MCP 服务",
        "added MCP server",
        link=_LINK_MCP,
        facts=("transport",),
        target="mcp",
    ),
    _e(
        "mcp_server.updated",
        "ai",
        "更新 MCP 服务",
        "MCP server updated",
        "更新了 MCP 服务",
        "updated MCP server",
        link=_LINK_MCP,
        target="mcp",
    ),
    _e(
        "mcp_server.deleted",
        "ai",
        "删除 MCP 服务",
        "MCP server deleted",
        "删除了 MCP 服务",
        "deleted MCP server",
        level="warning",
        link=_LINK_MCP,
        target="mcp",
    ),
    _e(
        "mcp_server.toggled",
        "ai",
        "启停 MCP 服务",
        "MCP server toggled",
        "启停了 MCP 服务",
        "toggled MCP server",
        link=_LINK_MCP,
        target="mcp",
    ),
    _e(
        "platform_mcp.toggled",
        "ai",
        "启停平台 MCP",
        "Platform MCP toggled",
        "启停了平台 MCP",
        "toggled the platform MCP",
        link=_LINK_MCP,
    ),
    _e(
        "platform_mcp.token_reset",
        "ai",
        "重置平台 MCP 令牌",
        "Platform MCP token reset",
        "重置了平台 MCP 访问令牌",
        "reset the platform MCP access token",
        level="critical",
        link=_LINK_MCP,
    ),
    _e(
        "platform_mcp.tool_toggled",
        "ai",
        "启停平台 MCP 工具",
        "Platform MCP tool toggled",
        "启停了平台 MCP 工具",
        "toggled the platform MCP tool",
        link=_LINK_MCP,
        target="tool",
    ),
    _e(
        "skill.created",
        "ai",
        "新增 Skill",
        "Skill added",
        "新增了 Skill",
        "added skill",
        link=_LINK_SKILLS,
        target="skill",
    ),
    _e(
        "skill.installed",
        "ai",
        "安装 Skill",
        "Skill installed",
        "从 SkillHub 安装了 Skill",
        "installed skill",
        link=_LINK_SKILLS,
        target="skill",
    ),
    _e(
        "skill.toggled",
        "ai",
        "启停 Skill",
        "Skill toggled",
        "启停了 Skill",
        "toggled skill",
        link=_LINK_SKILLS,
        target="skill",
    ),
    _e(
        "skill.deleted",
        "ai",
        "删除 Skill",
        "Skill deleted",
        "删除了 Skill",
        "deleted skill",
        level="warning",
        link=_LINK_SKILLS,
        target="skill",
    ),
    _e(
        "skillhub.changed",
        "ai",
        "变更 SkillHub 配置",
        "SkillHub config changed",
        "变更了 SkillHub 配置",
        "changed the SkillHub configuration",
        link=_LINK_SKILLS,
    ),
    _e(
        "tool_approval_rules.changed",
        "ai",
        "变更工具审批规则",
        "Tool approval rules changed",
        "变更了工具审批规则",
        "changed the tool approval rules",
        level="warning",
        link=_LINK_APPROVALS,
    ),
    # ---- 对话工具审批 ----
    _e(
        "tool_approval.decided",
        "approval",
        "对话工具审批决定",
        "Chat tool approval decided",
        "对对话中的工具调用做出了审批决定",
        "decided a chat tool approval",
        target="session",
        facts=("decision",),
    ),
    # 触发点在 chat_routes.py：流式路由（发消息 / 审批恢复）由旁路观察器 _observed 包住、从事件流
    # 里认「待审批」，非流式应答由 _pending_approval_cards 扫待审批卡片，两条路都汇到
    # _notify_approval_requested 发给会话的主人；不绑路由，原因与 tool_approval.decided 相同
    # （对话审批挂在流式响应上，不能等请求结束）。
    _e(
        "tool_approval.requested",
        "approval",
        "对话工具待审批",
        "Chat tool approval requested",
        "需要你审批对话中的工具调用",
        "has a chat tool approval waiting for you",
        level="warning",
        link="/app/chat",
        target="session",
        facts=("tool",),
        subject="actor",
    ),
    # ---- 主动唤醒回合收尾（proactive_runtime 显式触发；与对话审批一样不绑路由） ----
    _e(
        "wakeup.turn_completed",
        "ai",
        "主动唤醒结果（系统推送）",
        "Proactive wakeup result",
        "完成了一次主动唤醒",
        "completed a proactive wakeup",
        link="/app/chat",
        facts=("summary",),
        target="session",
        subject="target_user",
    ),
    _e(
        "wakeup.turn_failed",
        "ai",
        "主动唤醒执行失败",
        "Proactive wakeup failed",
        "一次主动唤醒执行失败",
        "failed to run a proactive wakeup",
        level="warning",
        link="/app/chat",
        facts=("summary",),
        target="session",
        subject="target_user",
    ),
    # ---- 插件与授权 ----
    _e(
        "plugin.installed",
        "plugin",
        "安装插件",
        "Plugin installed",
        "安装了插件",
        "installed plugin",
        link=_LINK_PLUGINS,
        facts=("version",),
        target="plugin",
    ),
    _e(
        "plugin.enabled",
        "plugin",
        "启用插件",
        "Plugin enabled",
        "启用了插件",
        "enabled plugin",
        link=_LINK_PLUGINS,
        target="plugin",
    ),
    _e(
        "plugin.disabled",
        "plugin",
        "停用插件",
        "Plugin disabled",
        "停用了插件",
        "disabled plugin",
        level="warning",
        link=_LINK_PLUGINS,
        target="plugin",
    ),
    _e(
        "plugin.uninstalled",
        "plugin",
        "卸载插件",
        "Plugin uninstalled",
        "卸载了插件",
        "uninstalled plugin",
        level="warning",
        link=_LINK_PLUGINS,
        target="plugin",
    ),
    _e(
        "plugin.upgraded",
        "plugin",
        "升级插件",
        "Plugin upgraded",
        "升级了插件",
        "upgraded plugin",
        link=_LINK_PLUGINS,
        facts=("version",),
        target="plugin",
    ),
    _e(
        "plugin.rolled_back",
        "plugin",
        "回滚插件",
        "Plugin rolled back",
        "回滚了插件版本",
        "rolled back plugin",
        link=_LINK_PLUGINS,
        facts=("version",),
        target="plugin",
    ),
    _e(
        "plugin.batch_changed",
        "plugin",
        "批量操作插件",
        "Plugins batch-updated",
        "批量操作了插件",
        "batch-updated plugins",
        link=_LINK_PLUGINS,
        facts=("action", "count"),
    ),
    # ---- 系统配置 ----
    _e(
        "system.config_changed",
        "system",
        "变更系统配置",
        "System config changed",
        "变更了系统配置",
        "changed the system configuration",
        level="warning",
        link=_LINK_SYSTEM,
    ),
    _e(
        "system.config_reset",
        "system",
        "重置系统配置",
        "System config reset",
        "重置了系统配置",
        "reset the system configuration",
        level="warning",
        link=_LINK_SYSTEM,
    ),
)

_STATIC_EVENTS_BY_KEY: dict[str, EventSpec] = {spec.key: spec for spec in EVENTS}

# 插件事件登记表（docs/NOTIFICATIONS.md §11.1）：plugin_id -> (分组, 条目)。
# 宿主在 T1 插件 worker 启停时登记 / 注销；停用或卸载后引用它的规则与订阅保持不变、只是不再生效，
# 重新启用即恢复，与「下线一个事件」同一口径。
_PLUGIN_EVENTS: dict[str, tuple[EventGroup, tuple[EventSpec, ...]]] = {}
_REGISTRY_LOCK = threading.RLock()
# 目录规模上限：防止清单或注册风暴把目录与下发载荷撑爆（单个插件的事件条数由契约限制）。
_MAX_PLUGIN_GROUPS = 200


def plugin_event_key(plugin_id: str, key: str) -> str:
    """插件事件进目录后的完整键（如 ``com.wharttest.api-testing/run.finished``）。"""
    return f"{plugin_id}/{key}"


def plugin_group_key(plugin_id: str) -> str:
    """插件事件分组的键（分组名是插件名，见 ``register_plugin_events``）。"""
    return f"plugin:{plugin_id}"


def specs_from_manifest(events: Sequence[PluginNotificationEventSpec]) -> tuple[EventSpec, ...]:
    """清单 ``notifications.events`` -> 目录条目（键、分组、当事人、插件 id 由 register_plugin_events 再冠上）。"""
    specs: list[EventSpec] = []
    for event in events:
        # 契约层保证 title 非空；仍按「中文标题 -> 英文标题 -> 键」回退，兼容绕过契约的构造与将来放宽。
        label_zh = event.title or event.title_en or event.key
        label_en = event.title_en or event.title or event.key
        fact_labels = {
            fact.key: (fact.label or fact.key, fact.label_en or fact.label or fact.key)
            for fact in event.facts
        }
        specs.append(
            EventSpec(
                key=event.key,
                group="",
                label_zh=label_zh,
                label_en=label_en,
                verb_zh=label_zh,
                verb_en=label_en,
                level=event.level,
                link=event.link,
                facts=tuple(fact.key for fact in event.facts),
                fact_labels=fact_labels,
                subject="actor",
            )
        )
    return tuple(specs)


def _rebuild_events_by_key() -> None:
    """整体重建键索引后原子替换（copy-on-write）：读路径不加锁，只做一次 dict.get。

    静态事件优先；插件事件键带 ``/``，结构上不会与静态键相撞，撞了也不许覆盖静态目录。
    """
    merged: dict[str, EventSpec] = dict(_STATIC_EVENTS_BY_KEY)
    for plugin_id in sorted(_PLUGIN_EVENTS):
        for spec in _PLUGIN_EVENTS[plugin_id][1]:
            merged.setdefault(spec.key, spec)
    global _EVENTS_BY_KEY
    _EVENTS_BY_KEY = merged


def register_plugin_events(
    plugin_id: str,
    plugin_name: str,
    specs: Sequence[EventSpec],
    *,
    plugin_name_en: str = "",
) -> None:
    """登记一个 T1 插件声明的事件（``notification.event@1``）。重复登记先替换旧的。

    清单只有中文 ``name``，英文名从插件导航槽位的 ``data.labelEn`` 取（真机没有就空着，
    分组英文标签回退中文名）。
    """
    if not plugin_id:
        raise ValueError("plugin_id must not be empty")
    if len({spec.key for spec in specs}) != len(specs):
        raise ValueError(f"duplicate event keys for plugin {plugin_id}")
    if len(specs) > MAX_PLUGIN_NOTIFICATION_EVENTS:
        raise ValueError(f"plugin {plugin_id} declares too many events")
    # 分组名回退插件 id：名字为空时两边都回退，分组仍要可显示、可排序；英文名只含空白按没传处理。
    group_label = plugin_name or plugin_id
    group = EventGroup(plugin_group_key(plugin_id), group_label, plugin_name_en.strip() or group_label)
    entries = tuple(
        replace(
            spec,
            key=plugin_event_key(plugin_id, spec.key),
            group=group.key,
            subject="actor",
            plugin_id=plugin_id,
        )
        for spec in specs
    )
    with _REGISTRY_LOCK:
        if plugin_id not in _PLUGIN_EVENTS and len(_PLUGIN_EVENTS) >= _MAX_PLUGIN_GROUPS:
            raise ValueError(f"too many plugins with notification events (>{_MAX_PLUGIN_GROUPS})")
        _PLUGIN_EVENTS[plugin_id] = (group, entries)
        _rebuild_events_by_key()


def unregister_plugin_events(plugin_id: str) -> None:
    """插件停用 / 卸载时注销；没登记过则无操作。"""
    with _REGISTRY_LOCK:
        if _PLUGIN_EVENTS.pop(plugin_id, None) is not None:
            _rebuild_events_by_key()


def registered_plugin_events(plugin_id: str) -> tuple[EventSpec, ...]:
    """该插件当前登记的事件条目（键已冠上插件 id）。"""
    with _REGISTRY_LOCK:
        entry = _PLUGIN_EVENTS.get(plugin_id)
        return entry[1] if entry is not None else ()


def all_events() -> tuple[EventSpec, ...]:
    """静态事件 + 插件事件（插件事件按分组键的字符串顺序、再按登记顺序）。"""
    with _REGISTRY_LOCK:
        plugin_specs: list[EventSpec] = []
        for plugin_id in sorted(_PLUGIN_EVENTS):
            plugin_specs.extend(_PLUGIN_EVENTS[plugin_id][1])
    return (*EVENTS, *plugin_specs)


def all_groups() -> tuple[EventGroup, ...]:
    """静态分组 + 插件分组（按分组键排序）。"""
    with _REGISTRY_LOCK:
        plugin_groups = tuple(_PLUGIN_EVENTS[plugin_id][0] for plugin_id in sorted(_PLUGIN_EVENTS))
    return (*GROUPS, *plugin_groups)


_EVENTS_BY_KEY: dict[str, EventSpec] = dict(_STATIC_EVENTS_BY_KEY)


def _has(key: str) -> Callable[[dict[str, Any]], bool]:
    return lambda body: key in body


def _status_disabled(body: dict[str, Any]) -> bool:
    return body.get("status") == "disabled"


ROUTE_BINDINGS: tuple[RouteBinding, ...] = (
    # ---- 认证与账号（change-password 是非公开端点，由中间件统一触发） ----
    RouteBinding("POST", "/api/v1/auth/change-password", "auth.password_changed"),
    RouteBinding("POST", "/api/v1/api-keys", "apikey.created"),
    RouteBinding("DELETE", "/api/v1/api-keys/{key_id}", "apikey.revoked"),
    # ---- 用户与组织 ----
    RouteBinding("POST", "/api/v1/users/invite", "user.invited"),
    # 同一模板按请求体细分：停用 > 角色变更 > 一般更新。带断言的绑定必须排在无条件绑定之前。
    RouteBinding("PUT", "/api/v1/users/{user_id}", "user.disabled", _status_disabled),
    RouteBinding("PATCH", "/api/v1/users/{user_id}", "user.disabled", _status_disabled),
    RouteBinding("PUT", "/api/v1/users/{user_id}", "user.role_changed", _has("role")),
    RouteBinding("PATCH", "/api/v1/users/{user_id}", "user.role_changed", _has("role")),
    RouteBinding("PUT", "/api/v1/users/{user_id}", "user.updated"),
    RouteBinding("PATCH", "/api/v1/users/{user_id}", "user.updated"),
    RouteBinding("POST", "/api/v1/users/{user_id}/reset-password", "user.password_reset"),
    RouteBinding("DELETE", "/api/v1/users/{user_id}", "user.deleted"),
    RouteBinding("POST", "/api/v1/organizations", "org.created"),
    RouteBinding("PUT", "/api/v1/organizations/{org_id}", "org.updated"),
    RouteBinding("DELETE", "/api/v1/organizations/{org_id}", "org.deleted"),
    RouteBinding("POST", "/api/v1/roles", "role.created"),
    RouteBinding("PUT", "/api/v1/roles/{role_id}", "role.permissions_changed", _has("permissions")),
    RouteBinding("PUT", "/api/v1/roles/{role_id}", "role.updated"),
    RouteBinding("DELETE", "/api/v1/roles/{role_id}", "role.deleted"),
    # ---- 项目 ----
    RouteBinding("POST", "/api/v1/projects", "project.created"),
    RouteBinding("PUT", "/api/v1/projects/{project_id}", "project.updated"),
    RouteBinding("PUT", "/api/v1/projects/{project_id}/policy", "project.policy_updated"),
    # 增量 opt-in 与整份策略更新同属「更新项目策略」：订阅了策略更新的规则同样要收到（WHTEST-752）。
    RouteBinding(
        "PUT", "/api/v1/projects/{project_id}/policy/plugins/{plugin_id}", "project.policy_updated"
    ),
    RouteBinding("PUT", "/api/v1/projects/{project_id}/members", "project.members_updated"),
    RouteBinding("DELETE", "/api/v1/projects/{project_id}", "project.deleted"),
    RouteBinding("POST", "/api/v1/projects/{project_id}/archive", "project.archived"),
    RouteBinding("POST", "/api/v1/projects/{project_id}/restore", "project.restored"),
    RouteBinding("POST", "/api/v1/projects/{project_id}/members", "project.member_added"),
    RouteBinding(
        "DELETE", "/api/v1/projects/{project_id}/members/{member_name}", "project.member_removed"
    ),
    RouteBinding(
        "PUT", "/api/v1/projects/{project_id}/members/{member_name}/owner", "project.owner_changed"
    ),
    # ---- AI 网关 ----
    RouteBinding("POST", "/api/v1/ai/models", "ai_model.created"),
    RouteBinding("PUT", "/api/v1/ai/models/{model_id}", "ai_model.updated"),
    RouteBinding("DELETE", "/api/v1/ai/models/{model_id}", "ai_model.deleted"),
    RouteBinding("PUT", "/api/v1/ai/module-routing", "ai_routing.changed"),
    RouteBinding("POST", "/api/v1/ai/sops", "ai_sop.created"),
    RouteBinding("PUT", "/api/v1/ai/sops/{sop_id}", "ai_sop.updated"),
    RouteBinding("POST", "/api/v1/ai/sops/{sop_id}/duplicate", "ai_sop.created"),
    RouteBinding("POST", "/api/v1/ai/sops/{sop_id}/default", "ai_sop.default_changed"),
    RouteBinding("DELETE", "/api/v1/ai/sops/{sop_id}", "ai_sop.deleted"),
    RouteBinding("PUT", "/api/v1/ai/quickchat-config", "quickchat.changed"),
    RouteBinding("POST", "/api/v1/ai/mcp/external", "mcp_server.created"),
    RouteBinding("PUT", "/api/v1/ai/mcp/external/{server_id}", "mcp_server.updated"),
    RouteBinding("DELETE", "/api/v1/ai/mcp/external/{server_id}", "mcp_server.deleted"),
    RouteBinding("POST", "/api/v1/ai/mcp/external/{server_id}/toggle", "mcp_server.toggled"),
    RouteBinding("POST", "/api/v1/ai/mcp/platform/toggle", "platform_mcp.toggled"),
    RouteBinding("POST", "/api/v1/ai/mcp/platform/regenerate-token", "platform_mcp.token_reset"),
    RouteBinding(
        "POST", "/api/v1/ai/mcp/platform/tools/{tool_name}/toggle", "platform_mcp.tool_toggled"
    ),
    RouteBinding("POST", "/api/v1/ai/skills", "skill.created"),
    RouteBinding("POST", "/api/v1/ai/skills/store/{skill_id}/install", "skill.installed"),
    RouteBinding("POST", "/api/v1/ai/skills/{skill_id}/toggle", "skill.toggled"),
    RouteBinding("DELETE", "/api/v1/ai/skills/{skill_id}", "skill.deleted"),
    RouteBinding("PUT", "/api/v1/ai/skills/store/settings", "skillhub.changed"),
    RouteBinding("PUT", "/api/v1/ai/tool-approval-rules", "tool_approval_rules.changed"),
    # ---- 对话工具审批（tool_approval.decided 不在这里绑定：两条审批路由是流式的，事件由路由显式触发） ----
    # ---- 插件与授权 ----
    RouteBinding("POST", "/api/v1/plugins/install", "plugin.installed"),
    RouteBinding("POST", "/api/v1/plugins/install-offline", "plugin.installed"),
    RouteBinding("POST", "/api/v1/plugins/{plugin_id}/enable", "plugin.enabled"),
    RouteBinding("POST", "/api/v1/plugins/{plugin_id}/disable", "plugin.disabled"),
    RouteBinding("POST", "/api/v1/plugins/{plugin_id}/uninstall", "plugin.uninstalled"),
    RouteBinding("DELETE", "/api/v1/plugins/{plugin_id}", "plugin.uninstalled"),
    RouteBinding("POST", "/api/v1/plugins/{plugin_id}/upgrade", "plugin.upgraded"),
    RouteBinding("POST", "/api/v1/plugins/{plugin_id}/rollback", "plugin.rolled_back"),
    RouteBinding("POST", "/api/v1/plugins/batch", "plugin.batch_changed"),
    # ---- 系统配置 ----
    RouteBinding("PUT", "/api/v1/system/config", "system.config_changed"),
    RouteBinding("POST", "/api/v1/system/config/reset", "system.config_reset"),
)

_BINDINGS_BY_ROUTE: dict[tuple[str, str], tuple[RouteBinding, ...]] = {}
for _binding in ROUTE_BINDINGS:
    _BINDINGS_BY_ROUTE.setdefault((_binding.method, _binding.template), ())
    _BINDINGS_BY_ROUTE[(_binding.method, _binding.template)] += (_binding,)


# 事实字段的语言无关键 → (中文, 英文) 标签。值一律取请求体 / 路径参数里的同名标量。
FACT_LABELS: dict[str, tuple[str, str]] = {
    "ip": ("来源 IP", "Source IP"),
    "email": ("邮箱", "Email"),
    "role": ("角色", "Role"),
    "orgName": ("组织", "Org"),
    "provider": ("服务商", "Provider"),
    "modelId": ("模型", "Model"),
    "transport": ("传输", "Transport"),
    "version": ("版本", "Version"),
    "decision": ("结论", "Decision"),
    "action": ("动作", "Action"),
    "count": ("数量", "Count"),
    "tool": ("工具", "Tool"),
    "summary": ("结果摘要", "Result summary"),
}

# 对象名称优先取请求体里的这些字段（按顺序），取不到再尝试按 ID 解析。
TARGET_NAME_FIELDS: dict[str, tuple[str, ...]] = {
    "user": ("displayName", "email"),
    "org": ("name",),
    "role": ("name",),
    "project": ("name",),
    "member": ("name", "memberName"),
    "model": ("name", "modelId"),
    "mcp": ("name",),
    "skill": ("name",),
    "sop": ("name",),
    "apikey": ("name",),
    "plugin": ("name", "pluginName", "pluginId"),
}

# 这些对象类型的 ID 可以在事件发生后解析出名称（更新 / 启停后对象仍然存在）。
RESOLVABLE_TARGETS: frozenset[str] = frozenset({"user", "org", "role", "project"})

# 对象 ID 不在路径参数里时，改从请求体取。
_TARGET_BODY_ID: dict[str, str] = {
    "apikey": "name",
    "session": "sessionId",
    # 安装 / 离线安装的请求体都带 pluginId：不同插件必须各自成对象，不能折叠成同一条通知。
    "plugin": "pluginId",
}

# 路径上只带一个对象 ID 的「单对象」路由（更新 / 删除）。删除执行完对象已经不存在，名称没法在请求
# 结束后解析，所以要在请求执行前先取出来。模板必须与控制面真实路由一致（测试会校验每条绑定）。
_SINGLE_OBJECT_ROUTES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"^/api/v1/users/([^/]+)$"), "/api/v1/users/{user_id}", "user"),
    (re.compile(r"^/api/v1/roles/([^/]+)$"), "/api/v1/roles/{role_id}", "role"),
    (re.compile(r"^/api/v1/organizations/([^/]+)$"), "/api/v1/organizations/{org_id}", "org"),
    (re.compile(r"^/api/v1/projects/([^/]+)$"), "/api/v1/projects/{project_id}", "project"),
)


def single_object_route(method: str, path: str) -> tuple[str, str, str] | None:
    """按真实路径认出「单对象」路由：返回 (路由模板, 对象类型, 解码后的对象 ID)，否则返回 None。

    请求还没进入路由时拿不到 ``scope["route"]``，所以用路径正则先认出来；只有该路由的事件
    确实可能被规则订阅时才返回，调用方据此决定要不要在请求执行前解析对象名称（未命中零开销）。
    """
    for pattern, template, kind in _SINGLE_OBJECT_ROUTES:
        matched = pattern.match(path)
        if matched and events_for_route(method, template):
            return template, kind, unquote(matched.group(1))
    return None


def event_spec(key: str) -> EventSpec | None:
    return _EVENTS_BY_KEY.get(key)


def events_for_route(method: str, template: str) -> tuple[str, ...]:
    """该路由模板可能产生的全部事件键（带断言的变体一并返回，供「是否有规则订阅」预判）。"""
    return tuple(
        binding.event for binding in _BINDINGS_BY_ROUTE.get((method.upper(), template), ())
    )


def plugin_ids_with_events() -> tuple[str, ...]:
    """当前登记了通知事件的插件 id（排序）。"""
    with _REGISTRY_LOCK:
        return tuple(sorted(_PLUGIN_EVENTS))


def route_has_default_audience(method: str, template: str) -> bool:
    """该路由可能产生的事件里有没有带默认受众的。中间件据此决定：没有规则订阅时还要不要继续走通知链路。"""
    return any(
        (spec := event_spec(key)) is not None and spec.has_default_audience
        for key in events_for_route(method, template)
    )


def match_route(method: str, template: str, body: Any) -> str | None:
    """把一次写操作映射为事件键；没有登记的路由返回 None。带断言的绑定先于无条件绑定匹配。"""
    for binding in _BINDINGS_BY_ROUTE.get((method.upper(), template), ()):
        if binding.when is None:
            return binding.event
        if binding.when(body if isinstance(body, dict) else {}):
            return binding.event
    return None


def catalog_payload() -> dict[str, Any]:
    """供规则编辑器使用的事件目录（中英双语一次下发，切换语言不必重新请求）。"""
    return {
        "groups": [
            {"key": group.key, "label": {"zh": group.label_zh, "en": group.label_en}}
            for group in all_groups()
        ],
        "events": [
            {
                "key": spec.key,
                "group": spec.group,
                "label": {"zh": spec.label_zh, "en": spec.label_en},
                "level": spec.level,
                "link": spec.link,
                "subject": spec.subject,
                "self": {"zh": spec.self_zh, "en": spec.self_en},
            }
            for spec in all_events()
        ],
        "levels": list(LEVELS),
    }
