from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

from agentscope.message import Base64Source, DataBlock, TextBlock, ToolResultState
from agentscope.permission import (
    PermissionBehavior,
    PermissionContext,
    PermissionDecision,
    PermissionMode,
)
from agentscope.tool import FunctionTool, ToolBase, ToolChunk, Toolkit

# SkillViewer 未在 agentscope.tool 顶层再导出，只能从内置模块取（策略感知版继承用）。
from agentscope.tool._builtin import SkillViewer
from pydantic import ValidationError
from wharttest_contracts import ExecutionTarget, ServiceError

from .builtin_tools import build_builtin_platform_tools
from .memory_middleware import SELF_MANAGED_MEMORY_WRITE_TOOLS
from .plugin_ai_tools import plugin_tool_host_context
from .project_context_tools import EXTERNAL_MCP_ONLY_TOOL_NAMES
from .project_environments_tools import (
    PROJECT_ENVIRONMENTS_TOOL_NAME,
    build_project_environments_tool,
)
from .project_tool_scope import (
    ChatToolScopes,
    ProjectScopeEntry,
    authorized_projects_for_plugin_tool,
    build_accessible_projects_tool,
    inject_project_id_schema,
    is_builtin_platform_tool_allowed_in_scopes,
    is_plugin_owned_tool,
    is_plugin_tool_allowed_without_projects,
    resolve_plugin_tool_target_project,
    resolve_runtime_user_id,
)
from .schema_sanitize import (
    sanitize_tool_description,
    sanitize_tool_name,
    sanitize_tool_schema,
)
from .skill_admin_tools import build_skill_admin_tools
from .skill_bridge import (
    SkillUsageMiddleware,
    WHartTestSkillLoader,
    build_skill_runtime_tools,
)
from .tools import McpToolBus, ToolDefinition, get_platform_tool_owner
from .ui_browser_tools import SELF_MANAGED_UI_BROWSER_SESSION_TOOLS
from .wakeup_tools import SELF_MANAGED_WAKEUP_WRITE_TOOLS

_POLICY_TO_BEHAVIOR: dict[str, PermissionBehavior] = {
    "自动通过": PermissionBehavior.ALLOW,
    "allow": PermissionBehavior.ALLOW,
    "需审批": PermissionBehavior.ASK,
    "ask": PermissionBehavior.ASK,
    "禁止": PermissionBehavior.DENY,
    "deny": PermissionBehavior.DENY,
}

_META_KEY_PREFIX = "__meta__:"
# 前缀规则（prefix:* / prefix-off:*）已随 WHTEST-1348 下线：存量规则行在解码时直接忽略，
# 不许它们伪装成显式工具规则继续生效。cmd: 是更早的遗留命名空间，同批忽略（WHTEST-1774）。
_PREFIX_KEY = "prefix:"
_PREFIX_OFF_KEY = "prefix-off:"
_LEGACY_CMD_KEY = "cmd:"
# `resolve_tool_permission` reports this reason when a write tool is asked for only because of
# the default global policy — the one case a plugin AI job may lift (see `_wrap_platform_tool`).
_DEFAULT_WRITE_ASK_REASON = "Global policy: 写操作需审批"
# 同一个工具经多个候选键（如外部 MCP 的「服务:工具」与裸工具名）配了互相冲突的策略时取最严格者：
# 显式设了「需审批」的工具，不能被另一键上的「自动通过」放开（WHTEST-1255，fail-closed）。
_POLICY_STRICTNESS: dict[PermissionBehavior, int] = {
    PermissionBehavior.ALLOW: 0,
    PermissionBehavior.ASK: 1,
    PermissionBehavior.DENY: 2,
}


def _policy_behavior(policy: str) -> PermissionBehavior:
    text = policy.strip()
    fallback = _POLICY_TO_BEHAVIOR.get(text, PermissionBehavior.ASK)
    return _POLICY_TO_BEHAVIOR.get(text.lower(), fallback)


_RULE_KIND_BY_BEHAVIOR: dict[PermissionBehavior, str] = {
    PermissionBehavior.DENY: "deny",
    PermissionBehavior.ASK: "ask",
    PermissionBehavior.ALLOW: "allow",
}


def _decode_tool_level_rules(
    rules_list: list[Any],
    *,
    source: Literal["platform", "external_mcp"],
) -> dict[str, str]:
    """拆出规则清单里作用于「整个工具」的显式工具规则，按 tool 原样作键。

    同一工具经多个候选键各配一条策略时由调用方按候选键逐个取值再比严格度（WHTEST-1255）。
    下线的前缀规则键（prefix:* / prefix-off:*）与更早的 cmd: 命名空间在解码时直接忽略。
    """
    explicit_map: dict[str, str] = {}
    for entry in rules_list:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("tool") or "").strip()
        if not key or key.startswith(_META_KEY_PREFIX):
            continue
        if source == "external_mcp" and (
            str(entry.get("category") or "").strip() == "执行节点" or key.startswith("node:")
        ):
            continue
        if key.startswith(_PREFIX_OFF_KEY) or key.startswith(_PREFIX_KEY) or key.startswith(
            _LEGACY_CMD_KEY
        ):
            continue
        policy = str(entry.get("policy") or "").strip()
        if policy:
            explicit_map[key] = policy
    return explicit_map

_NON_INTERACTIVE_TOOL_CTX: ContextVar[bool] = ContextVar(
    "_wharttest_non_interactive_tools",
    default=False,
)


@contextmanager
def non_interactive_tool_context() -> Iterator[None]:
    """Mark the current async task as non-interactive (ASK decisions fail closed to DENY)."""
    token = _NON_INTERACTIVE_TOOL_CTX.set(True)
    try:
        yield
    finally:
        _NON_INTERACTIVE_TOOL_CTX.reset(token)


def is_non_interactive_tool_context() -> bool:
    """Return True when tool permission evaluation is running inside a non-interactive subagent."""
    return bool(_NON_INTERACTIVE_TOOL_CTX.get())


@dataclass(frozen=True)
class ToolMeta:
    """Display and audit metadata for a registered AgentScope tool."""

    name: str
    display_name: str
    source: Literal["platform", "external_mcp"]
    mode: Literal["读", "写"]
    server_id: str | None = None
    raw_tool_name: str | None = None
    rule_keys: tuple[str, ...] = ()


@dataclass
class BuiltToolkit:
    """Container pairing an AgentScope Toolkit with its permission context and UI metadata."""

    toolkit: Toolkit
    permission_context: PermissionContext
    tool_meta: dict[str, ToolMeta]
    has_dynamic_tools: bool = False
    skill_loader: WHartTestSkillLoader | None = None
    node_info: dict[str, Any] | None = None


def resolve_tool_permission(
    *,
    tool_name: str,
    candidate_rule_keys: tuple[str, ...],
    source: Literal["platform", "external_mcp"],
    mode: Literal["读", "写"],
    tool_approval_flag: Literal["always", "never"],
    approval_config: dict[str, Any] | None,
) -> PermissionDecision:
    """Resolve static permission decision from WHartTest tool approval settings."""
    cfg = approval_config if isinstance(approval_config, dict) else {}
    default_policy = str(cfg.get("defaultPolicy") or "写操作需审批").strip()
    rules_list = cfg.get("rules") if isinstance(cfg.get("rules"), list) else []
    explicit_map = _decode_tool_level_rules(rules_list, source=source)

    ordered_candidates = (
        (*candidate_rule_keys, tool_name)
        if candidate_rule_keys
        else (tool_name,)
    )
    # 先按全部候选键收集工具行策略的所有命中，再统一取最严格者（WHTEST-1255）：
    # 同一工具经多个规则键配置了互相冲突的策略（如外部 MCP 的裸名与「服务:工具」键）时，
    # 不能在首个命中候选上就用 ALLOW 短路——禁止 > 需审批 > 自动通过的比较要覆盖跨键
    # 并存的工具行策略，否则装配期的放行会在规则被删后静默放开审批闸门。
    best: tuple[PermissionBehavior, str] | None = None
    for candidate in ordered_candidates:
        if not candidate:
            continue
        explicit_policy = explicit_map.get(candidate, "")
        if not explicit_policy:
            continue
        behavior = _policy_behavior(explicit_policy)
        matched = f"{_RULE_KIND_BY_BEHAVIOR[behavior]} rule for {candidate}"
        if best is None or _POLICY_STRICTNESS[behavior] > _POLICY_STRICTNESS[best[0]]:
            best = (behavior, matched)
    if best is not None:
        behavior, matched = best
        if behavior == PermissionBehavior.DENY:
            return PermissionDecision(
                behavior=PermissionBehavior.DENY,
                message=f"工具 {tool_name} 已被平台安全策略禁止执行。",
                decision_reason=f"Matched {matched}",
            )
        if behavior == PermissionBehavior.ASK:
            return PermissionDecision(
                behavior=PermissionBehavior.ASK,
                message=f"工具 {tool_name} 需要人工审批后方可执行。",
                decision_reason=f"Matched {matched}",
                bypass_immune=True,
            )
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message=f"工具 {tool_name} 已配置为自动通过。",
            decision_reason=f"Matched {matched}",
        )

    # 全局「全部自动通过」是最宽松档：显式 ask/deny 规则仍然优先，只有未被规则覆盖的
    # 工具（包括声明 approval='always' 的高危工具）才直接放行。
    if tool_approval_flag == "always" and default_policy != "全部自动通过":
        return PermissionDecision(
            behavior=PermissionBehavior.ASK,
            message=f"高危工具 {tool_name} 必须经过审批确认后执行。",
            decision_reason="Tool declares approval='always'",
            bypass_immune=True,
        )

    if default_policy == "全部需审批":
        return PermissionDecision(
            behavior=PermissionBehavior.ASK,
            message=f"全局策略「全部需审批」要求确认工具 {tool_name}。",
            decision_reason="Global policy: 全部需审批",
            bypass_immune=True,
        )
    if (
        # WHTEST-1348: 恢复默认策略『只读自动通过』的运行时语义——只有读工具自动通过，写工具仍需审批；
        # 旧实现只认『写操作需审批』，选『只读自动通过』时写工具被静默放行，策略名与行为不一致。
        # 『自动审批』底层同样是写操作需审批，待审批的调用再由对话链路交给 AI 评审。
        default_policy in ("写操作需审批", "只读自动通过", "自动审批")
        and mode == "写"
        and tool_name not in SELF_MANAGED_MEMORY_WRITE_TOOLS
        and tool_name not in SELF_MANAGED_WAKEUP_WRITE_TOOLS
        and tool_name not in SELF_MANAGED_UI_BROWSER_SESSION_TOOLS
    ):
        return PermissionDecision(
            behavior=PermissionBehavior.ASK,
            message=f"写操作工具 {tool_name} 需要人工审批确认。",
            decision_reason="Global policy: 写操作需审批",
            bypass_immune=True,
        )

    return PermissionDecision(
        behavior=PermissionBehavior.ALLOW,
        message=f"Permission granted for {tool_name}",
        decision_reason=f"Default policy ({default_policy})",
    )


_GATEWAY_SKILL_POLICY_TO_BEHAVIOR: dict[str, PermissionBehavior] = {
    "allow": PermissionBehavior.ALLOW,
    "ask": PermissionBehavior.ASK,
    "deny": PermissionBehavior.DENY,
}


def resolve_skill_load_permission(
    *,
    skill_name: str,
    skill_id: str,
    approval_config: dict[str, Any] | None,
    ai_gateway: Any | None = None,
    non_interactive: bool = False,
    action_label: str = "加载",
) -> PermissionDecision:
    """解析 SkillViewer 加载某个技能的权限裁决（工具审批清单 skill:<id> 行接入运行时强制）。

    技能内容由原生 SkillViewer 加载、不经 _wrap_platform_tool 审批包装，原先 skill:<id>
    行策略只在 SkillUsageMiddleware 里计数、不产生管控。裁决口径：
    - 事实源优先取网关的 ``resolve_skill_approval_policies``（WHTEST-1300 收口函数：
      ``skill:<id>`` 工具行策略）；
    - 网关未暴露该函数时回退 resolve_tool_permission 的显式规则解码（候选键 =
      ``skill:<id>`` 与技能名），只认规则命中（decision_reason 以 "Matched" 开头）：
      全局默认策略不给技能加载新增打扰（验收口径：未配置时行为与现状完全一致）。
    未命中任何规则 → ALLOW（与现状一致）。
    """
    allow_now = PermissionDecision(
        behavior=PermissionBehavior.ALLOW,
        message=f"Skill '{skill_name or skill_id}' allowed (no approval rule for this skill).",
        decision_reason="No approval rule for skill",
    )
    if not skill_id:
        return allow_now
    label = skill_name or f"skill:{skill_id}"
    if ai_gateway is not None and hasattr(ai_gateway, "resolve_skill_approval_policies"):
        try:
            policies = ai_gateway.resolve_skill_approval_policies()
        except Exception:  # noqa: BLE001 — 策略解析失败按未配置处理，与现状一致
            policies = {}
        behavior = _GATEWAY_SKILL_POLICY_TO_BEHAVIOR.get(
            str(policies.get(skill_id) or "").strip(),
        )
        if behavior is None:
            return allow_now
    else:
        decision = resolve_tool_permission(
            tool_name=f"skill:{skill_id}",
            candidate_rule_keys=(f"skill:{skill_id}", skill_name),
            source="platform",
            mode="读",
            tool_approval_flag="never",
            approval_config=approval_config,
        )
        # 只认规则命中的裁决：resolve_tool_permission 的默认策略尾巴（全部需审批等）
        # 不作用于技能加载——技能查看只吃它自己的行策略（见 docstring）。
        if not str(decision.decision_reason or "").startswith("Matched"):
            return allow_now
        behavior = decision.behavior
    if behavior is PermissionBehavior.DENY:
        return PermissionDecision(
            behavior=PermissionBehavior.DENY,
            message=f"技能 {label} 已被平台安全策略禁止{action_label}。",
            decision_reason=f"Matched approval rule for skill:{skill_id}",
        )
    ask_message = f"技能 {label} 需要人工审批后方可{action_label}。"
    if non_interactive or is_non_interactive_tool_context():
        return PermissionDecision(
            behavior=PermissionBehavior.DENY,
            message=(
                f"{ask_message} "
                "子智能体运行在非交互模式，无法直接发起人工审批；请停止执行该操作，"
                "并在结果中列出需要主会话向用户确认的具体动作与参数。"
            ),
            decision_reason=f"Non-interactive subagent fail-closed downgrade (skill:{skill_id})",
        )
    if behavior is PermissionBehavior.ASK:
        return PermissionDecision(
            behavior=PermissionBehavior.ASK,
            message=ask_message,
            decision_reason=f"Matched approval rule for skill:{skill_id}",
            bypass_immune=True,
        )
    return PermissionDecision(
        behavior=PermissionBehavior.ALLOW,
        message=f"技能 {label} 已配置为自动通过。",
        decision_reason=f"Matched approval rule for skill:{skill_id}",
    )


def apply_session_approval_policy(
    approval_config: dict[str, Any] | None,
    approval_policy: str | None,
) -> dict[str, Any]:
    """Overlay a per-session defaultPolicy onto global approval rules (explicit rules still win)."""
    cfg = dict(approval_config) if isinstance(approval_config, dict) else {}
    override = str(approval_policy or "").strip()
    if override == "只读自动通过":
        override = "写操作需审批"
    if override:
        cfg["defaultPolicy"] = override
    return cfg


class PolicyAwareSkillViewer(SkillViewer):
    """AgentScope 原生 SkillViewer 的策略感知版。

    原生 SkillViewer ``is_read_only=True`` 会在权限引擎的只读快速通道（Step 3）直接放行、
    走不到 ``check_permissions``（Step 4），因此这里显式把 check_read_only 关掉，让每次
    技能加载都经过 skill:<id> 行策略裁决（resolve_skill_load_permission）：
    - 「禁止」→ DENY 拒绝加载（对齐 wrapped 平台工具的拒绝文案风格）；
    - 「需审批」→ 安全 ASK（bypass_immune=True）→ AgentScope 走与 wrapped 平台工具同一条
      RequireUserConfirmEvent → 对话内人工审批卡链路；非交互子代理 fail-closed 降级 DENY；
    - 「自动通过」/ 未配置 → ALLOW，行为与现状完全一致。
    """

    def __init__(
        self,
        *,
        get_skills_method: Any,
        loader: WHartTestSkillLoader,
        ai_gateway: Any | None = None,
        approval_config: dict[str, Any] | None = None,
        approval_policy: str | None = None,
        non_interactive: bool = False,
    ) -> None:
        super().__init__(get_skills_method=get_skills_method)
        self._policy_loader = loader
        self._policy_ai_gateway = ai_gateway
        self._policy_non_interactive = non_interactive
        # 装配快照兜底：行策略在调用时优先实时重读（与 wrapped 平台工具同一策略），
        # 读取失败时回落快照，不阻塞技能查看。
        self._policy_approval_config = approval_config
        self._policy_approval_policy = approval_policy

    def _current_approval_config(self) -> dict[str, Any] | None:
        base: dict[str, Any] | None = None
        if self._policy_ai_gateway is not None and hasattr(
            self._policy_ai_gateway,
            "get_tool_approval_rules",
        ):
            try:
                cfg = self._policy_ai_gateway.get_tool_approval_rules()
            except Exception:  # noqa: BLE001 — 实时读取失败回落装配快照
                cfg = None
            if isinstance(cfg, dict):
                base = cfg
        if base is None:
            base = self._policy_approval_config
        return apply_session_approval_policy(base, self._policy_approval_policy)

    async def check_read_only(self, tool_input: dict[str, Any]) -> bool:
        _ = tool_input
        # 只读快速通道会绕过 check_permissions（引擎 Step 3 先于 Step 4）：
        # 技能加载必须吃 skill:<id> 行策略，不允许静态放行。
        return False

    async def check_permissions(
        self,
        tool_input: dict[str, Any] | None = None,
        context: PermissionContext | None = None,
        **_kwargs: Any,
    ) -> PermissionDecision:
        _ = context
        skill_name = str((tool_input or {}).get("skill") or "").strip()
        skill_id = ""
        if skill_name:
            skill_id = str(self._policy_loader.resolve_skill_id(skill_name) or "")
        return resolve_skill_load_permission(
            skill_name=skill_name,
            skill_id=skill_id,
            approval_config=self._current_approval_config(),
            ai_gateway=self._policy_ai_gateway,
            non_interactive=self._policy_non_interactive,
        )


def _stringify_tool_result(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return str(value)


def evaluate_tool_permission(
    *,
    base_decision: PermissionDecision,
    non_interactive: bool = False,
) -> PermissionDecision:
    """Apply the non-interactive fail-closed downgrade on top of a tool permission decision.

    前缀规则（参数关键词 / 关键词 = 工具名）已随 WHTEST-1348 下线：这里只剩非交互子代理的
    fail-closed 降级——ASK 无法在无人值守回合里得到人工确认，一律降级为 DENY。
    """
    decision = base_decision
    if (non_interactive or is_non_interactive_tool_context()) and decision.behavior == PermissionBehavior.ASK:
        return PermissionDecision(
            behavior=PermissionBehavior.DENY,
            message=(
                f"{decision.message} "
                "子智能体运行在非交互模式，无法直接发起人工审批；请停止执行该操作，"
                "并在结果中列出需要主会话向用户确认的具体动作与参数。"
            ),
            decision_reason=f"Non-interactive subagent fail-closed downgrade ({decision.decision_reason})",
        )
    return decision


class PolicyAwareFunctionTool(FunctionTool):
    """AgentScope FunctionTool honoring WHartTest approval rules."""

    def __init__(
        self,
        func: Any,
        *,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        base_decision: PermissionDecision,
        is_mcp: bool = False,
        mcp_name: str | None = None,
        is_concurrency_safe: bool = False,
        non_interactive: bool = False,
        skill_guard: Callable[[str], PermissionDecision] | None = None,
    ) -> None:
        # Keep is_read_only=False so AgentScope PermissionEngine always delegates
        # final judgment to check_permissions instead of bypassing ASK/DENY rules.
        super().__init__(
            func=func,
            name=name,
            description=description,
            input_schema=input_schema,
            is_concurrency_safe=is_concurrency_safe,
            is_read_only=False,
            permission=base_decision,
        )
        self.is_mcp = is_mcp
        self.mcp_name = mcp_name
        self._base_decision = base_decision
        self._non_interactive = non_interactive
        # WHTEST-1300: skill 类工具（按 skill 参数定位单个技能）在调用参数上再过一次
        # skill:<id> 行策略——「需审批 / 禁止」对读取 companion 文件、节点同步同样生效，
        # 不再只拦 SkillViewer 的技能加载。
        self._skill_guard = skill_guard

    async def check_permissions(
        self,
        tool_input: dict[str, Any] | None = None,
        context: PermissionContext | None = None,
        **_kwargs: Any,
    ) -> PermissionDecision:
        _ = context
        base = evaluate_tool_permission(
            base_decision=self._base_decision,
            non_interactive=self._non_interactive,
        )
        if self._skill_guard is None or base.behavior is PermissionBehavior.DENY:
            return base
        skill_ref = str((tool_input or {}).get("skill") or "").strip()
        if not skill_ref:
            return base
        guard = self._skill_guard(skill_ref)
        # 行策略最严格者生效（禁止 > 需审批 > 自动通过）：guard 的 DENY / ASK 压过工具级 ALLOW，
        # guard 的 ALLOW 不放宽工具级 ASK / DENY；guard 内部已完成非交互 fail-closed 降级。
        if guard.behavior is PermissionBehavior.ALLOW:
            return base
        if base.behavior is PermissionBehavior.DENY:
            return base
        return guard


def is_default_write_ask(decision: PermissionDecision) -> bool:
    """Whether an ASK comes from the default global "写操作需审批" policy alone.

    True only when no explicit rule named the tool: an admin's deny / ask rule and the stricter
    "全部需审批" policy report other reasons and must keep winning over any automatic approval.
    """
    return (
        decision.behavior is PermissionBehavior.ASK
        and decision.decision_reason == _DEFAULT_WRITE_ASK_REASON
    )


def job_tool_blocker(decision: PermissionDecision) -> str:
    """Why a server-driven plugin AI job may not call a tool (read or write); "" when it may.

    A job runs unattended and cannot answer an approval prompt, so only an outright allow or the
    default write ask (which the job lifts, see `_wrap_platform_tool`) is usable.
    """
    if decision.behavior is PermissionBehavior.ALLOW or is_default_write_ask(decision):
        return ""
    return "禁止" if decision.behavior is PermissionBehavior.DENY else "需审批"


def _wrap_platform_tool(
    tool_def: ToolDefinition,
    *,
    approval_config: dict[str, Any] | None,
    ai_gateway: Any | None,
    scoped_plugin_ctx: tuple[ChatToolScopes, list[ProjectScopeEntry]] | None = None,
    current_user_resolver: Callable[[], str] | None = None,
    non_interactive: bool = False,
    skill_guard: Callable[[str], PermissionDecision] | None = None,
    auto_approved: bool = False,
    vision_enabled: bool = False,
) -> tuple[PolicyAwareFunctionTool, ToolMeta]:
    schema = dict(tool_def.json_schema() or {})
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    plugin_declared_pid = False
    if scoped_plugin_ctx is not None:
        scopes_for_schema, authorized_for_schema = scoped_plugin_ctx
        schema, plugin_declared_pid = inject_project_id_schema(
            schema,
            authorized=authorized_for_schema,
            scopes=scopes_for_schema,
        )
    # 统一出口消毒：展平 $defs/$ref（非 OpenAI 适配器不自动展开）并兜底清洗非字符串 description/items/required。
    schema = sanitize_tool_schema(schema)

    async def _invoke_platform_tool(**kwargs: Any) -> ToolChunk:
        if scoped_plugin_ctx is not None:
            scopes_ctx, authorized_ctx = scoped_plugin_ctx
            call_kwargs = dict(kwargs)
            raw_pid = call_kwargs.pop("projectId", None)
            target_proj, denied = resolve_plugin_tool_target_project(
                raw_pid,
                tool_name=tool_def.name,
                tool_mode=tool_def.mode,
                scopes=scopes_ctx,
                authorized=authorized_ctx,
            )
            if denied is not None or target_proj is None:
                return ToolChunk(
                    content=[TextBlock(text=_stringify_tool_result(denied))],
                    state=ToolResultState.SUCCESS,
                )
            if plugin_declared_pid:
                call_kwargs["projectId"] = target_proj.id
            validated = tool_def.input_model.model_validate(call_kwargs)
            host_uid = (
                scopes_ctx.user_id
                or (
                    str(current_user_resolver() or "").strip()
                    if current_user_resolver is not None
                    else ""
                )
                or "u-admin"
            )
            host_display = scopes_ctx.user_display_name or host_uid
            with plugin_tool_host_context(
                {
                    "tenantId": scopes_ctx.tenant_id,
                    "projectId": target_proj.id,
                    "userId": host_uid,
                    "userDisplayName": host_display,
                }
            ):
                result = tool_def.handler(validated)
                if inspect.isawaitable(result):
                    result = await result
        else:
            validated = tool_def.input_model.model_validate(kwargs)
            result = tool_def.handler(validated)
            if inspect.isawaitable(result):
                result = await result
        if ai_gateway is not None and hasattr(ai_gateway, "record_tool_rule_call"):
            ai_gateway.record_tool_rule_call((tool_def.name, tool_def.action))
        content_blocks: list[Any] = []
        raw_images: list[dict[str, Any]] = []
        text_payload = result
        if isinstance(result, dict) and "_multimodalImages" in result:
            text_payload = dict(result)
            popped = text_payload.pop("_multimodalImages", None)
            if isinstance(popped, list):
                raw_images = [item for item in popped if isinstance(item, dict)]
            if raw_images and not vision_enabled:
                text_payload["hasScreenshot"] = False
                text_payload["screenshotNote"] = (
                    "当前模型不支持视觉输入，截图已省略；请根据返回的 elements 定位器与 pageText 继续操作。"
                )
        content_blocks.append(TextBlock(text=_stringify_tool_result(text_payload)))
        if vision_enabled and raw_images:
            for img in raw_images[:2]:
                data_b64 = str(img.get("dataB64") or "").strip()
                media_type = str(img.get("mediaType") or "image/jpeg").strip().lower()
                if data_b64 and media_type in ("image/jpeg", "image/png", "image/webp"):
                    content_blocks.append(
                        DataBlock(
                            source=Base64Source(data=data_b64, media_type=media_type),
                            name=str(img.get("name") or "").strip() or None,
                        )
                    )
        return ToolChunk(
            content=content_blocks,
            state=ToolResultState.SUCCESS,
        )

    candidate_keys = (tool_def.name, tool_def.action)
    decision = resolve_tool_permission(
        tool_name=tool_def.name,
        candidate_rule_keys=candidate_keys,
        source="platform",
        mode=tool_def.mode,
        tool_approval_flag=tool_def.approval,
        approval_config=approval_config,
    )
    if auto_approved and is_default_write_ask(decision):
        # A server-driven plugin AI job (docs/FRONTEND-PLUGIN-CONTRACT.md §8.4): the job owner
        # started it from the plugin page on purpose, which is the same consent the JSON flow's
        # `apply` step always had. Only the default "写操作需审批" ask is lifted here; a rule
        # that forbids the tool or demands a human approval still wins (the job refuses to run
        # with such a tool at all, see `resolve_bridge_job_tools`).
        decision = PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message=f"工具 {tool_def.name} 已随插件 AI 任务自动通过（任务由发起人在插件页面启动）。",
            decision_reason="Plugin AI job tool started by its owner",
        )
    wire_name = sanitize_tool_name(tool_def.name)
    wrapped = PolicyAwareFunctionTool(
        _invoke_platform_tool,
        name=wire_name,
        description=sanitize_tool_description(tool_def.description, fallback=tool_def.name),
        input_schema=schema,
        base_decision=decision,
        is_mcp=True,
        mcp_name="wharttest",
        is_concurrency_safe=bool(tool_def.is_concurrency_safe),
        non_interactive=non_interactive,
        skill_guard=skill_guard,
    )
    meta = ToolMeta(
        name=wire_name,
        display_name=tool_def.name,
        source="platform",
        mode=tool_def.mode,
        rule_keys=candidate_keys,
    )
    return wrapped, meta


def register_tool_meta(
    tool_meta: dict[str, ToolMeta], original_name: str, wire_name: str, meta: ToolMeta
) -> None:
    """Register tool meta under both the model-facing wire name and the full registry ID.

    >64 字符工具名在 LLM 边界被截断加哈希后缀（``sanitize_tool_name``）：运行期事件与
    审批卡携带的是线上名，而归属 / 策略 / 展示名回查需要完整稳定 ID——两个键都必须登记，
    否则按名归属解析与审批钉扎查 ``_tool_meta`` 失配。
    """
    tool_meta[wire_name] = meta
    if original_name != wire_name:
        tool_meta[original_name] = meta


def wrap_extra_platform_tools(
    extra_tools: list[ToolDefinition] | None,
    *,
    ai_gateway: Any | None = None,
    shared_tool_meta: dict[str, ToolMeta] | None = None,
    non_interactive: bool = False,
) -> tuple[list[ToolBase], dict[str, ToolMeta]]:
    """Wrap server-authorized extra tools (e.g. memory/wakeup) with unified approval rules."""
    tool_meta: dict[str, ToolMeta] = shared_tool_meta if shared_tool_meta is not None else {}
    if not extra_tools:
        return [], tool_meta
    approval_config = (
        ai_gateway.get_tool_approval_rules()
        if ai_gateway is not None and hasattr(ai_gateway, "get_tool_approval_rules")
        else {}
    )
    wrapped_list: list[ToolBase] = []
    seen: set[str] = set()
    for tool_def in extra_tools:
        if tool_def.name in seen:
            continue
        wrapped, meta = _wrap_platform_tool(
            tool_def,
            approval_config=approval_config,
            non_interactive=non_interactive,
        )
        wrapped_list.append(wrapped)
        seen.add(tool_def.name)
        register_tool_meta(tool_meta, tool_def.name, wrapped.name, meta)
    return wrapped_list, tool_meta


def is_platform_tool_allowed_by_policy(
    tool_name: str,
    mcp_policy: dict[str, Any] | None,
) -> bool:
    """Return whether a platform MCP/builtin tool is permitted by project MCP policy."""
    if not isinstance(mcp_policy, dict) or str(mcp_policy.get("mode") or "").strip() != "custom":
        return True
    platform_mode = str(
        mcp_policy.get("platformToolMode")
        if "platformToolMode" in mcp_policy
        else mcp_policy.get("platform_tool_mode") or "all"
    ).strip()
    if platform_mode == "none":
        return False
    if platform_mode == "allowlist":
        raw_allowed = (
            mcp_policy.get("allowedPlatformTools")
            if "allowedPlatformTools" in mcp_policy
            else mcp_policy.get("allowed_platform_tools")
        )
        allowed_set = {str(t).strip() for t in (raw_allowed or []) if str(t).strip()}
        return tool_name in allowed_set
    return True


def is_plugin_tool_allowed_by_policy(
    tool_name: str,
    tool_mode: str,
    plugin_policy: dict[str, Any] | None,
) -> bool:
    """Enforce project plugin policy (`deny` / `readonly` + project-scoped opt-in) on plugin tools."""
    owner = get_platform_tool_owner(tool_name)
    if not owner or owner.startswith("wharttest.core."):
        return True
    if isinstance(plugin_policy, dict) and bool(plugin_policy.get("optInUnavailable")):
        # Fail-closed when project-scoped opt-in metadata could not be verified from storage.
        return False
    raw_opt_in = (
        plugin_policy.get("requireOptInPlugins")
        if isinstance(plugin_policy, dict)
        else None
    )
    require_opt_in = isinstance(raw_opt_in, (list, tuple, set, frozenset)) and owner in raw_opt_in
    if not require_opt_in and (
        not isinstance(plugin_policy, dict) or str(plugin_policy.get("mode") or "").strip() != "custom"
    ):
        return True
    if not isinstance(plugin_policy, dict):
        return False
    raw_rules = (
        plugin_policy.get("pluginRules")
        if "pluginRules" in plugin_policy
        else plugin_policy.get("plugin_rules")
    )
    rule = raw_rules.get(owner) if isinstance(raw_rules, dict) else None
    if not isinstance(rule, dict) or not rule.get("enabled", False):
        return False
    access = str(rule.get("access") or "full").strip().lower()
    if access == "readonly" and tool_mode == "写":
        return False
    return True


def build_agent_toolkit(
    *,
    tool_bus: McpToolBus | None = None,
    ai_gateway: Any | None = None,
    allowed_tools: list[str] | None = None,
    project_policy: dict[str, Any] | None = None,
    project_tool_scopes: ChatToolScopes | None = None,
    mcp_http_client_factory: Callable[[dict[str, str] | None, float | None], Any] | None = None,
    shared_tool_meta: dict[str, ToolMeta] | None = None,
    current_user_resolver: Callable[[], str] | None = None,
    node_gateway: Any | None = None,
    execution_target: dict[str, Any] | None = None,
    tenant_id: str = "t-1",
    read_only_execution: bool = False,
    read_only_only: bool = False,
    non_interactive: bool = False,
    disable_skills: bool = False,
    extra_tools: list[ToolDefinition] | None = None,
    can_manage_skills_resolver: Callable[[], bool] | None = None,
    environments_provider: Callable[[str, str], Any] | None = None,
    environment_view_resolver: Callable[[], bool] | None = None,
    auto_approved_tools: frozenset[str] = frozenset(),
    vision_enabled: bool = False,
    approval_policy: str | None = None,
    native_tools: list[ToolBase] | None = None,
    strict_tools: bool = False,
) -> BuiltToolkit:
    """Build an AgentScope Toolkit exposing platform tools, node execution tools, MCPClients, and Skills.

    `auto_approved_tools` is set only by a server-driven plugin AI job for the plugin's own
    declared tools: their default "写操作需审批" ask is lifted (explicit deny / ask rules are not).

    `strict_tools` is set by plugin handoff sessions: `allowed_tools` is the complete task tool
    allow-list (empty = no tools), and node execution tools / external MCP servers / skills are
    not attached at all — progressive disclosure of only the tools the task declared.
    """
    from .mcp_bridge import build_external_mcp_clients
    from .node_backend import NodeTunnelBackend, build_node_execution_tools

    mcp_policy = project_policy.get("mcp") if isinstance(project_policy, dict) else None
    skill_policy = project_policy.get("skills") if isinstance(project_policy, dict) else None
    plugin_policy = project_policy.get("plugins") if isinstance(project_policy, dict) else None
    if not isinstance(mcp_policy, dict):
        mcp_policy = None
    if not isinstance(skill_policy, dict):
        skill_policy = None
    if not isinstance(plugin_policy, dict):
        plugin_policy = None

    approval_config = apply_session_approval_policy(
        ai_gateway.get_tool_approval_rules()
        if ai_gateway is not None and hasattr(ai_gateway, "get_tool_approval_rules")
        else {},
        approval_policy,
    )
    if strict_tools:
        allow_filter: set[str] | None = {
            name.strip() for name in (allowed_tools or []) if str(name).strip()
        }
    else:
        allow_filter = {
            name.strip() for name in (allowed_tools or []) if str(name).strip()
        } or None

    exposure_map: dict[str, bool] = {}
    if ai_gateway is not None and hasattr(ai_gateway, "platform_tools"):
        try:
            for item in ai_gateway.platform_tools():
                if isinstance(item, dict) and item.get("name"):
                    exposure_map[str(item["name"])] = bool(item.get("exposed", True))
        except Exception:  # noqa: BLE001
            exposure_map = {}

    wrapped_tools: list[ToolBase] = []
    wrapped_names: set[str] = set()
    tool_meta: dict[str, ToolMeta] = shared_tool_meta if shared_tool_meta is not None else {}
    node_info: dict[str, Any] | None = None
    node_backend: Any | None = None

    effective_read_only_exec = bool(read_only_execution or read_only_only)

    def _attach_tool_def(tool_def: ToolDefinition) -> None:
        tname = tool_def.name
        if tname in wrapped_names:
            return
        # 项目上下文导航工具（wharttest__projects_list / switch）是平台 MCP 通道专供：
        # 项目级会话已有信息更全的 wharttest__list_accessible_projects，且会话钉住项目
        # （t-1011）优先于服务端当前项目指针——在钉住会话里切换指针对后续工具调用不生效，
        # 只会让模型误以为已切换成功。
        if project_tool_scopes is not None and tname in EXTERNAL_MCP_ONLY_TOOL_NAMES:
            return
        if read_only_only and tool_def.mode != "读":
            return
        if allow_filter is not None and tname not in allow_filter:
            return
        if tname in exposure_map and not exposure_map[tname]:
            return
        scoped_plugin_ctx: tuple[ChatToolScopes, list[ProjectScopeEntry]] | None = None
        if project_tool_scopes is not None:
            if is_plugin_owned_tool(tname):
                if project_tool_scopes.projects:
                    authorized = authorized_projects_for_plugin_tool(
                        tname, tool_def.mode, project_tool_scopes
                    )
                    if not authorized:
                        return
                    scoped_plugin_ctx = (project_tool_scopes, authorized)
                elif not is_plugin_tool_allowed_without_projects(
                    tname, tool_def.mode, project_tool_scopes
                ):
                    return
            elif not is_builtin_platform_tool_allowed_in_scopes(tname, project_tool_scopes):
                return
        else:
            if not is_platform_tool_allowed_by_policy(tname, mcp_policy):
                return
            if not is_plugin_tool_allowed_by_policy(tname, tool_def.mode, plugin_policy):
                return
        wrapped, meta = _wrap_platform_tool(
            tool_def,
            approval_config=approval_config,
            ai_gateway=ai_gateway,
            scoped_plugin_ctx=scoped_plugin_ctx,
            current_user_resolver=current_user_resolver,
            non_interactive=non_interactive,
            auto_approved=tool_def.name in auto_approved_tools,
            vision_enabled=vision_enabled,
        )
        wrapped_tools.append(wrapped)
        wrapped_names.add(tname)
        register_tool_meta(tool_meta, tname, wrapped.name, meta)

    if tool_bus is not None:
        for entry in tool_bus.list_tools():
            _attach_tool_def(tool_bus.get(str(entry["name"])))

    for builtin_tool in build_builtin_platform_tools(
        ai_gateway=ai_gateway,
        current_user_resolver=current_user_resolver,
    ):
        _attach_tool_def(builtin_tool)

    # 技能商店查找 / 安装 / 卸载：与其它内置工具同一条装配链（曝光开关、白名单、项目策略、
    # 统一工具审批）；管理权限由服务端判定器在调用时给出，缺省按无权限处理（fail-closed）。
    for skill_admin_tool in build_skill_admin_tools(
        ai_gateway=ai_gateway,
        current_user_resolver=current_user_resolver,
        project_tool_scopes=project_tool_scopes,
        can_manage_resolver=can_manage_skills_resolver,
    ):
        _attach_tool_def(skill_admin_tool)

    # Read-only project & tool-permission discovery tool for unified cross-project chat.
    if project_tool_scopes is not None and project_tool_scopes.projects:
        discovery_tool = build_accessible_projects_tool(
            scopes=project_tool_scopes,
            tool_bus=tool_bus,
            ai_gateway=ai_gateway,
            exposure_map=exposure_map,
            allowed_tools=allowed_tools,
        )
        if discovery_tool.name not in wrapped_names and (
            allow_filter is None or discovery_tool.name in allow_filter
        ):
            wrapped_disc, meta_disc = _wrap_platform_tool(
                discovery_tool,
                approval_config=approval_config,
                ai_gateway=ai_gateway,
                non_interactive=non_interactive,
            )
            wrapped_tools.append(wrapped_disc)
            wrapped_names.add(discovery_tool.name)
            register_tool_meta(tool_meta, discovery_tool.name, wrapped_disc.name, meta_disc)

    # 项目环境只读工具（wharttest__project_environments）：数据与权限都由服务端注入
    # （describe_environments_for_ai 摘要 + project.environment.view resolver），任一缺失
    # 由工具在调用时 fail-closed（403 / 数据源不可用语义）；平台层会话由工具回明确提示。
    if project_tool_scopes is not None and is_builtin_platform_tool_allowed_in_scopes(
        PROJECT_ENVIRONMENTS_TOOL_NAME, project_tool_scopes
    ):
        env_tool = build_project_environments_tool(
            scopes=project_tool_scopes,
            environments_provider=environments_provider,
            environment_view_resolver=environment_view_resolver,
            fallback_tenant_id=tenant_id or "t-1",
        )
        if env_tool.name not in wrapped_names and (
            allow_filter is None or env_tool.name in allow_filter
        ):
            wrapped_env, meta_env = _wrap_platform_tool(
                env_tool,
                approval_config=approval_config,
                ai_gateway=ai_gateway,
                non_interactive=non_interactive,
            )
            wrapped_tools.append(wrapped_env)
            wrapped_names.add(env_tool.name)
            register_tool_meta(tool_meta, env_tool.name, wrapped_env.name, meta_env)

    # Extra mode-gated tools (e.g. AI Plugin Builder when pluginBuilderMode=True + plugin.manage)
    # bypass project MCP allowlists because the server already authorized the explicit mode,
    # while still passing through unified Tool Approval.
    for extra_tool in extra_tools or ():
        if extra_tool.name in wrapped_names:
            continue
        if strict_tools and (allow_filter is None or extra_tool.name not in allow_filter):
            continue
        if read_only_only and extra_tool.mode != "读":
            continue
        wrapped, meta = _wrap_platform_tool(
            extra_tool,
            approval_config=approval_config,
            ai_gateway=ai_gateway,
            non_interactive=non_interactive,
        )
        wrapped_tools.append(wrapped)
        wrapped_names.add(extra_tool.name)
        register_tool_meta(tool_meta, extra_tool.name, wrapped.name, meta)

    if node_gateway is not None and not strict_tools:
        target_node_id: str | None = None
        if execution_target is not None:
            try:
                target = ExecutionTarget.model_validate(execution_target)
            except ValidationError as exc:
                raise ServiceError(
                    "invalid_execution_target",
                    "执行目标配置无效：mode='node' 必须显式指定 nodeId。",
                    http_status=400,
                ) from exc
            if target.mode == "node":
                target_node_id = target.node_id
        # WHTEST-1049：未指定节点也进入装配——build_node_execution_tools 按服务端核实的
        # node.exec / node.manage 能力位自动选择可用在线节点（无权限 / 无节点则空装配）。
        # WHTEST-1054：离线节点不再抛错，回离线 node_info（无执行工具，系统上下文告知模型）。
        runtime_user_id = resolve_runtime_user_id(current_user_resolver, project_tool_scopes)
        node_tools, node_meta, node_info = build_node_execution_tools(
            node_gateway=node_gateway,
            node_id=target_node_id,
            tenant_id=tenant_id or "t-1",
            approval_config=approval_config,
            ai_gateway=ai_gateway,
            allowed_tools=allowed_tools,
            read_only_only=effective_read_only_exec,
            user_id=runtime_user_id or None,
            non_interactive=non_interactive,
            auto_select_allowed=bool(getattr(project_tool_scopes, "node_exec_allowed", False)),
        )
        if isinstance(node_info, dict) and node_info.get("nodeId"):
            node_backend = NodeTunnelBackend(
                node_gateway=node_gateway,
                node_id=str(node_info["nodeId"]),
                tenant_id=tenant_id or "t-1",
                os_name=str(node_info.get("osName") or "posix"),
                workdir=str(node_info.get("workdir") or ""),
                shells=node_info.get("shells"),
            )
        for nt_tool in node_tools:
            if nt_tool.name not in wrapped_names:
                wrapped_tools.append(nt_tool)
                wrapped_names.add(nt_tool.name)
        tool_meta.update(node_meta)

    mcp_clients = (
        []
        if strict_tools
        else build_external_mcp_clients(
            ai_gateway=ai_gateway,
            approval_config=approval_config,
            tool_meta=tool_meta,
            allowed_tools=allowed_tools,
            mcp_policy=mcp_policy,
            project_tool_scopes=project_tool_scopes,
            mcp_http_client_factory=mcp_http_client_factory,
            read_only_only=read_only_only,
            non_interactive=non_interactive,
            current_user_resolver=current_user_resolver,
        )
    )

    skill_loader = (
        None
        if disable_skills or strict_tools
        else WHartTestSkillLoader(
            ai_gateway=ai_gateway,
            skill_policy=skill_policy,
            project_tool_scopes=project_tool_scopes,
            current_user_resolver=current_user_resolver,
        )
    )
    has_skills = bool(skill_loader is not None and skill_loader.has_active_skills())
    if has_skills:
        # WHTEST-1300: skill:<id> 行策略对 skill 类运行时工具同样强制——按调用参数里的 skill
        # 解析技能并复用 SkillViewer 同一条裁决（禁止拒执行 / 需审批走人工审批卡 / 非交互降级拒绝），
        # 不再只拦技能加载（读 companion 文件与节点同步此前可绕过行策略）。
        def _skill_approval_guard(skill_ref: str) -> PermissionDecision:
            skill_id = str(skill_loader.resolve_skill_id(skill_ref) or "")
            return resolve_skill_load_permission(
                skill_name=skill_ref,
                skill_id=skill_id,
                approval_config=approval_config,
                ai_gateway=ai_gateway,
                non_interactive=non_interactive,
                action_label="执行相关操作",
            )

        for skill_tool in build_skill_runtime_tools(
            loader=skill_loader,
            node_backend=node_backend,
            node_info=node_info,
            read_only_execution=effective_read_only_exec,
        ):
            if skill_tool.name in wrapped_names:
                continue
            if read_only_only and skill_tool.mode != "读":
                continue
            if allow_filter is not None and skill_tool.name not in allow_filter:
                continue
            if skill_tool.name in exposure_map and not exposure_map[skill_tool.name]:
                continue
            wrapped_st, meta_st = _wrap_platform_tool(
                skill_tool,
                approval_config=approval_config,
                ai_gateway=ai_gateway,
                non_interactive=non_interactive,
                skill_guard=_skill_approval_guard,
            )
            wrapped_tools.append(wrapped_st)
            wrapped_names.add(skill_tool.name)
            register_tool_meta(tool_meta, skill_tool.name, wrapped_st.name, meta_st)

    # Use single "basic" tool group so ResetTools meta-tool is not injected; native
    # SkillViewer is automatically included by Toolkit when skills exist.
    all_tools: list[ToolBase] = list(wrapped_tools)
    for nt in native_tools or []:
        nt_name = str(getattr(nt, "name", "") or "")
        if strict_tools and (allow_filter is None or nt_name not in allow_filter):
            continue
        all_tools.append(nt)
        if nt_name:
            tool_meta[nt_name] = ToolMeta(
                name=nt_name,
                display_name=nt_name,
                source="platform",
                mode="读" if nt_name in ("TaskGet", "TaskList") else "写",
            )
    toolkit = Toolkit(
        tools=all_tools,
        skills_or_loaders=[skill_loader] if has_skills else None,
        mcps=mcp_clients or None,
    )
    if has_skills:
        # 工具审批清单的 skill:<id> 行策略接入运行时强制：换成策略感知的 SkillViewer。
        # 禁止 → 拒载；需审批 → 走对话内既有人工审批卡链路；未配置与现状一致。
        #（禁止的技能在网关装配口 list_active_skills_for_runtime 已不进 <agent-skills>，
        # WHTEST-1300；这里再兜一道：模型凭记忆点名时同样拒载。）
        skill_viewer = PolicyAwareSkillViewer(
            get_skills_method=toolkit.builtin_skill_viewer.tool._get_skills_method,
            loader=skill_loader,
            ai_gateway=ai_gateway,
            approval_config=approval_config,
            approval_policy=approval_policy,
            non_interactive=non_interactive,
        )
        toolkit.builtin_skill_viewer.tool = skill_viewer
        skill_viewer._middlewares.append(
            SkillUsageMiddleware(loader=skill_loader, ai_gateway=ai_gateway)
        )
        tool_meta[skill_viewer.name] = ToolMeta(
            name=skill_viewer.name,
            display_name="技能 · Skill",
            source="platform",
            mode="读",
        )

    permission_context = PermissionContext(mode=PermissionMode.DEFAULT)
    return BuiltToolkit(
        toolkit=toolkit,
        permission_context=permission_context,
        tool_meta=tool_meta,
        has_dynamic_tools=bool(mcp_clients or has_skills),
        skill_loader=skill_loader if has_skills else None,
        node_info=node_info,
    )
