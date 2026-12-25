"""Dynamic AgentScope registration for declarative plugin `aiTools` (T1-backed)."""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from pydantic import BaseModel, ConfigDict
from wharttest_contracts import PluginAiToolSpec, ServiceError

from .schema_sanitize import (
    sanitize_tool_description,
    sanitize_tool_schema,
)
from .tools import PLATFORM_TOOL_REGISTRY, ToolDefinition

logger = logging.getLogger("wharttest.ai.plugin_tools")

_SAFE_SEGMENT_RE = re.compile(r"[^a-z0-9_]+")
_PLUGIN_TOOL_HOST_CTX: ContextVar[dict[str, Any] | None] = ContextVar(
    "wharttest_plugin_tool_host_ctx",
    default=None,
)


@contextmanager
def plugin_tool_host_context(host_ctx: dict[str, Any] | None) -> Iterator[None]:
    """Pin trusted server `_host` scope (`tenantId`/`projectId`/`userId`) for T1 plugin `aiTools` calls."""
    token = _PLUGIN_TOOL_HOST_CTX.set(dict(host_ctx) if isinstance(host_ctx, dict) else None)
    try:
        yield
    finally:
        try:
            _PLUGIN_TOOL_HOST_CTX.reset(token)
        except ValueError:
            # WHTEST-805: 生成器可能在另一个任务上下文里收尾（如 SSE 客户端断连后由
            # GC finalizer 任务 aclose），token 无法跨上下文复位——此刻该上下文从未
            # 被本上下文管理器改写过，直接跳过即可；若按原样抛出，会替换掉正在传播
            # 的 GeneratorExit，令断连收尾分支永远走不到。
            pass


def current_plugin_tool_host_context() -> dict[str, Any] | None:
    """The trusted host scope pinned for the plugin tool call in flight, if any.

    Set by server code only (`plugin_tool_host_context`), never by a model: the same
    server-verified `userId` the worker receives in `_host`. The host's permission gate reads it
    when no request identity is bound, so a tool call outside an HTTP request is still answered
    for a real user instead of the identity service's built-in default.
    """
    ctx = _PLUGIN_TOOL_HOST_CTX.get()
    return dict(ctx) if isinstance(ctx, dict) and ctx else None


class DynamicPluginToolInput(BaseModel):
    """Permissive Pydantic v2 input container for JSON-Schema-declared plugin `aiTools`."""

    model_config = ConfigDict(extra="allow")


def make_plugin_ai_tool_name(plugin_id: str, tool_name: str) -> str:
    """Build deterministic namespaced platform tool ID `wharttest__plugin_<id>__<tool>`.

    Wire-level 64-char truncation happens at the LLM boundary (`_wrap_platform_tool`) so
    internal registry lookups, allowlists, and approval rules keep using the full stable ID.
    """
    safe_pid = _SAFE_SEGMENT_RE.sub("_", plugin_id.strip().lower()).strip("_") or "custom"
    safe_tool = _SAFE_SEGMENT_RE.sub("_", tool_name.strip().lower()).strip("_") or "action"
    return f"wharttest__plugin_{safe_pid}__{safe_tool}"


def build_plugin_ai_tool_definition(
    *,
    plugin_id: str,
    spec: PluginAiToolSpec,
    invoker: Callable[[str, dict[str, Any]], Awaitable[Any]],
) -> ToolDefinition:
    """Wrap a manifest `PluginAiToolSpec` into a platform `ToolDefinition` wired to Tool Approval."""
    full_name = make_plugin_ai_tool_name(plugin_id, spec.name)
    safe_domain = f"plugin_{_SAFE_SEGMENT_RE.sub('_', plugin_id.strip().lower()).strip('_')}"
    mode_zh = "写" if spec.mode == "write" else "读"

    async def _handler(payload: DynamicPluginToolInput) -> Any:
        args = dict(payload.model_extra or {})
        try:
            return await invoker(spec.action, args)
        except ServiceError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface plugin T1 errors cleanly to AgentScope
            return {"ok": False, "pluginId": plugin_id, "action": spec.action, "error": str(exc)}

    schema = sanitize_tool_schema(spec.input_schema or {})

    return ToolDefinition(
        name=full_name,
        domain=safe_domain,
        action=spec.name,
        description=sanitize_tool_description(
            spec.description,
            fallback=f"Invoke plugin {plugin_id} action {spec.action}",
        ),
        input_model=DynamicPluginToolInput,
        handler=_handler,
        approval="never",
        mode=mode_zh,
        schema_override=schema,
    )


def register_active_plugin_ai_tools(
    host: Any,
    *,
    action_authorizer: Callable[[str, str], bool],
    tenant_resolver: Callable[[], str] | None = None,
    host_context_resolver: Callable[[], dict[str, Any]] | None = None,
    host_scope_enricher: Callable[
        [str, dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any] | None]
    ] | None = None,
    project_access_authorizer: Callable[
        [str, str, dict[str, Any]], Awaitable[None]
    ] | None = None,
    host_action_invoker: Callable[
        [str, str, dict[str, Any], dict[str, Any]], Awaitable[Any]
    ] | None = None,
    post_invoke_hook: Callable[
        [str, str, Any, dict[str, Any]], Any
    ] | None = None,
) -> list[str]:
    """Register manifest `aiTools` for every active plugin that has a running `t1.client`.

    Reconciles the dedicated `manifest_ai` source slice on `PLATFORM_TOOL_REGISTRY` so
    plugin disable, upgrade, rollback, or uninstall cleanly removes stale tools.

    `action_authorizer(plugin_id, action)` is mandatory and fail-closed by construction: the
    invoker talks to the worker directly, bypassing the HTTP action-permission gate, so the host
    must say for every call whether the current identity may run the tool's action (the same
    gate the plugin's own page goes through with `plugin.invoke`).

    `host_scope_enricher(plugin_id, host_scope, payload)` (optional, async) lets the server add
    trusted keys to the pinned `_host` right before the call. The page HTTP path gets the project
    outbound whitelist and the payload-selected project environment from `dispatch_plugin_http`;
    aiTool calls bypass dispatch entirely, so without this hook those two execution prerequisites
    never reach the worker (WHTEST-2289). A `ServiceError` raised here short-circuits the tool
    call the same way the page dispatch does; any other failure is logged and the call proceeds
    without enrichment (the worker's guards behind a missing key stay fail-closed).

    `host_action_invoker(plugin_id, action, payload, host_scope)` (optional, async) executes
    `provider: host` tools — manifest-declared tools whose implementation lives server-side
    because they write core main data the T1 worker has no channel back to. The declaration
    stays in the manifest (visibility follows the plugin, permission registered in
    `entry.actionPermissions`), so the same `action_authorizer` gate applies; the handler is
    called with the pinned host scope (`tenantId`/`projectId`/`userId`) instead of a `_host`
    payload key. When the host provides no handler, host tools are skipped with a warning
    rather than registered dead (fail-closed).

    `project_access_authorizer(plugin_id, method, host_scope)` (optional, async) applies the
    project-level plugin policy to the direct worker call. It receives ``GET`` for read tools and
    ``POST`` for write tools and must raise ``ServiceError`` when the plugin is denied or only
    read-only in the target project; the invoker returns that refusal without touching the worker.
    """
    registry = PLATFORM_TOOL_REGISTRY
    for stale_owner in registry.owners_for_source("manifest_ai"):
        registry.remove_all_for_owner("manifest_ai", stale_owner)
    if host is None:
        return []
    registered: list[str] = []

    t1_clients: dict[str, Any] = {}
    for contrib in getattr(host, "contributions", []):
        if getattr(contrib, "point", "") == "t1.client" and getattr(contrib, "value", None) is not None:
            t1_clients[str(contrib.plugin_id)] = contrib.value

    for entry in getattr(host, "entries", []):
        if getattr(entry, "state", "") != "active":
            continue
        manifest = getattr(entry, "manifest", None)
        ai_tools = getattr(manifest, "ai_tools", None) or []
        if not ai_tools:
            continue
        pid = str(entry.id)
        t1_client = t1_clients.get(pid)
        needs_t1 = any(str(getattr(s, "provider", "t1") or "t1") != "host" for s in ai_tools)
        if t1_client is None and needs_t1:
            logger.warning("插件 %s 声明了 aiTools 但无可用 t1.client，跳过工具注册", pid)
            continue

        def _gate(owner_id: str, action: str) -> dict[str, Any] | None:
            # The HTTP gate's permission check, applied by hand: without it a viewer could
            # write through a model what the plugin page would refuse (fail-closed: an
            # authorizer that raises closes the gate too).
            try:
                allowed = bool(action_authorizer(owner_id, action))
            except Exception as exc:  # noqa: BLE001 - never let a broken gate pass a call
                logger.warning(
                    "插件 AI 工具权限校验异常，按拒绝处理 plugin=%s action=%s：%s", owner_id, action, exc
                )
                allowed = False
            if not allowed:
                logger.info(
                    "插件 AI 工具调用被拒绝：当前身份无权执行 plugin=%s action=%s", owner_id, action
                )
                return {
                    "ok": False,
                    "code": "permission_denied",
                    "message": "当前用户没有执行该插件动作的权限。",
                }
            return None

        def _resolve_host_scope() -> tuple[dict[str, Any], str]:
            pinned_ctx = _PLUGIN_TOOL_HOST_CTX.get()
            if isinstance(pinned_ctx, dict) and pinned_ctx:
                host_scope = dict(pinned_ctx)
            elif host_context_resolver is not None:
                resolved = host_context_resolver()
                host_scope = dict(resolved) if isinstance(resolved, dict) else {}
            else:
                host_scope = {}
            tenant = str(
                host_scope.get("tenantId")
                or (tenant_resolver() if tenant_resolver is not None else "t-1")
                or "t-1"
            ).strip() or "t-1"
            host_scope.setdefault("tenantId", tenant)
            return host_scope, tenant

        async def _project_gate(
            owner_id: str, mode: str, host_scope: dict[str, Any]
        ) -> dict[str, Any] | None:
            if project_access_authorizer is None:
                return None
            method = "POST" if str(mode or "").strip().lower() == "write" else "GET"
            try:
                result = project_access_authorizer(owner_id, method, host_scope)
                if inspect.isawaitable(result):
                    await result
            except ServiceError as exc:
                return {"ok": False, "code": exc.code, "message": exc.message}
            except Exception as exc:  # noqa: BLE001 - broken policy source must fail closed
                logger.warning(
                    "插件 AI 工具项目授权校验异常，按拒绝处理 plugin=%s：%s", owner_id, exc
                )
                return {
                    "ok": False,
                    "code": "permission_denied",
                    "message": "当前用户没有在该项目使用该插件的权限。",
                }
            return None

        def _make_invoker(
            client: Any, owner_id: str, mode: str
        ) -> Callable[[str, dict[str, Any]], Awaitable[Any]]:
            async def _invoke(action: str, payload: dict[str, Any]) -> Any:
                refusal = _gate(owner_id, action)
                if refusal is not None:
                    return refusal
                # Strip any LLM-supplied `_host` and inject server-verified scope (fail-closed)
                safe_payload = {k: v for k, v in payload.items() if k != "_host"}
                host_scope, tenant = _resolve_host_scope()
                refusal = await _project_gate(owner_id, mode, host_scope)
                if refusal is not None:
                    return refusal
                if host_scope:
                    if host_scope_enricher is not None:
                        # dispatch_plugin_http gives page calls the project outbound whitelist and
                        # the payload-selected environment; the model channel gets them here
                        # instead (a ServiceError short-circuits like the page dispatch would).
                        try:
                            extra = await host_scope_enricher(owner_id, host_scope, safe_payload)
                        except ServiceError:
                            raise
                        except Exception as exc:  # noqa: BLE001 - guards behind a missing key stay fail-closed
                            logger.warning(
                                "插件 AI 工具宿主上下文富化失败，按未富化继续 plugin=%s action=%s：%s",
                                owner_id,
                                action,
                                exc,
                            )
                        else:
                            if isinstance(extra, dict) and extra:
                                host_scope = {**host_scope, **extra}
                    safe_payload["_host"] = host_scope
                result = await client.invoke(action, safe_payload, tenant=tenant, timeout=20.0)
                if post_invoke_hook is not None:
                    try:
                        post_invoke_hook(owner_id, action, result, dict(host_scope))
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "插件 AI 工具 post_invoke_hook 异常 plugin=%s action=%s：%s",
                            owner_id,
                            action,
                            exc,
                        )
                return result

            return _invoke

        def _make_host_invoker(
            owner_id: str, mode: str
        ) -> Callable[[str, dict[str, Any]], Awaitable[Any]]:
            async def _invoke(action: str, payload: dict[str, Any]) -> Any:
                refusal = _gate(owner_id, action)
                if refusal is not None:
                    return refusal
                # Same `_host` strip as the T1 path; the handler receives the pinned host scope
                # directly instead of a payload key — it resolves the environment itself from
                # the project config service, so no enricher round-trip is needed here.
                safe_payload = {k: v for k, v in payload.items() if k != "_host"}
                host_scope, _tenant = _resolve_host_scope()
                refusal = await _project_gate(owner_id, mode, host_scope)
                if refusal is not None:
                    return refusal
                return await host_action_invoker(owner_id, action, safe_payload, dict(host_scope))

            return _invoke

        for spec in ai_tools:
            mode = str(getattr(spec, "mode", "read") or "read")
            if str(getattr(spec, "provider", "t1") or "t1") == "host":
                if host_action_invoker is None:
                    logger.warning(
                        "插件 %s 声明了宿主工具 %s，但宿主未提供实现，跳过注册（fail-closed）",
                        pid,
                        spec.name,
                    )
                    continue
                tool_invoker = _make_host_invoker(pid, mode)
            else:
                tool_invoker = _make_invoker(t1_client, pid, mode)
            tool_def = build_plugin_ai_tool_definition(
                plugin_id=pid,
                spec=spec,
                invoker=tool_invoker,
            )
            registry.push_owned("manifest_ai", pid, f"ai_tool:{spec.name}", tool_def)
            registered.append(tool_def.name)
    return registered
