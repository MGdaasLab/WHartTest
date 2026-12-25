"""Dedicated FastAPI router for AI Gateway (Models, Module Routing, MCP, OAuth, Tool Approvals) and Approval Center."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from wharttest_ai.tools import mcp_session_workspace
from wharttest_contracts import DEFAULT_ADMIN_DISPLAY_NAME, ServiceError
from wharttest_services import bind_request_context, reset_request_context
from wharttest_services.mcp_oauth import resolve_callback_base_url

from .route_models import (
    McpToolsToggleBody,
    OAuthExchangeBody,
    OAuthStartBody,
    OAuthTokenBody,
    ToggleBody,
)

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

logger = logging.getLogger("wharttest_server.ai_gateway")


def build_ai_gateway_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    require_any_permission: Callable[..., None],
    raise_permission_error: Callable[[str], None],
    log_operation: Callable[..., Any],
    oauth_result_page: Callable[..., str],
) -> APIRouter:
    """Create routes for AI models, module routing, external/platform MCP, and approval center."""
    router = APIRouter()

    @router.get("/api/v1/ai/models")
    async def list_ai_models(
        project_scope: bool = False,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        # WHTEST-1076：管理态完整模型池只读按 ai.model.view 放行（按钮级权限，PERMISSION-ACTIONS.md §4；
        # 旧的 ai.model.manage / plugin.manage 持有者加载时已换算出本点）；
        # 项目范围（project_scope=True）是对话选模型器的只读口径，仍按 project.view 放行。
        if project_scope:
            require_permission("project.view")
        else:
            require_permission("ai.model.view")
        if project_scope:
            explicit_pid = (project_id or "").strip()
            project_models: list[dict[str, Any]] | None = None
            if explicit_pid:
                rt.core.identity.get_project(explicit_pid)
                target_pid = explicit_pid
                project_models = await rt.core.project_config.list_project_models_runtime(
                    rt.core.identity.current_tenant_id, target_pid
                )
            else:
                target_pid = rt.effective_project_id()
            policy = rt.core.identity.get_project_policy(target_pid)
            pool = rt.core.ai_gateway.list_models(
                project_policy=policy,
                project_models=project_models,
                only_enabled=True,
            )
        else:
            pool = rt.core.ai_gateway.list_models()
        # 只补 models.dev 推荐值给列表提示「超出推荐值」用：记录的 maxOutput 原样保留、不夹不拦（WHTEST-816）
        pool["items"] = await rt.model_catalog.annotate_recommended_max_output(pool["items"])
        return pool

    @router.get("/api/v1/ai/models/catalog/lookup")
    async def lookup_ai_model_catalog(
        modelId: str = "",  # noqa: N803 - 外部查询参数按 camelCase 契约命名
        provider: str = "",
    ) -> dict[str, Any]:
        # 目录查询与推荐参数拉取供新建弹窗使用（§4）：查看模型池即可。
        require_permission("ai.model.view")
        if not str(modelId or "").strip():
            return {
                "found": False,
                "source": "models.dev",
                "catalogReady": rt.model_catalog.is_ready,
            }
        return await rt.model_catalog.lookup_async(modelId, provider=provider)

    @router.post("/api/v1/ai/models/pull-levels")
    async def pull_model_reasoning_levels(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("ai.model.view")
        return rt.core.ai_gateway.pull_provider_levels(
            str(body.get("provider", "DeepSeek")),
            body.get("modelId"),
        )

    @router.post("/api/v1/ai/models")
    async def create_ai_model(body: dict[str, Any]) -> dict[str, Any]:
        # 模型池落库是同步 PG IO：进工作线程，不占事件循环（下同）。
        require_permission("ai.model.create")
        return await asyncio.to_thread(rt.core.ai_gateway.save_model, body)

    @router.put("/api/v1/ai/models/{model_id}")
    async def update_ai_model(model_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require_permission("ai.model.edit")
        return await asyncio.to_thread(rt.core.ai_gateway.save_model, body, model_id=model_id)

    @router.delete("/api/v1/ai/models/{model_id}")
    async def delete_ai_model(model_id: str) -> dict[str, Any]:
        # 删除模型（不可恢复操作）只认 ai.model.delete；落库由 ForcedAuditMiddleware 统一在 2xx 后
        # 调用 rt.persist_state()。
        require_permission("ai.model.delete")
        return await asyncio.to_thread(rt.core.ai_gateway.delete_model, model_id)

    @router.post("/api/v1/ai/models/fetch-models")
    async def fetch_remote_ai_models(body: dict[str, Any]) -> dict[str, Any]:
        # 新建 / 编辑弹窗的「拉取模型列表」：会带着已保存的模型凭据出网探测，所以只认这两个弹窗各自的
        # 操作级点，不随只读的 ai.model.view 放开。
        require_any_permission("ai.model.create", "ai.model.edit")
        return await asyncio.to_thread(rt.core.ai_gateway.fetch_remote_models, body)

    @router.post("/api/v1/ai/models/test")
    async def test_ai_model_draft(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("ai.model.test")
        return await asyncio.to_thread(rt.core.ai_gateway.test_model_connection, body)

    @router.post("/api/v1/ai/models/{model_id}/test")
    async def test_ai_model(model_id: str) -> dict[str, Any]:
        require_permission("ai.model.test")
        return await asyncio.to_thread(rt.core.ai_gateway.test_model_connection, model_id)

    @router.post("/api/v1/ai/models/{model_id}/test-tools")
    async def test_ai_model_tools(model_id: str) -> dict[str, Any]:
        # 「测试工具调用」：带 1 个 dummy tool 的最小 messages 请求，验证网关是否支持 tools 参数
        # （如 aigw glm-5.3-flash 带工具请求 400 的场景）。与普通连通性测试同一权限点，
        # 同样带着已保存的凭据出网；失败时把上游响应体原样回显，配置页即可看拒绝原因。
        require_permission("ai.model.test")
        return await asyncio.to_thread(
            rt.core.ai_gateway.test_model_connection,
            model_id,
            with_tools=True,
        )

    @router.get("/api/v1/ai/module-routing")
    async def get_ai_module_routing() -> dict[str, Any]:
        # WHTEST-1076：模块路由属模型配置读，按 ai.model.view 放行（写见下方 ai.model.edit）。
        require_permission("ai.model.view")
        return rt.core.ai_gateway.get_module_routing()

    @router.put("/api/v1/ai/module-routing")
    async def update_ai_module_routing(body: dict[str, str | None]) -> dict[str, Any]:
        # 改路由与模型编辑同一按钮级口径：ai.model.edit（落库由 ForcedAuditMiddleware 负责）。
        require_permission("ai.model.edit")
        return rt.core.ai_gateway.update_module_routing(body)

    # 流程 SOP 与 Quick Chat 配置路由已独立至 sop_routes.py / quickchat_routes.py。

    def _current_user() -> str:
        return str(rt.core.identity.current_user_id or "").strip()

    def _may(point: str) -> bool:
        """按钮级 MCP 判权（docs/PERMISSION-ACTIONS.md §4）：按本次操作对应的操作级点判——公共项的
        新增 / 修改 / 删除 / 连接测试分别要 ai.mcp.create / edit / delete / test。旧的 ai.mcp.manage、
        plugin.manage 持有者加载时已换算出全部点，能力不变。"""
        return bool(rt.allowed(point))

    # 外部 MCP 的写接口不整体要求管理点：任何登录用户都可建私有 MCP、改删开关自己的私有项；
    # 公共项按按钮要对应的操作级点，权限与归属由网关按记录逐条判定
    # （403 public_item_forbidden / 404 mcp_not_found）。
    @router.get("/api/v1/ai/mcp/external")
    async def list_external_mcp(
        keyword: str | None = None,
        transport: str | None = None,
        status: str | None = None,
        scope: str | None = None,
    ) -> dict[str, Any]:
        # WHTEST-1076：外部 MCP 清单属智能中心管理读，按 ai.mcp.view 放行（写按按钮见下方各路由）。
        require_permission("ai.mcp.view")
        return rt.core.ai_gateway.list_external_mcp(
            keyword=keyword,
            transport=transport,
            status=status,
            user_id=_current_user(),
            scope_filter=scope or "all",
        )

    @router.post("/api/v1/ai/mcp/external")
    async def add_external_mcp(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        # WHTEST-1000：DNS 校验走异步入口（loop.getaddrinfo），不在事件循环上阻塞解析。
        return await rt.core.ai_gateway.add_external_mcp_async(
            body, user_id=_current_user(), can_manage=_may("ai.mcp.create")
        )

    @router.put("/api/v1/ai/mcp/external/{server_id}")
    async def update_external_mcp(server_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        return await rt.core.ai_gateway.update_external_mcp_async(
            server_id, body, user_id=_current_user(), can_manage=_may("ai.mcp.edit")
        )

    @router.delete("/api/v1/ai/mcp/external/{server_id}")
    async def delete_external_mcp(server_id: str) -> dict[str, Any]:
        require_permission("project.view")
        return rt.core.ai_gateway.delete_external_mcp(
            server_id, user_id=_current_user(), can_manage=_may("ai.mcp.delete")
        )

    def _enforce_external_mcp_access(server_id: str) -> tuple[bool, set[str] | None]:
        """读类接口的项目策略闸门：先按归属收口（他人私有 → 404），再对非管理者套项目 MCP 策略。

        管理视图（ai.mcp.view）不受项目 MCP 策略收窄；其余调用方按项目策略过滤可用工具。
        """
        rt.core.ai_gateway.ensure_external_mcp_visible(server_id, user_id=_current_user())
        if _may("ai.mcp.view"):
            return True, None
        from wharttest_ai.mcp_bridge import resolve_mcp_server_policy

        policy = rt.core.identity.get_project_policy(rt.effective_project_id())
        allowed_srv, allowed_tools = resolve_mcp_server_policy(
            server_id,
            policy.mcp.model_dump(by_alias=True),
        )
        if not allowed_srv:
            raise ServiceError(
                "mcp_not_allowed_in_project",
                f"MCP 服务 {server_id!r} 未在当前项目中授权使用",
                http_status=403,
            )
        return False, allowed_tools

    @router.get("/api/v1/ai/mcp/external/{server_id}/tools")
    async def list_external_mcp_tools(server_id: str, refresh: bool = False) -> dict[str, Any]:
        # 工具清单属管理视图（ai.mcp.view）；带 refresh 是重测连接并回写工具清单，公共项按
        # 连接测试的按钮级口径（ai.mcp.test）判权。
        require_permission("ai.mcp.view")
        can_manage, allowed_tools = _enforce_external_mcp_access(server_id)
        # refresh 会重测连接并回写工具清单：网关按写路径判权（本人私有可刷，公共需管理权限）。
        # WHTEST-1000：refresh 触发同步网络握手 / DNS，整体放工作线程，不阻塞事件循环。
        # WHTEST-1152：工作线程并发到达时，网关按 server_id 合并在途握手（同一 server 只握手
        # 一次、回写一次成型），共享网关状态的互斥在领域服务里，路由层不必再加锁。
        res = await asyncio.to_thread(
            rt.core.ai_gateway.list_external_mcp_tools,
            server_id,
            refresh=refresh,
            user_id=_current_user(),
            can_manage=_may("ai.mcp.test"),
        )
        if not can_manage and allowed_tools is not None:
            tools = [
                t
                for t in (res.get("tools") or [])
                if isinstance(t, dict) and str(t.get("name") or "").strip() in allowed_tools
            ]
            res = {**res, "tools": tools, "total": len(tools)}
        return res

    @router.post("/api/v1/ai/mcp/external/{server_id}/toggle")
    async def toggle_external_mcp(server_id: str, body: ToggleBody) -> dict[str, Any]:
        require_permission("project.view")
        return rt.core.ai_gateway.toggle_external_mcp(
            server_id, body.enabled, user_id=_current_user(), can_manage=_may("ai.mcp.edit")
        )

    @router.post("/api/v1/ai/mcp/external/{server_id}/test")
    async def test_external_mcp(server_id: str) -> dict[str, Any]:
        require_permission("project.view")
        _enforce_external_mcp_access(server_id)
        # WHTEST-1000：测试连接是同步 DNS + HTTP/SSE 握手，放工作线程执行（AGENTS §9）。
        # WHTEST-961：测试连接回写公共记录状态，按写路径判权（公共项需 ai.mcp.test）。
        # WHTEST-1152：与 refresh 并发时由网关按 server_id 合并在途握手（见 list_external_mcp_tools）。
        return await asyncio.to_thread(
            rt.core.ai_gateway.test_external_mcp,
            server_id,
            user_id=_current_user(),
            can_manage=_may("ai.mcp.test"),
        )

    # ------------------------------------------------------------------
    # External MCP OAuth（契约 docs/MCP-OAUTH.md §4）
    # ------------------------------------------------------------------
    @router.post("/api/v1/ai/mcp/external/{server_id}/oauth/start")
    async def start_external_mcp_oauth(
        server_id: str,
        request: Request,
        body: OAuthStartBody | None = None,
    ) -> dict[str, Any]:
        require_permission("project.view")
        base_url = resolve_callback_base_url(request.headers, scheme=request.url.scheme)
        return rt.core.ai_gateway.start_external_mcp_oauth(
            server_id,
            force_manual=bool(body.forceManual) if body else False,
            public_base_url=base_url,
            initiated_by=rt.core.identity.current_user_id,
            user_id=_current_user(),
            can_manage=_may("ai.mcp.edit"),
        )

    @router.get("/api/v1/ai/mcp/oauth/callback", response_class=HTMLResponse)
    async def mcp_oauth_callback(
        request: Request,
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ) -> HTMLResponse:
        # 浏览器直接跳转，没有登录态：安全性由一次性、10 分钟过期的 state 保证。
        # 这是公开的 GET：中间件不留痕，而它会把访问令牌写进平台——授权完成与每一次失败
        # 都在这里显式留痕；detail 只放服务器、发起人与错误码，绝不放 code / state。
        callback_path = "/api/v1/ai/mcp/oauth/callback"
        provider_error = (error or "").strip()[:64]
        try:
            # WHTEST-1082：授权完成后会立即重测连接（同步网络握手），整体放工作线程不阻塞事件循环。
            result = await asyncio.to_thread(
                rt.core.ai_gateway.complete_oauth_callback,
                state=state or "",
                code=code,
                error=error,
            )
        except ServiceError as exc:
            await log_operation(
                request,
                actor="anonymous",
                module="ai",
                action="mcp.oauth_callback",
                path=callback_path,
                status="failure",
                status_code=400,
                detail={
                    "error": {"code": exc.code},
                    **({"authError": provider_error} if provider_error else {}),
                },
                anonymous=True,
            )
            return HTMLResponse(
                oauth_result_page(ok=False, message=exc.message),
                status_code=400,
            )
        except Exception:  # noqa: BLE001 - 回调页面永不以 500 白屏暴露内部细节
            logger.exception("MCP OAuth 回调处理失败")
            await log_operation(
                request,
                actor="anonymous",
                module="ai",
                action="mcp.oauth_callback",
                path=callback_path,
                status="failure",
                status_code=400,
                detail={"error": {"code": "callback_failed"}},
                anonymous=True,
            )
            return HTMLResponse(
                oauth_result_page(ok=False, message="授权失败，请回到平台重新发起授权。"),
                status_code=400,
            )
        # 回调是 GET，不经过 ForcedAuditMiddleware 的写请求落盘，这里显式持久化令牌。
        await rt.persist_state_async()
        initiated_by = str(result.get("initiatedBy") or "")
        await log_operation(
            request,
            actor=initiated_by or "anonymous",
            module="ai",
            action="mcp.oauth_callback",
            path=callback_path,
            status="success",
            status_code=200,
            detail={"serverId": result.get("serverId"), "name": result.get("name")},
            anonymous=not initiated_by,
        )
        return HTMLResponse(
            oauth_result_page(
                ok=True,
                message=f"授权成功，可以关闭本页并回到平台（{result.get('name') or ''}）",
            )
        )

    @router.post("/api/v1/ai/mcp/external/{server_id}/oauth/exchange")
    async def exchange_external_mcp_oauth_code(
        server_id: str,
        body: OAuthExchangeBody,
    ) -> dict[str, Any]:
        require_permission("project.view")
        # WHTEST-1082：换取令牌后立即重测连接（同步网络握手），放工作线程执行。
        return await asyncio.to_thread(
            rt.core.ai_gateway.exchange_oauth_code,
            server_id,
            body.model_dump(),
            user_id=_current_user(),
            can_manage=_may("ai.mcp.edit"),
        )

    @router.post("/api/v1/ai/mcp/external/{server_id}/oauth/token")
    async def save_external_mcp_oauth_token(
        server_id: str,
        body: OAuthTokenBody,
    ) -> dict[str, Any]:
        require_permission("project.view")
        # WHTEST-1082：保存令牌后立即重测连接（同步网络握手），放工作线程执行。
        return await asyncio.to_thread(
            rt.core.ai_gateway.save_oauth_token,
            server_id,
            body.model_dump(),
            user_id=_current_user(),
            can_manage=_may("ai.mcp.edit"),
        )

    @router.get("/api/v1/ai/mcp/external/{server_id}/oauth/status")
    async def get_external_mcp_oauth_status(server_id: str) -> dict[str, Any]:
        # OAuth 状态与断开归 ai.mcp.test（docs/PERMISSION-ACTIONS.md §2）。
        require_permission("ai.mcp.test")
        return rt.core.ai_gateway.oauth_status(server_id, user_id=_current_user())

    @router.post("/api/v1/ai/mcp/external/{server_id}/oauth/disconnect")
    async def disconnect_external_mcp_oauth(server_id: str) -> dict[str, Any]:
        require_permission("project.view")
        return rt.core.ai_gateway.disconnect_external_mcp_oauth(
            server_id, user_id=_current_user(), can_manage=_may("ai.mcp.test")
        )

    def _platform_mcp_base_url(request: Request) -> str | None:
        proto = (
            (request.headers.get("x-forwarded-proto") or request.url.scheme or "http")
            .split(",")[0]
            .strip()
        )
        host = (
            (
                request.headers.get("x-forwarded-host")
                or request.headers.get("host")
                or request.url.netloc
                or ""
            )
            .split(",")[0]
            .strip()
        )
        return f"{proto}://{host}" if host else None

    _TOOL_SCOPE_PLUGIN_IDS = {
        "api_testing": "com.wharttest.api-testing",
        "requirements": "com.wharttest.requirements",
        "requirement": "com.wharttest.requirements",
        "test_cases": "com.wharttest.test-cases",
        "test_case": "com.wharttest.test-cases",
        "ui_automation": "com.wharttest.ui-automation",
        "ui": "com.wharttest.ui-automation",
    }

    def _disabled_plugin_ids() -> set[str]:
        host = getattr(rt, "host", None)
        entries = getattr(host, "entries", ()) if host is not None else ()
        if not entries:
            return set()
        active = {
            str(getattr(entry, "id", "") or "")
            for entry in entries
            if str(getattr(entry, "state", "") or "") == "active"
        }
        disabled = {
            str(getattr(entry, "id", "") or "")
            for entry in entries
            if str(getattr(entry, "id", "") or "")
            and str(getattr(entry, "state", "") or "") != "active"
        }
        # 插件被卸载后宿主条目会消失；已知平台静态领域工具同样视为不可用。
        disabled.update(plugin_id for plugin_id in set(_TOOL_SCOPE_PLUGIN_IDS.values()) if plugin_id not in active)
        return disabled

    def _tool_plugin_available(tool: Any) -> bool:
        if not isinstance(tool, dict):
            return False
        scope = str(tool.get("scope") or "").strip()
        domain = str(tool.get("domain") or "").strip().lower()
        plugin_id = _TOOL_SCOPE_PLUGIN_IDS.get(scope) or _TOOL_SCOPE_PLUGIN_IDS.get(domain, "")
        if not plugin_id:
            return True
        return plugin_id not in _disabled_plugin_ids()

    def _filter_tools_for_disabled_plugins(payload: dict[str, Any]) -> dict[str, Any]:
        disabled = _disabled_plugin_ids()
        if not disabled:
            return payload
        out = dict(payload)
        tools = payload.get("tools")
        if isinstance(tools, list):
            filtered = [tool for tool in tools if _tool_plugin_available(tool)]
            out["tools"] = filtered
            if "totalToolsCount" in out:
                out["totalToolsCount"] = len(filtered)
            if "exposedCount" in out:
                out["exposedCount"] = sum(
                    1 for tool in filtered if isinstance(tool, dict) and tool.get("exposed")
                )
        builtin = payload.get("builtinTools")
        if isinstance(builtin, list):
            out["builtinTools"] = [tool for tool in builtin if _tool_plugin_available(tool)]
        return out

    @router.get("/api/v1/ai/mcp/platform")
    async def get_platform_mcp(request: Request) -> dict[str, Any]:
        # 登录即可（不设权限点）：端点与接入示例人人可见，令牌按用户隔离——maskedToken /
        # 客户端配置只含当前用户自己的个人令牌（WHTEST-1301）；全局的服务启停与工具开关
        # 不在本接口里放行写操作（见下方 toggle 路由的 ai.mcp.edit）。
        return _filter_tools_for_disabled_plugins(
            rt.core.ai_gateway.get_platform_mcp(
                base_url=_platform_mcp_base_url(request), user_id=_current_user()
            )
        )

    @router.post("/api/v1/ai/mcp/platform/toggle")
    async def toggle_platform_mcp(request: Request, body: ToggleBody) -> dict[str, Any]:
        require_permission("ai.mcp.edit")
        return _filter_tools_for_disabled_plugins(
            rt.core.ai_gateway.toggle_platform_mcp(
                body.enabled, base_url=_platform_mcp_base_url(request), user_id=_current_user()
            )
        )

    @router.post("/api/v1/ai/mcp/platform/regenerate-token")
    async def regenerate_platform_mcp_token() -> dict[str, Any]:
        # 登录即可（不设权限点）：轮换的是当前用户自己的个人令牌（WHTEST-1301），明文只在本响应出现一次。
        return rt.core.ai_gateway.regenerate_platform_mcp_token(user_id=_current_user())

    @router.post("/api/v1/ai/mcp/platform/tools/{tool_name}/toggle")
    async def toggle_platform_mcp_tool(
        tool_name: str, request: Request, body: ToggleBody
    ) -> dict[str, Any]:
        require_permission("ai.mcp.edit")
        return _filter_tools_for_disabled_plugins(
            rt.core.ai_gateway.toggle_platform_mcp_tool(
                tool_name, body.enabled, base_url=_platform_mcp_base_url(request), user_id=_current_user()
            )
        )

    @router.post("/api/v1/ai/mcp/platform/tools/toggle")
    async def toggle_platform_mcp_tools(request: Request, body: McpToolsToggleBody) -> dict[str, Any]:
        require_permission("ai.mcp.edit")
        return _filter_tools_for_disabled_plugins(
            rt.core.ai_gateway.toggle_platform_mcp_tools(
                body.toolNames, body.enabled, base_url=_platform_mcp_base_url(request), user_id=_current_user()
            )
        )

    @router.post("/api/v1/ai/mcp/platform/test")
    async def test_platform_mcp(request: Request) -> dict[str, Any]:
        require_permission("project.view")
        return rt.core.ai_gateway.test_platform_mcp_endpoint(
            base_url=_platform_mcp_base_url(request),
            disabled_plugin_ids=_disabled_plugin_ids(),
        )

    async def _handle_platform_mcp_http(request: Request) -> Response:
        auth_header = request.headers.get("authorization")
        granted_scope: str | None = None
        granted_allowed_tools: list[str] | None = None
        ctx_token = None
        try:
            rt.core.ai_gateway.enforce_platform_mcp_enabled()
            raw_hdr = str(auth_header or "").strip()
            scheme, _, provided = raw_hdr.partition(" ")
            provided_tok = provided.strip()
            if scheme.lower() == "bearer" and provided_tok.startswith("wht_mcp_at_"):
                # WHTEST-1011：伪造令牌洪泛不得占满合法客户端共享的全局配额。查库前按来源 IP
                # 预限流（独立窗口）——既保留 WHTEST-808 的边界（匿名风暴在进 PG 前被 429 拦下、
                # 查库频率按 IP 封顶），又不把未认证请求计入共享配额窗口。
                # 来源 IP 复用 app 层可信代理 XFF 解析（单一事实源）；函数内导入避免循环依赖。
                from .app import _request_client_ip

                rt.core.ai_gateway.enforce_platform_mcp_unauth_ip_limit(
                    _request_client_ip(request)
                )
                oauth_grant = await rt.core.mcp_oauth.verify_access_token_async(provided_tok)
                if oauth_grant is None:
                    raise ServiceError(
                        "mcp_auth_failed",
                        "无效或已过期的 MCP OAuth 访问令牌",
                        http_status=401,
                    )
                # 只有认证成功的请求才消耗共享全局配额；计费口径与静态令牌分支一致（仅 POST）。
                rt.core.ai_gateway.enforce_platform_mcp_quota(
                    consume_quota=(request.method == "POST")
                )
                grant_user_id = str(oauth_grant.get("userId") or "").strip()
                grant_tenant_id = str(oauth_grant.get("tenantId") or "").strip() or None
                user_ctx = rt.core.identity.resolve_user_context(
                    grant_user_id, tenant_id=grant_tenant_id
                )
                ctx_token = bind_request_context(user_ctx)
                request.state.audit_actor = user_ctx.user_id
                request.state.audit_actor_name = user_ctx.display_name
                request.state.audit_tenant_id = user_ctx.tenant_id
                granted_scope = str(oauth_grant.get("scope") or "mcp:tools")
                granted_allowed_tools = list(oauth_grant.get("allowedTools") or [])
            else:
                # WHTEST-1301：静态令牌分支现在有两类凭据——每用户个人令牌（绑定归属账号，
                # 审计与工具执行记到令牌主人名下，语义与上方 OAuth 分支一致）与旧全局共享令牌
                # （迁移窗口内继续放行，actor 保持 mcp:static-token）。
                static_identity = rt.core.ai_gateway.verify_platform_mcp_access(
                    auth_header,
                    consume_quota=(request.method == "POST"),
                )
                grant_user_id = str(static_identity.get("userId") or "").strip()
                if static_identity.get("mode") == "user" and grant_user_id:
                    user_ctx = rt.core.identity.resolve_user_context(grant_user_id)
                    ctx_token = bind_request_context(user_ctx)
                    request.state.audit_actor = user_ctx.user_id
                    request.state.audit_actor_name = user_ctx.display_name
                    request.state.audit_tenant_id = user_ctx.tenant_id
                else:
                    request.state.audit_actor = "mcp:static-token"
                    request.state.audit_actor_name = "Platform MCP Token"
                    request.state.audit_tenant_id = rt.core.identity.current_tenant_id
        except ServiceError as exc:
            if ctx_token is not None:
                reset_request_context(ctx_token)
                ctx_token = None
            headers: dict[str, str] = {}
            if exc.http_status == 401:
                endpoint = rt.core.ai_gateway._resolve_platform_mcp_endpoint(
                    _platform_mcp_base_url(request)
                )
                origin = endpoint[:-4] if endpoint.endswith("/mcp") else endpoint.rstrip("/")
                headers["WWW-Authenticate"] = (
                    f'Bearer realm="wharttest-mcp", '
                    f'resource_metadata="{origin}/.well-known/oauth-protected-resource"'
                )
            return JSONResponse(
                status_code=exc.http_status,
                headers=headers,
                content={
                    "code": exc.code,
                    "message": exc.message,
                    "detail": f"{exc.code}: {exc.message}",
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32001 if exc.http_status == 401 else -32000,
                        "message": exc.message,
                    },
                },
            )

        try:
            incoming_session_id = str(request.headers.get("mcp-session-id") or "").strip()
            mcp_tenant_id = str(
                getattr(request.state, "audit_tenant_id", None)
                or rt.core.identity.current_tenant_id
                or "t-1"
            ).strip()
            mcp_user_id = str(
                getattr(request.state, "audit_actor", None)
                or rt.core.identity.current_user_id
                or "mcp:static-token"
            ).strip()

            if request.method == "DELETE":
                if incoming_session_id:
                    await rt.core.mcp_workspaces.delete_binding_async(
                        mcp_tenant_id, mcp_user_id, incoming_session_id
                    )
                return Response(status_code=204)
            if request.method == "GET":
                return JSONResponse(
                    status_code=405,
                    headers={"Allow": "POST, DELETE"},
                    content={
                        "code": "method_not_allowed",
                        "message": "Use HTTP POST for Streamable HTTP JSON-RPC requests",
                    },
                )

            try:
                payload = await request.json()
            except Exception:  # noqa: BLE001 - 非法 JSON 返回标准 JSON-RPC -32700 Parse error
                return JSONResponse(
                    status_code=400,
                    content={
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    },
                )

            bound_project_id = await rt.core.mcp_workspaces.get_binding_async(
                mcp_tenant_id, mcp_user_id, incoming_session_id
            )
            session_id = incoming_session_id
            with mcp_session_workspace(bound_project_id) as ws_state:
                try:
                    rpc_out, session_id = await rt.core.ai_gateway.handle_platform_mcp_jsonrpc(
                        payload,
                        session_id=incoming_session_id or None,
                        scope=granted_scope,
                        allowed_tools=granted_allowed_tools,
                        disabled_plugin_ids=_disabled_plugin_ids(),
                    )
                finally:
                    if ws_state.dirty:
                        await rt.core.mcp_workspaces.set_binding_async(
                            mcp_tenant_id, mcp_user_id, incoming_session_id, ws_state.project_id
                        )
                        if not incoming_session_id and session_id:
                            # 客户端首次未带 Mcp-Session-Id 时同时写下生成的会话 ID：
                            # 后续无论继续省略头还是回传该头，都能命中本次切换的项目。
                            await rt.core.mcp_workspaces.set_binding_async(
                                mcp_tenant_id, mcp_user_id, session_id, ws_state.project_id
                            )
            if rpc_out is None:
                return Response(status_code=202, headers={"Mcp-Session-Id": session_id})
            return JSONResponse(
                status_code=200,
                headers={"Mcp-Session-Id": session_id},
                content=rpc_out,
            )
        except ServiceError as exc:
            return JSONResponse(
                status_code=exc.http_status,
                content={
                    "code": exc.code,
                    "message": exc.message,
                    "detail": f"{exc.code}: {exc.message}",
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32000,
                        "message": exc.message,
                    },
                },
            )
        finally:
            if ctx_token is not None:
                reset_request_context(ctx_token)

    @router.api_route("/mcp", methods=["POST", "GET", "DELETE"])
    async def platform_mcp_root(request: Request) -> Response:
        return await _handle_platform_mcp_http(request)

    @router.api_route("/api/v1/mcp", methods=["POST", "GET", "DELETE"])
    async def platform_mcp_v1(request: Request) -> Response:
        return await _handle_platform_mcp_http(request)

    @router.get("/api/v1/ai/tool-approval-rules")
    async def get_tool_approval_rules() -> dict[str, Any]:
        # 登录即可（不设权限点）：这是当前用户自己的工具审批偏好（按 user_id 隔离存取），
        # 与外观 / 通知设置同口径；对话运行时本来就不查任何审批配置权限点。
        return _filter_tools_for_disabled_plugins(
            rt.core.ai_gateway.get_tool_approval_rules(user_id=_current_user())
        )

    @router.put("/api/v1/ai/tool-approval-rules")
    async def update_tool_approval_rules(body: dict[str, Any]) -> dict[str, Any]:
        # 同上：改的是自己的审批偏好，登录即可（ai.approval.* 已在注册表退役）。
        return rt.core.ai_gateway.update_tool_approval_rules(body, user_id=_current_user())

    # ------------------------------------------------------------------
    # Base 1.8: Approval Center Full Workflow (React `/app/approvals`)
    # ------------------------------------------------------------------
    @router.get("/api/v1/approvals")
    async def list_approvals(
        tab: str = "pending",
        type: str = "all",
        risk: str = "",
        sla_status: str = "",
        keyword: str = "",
    ) -> dict[str, Any]:
        require_permission("approval.view")
        return rt.core.approvals.list_center_items(
            tab=tab,
            approval_type=type,
            risk=risk,
            sla_status=sla_status,
            keyword=keyword,
        )

    @router.get("/api/v1/approvals/stats")
    async def get_approvals_stats() -> dict[str, Any]:
        require_permission("approval.view")
        return rt.core.approvals.get_summary_stats()

    @router.get("/api/v1/approvals/rules")
    async def get_approvals_rules() -> dict[str, Any]:
        require_permission("approval.view")
        return rt.core.approvals.get_rules()

    @router.get("/api/v1/approvals/{approval_id}")
    async def get_approval_detail(approval_id: str) -> dict[str, Any]:
        require_permission("approval.view")
        return rt.core.approvals.get_center_detail(approval_id)

    @router.post("/api/v1/approvals")
    async def create_approval_ticket(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("approval.view")
        default_actor = rt.core.identity.current_display_name or DEFAULT_ADMIN_DISPLAY_NAME
        return rt.core.approvals.create_center_ticket(
            body,
            actor_name=str(body.get("submitter") or default_actor),
            tenant_id=rt.core.identity.current_tenant_id,
        )

    @router.post("/api/v1/approvals/{approval_id}/decide")
    async def decide_approval_ticket(approval_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require_permission("approval.decide")
        default_actor = rt.core.identity.current_display_name or DEFAULT_ADMIN_DISPLAY_NAME
        verdict = str(body.get("verdict") or body.get("decision") or "approved")
        comment = str(body.get("comment") or body.get("reason") or "")
        return rt.core.approvals.decide_center_ticket(
            approval_id,
            verdict=verdict,
            comment=comment,
            actor_name=str(body.get("actor") or default_actor),
        )

    @router.post("/api/v1/approvals/{approval_id}/approve")
    async def approve_approval_ticket(
        approval_id: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        require_permission("approval.decide")
        default_actor = rt.core.identity.current_display_name or DEFAULT_ADMIN_DISPLAY_NAME
        comment = str((body or {}).get("comment") or (body or {}).get("reason") or "")
        return rt.core.approvals.decide_center_ticket(
            approval_id,
            verdict="approved",
            comment=comment,
            actor_name=str((body or {}).get("actor") or default_actor),
        )

    @router.post("/api/v1/approvals/{approval_id}/reject")
    async def reject_approval_ticket(approval_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require_permission("approval.decide")
        default_actor = rt.core.identity.current_display_name or DEFAULT_ADMIN_DISPLAY_NAME
        comment = str(body.get("comment") or body.get("reason") or "")
        return rt.core.approvals.decide_center_ticket(
            approval_id,
            verdict="rejected",
            comment=comment,
            actor_name=str(body.get("actor") or default_actor),
        )

    @router.post("/api/v1/approvals/{approval_id}/forward")
    async def forward_approval_ticket(approval_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require_permission("approval.decide")
        default_actor = rt.core.identity.current_display_name or DEFAULT_ADMIN_DISPLAY_NAME
        target = str(body.get("target") or "周航 · 测试负责人")
        note = str(body.get("note") or "")
        return rt.core.approvals.forward_center_ticket(
            approval_id,
            target=target,
            note=note,
            actor_name=str(body.get("actor") or default_actor),
        )

    @router.post("/api/v1/approvals/{approval_id}/remind")
    async def remind_approval_ticket(approval_id: str) -> dict[str, Any]:
        require_permission("approval.view")
        return rt.core.approvals.remind_center_ticket(approval_id)

    @router.post("/api/v1/approvals/{approval_id}/withdraw")
    async def withdraw_approval_ticket(approval_id: str) -> dict[str, Any]:
        require_permission("approval.view")
        return rt.core.approvals.withdraw_center_ticket(approval_id)

    return router
