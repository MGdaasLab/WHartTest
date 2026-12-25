from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

if TYPE_CHECKING:
    from wharttest_kernel import Contribution

logger = logging.getLogger(__name__)


@dataclass
class ToolDefinition:
    """MCP Tool definition with Pydantic v2 JSON Schema and approval policy (ARCHITECTURE §3.6 & C9)."""

    name: str
    domain: str
    action: str
    description: str
    input_model: type[BaseModel]
    handler: Callable[[BaseModel], Any]
    approval: Literal["always", "never"] = "never"
    # 平台 MCP 面板展示的读写属性：写工具在审批策略里默认按中风险处理。
    mode: Literal["读", "写"] = "读"
    # 可选原始 JSON Schema 覆盖（用于插件声明的 aiTools，保留精确属性定义）。
    schema_override: dict[str, Any] | None = None
    # 是否允许 AgentScope 在同一推理轮次并发执行多个调用（仅限无共享可变状态或自带并发限流的工具）。
    is_concurrency_safe: bool = False

    def json_schema(self) -> dict[str, Any]:
        if isinstance(self.schema_override, dict) and self.schema_override:
            schema = dict(self.schema_override)
            schema.setdefault("type", "object")
            schema.setdefault("properties", {})
            return schema
        return self.input_model.model_json_schema()


def define_tool(
    *,
    domain: str,
    action: str,
    description: str,
    input_model: type[BaseModel],
    handler: Callable[[BaseModel], Any],
    approval: Literal["always", "never"] = "never",
    mode: Literal["读", "写"] = "读",
    is_concurrency_safe: bool = False,
) -> ToolDefinition:
    """Create a domain MCP tool named `wharttest__<domain>_<action>` (CONTRACTS-v1 C9)."""
    clean_domain = domain.strip().lower().replace("-", "_").replace(".", "_")
    clean_action = action.strip().lower().replace("-", "_").replace(".", "_")
    mcp_name = f"wharttest__{clean_domain}_{clean_action}"
    return ToolDefinition(
        name=mcp_name,
        domain=clean_domain,
        action=clean_action,
        description=description,
        input_model=input_model,
        handler=handler,
        approval=approval,
        mode=mode,
        is_concurrency_safe=is_concurrency_safe,
    )


# 平台 MCP 通道标记（仅服务端平台 MCP 执行器设置，模型 / 请求体改不了）：外部 agent 经
# /api/v1/mcp 调用工具时，远程 HTTP 客户端对单次调用的读取超时不可控（常见 30s），工具内
# 以分钟计的阻塞轮询必被客户端掐断、结果还可能被误判为失败。走该通道的长任务工具（aiJobs
# 生成类）改为「立即返回任务句柄 + 专用轮询工具」收口；进程内通道（主会话 / 快捷对话 /
# 子智能体 / 插件任务回合）没有这层传输超时，保持既有阻塞语义不变。
_MCP_CALL_CHANNEL: ContextVar[bool] = ContextVar("wharttest_ai_platform_mcp_call_channel", default=False)


@contextmanager
def platform_mcp_call_channel() -> Iterator[None]:
    """Pin the current tool execution to the remote platform-MCP channel (server-only)."""
    token = _MCP_CALL_CHANNEL.set(True)
    try:
        yield
    finally:
        try:
            _MCP_CALL_CHANNEL.reset(token)
        except ValueError:
            # 收尾可能落在别的任务上下文（SSE 断连后由 GC 收尾），无法复位时跳过即可。
            pass


def in_platform_mcp_call_channel() -> bool:
    """True when the tool in flight is executing on the remote platform-MCP channel."""
    return bool(_MCP_CALL_CHANNEL.get())


# 外部 MCP 会话级工作区绑定（与 Web UI 的 identity.current_project_id 彻底解耦）：
# 仅由服务端 /mcp HTTP 边界在读取 core_mcp_session_projects 后进入此上下文；
# wharttest__projects_switch 只更新本对象并标 dirty（由路由层异步回写 PG），
# 绝不改写 Web UI 的当前项目指针；Web 端浏览 / 聚焦标签页也永不影响本会话。
class McpSessionWorkspace:
    """Mutable per-request state for an external MCP session's bound workspace project."""

    __slots__ = ("project_id", "dirty")

    def __init__(self, project_id: str = "") -> None:
        self.project_id: str = str(project_id or "").strip()
        self.dirty: bool = False


_MCP_SESSION_WORKSPACE: ContextVar[McpSessionWorkspace | None] = ContextVar(
    "wharttest_ai_mcp_session_workspace", default=None
)


@contextmanager
def mcp_session_workspace(project_id: str = "") -> Iterator[McpSessionWorkspace]:
    """Bind an isolated workspace state for the duration of an external MCP HTTP request."""
    state = McpSessionWorkspace(project_id)
    token = _MCP_SESSION_WORKSPACE.set(state)
    try:
        yield state
    finally:
        try:
            _MCP_SESSION_WORKSPACE.reset(token)
        except ValueError:
            pass


def current_mcp_session_workspace() -> McpSessionWorkspace | None:
    """Return the active external MCP session workspace state, or None outside /mcp."""
    return _MCP_SESSION_WORKSPACE.get()


def current_mcp_session_project_id() -> str:
    """Bound project id for the current external MCP session (empty string if unbound / outside /mcp)."""
    state = _MCP_SESSION_WORKSPACE.get()
    return state.project_id if state is not None else ""


def set_mcp_session_project_id(project_id: str) -> bool:
    """Update the active external MCP session workspace binding.

    Returns True when updated inside an MCP session workspace context (caller must NOT
    mutate Web UI's identity.current_project_id), or False when outside /mcp.
    """
    state = _MCP_SESSION_WORKSPACE.get()
    if state is None:
        return False
    state.project_id = str(project_id or "").strip()
    state.dirty = True
    return True


class McpToolBus:
    """Platform MCP tool bus exposing domain tools to AgentScope in Runner."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        if not tool.name.startswith("wharttest__"):
            raise ValueError(f"MCP tool name must start with 'wharttest__': {tool.name!r}")
        with self._lock:
            existing = self._tools.get(tool.name)
            if existing is not None and existing is not tool:
                # 保持「后注册者生效」（重装 / 升级会先 dispose 再注册，抛异常会打断合法重载），
                # 但绝不静默覆盖：同名工具被顶掉时把两个来源都写进告警。
                logger.warning(
                    "平台 MCP 工具 %s 重名，后注册者覆盖先注册者：被覆盖=%s 覆盖=%s",
                    tool.name,
                    _describe_tool_origin(existing),
                    _describe_tool_origin(tool),
                )
            self._tools[tool.name] = tool

    def get(self, name: str) -> ToolDefinition:
        with self._lock:
            if name not in self._tools:
                raise KeyError(f"MCP tool {name!r} is not registered")
            return self._tools[name]

    def get_or_none(self, name: str) -> ToolDefinition | None:
        with self._lock:
            return self._tools.get(name)

    def unregister(self, name: str) -> None:
        with self._lock:
            self._tools.pop(name, None)

    def clear(self) -> None:
        with self._lock:
            self._tools.clear()

    def list_tools(self) -> list[dict[str, Any]]:
        with self._lock:
            tools_snapshot = sorted(self._tools.values(), key=lambda x: x.name)
        return [
            {
                "name": t.name,
                "description": t.description,
                "approval": t.approval,
                "mode": t.mode,
                "inputSchema": t.json_schema(),
                "domain": t.domain,
            }
            for t in tools_snapshot
        ]


_StackKey = tuple[str, str, str]  # (source_kind: "contrib"|"direct", owner, key_id)


class PlatformToolRegistry:
    """平台 MCP 工具注册表（进程级单例，线程安全，按注册栈追踪归属）。

    基座不注册任何业务工具：需求 / 用例 / 执行 / 缺陷 / 安全等业务域已从基座移除，
    对应工具必须由插件在自己的插件包里通过 `ctx.contribute("mcp.tool", tool)`
    （或在 setup 内调用 `register_platform_tool`）注册，停用/卸载时自动注销。
    """

    def __init__(self) -> None:
        self._bus = McpToolBus()
        self._lock = self._bus._lock
        self._stacks: dict[str, list[tuple[_StackKey, ToolDefinition]]] = {}

    def register(self, tool: ToolDefinition) -> None:
        self._bus.register(tool)

    def unregister(self, name: str) -> None:
        self._bus.unregister(name)

    def push_owned(
        self, source_kind: str, owner: str, key_id: str, tool: ToolDefinition
    ) -> None:
        """Push an owned registration onto the per-tool stack and activate it."""
        key: _StackKey = (source_kind, owner, key_id)
        with self._lock:
            stack = self._stacks.setdefault(tool.name, [])
            stack[:] = [entry for entry in stack if entry[0] != key]
            stack.append((key, tool))
            self._bus.register(tool)

    def remove_owned(
        self,
        source_kind: str,
        owner: str,
        key_id: str,
        tool_name: str,
        expected_tool: ToolDefinition | None = None,
    ) -> bool:
        """Remove an owned entry and restore any surviving lower stack entry."""
        key: _StackKey = (source_kind, owner, key_id)
        with self._lock:
            stack = self._stacks.get(tool_name)
            if stack is not None:
                had = any(entry[0] == key for entry in stack)
                if had:
                    stack[:] = [entry for entry in stack if entry[0] != key]
                if stack:
                    _, top_tool = stack[-1]
                    if self._bus.get_or_none(tool_name) is not top_tool:
                        self._bus.register(top_tool)
                    return had
                self._stacks.pop(tool_name, None)
                if had:
                    self._bus.unregister(tool_name)
                    return True
            if expected_tool is not None and self._bus.get_or_none(tool_name) is expected_tool:
                self._bus.unregister(tool_name)
                return True
            return False

    def remove_all_for_owner(self, source_kind: str, owner: str) -> list[str]:
        """Remove all registrations belonging to `(source_kind, owner)` cleanly."""
        removed: list[str] = []
        with self._lock:
            for tool_name in sorted(list(self._stacks)):
                stack = self._stacks[tool_name]
                new_stack = [
                    entry
                    for entry in stack
                    if not (entry[0][0] == source_kind and entry[0][1] == owner)
                ]
                if len(new_stack) == len(stack):
                    continue
                removed.append(tool_name)
                if new_stack:
                    self._stacks[tool_name] = new_stack
                    _, top_tool = new_stack[-1]
                    if self._bus.get_or_none(tool_name) is not top_tool:
                        self._bus.register(top_tool)
                else:
                    self._stacks.pop(tool_name, None)
                    self._bus.unregister(tool_name)
        return removed

    def owners_for_source(self, source_kind: str) -> list[str]:
        with self._lock:
            owners: set[str] = set()
            for stack in self._stacks.values():
                for (skind, owner, _), _ in stack:
                    if skind == source_kind:
                        owners.add(owner)
            return sorted(owners)

    def rebind_owner(self, source_kind: str, old_owner: str, new_owner: str) -> list[str]:
        if not old_owner or not new_owner or old_owner == new_owner:
            return []
        moved: list[str] = []
        with self._lock:
            for tool_name, stack in self._stacks.items():
                updated = False
                for idx, ((skind, owner, key_id), tool) in enumerate(stack):
                    if skind == source_kind and owner == old_owner:
                        stack[idx] = ((skind, new_owner, key_id), tool)
                        updated = True
                if updated:
                    moved.append(tool_name)
        return sorted(moved)

    def snapshot_direct_for_owner(self, owner: str) -> list[tuple[str, ToolDefinition]]:
        with self._lock:
            items: list[tuple[str, ToolDefinition]] = []
            for stack in self._stacks.values():
                for (skind, sowner, key_id), tool in stack:
                    if skind == "direct" and sowner == owner:
                        items.append((key_id, tool))
            return items

    def restore_direct_for_owner(
        self, owner: str, entries: list[tuple[str, ToolDefinition]]
    ) -> None:
        with self._lock:
            self.remove_all_for_owner("direct", owner)
            for key_id, tool in entries:
                self.push_owned("direct", owner, key_id, tool)

    def clear(self) -> None:
        with self._lock:
            self._bus.clear()
            self._stacks.clear()

    def get(self, name: str) -> ToolDefinition | None:
        return self._bus.get_or_none(name)

    def owner_of(self, name: str) -> str:
        """Return the owning plugin_id for the currently active registration of `name`, if any."""
        with self._lock:
            stack = self._stacks.get(name)
            if not stack:
                return ""
            (_skind, owner, _key_id), _tool = stack[-1]
            return str(owner or "")

    def as_entries(self) -> list[dict[str, Any]]:
        return [
            {
                "name": tool["name"],
                "mcpName": tool["name"],
                "mode": tool["mode"],
                "approval": tool["approval"],
                "description": tool["description"],
                "inputSchema": tool["inputSchema"],
                "domain": tool.get("domain", ""),
                "exposed": True,
            }
            for tool in self._bus.list_tools()
        ]


PLATFORM_TOOL_REGISTRY = PlatformToolRegistry()


def platform_tool_bus() -> McpToolBus:
    """AI 运行时共用平台注册表里的工具总线。"""
    return PLATFORM_TOOL_REGISTRY._bus


_ACTIVE_SETUP_CTX: ContextVar[Any] = ContextVar("wharttest_ai_active_setup_ctx", default=None)
_OWNER_SCOPE: ContextVar[str] = ContextVar("wharttest_ai_tool_owner_scope", default="")
_SETUP_SCOPE_TOKENS: dict[int, tuple[Token[Any], Token[str]]] = {}


@contextmanager
def platform_tool_owner_scope(plugin_id: str, *, ctx: Any = None) -> Iterator[None]:
    """Bind direct register_platform_tool() calls (including at import time) to plugin_id."""
    if ctx is not None and not callable(getattr(ctx, "contribute", None)):
        raise TypeError("ctx must provide a callable contribute() method")
    token = _OWNER_SCOPE.set(plugin_id or "")
    # Always bind _ACTIVE_SETUP_CTX (including resetting to None when ctx is None) so an
    # import-time / nested load scope cannot inherit a caller's unrelated setup context.
    ctx_token = _ACTIVE_SETUP_CTX.set(ctx)
    try:
        yield
    finally:
        _ACTIVE_SETUP_CTX.reset(ctx_token)
        _OWNER_SCOPE.reset(token)


def rebind_direct_tool_owner(old_owner: str, new_owner: str) -> list[str]:
    """Re-attribute directly registered tools from a discovery key to the resolved plugin_id."""
    return PLATFORM_TOOL_REGISTRY.rebind_owner("direct", old_owner, new_owner)


def snapshot_direct_tools_for_owner(owner: str) -> list[tuple[str, ToolDefinition]]:
    """Snapshot direct-registered tools owned by `owner` for upgrade rollback recovery."""
    return PLATFORM_TOOL_REGISTRY.snapshot_direct_for_owner(owner)


def restore_direct_tools_for_owner(
    owner: str, entries: list[tuple[str, ToolDefinition]]
) -> None:
    """Restore previously snapshotted direct tools for `owner`."""
    PLATFORM_TOOL_REGISTRY.restore_direct_for_owner(owner, entries)


def _resolve_direct_tool_owner(tool: ToolDefinition, owner: str | None = None) -> str:
    # Host-enforced scope always wins over caller/tool self-claims so a plugin cannot
    # spoof its owner as a core service or another plugin to survive disable/uninstall.
    ctx_owner = str(getattr(_ACTIVE_SETUP_CTX.get(), "plugin_id", "") or "").strip()
    if ctx_owner:
        return ctx_owner
    scope_owner = (_OWNER_SCOPE.get() or "").strip()
    if scope_owner:
        return scope_owner
    if isinstance(owner, str) and owner.strip():
        return owner.strip()
    for attr in ("plugin_id", "plugin", "owner"):
        value = getattr(tool, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def register_platform_tool(
    tool: ToolDefinition,
    *,
    ctx: Any = None,
    owner: str | None = None,
) -> None:
    """把工具注册进平台 MCP 注册表并绑定到插件生命周期。

    推荐插件在 setup(ctx, config) 中使用 `ctx.contribute("mcp.tool", tool, id=...)`；
    若在 setup 期间调用本函数，也会自动桥接到活跃插件的 `ctx.contribute("mcp.tool", ...)`，
    从而在停用 / 卸载 / reload 时随宿主自动注销；在模块导入期调用则会记录 owner，
    在 `reconcile_platform_tools` 时一并清理。
    """
    if ctx is not None and not callable(getattr(ctx, "contribute", None)):
        raise TypeError("ctx must provide a callable contribute() method")
    target_ctx = ctx if ctx is not None else _ACTIVE_SETUP_CTX.get()
    if target_ctx is not None:
        host = getattr(target_ctx, "host", None)
        if getattr(target_ctx, "_disposed", False) or getattr(host, "_stopped", False):
            raise RuntimeError(
                f"Cannot register platform tool {tool.name!r} after plugin context disposal"
            )
    if target_ctx is not None and callable(getattr(target_ctx, "contribute", None)):
        pid = str(getattr(target_ctx, "plugin_id", "") or "")
        contrib_id = f"{pid}.mcp.{tool.name}"
        host = getattr(target_ctx, "host", None)
        existing_contrib = None
        if host is not None and hasattr(host, "contributions"):
            existing_contrib = next(
                (
                    c
                    for c in host.contributions
                    if c.plugin_id == pid and c.point == "mcp.tool" and c.id == contrib_id
                ),
                None,
            )
        if existing_contrib is not None:
            existing_contrib.value = tool
            if getattr(host, _BINDING_MARKER, False):
                PLATFORM_TOOL_REGISTRY.push_owned("contrib", pid, contrib_id, tool)
        else:
            target_ctx.contribute("mcp.tool", tool, id=contrib_id)

        if not getattr(host, _BINDING_MARKER, False):
            PLATFORM_TOOL_REGISTRY.push_owned("direct", pid, contrib_id, tool)
            if callable(getattr(target_ctx, "effect", None)):
                def _cleanup_direct_tool() -> None:
                    PLATFORM_TOOL_REGISTRY.remove_owned("direct", pid, contrib_id, tool.name, tool)

                target_ctx.effect(_cleanup_direct_tool)
        return

    resolved_owner = _resolve_direct_tool_owner(tool, owner)
    PLATFORM_TOOL_REGISTRY.push_owned("direct", resolved_owner, tool.name, tool)


def unregister_platform_tools_for_owner(owner: str) -> list[str]:
    """注销指定 owner 通过直连路径注册的全部平台工具。"""
    return PLATFORM_TOOL_REGISTRY.remove_all_for_owner("direct", owner)


def reconcile_platform_tools(
    active_plugin_ids: set[str], *, drop_unowned: bool = False
) -> list[str]:
    """清理不再处于 active 状态的插件直连或声明式注册的平台工具。"""
    removed: list[str] = []
    for owner in PLATFORM_TOOL_REGISTRY.owners_for_source("direct"):
        if owner:
            if owner not in active_plugin_ids:
                removed.extend(unregister_platform_tools_for_owner(owner))
        elif drop_unowned:
            removed.extend(unregister_platform_tools_for_owner(""))
    for owner in PLATFORM_TOOL_REGISTRY.owners_for_source("manifest_ai"):
        if owner and owner not in active_plugin_ids:
            removed.extend(PLATFORM_TOOL_REGISTRY.remove_all_for_owner("manifest_ai", owner))
    return removed


def _describe_tool_origin(tool: ToolDefinition) -> str:
    """拼装工具来源描述：优先用插件信息，缺失时退到业务域，再退到工具名。"""
    parts: list[str] = []
    for attr in ("plugin_id", "plugin", "owner"):
        value = getattr(tool, attr, None)
        if isinstance(value, str) and value:
            parts.append(f"{attr}={value}")
    domain = getattr(tool, "domain", None)
    if isinstance(domain, str) and domain:
        parts.append(f"domain={domain}")
    return "(" + ", ".join(parts) + ")" if parts else f"(tool={getattr(tool, 'name', '?')})"


_BINDING_MARKER = "_wharttest_platform_tool_contributions_bound"


def _on_setup_scope_enter(ctx: Any) -> None:
    ctx_token = _ACTIVE_SETUP_CTX.set(ctx)
    owner_token = _OWNER_SCOPE.set(str(getattr(ctx, "plugin_id", "") or ""))
    _SETUP_SCOPE_TOKENS[id(ctx)] = (ctx_token, owner_token)


def _on_setup_scope_exit(ctx: Any) -> None:
    tokens = _SETUP_SCOPE_TOKENS.pop(id(ctx), None)
    if tokens is not None:
        ctx_token, owner_token = tokens
        _OWNER_SCOPE.reset(owner_token)
        _ACTIVE_SETUP_CTX.reset(ctx_token)


def bind_platform_tool_contributions(host: Any) -> None:
    """把宿主贡献点 mcp.tool 与 setup 作用域接到平台 MCP 工具注册表（重复调用幂等）。

    host 只需提供 bind_contribution_sink(point, on_add, on_remove)（即
    wharttest_kernel.Host 的通用贡献点监听机制）。绑定前的存量贡献会被回放，
    因此 runtime 在 host 创建后的任意时机调用都成立。
    """
    bind = getattr(host, "bind_contribution_sink", None)
    if not callable(bind):
        raise TypeError(
            "bind_platform_tool_contributions 需要一个提供 bind_contribution_sink 的宿主对象，"
            f"实际收到 {type(host).__name__}"
        )
    if getattr(host, _BINDING_MARKER, False):
        return

    def _on_contributed(contribution: Contribution) -> None:
        value = getattr(contribution, "value", None)
        if not isinstance(value, ToolDefinition):
            return
        PLATFORM_TOOL_REGISTRY.push_owned(
            "contrib", contribution.plugin_id, contribution.id, value
        )

    def _on_removed(contribution: Contribution) -> None:
        """注销贡献对应的工具：同工具名存在其他活跃贡献时回退到前序存活者。"""
        value = getattr(contribution, "value", None)
        if not isinstance(value, ToolDefinition):
            return
        PLATFORM_TOOL_REGISTRY.remove_owned(
            "contrib", contribution.plugin_id, contribution.id, value.name, value
        )

    bind("mcp.tool", _on_contributed, _on_removed)
    bind_scope = getattr(host, "bind_setup_scope", None)
    if callable(bind_scope):
        bind_scope(_on_setup_scope_enter, _on_setup_scope_exit)
    try:
        setattr(host, _BINDING_MARKER, True)
    except (AttributeError, TypeError):  # 只读 / 槽位宿主：内核侧按回调对去重
        pass


def get_platform_tool(name: str) -> ToolDefinition | None:
    """按工具名从平台 MCP 注册表取出工具定义（不存在返回 None）。"""
    return PLATFORM_TOOL_REGISTRY.get(name)


def get_platform_tool_owner(name: str) -> str:
    """按工具名从平台 MCP 注册表取出归属插件 ID（内置或无归属返回空串）。"""
    return PLATFORM_TOOL_REGISTRY.owner_of(name)


def platform_tool_entries() -> list[dict[str, Any]]:
    """平台 MCP 工具清单：供 AI 网关实时读取，不做缓存。"""
    return PLATFORM_TOOL_REGISTRY.as_entries()
