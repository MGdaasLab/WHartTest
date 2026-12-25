from __future__ import annotations

import re
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any, Literal

import mcp.types
from agentscope.mcp import HttpMCPConfig, MCPClient
from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionContext, PermissionDecision
from agentscope.tool import MCPTool, ToolBase, ToolChunk, ToolMiddlewareBase
from mcp import MCPError
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from pydantic import PrivateAttr
from wharttest_contracts import ServiceError

from .node_backend import NODE_EXECUTION_TOOL_NAMES
from .project_tool_scope import resolve_runtime_user_id
from .schema_sanitize import (
    sanitize_tool_description,
    sanitize_tool_name,
    sanitize_tool_schema,
)
from .toolkit_bridge import (
    ToolMeta,
    evaluate_tool_permission,
    resolve_tool_permission,
)

_SAFE_MCP_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_SANITIZE_TOOL_RE = re.compile(r"[^a-zA-Z0-9_-]")


class MCPUsageMiddleware(ToolMiddlewareBase):
    """Record remote MCP tool latency & call counters around AgentScope MCPTool execution."""

    def __init__(
        self,
        *,
        ai_gateway: Any | None,
        server_id: str,
        raw_tool_name: str,
        rule_keys: tuple[str, ...],
        user_id: str = "",
    ) -> None:
        self._ai_gateway = ai_gateway
        self._server_id = server_id
        self._raw_tool_name = raw_tool_name
        self._rule_keys = rule_keys
        self._user_id = str(user_id or "").strip()

    async def on_tool_call(
        self,
        tool: ToolBase,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., AsyncGenerator[ToolChunk, None]],
    ) -> AsyncGenerator[ToolChunk, None]:
        # 使用点二次校验：对话装配后记录可能被改成他人私有或被停用，真正外发前再问一次网关（fail-closed）。
        if self._ai_gateway is not None and hasattr(self._ai_gateway, "ensure_external_mcp_callable"):
            try:
                self._ai_gateway.ensure_external_mcp_callable(self._server_id, user_id=self._user_id)
            except ServiceError as exc:
                yield ToolChunk(
                    content=[TextBlock(text=f"{exc.code}: {exc.message}")],
                    state=ToolResultState.ERROR,
                )
                return
        t0 = time.perf_counter()
        try:
            async for chunk in next_handler(**input_kwargs):
                yield chunk
        finally:
            latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
            if self._ai_gateway is not None:
                if hasattr(self._ai_gateway, "record_external_mcp_call"):
                    self._ai_gateway.record_external_mcp_call(self._server_id, latency_ms=latency_ms)
                if hasattr(self._ai_gateway, "record_tool_rule_call"):
                    self._ai_gateway.record_tool_rule_call((tool.name, *self._rule_keys))


class PolicyAwareMCPTool(MCPTool):
    """Native AgentScope MCPTool honoring WHartTest approval rules."""

    def __init__(
        self,
        *,
        mcp_name: str,
        tool: mcp.types.Tool,
        client_gen: Callable[..., Any] | None = None,
        session: Any | None = None,
        timeout: float | None = None,
        middlewares: list[ToolMiddlewareBase] | None = None,
        stream_progress: bool = False,
        base_decision: PermissionDecision,
        non_interactive: bool = False,
    ) -> None:
        super().__init__(
            mcp_name=mcp_name,
            tool=tool,
            client_gen=client_gen,
            session=session,
            timeout=timeout,
            middlewares=middlewares,
            stream_progress=stream_progress,
        )
        # 严格上游（OpenAI / 智谱 / Anthropic）要求工具名 ≤64 字符、description 为非空字符串、
        # input_schema 为合法无悬空 $ref 的 object；self._tool.name 保持原名供远端 MCP 调用。
        self.name = sanitize_tool_name(self.name)
        self.description = sanitize_tool_description(
            self.description,
            fallback=f"MCP tool {tool.name}",
        )
        self.input_schema = sanitize_tool_schema(self.input_schema)
        # Keep is_read_only=False so AgentScope PermissionEngine always evaluates
        # WHartTest explicit rules instead of auto-allowing read_only_hint tools.
        self.is_read_only = False
        self._base_decision = base_decision
        self._non_interactive = non_interactive

    async def check_permissions(
        self,
        tool_input: dict[str, Any] | None = None,
        context: PermissionContext | None = None,
        **_kwargs: Any,
    ) -> PermissionDecision:
        _ = context
        return evaluate_tool_permission(
            base_decision=self._base_decision,
            non_interactive=self._non_interactive,
        )


def _infer_mcp_tool_mode(target_tool: Any) -> Literal["读", "写"]:
    ann = getattr(target_tool, "annotations", None)
    if ann is None:
        return "读"
    is_destructive = (
        ann.get("destructiveHint") is True or ann.get("destructive_hint") is True
        if isinstance(ann, dict)
        else (
            getattr(ann, "destructive_hint", None) is True
            or getattr(ann, "destructiveHint", None) is True
        )
    )
    is_non_readonly = (
        ann.get("readOnlyHint") is False or ann.get("read_only_hint") is False
        if isinstance(ann, dict)
        else (
            getattr(ann, "read_only_hint", None) is False
            or getattr(ann, "readOnlyHint", None) is False
        )
    )
    return "写" if (is_destructive or is_non_readonly) else "读"


class WHartTestMCPClient(MCPClient):
    """Native AgentScope MCPClient hardened for HTTP/SSE-only remote transport."""

    transport_mode: Literal["HTTP", "SSE"] = "HTTP"
    server_id: str = ""
    display_server_name: str = ""

    _approval_config: dict[str, Any] = PrivateAttr(default_factory=dict)
    _ai_gateway: Any | None = PrivateAttr(default=None)
    _tool_meta_sink: dict[str, ToolMeta] = PrivateAttr(default_factory=dict)
    _mcp_http_client_factory: Callable[[dict[str, str] | None, float | None], Any] | None = PrivateAttr(default=None)
    _read_only_only: bool = PrivateAttr(default=False)
    _non_interactive: bool = PrivateAttr(default=False)
    # 装配时记下的当前用户：每次工具调用都带着它回网关复核可见性。
    _user_id: str = PrivateAttr(default="")

    def model_post_init(self, __context: Any) -> None:
        super().model_post_init(__context)
        if not isinstance(self.mcp_config, HttpMCPConfig):
            raise ValueError("STDIO MCP transport is forbidden in WHartTest")

    @property
    def _is_sse(self) -> bool:
        return self.transport_mode == "SSE"

    def _create_http_client(self) -> Any:
        config = self.mcp_config
        assert isinstance(config, HttpMCPConfig)
        if self._is_sse:
            timeout_val = float(config.timeout or 30.0)
            if self._mcp_http_client_factory is not None:
                factory = self._mcp_http_client_factory

                def _sse_client_factory(
                    headers: dict[str, str] | None = None,
                    timeout: Any = None,
                    auth: Any = None,
                ) -> Any:
                    _ = auth
                    resolved_timeout = getattr(timeout, "read", timeout) if timeout is not None else timeout_val
                    return factory(headers, resolved_timeout)

                return sse_client(
                    url=config.url,
                    headers=config.headers,
                    timeout=timeout_val,
                    httpx_client_factory=_sse_client_factory,
                )
            return sse_client(
                url=config.url,
                headers=config.headers,
                timeout=timeout_val,
            )
        return self._create_streamable_http_client()

    @asynccontextmanager
    async def _create_streamable_http_client(self) -> AsyncGenerator[Any, None]:
        config = self.mcp_config
        assert isinstance(config, HttpMCPConfig)
        if self._mcp_http_client_factory is not None:
            client = self._mcp_http_client_factory(config.headers, config.timeout)
            async with client:
                async with streamable_http_client(
                    url=config.url,
                    http_client=client,
                ) as transport:
                    yield transport
            return
        async with super()._create_streamable_http_client() as transport:
            yield transport

    async def list_tools(self) -> list[PolicyAwareMCPTool]:
        """Report load failures to the gateway before AgentScope swallows them.

        Toolkit drops a server whose listing raises (warning only), so without this the
        MCP page keeps showing「已连接」while the model sees none of its tools.
        """
        try:
            raw_tools = await self.list_raw_tools()
            if self._read_only_only:
                raw_tools = [t for t in raw_tools if _infer_mcp_tool_mode(t) == "读"]
            return [await self.get_tool(t.name) for t in raw_tools]
        except Exception as exc:
            if self._ai_gateway is not None and hasattr(self._ai_gateway, "note_external_mcp_load_failure"):
                self._ai_gateway.note_external_mcp_load_failure(self.server_id, _describe_mcp_load_failure(exc))
            raise

    async def get_tool(self, name: str) -> PolicyAwareMCPTool:
        if self.enable_tools is not None and name not in self.enable_tools:
            raise PermissionError(f"Tool {name!r} is not allowed on MCP server {self.server_id!r}")
        tools = self._cached_tools
        if tools is None:
            tools = await self._discover_tools()
        target_tool = next((tool for tool in tools if tool.name == name), None)
        if target_tool is None:
            raise ValueError(f"Tool {name!r} not found in MCP server {self.name!r}")

        sanitized_tool = _SANITIZE_TOOL_RE.sub("x", target_tool.name)
        alias = sanitize_tool_name(f"mcp__{self.name}__{sanitized_tool}")
        tool_mode: Literal["读", "写"] = _infer_mcp_tool_mode(target_tool)
        if self._read_only_only and tool_mode != "读":
            raise PermissionError(
                f"Write MCP tool {target_tool.name!r} is forbidden in read-only subagent mode"
            )
        # Do not fall back to bare Read/Write/Edit/Bash/PowerShell/NodeListDir names on
        # external MCP servers so built-in execution-node rules never cross trust boundaries.
        candidate_keys: tuple[str, ...] = (
            (f"{self.server_id}:{target_tool.name}",)
            if target_tool.name in NODE_EXECUTION_TOOL_NAMES
            else (f"{self.server_id}:{target_tool.name}", target_tool.name)
        )
        base_decision = resolve_tool_permission(
            tool_name=alias,
            candidate_rule_keys=candidate_keys,
            source="external_mcp",
            mode=tool_mode,
            tool_approval_flag="never",
            approval_config=self._approval_config,
        )
        middleware = MCPUsageMiddleware(
            ai_gateway=self._ai_gateway,
            server_id=self.server_id,
            raw_tool_name=target_tool.name,
            rule_keys=candidate_keys,
            user_id=self._user_id,
        )
        wrapped = PolicyAwareMCPTool(
            mcp_name=self.name,
            tool=target_tool,
            client_gen=self._get_client_gen,
            timeout=self.execution_timeout,
            stream_progress=self.stream_progress,
            middlewares=[middleware],
            base_decision=base_decision,
            non_interactive=self._non_interactive,
        )
        display_srv = self.display_server_name or self.name
        self._tool_meta_sink[wrapped.name] = ToolMeta(
            name=wrapped.name,
            display_name=f"{display_srv} · {target_tool.name}",
            source="external_mcp",
            mode=tool_mode,
            server_id=self.server_id,
            raw_tool_name=target_tool.name,
            rule_keys=candidate_keys,
        )
        return wrapped


def _describe_mcp_load_failure(exc: BaseException) -> str:
    """Flatten the SDK's exception group into one readable reason for the MCP page."""
    leaf: BaseException = exc
    while getattr(leaf, "exceptions", None):
        leaf = leaf.exceptions[0]
    if isinstance(leaf, MCPError):
        return "对话加载 MCP 工具失败：服务端拒绝了请求，请检查访问令牌或重新测试连接。"
    return f"对话加载 MCP 工具失败：{leaf}"


def _sanitize_mcp_name(server_id: str, used: set[str]) -> str:
    base = _SAFE_MCP_NAME_RE.sub("_", server_id).strip("_") or "mcp"
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def resolve_mcp_server_policy(
    server_id: str,
    mcp_policy: dict[str, Any] | None,
) -> tuple[bool, set[str] | None]:
    """Resolve (allowed, optional_tool_allowlist) for an external MCP server under project policy."""
    if not isinstance(mcp_policy, dict) or str(mcp_policy.get("mode") or "").strip() != "custom":
        return True, None
    server_rules = (
        mcp_policy.get("serverRules")
        if "serverRules" in mcp_policy
        else mcp_policy.get("server_rules")
    )
    rule = server_rules.get(server_id) if isinstance(server_rules, dict) else None
    if not isinstance(rule, dict) or not rule.get("enabled", False):
        return False, None
    tool_mode = str(
        (rule.get("toolMode") if rule.get("toolMode") is not None else rule.get("tool_mode"))
        or "all"
    ).strip()
    if tool_mode != "allowlist":
        return True, None
    raw_tools = (
        rule.get("allowedTools")
        if "allowedTools" in rule
        else rule.get("allowed_tools")
    )
    allowed_tools = {str(t).strip() for t in (raw_tools or []) if str(t).strip()}
    if not allowed_tools:
        return False, None
    return True, allowed_tools


def build_external_mcp_clients(
    *,
    ai_gateway: Any | None,
    approval_config: dict[str, Any] | None,
    tool_meta: dict[str, ToolMeta],
    allowed_tools: list[str] | None = None,
    mcp_policy: dict[str, Any] | None = None,
    project_tool_scopes: Any | None = None,
    mcp_http_client_factory: Callable[[dict[str, str] | None, float | None], Any] | None = None,
    read_only_only: bool = False,
    non_interactive: bool = False,
    current_user_resolver: Callable[[], str] | None = None,
) -> list[WHartTestMCPClient]:
    """Build native AgentScope HTTP/SSE MCPClient instances from active gateway configs.

    只装配当前用户可见的 MCP（公共 + 本人私有）；拿不到用户时网关只回公共条目（fail-closed）。
    """
    if ai_gateway is None or not hasattr(ai_gateway, "list_active_external_mcp_configs"):
        return []

    user_id = resolve_runtime_user_id(current_user_resolver, project_tool_scopes)
    raw_configs = ai_gateway.list_active_external_mcp_configs(user_id=user_id)
    allow_filter = {name.strip() for name in (allowed_tools or []) if str(name).strip()}
    clients: list[WHartTestMCPClient] = []
    used_names: set[str] = set()

    for cfg in raw_configs:
        if not isinstance(cfg, dict):
            continue
        sid = str(cfg.get("id") or "").strip()
        url = str(cfg.get("url") or "").strip()
        transport = str(cfg.get("transport") or "HTTP").strip().upper()
        if not sid or not url or transport not in ("HTTP", "SSE"):
            continue
        if project_tool_scopes is not None:
            from .project_tool_scope import resolve_mcp_server_policy_in_scopes

            policy_allowed, policy_tool_allowlist, _ = resolve_mcp_server_policy_in_scopes(
                sid, project_tool_scopes
            )
        else:
            policy_allowed, policy_tool_allowlist = resolve_mcp_server_policy(sid, mcp_policy)
        if not policy_allowed:
            continue
        mcp_name = _sanitize_mcp_name(sid, used_names)

        enable_tools: list[str] | None = None
        if allow_filter:
            prefix = f"mcp__{mcp_name}__"
            matched = [
                (item[len(prefix) :] if item.startswith(prefix) else item)
                for item in allow_filter
                if item.startswith(prefix) or "::" not in item
            ]
            if not matched:
                continue
            enable_tools = sorted(set(matched))

        if policy_tool_allowlist is not None:
            if enable_tools is not None:
                intersected = sorted(set(enable_tools) & policy_tool_allowlist)
                if not intersected:
                    continue
                enable_tools = intersected
            else:
                enable_tools = sorted(policy_tool_allowlist)

        timeout_s = float(cfg.get("timeout") or 30.0)
        headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else None
        client = WHartTestMCPClient(
            name=mcp_name,
            is_stateful=False,
            transport_mode="SSE" if transport == "SSE" else "HTTP",
            server_id=sid,
            display_server_name=str(cfg.get("name") or sid),
            enable_tools=enable_tools,
            execution_timeout=timeout_s,
            mcp_config=HttpMCPConfig(
                url=url,
                headers=headers or None,
                timeout=timeout_s,
            ),
        )
        client._approval_config = dict(approval_config) if isinstance(approval_config, dict) else {}
        client._ai_gateway = ai_gateway
        client._tool_meta_sink = tool_meta
        client._mcp_http_client_factory = mcp_http_client_factory
        client._read_only_only = bool(read_only_only)
        client._non_interactive = bool(non_interactive)
        client._user_id = user_id
        clients.append(client)

    return clients
