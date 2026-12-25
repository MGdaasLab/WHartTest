"""Chat project context, cross-project tool scope builder and fail-closed approval re-checks."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from wharttest_ai.project_tool_scope import (
    authorized_projects_for_plugin_tool,
    is_plugin_owned_tool,
    normalize_chat_tool_scopes,
    resolve_plugin_tool_target_project,
)
from wharttest_ai.tools import get_platform_tool
from wharttest_contracts import ProjectPolicy, ServiceError
from wharttest_services.item_scope import is_item_visible_to

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

# 会话项目上下文的状态：可用 / 已归档（照常带项目，写操作由各服务按 project_archived 拒绝）/
# 已删除（项目不在了，会话按平台层继续）/ 已无权（项目还在，只是当前用户不可见，会话不能再续）。
PROJECT_NONE = "none"
PROJECT_ACTIVE = "active"
PROJECT_ARCHIVED = "archived"
PROJECT_DELETED = "deleted"
PROJECT_REVOKED = "revoked"

# ---------------------------------------------------------------------------
# 会话钉住项目的回合级上下文（t-1011）
#
# 会话在创建时即持久化归属项目（sess["projectId"]，chat L1 快照）；每轮消息由路由层
# 经 _resolve_chat_project 解析出「本轮实际使用的项目」（专题 / 新建会话 = 会话绑定项目，
# 主会话沿用用户级动态跟随语义，存量无绑定会话回落动态解析）。这里把该解析结果以
# ContextVar 钉进本轮任务上下文，供领域工具的服务端项目解析器
# （lifecycle_loader._resolve_domain_project_context）在工具调用时优先读取——
# 与身份服务 _REQUEST_IDENTITY_CTX、插件工具 _PLUGIN_TOOL_HOST_CTX 同一模式：
# 请求/任务级上下文，绝不挂服务实例属性、不新增进程级共享可变状态，保证 L1 快照安全。
# ---------------------------------------------------------------------------
_TURN_PROJECT_CTX: ContextVar[str] = ContextVar("wharttest_chat_turn_project", default="")


def current_chat_turn_project_id() -> str:
    """本轮对话钉住的项目 id；不在任何对话回合内（平台 MCP 直调、后台任务）时为空串。"""
    return _TURN_PROJECT_CTX.get()


@contextmanager
def pin_chat_turn_project(project_id: str | None) -> Iterator[None]:
    """把本轮解析出的会话项目钉进当前任务上下文；退出时复位。

    复位遇到 ValueError（WHTEST-805 同因：异步生成器可能在与进入时不同的任务上下文里收尾，
    如 SSE 断连后由 GC finalizer aclose）直接跳过——该上下文本就未被本管理器改写过，
    若按原样抛出会替换掉正在传播的 GeneratorExit。
    """
    token = _TURN_PROJECT_CTX.set(str(project_id or "").strip())
    try:
        yield
    finally:
        try:
            _TURN_PROJECT_CTX.reset(token)
        except ValueError:
            pass


async def pinned_chat_turn_stream(
    source: AsyncIterator[Any], *, project_id: str | None
) -> AsyncIterator[Any]:
    """给一条对话回合事件流逐次钉住会话项目。

    流式回合真正的工具调用发生在消费方 __anext__ 期间（回合交给后台任务或响应流驱动，
    与路由处理函数不是同一个上下文），所以不能只在路由里用 with 钉一次：每次向内层取
    事件时在当前驱动任务里重新钉住，工具调用落在这个 with 块内即能读到。
    """
    it = source.__aiter__()
    while True:
        with pin_chat_turn_project(project_id):
            try:
                event = await it.__anext__()
            except StopAsyncIteration:
                return
        yield event


@dataclass(frozen=True)
class ChatProjectResolution:
    """一次对话请求实际使用的项目上下文。

    ``project_id`` 是这一请求绑定的项目：空串 = 不绑定项目（平台层）——不带项目私有模型与项目工具作用域，
    策略取平台层口径（见 ``ChatProjectResolution`` 的调用方）。``policy`` 是本轮生效的策略。
    ``bound_project_id`` 是会话（或请求）原本指向的那个项目，失效时也保留下来供出站说明。
    """

    project_id: str
    policy: ProjectPolicy
    state: str
    project_name: str = ""
    bound_project_id: str = ""

    @property
    def has_context(self) -> bool:
        return bool(self.bound_project_id or self.project_id)

    @property
    def lost(self) -> bool:
        """会话原本指向的项目已不可用（删除 / 无权）：本轮不绑定项目。"""
        return self.state in (PROJECT_DELETED, PROJECT_REVOKED)

    def payload(self) -> dict[str, str | None]:
        return {
            "state": self.state,
            "projectId": self.bound_project_id or self.project_id,
            "projectName": self.project_name or None,
        }


def resolve_chat_project(rt: PlatformRuntime, project_id: str) -> ChatProjectResolution | None:
    """把项目 id 解析成当前用户可用的项目上下文；不可见返回 None。

    身份服务对「已删除」「已不在成员名单」「跨租户」回同一个 ``project_not_found``（不泄露存在性），
    这里保持同一口径。其它 ``ServiceError`` 原样抛出：那是真实故障，调用方该报错重试，
    不能当成「项目没了」静默降级。
    """
    pid = str(project_id or "").strip()
    if not pid:
        return None
    try:
        proj = rt.core.identity.get_project(pid)
    except ServiceError as exc:
        if exc.code != "project_not_found":
            raise
        return None
    status = str(
        (proj.get("status") if isinstance(proj, dict) else getattr(proj, "status", "")) or ""
    ).strip().lower()
    raw_name = proj.get("name") if isinstance(proj, dict) else getattr(proj, "name", None)
    return ChatProjectResolution(
        project_id=pid,
        policy=rt.core.identity.get_project_policy(pid),
        state=PROJECT_ARCHIVED if status == "archived" else PROJECT_ACTIVE,
        project_name=str(raw_name or "").strip(),
        bound_project_id=pid,
    )


def platform_default_context() -> ChatProjectResolution:
    """没有任何可用项目：不绑定项目，平台默认策略。"""
    return ChatProjectResolution(project_id="", policy=ProjectPolicy(), state=PROJECT_NONE)


def resolve_session_project(rt: PlatformRuntime, project_id: str) -> ChatProjectResolution:
    """会话自己指向的项目：在「当前用户不可见」之下再分两种（WHTEST-1250）。

    - 项目还在、只是当前用户不可见（被移出成员名单）→ ``revoked``：项目没放手，会话不能绕开它继续；
    - 项目已不在本租户（删除；跨租户残留同一口径）→ ``deleted``：由调用方按平台层继续。

    两者都 ``project_id=""``（不绑定）并带平台默认策略；是否继续、用什么策略由路由层决定。
    """
    pid = str(project_id or "").strip()
    if not pid:
        return platform_default_context()
    resolved = resolve_chat_project(rt, pid)
    if resolved is not None:
        return resolved
    try:
        rt.core.identity.get_project(pid, apply_scope=False)
    except ServiceError as exc:
        if exc.code != "project_not_found":
            raise
        state = PROJECT_DELETED
    else:
        state = PROJECT_REVOKED
    return ChatProjectResolution(
        project_id="",
        policy=ProjectPolicy(),
        state=state,
        bound_project_id=pid,
    )


def visible_projects_for_chat(rt: PlatformRuntime) -> list[Any]:
    """Return every project (active and archived, WHTEST-1173) visible to the current user in the current tenant.

    已归档项目也要进入对话作用域供查询（读路径照常，写路径仍由服务端按 ``project_archived`` 拒绝）。
    """
    return rt.core.identity.list_projects()


def allowed_node_ids_for_chat(rt: PlatformRuntime) -> list[str]:
    """Node IDs the current user may target: all online visible nodes (`public` ∪ own `private`).

    Execution nodes are governed solely by `item_scope` visibility and node RBAC without project binding.
    Private nodes of other users are never included (strict privacy — not even for administrators).
    """
    seen: set[str] = set()
    ordered: list[str] = []
    # 本函数在同步上下文（无 await）里被调用，只读网关的内存态在线会话，不做同步 PG IO；
    # 离线节点不再拒绝对话（WHTEST-1054）：存在性 / 可见性由 _validate_chat_node_target
    # 按存储收口，在线状态留给节点 RPC 的 node_offline(503)。
    user_id = str(rt.core.identity.current_user_id or "").strip()
    tenant_id = str(rt.core.identity.current_tenant_id or "t-1").strip() or "t-1"
    for item in rt.node_gateway.list_online_scope_fields(tenant_id=tenant_id):
        if is_item_visible_to(item, user_id=user_id):
            nid = str(item.get("nodeId") or "").strip()
            if nid and nid not in seen:
                seen.add(nid)
                ordered.append(nid)
    return ordered


def build_chat_project_tool_scopes(
    rt: PlatformRuntime,
    *,
    payload: dict[str, Any] | None = None,
    fallback_project_id: str | None = None,
    neutral: bool = False,
) -> dict[str, Any]:
    """Build server-trusted per-user cross-project tool scopes for unified chat turns.

    显式 ``currentProjectId`` / ``projectId`` 仍按租户与成员可见性核实，但解析不到（已删除 / 不可见 /
    跨租户）时视同没带、走回落，而不是把整轮对话带成 404（WHTEST-1250）：会话自己的项目才是事实源，
    过期的客户端参数改不了绑，也不会因此多出任何项目。显式给空串仍是平台页的中立视角、不回落。

    ``neutral=True``：会话指向的项目已不可用，不回落到会话 / 当前有效项目——省略 projectId 的工具调用
    要求模型显式指定，不静默改投别的项目。
    """
    body = payload if isinstance(payload, dict) else {}
    visible_projects = visible_projects_for_chat(rt)
    visible_by_id = {proj.id: proj for proj in visible_projects}

    has_explicit_current = "currentProjectId" in body or "current_project_id" in body
    req_cur = ""
    if has_explicit_current:
        raw_cur = (
            body.get("currentProjectId")
            if "currentProjectId" in body
            else body.get("current_project_id")
        )
        req_cur = str(raw_cur or "").strip()
    req_pid = "" if has_explicit_current else str(body.get("projectId") or "").strip()
    current_pid = ""
    explicit_pid = req_cur or req_pid
    if explicit_pid:
        # Verify tenant/member RLS on explicit projectId.
        if resolve_chat_project(rt, explicit_pid) is not None and explicit_pid in visible_by_id:
            current_pid = explicit_pid
    explicit_neutral = has_explicit_current and not req_cur
    if not current_pid and not explicit_neutral and not neutral:
        fb = str(fallback_project_id or "").strip()
        if fb and fb in visible_by_id:
            current_pid = fb
        else:
            eff = str(rt.effective_project_id() or "").strip()
            if eff and eff in visible_by_id:
                current_pid = eff

    current_name = visible_by_id[current_pid].name if current_pid in visible_by_id else ""
    current_testing_notes = (
        str(getattr(visible_by_id[current_pid], "testing_notes", "") or "").strip()[:4000]
        if current_pid in visible_by_id
        else ""
    )
    uid = str(rt.core.identity.current_user_id or "u-admin").strip() or "u-admin"
    display_name = str(rt.core.identity.current_display_name or uid).strip() or uid
    tenant_id = str(rt.core.identity.current_tenant_id or "t-1").strip() or "t-1"
    try:
        opt_in_plugins = sorted(rt.project_scoped_plugin_ids(tenant_id))
        opt_in_unavailable = False
    except Exception:  # noqa: BLE001 - fail-closed when opt-in metadata is unavailable
        opt_in_plugins = []
        opt_in_unavailable = True

    out: dict[str, Any] = {
        "tenantId": tenant_id,
        "userId": uid,
        "userDisplayName": display_name,
        "currentProjectId": current_pid,
        "currentProjectName": current_name,
        **({"currentProjectTestingNotes": current_testing_notes} if current_testing_notes else {}),
        "requireOptInPlugins": opt_in_plugins,
        # WHTEST-1049：未指定节点时自动选择可用在线节点的 RBAC 门（服务端逐请求核实）。
        # 只认 node.exec：它是执行类点，不蕴含 view；旧 node.manage 持有者加载时已换算出 node.exec。
        "nodeExecAllowed": bool(rt.allowed("node.exec")),
        "projects": [
            {
                "id": proj.id,
                "name": proj.name,
                "description": proj.description,
                "status": proj.status,
                "policy": rt.core.identity.get_project_policy(proj.id).model_dump(by_alias=True),
            }
            for proj in visible_projects
        ],
    }
    if opt_in_unavailable:
        out["optInUnavailable"] = True
    return out


def enforce_pending_plugin_tool_approval(
    rt: PlatformRuntime,
    *,
    tool_name: str,
    arguments: dict[str, Any] | None,
    project_tool_scopes: dict[str, Any],
) -> None:
    """Re-verify live per-project authorization for plugin AI tools before approval reissue/allow."""
    clean_tool = str(tool_name or "").strip()
    if not clean_tool or not is_plugin_owned_tool(clean_tool):
        return
    tool_def = get_platform_tool(clean_tool)
    tool_mode = str(getattr(tool_def, "mode", "读") or "读")
    tenant_id = str(rt.core.identity.current_tenant_id or "t-1").strip() or "t-1"
    try:
        opt_in = rt.project_scoped_plugin_ids(tenant_id)
        unavailable = False
    except Exception:  # noqa: BLE001 - fail-closed when opt-in metadata is unavailable
        opt_in = set()
        unavailable = True

    scopes = normalize_chat_tool_scopes(
        project_tool_scopes,
        opt_in_plugins=opt_in,
        opt_in_unavailable=unavailable,
        fallback_tenant_id=tenant_id,
    )
    if scopes is None or not scopes.projects:
        raise ServiceError(
            "tool_not_allowed_in_project",
            f"当前账号没有可授权执行工具 {clean_tool!r} 的有效项目。",
            http_status=403,
        )
    authorized = authorized_projects_for_plugin_tool(clean_tool, tool_mode, scopes)
    if not authorized:
        raise ServiceError(
            "tool_not_allowed_in_project",
            f"当前账号下没有任何项目授权执行工具 {clean_tool!r}。",
            http_status=403,
        )
    raw_pid = (arguments or {}).get("projectId") if isinstance(arguments, dict) else None
    target_proj, denied = resolve_plugin_tool_target_project(
        raw_pid,
        tool_name=clean_tool,
        tool_mode=tool_mode,
        scopes=scopes,
        authorized=authorized,
    )
    if denied is not None or target_proj is None:
        raise ServiceError(
            str((denied or {}).get("code") or "tool_not_allowed_in_project"),
            str((denied or {}).get("message") or f"目标项目未授权执行工具 {clean_tool!r}。"),
            http_status=403,
        )
