"""Dedicated FastAPI router for health, database status, runtime snapshot/profile/role controls, and service bridge."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from wharttest_contracts import ServiceError

from .plugin_packages import update_local_package_meta
from .route_models import InvokeBody, ProfileBody, RoleBody, ToggleBody
from .runtime import PACK_FILES

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_platform_control_router(
    rt: PlatformRuntime,
    *,
    effective_require_auth: bool,
    require_permission: Callable[[str], None],
    require_any_permission: Callable[..., None],
) -> APIRouter:
    """Create routes for `/api/health`, `/api/v1/system/database-status`, runtime snapshot/profile/toggle, and service invoke."""
    router = APIRouter()

    @router.get("/api/health", response_model=None)
    async def health() -> dict[str, Any] | JSONResponse:
        unavailable = rt.persistence.backend == "postgresql-unavailable"
        payload = {
            "status": "degraded" if unavailable else "ok",
            "version": "3.0.0",
            "aiEngine": "agentscope",
            "agentscopeVersion": rt.agentscope_version,
            "persistenceEnabled": rt.persistence.enabled,
            "databaseBackend": rt.persistence.backend,
            "dbPath": rt.persistence.display_target,
            "persistenceError": rt.persistence.error,
            "operationLog": rt.core.oplogs.status(),
            "notifications": rt.core.notifications.status(),
            "projectConfig": rt.core.project_config.status(),
            # 模型池：只读已缓存的加载状态（不做 IO）。未加载 = 仍按旧快照运行、写返回 503，error 带原因。
            "modelPool": rt.core.ai_gateway.model_pool_health(),
            "nodes": rt.node_gateway.status(),
            "pluginKv": rt.core.data_store.status(),
            "pluginRuntimeEnv": rt.plugin_runtime_env.status(),
        }
        if unavailable:
            return JSONResponse(status_code=503, content=payload)
        return payload

    @router.get("/api/v1/system/database-status")
    async def get_database_status() -> dict[str, Any]:
        # WHTEST-1076：数据库状态属系统管理读，按 system.config 的查看 / 编辑点放行
        # （旧 system.config.manage、plugin.manage 持有者加载时已换算出 system.config.edit）。
        require_any_permission("system.config.view", "system.config.edit")
        return {
            "enabled": rt.persistence.enabled,
            "backend": rt.persistence.backend,
            "dbPath": rt.persistence.display_target,
            "error": rt.persistence.error,
            # 统计要跑 5 条 COUNT(*)：放到工作线程，不占用事件循环。
            "tableCounts": await asyncio.to_thread(rt.persistence.inspect_counts),
            "operationLog": await asyncio.to_thread(rt.core.oplogs.status),
        }

    @router.get("/api/state")
    async def api_state() -> dict[str, Any]:
        # 运行时快照只含插件清单 / 贡献 / 状态计数，按插件管理视图（plugin.view）放行。
        if effective_require_auth:
            require_permission("plugin.view")
        return rt.snapshot()

    @router.post("/api/role")
    async def api_role(body: RoleBody) -> dict[str, Any]:
        # WHTEST-1201：本路由不在 PERMISSION-ACTIONS.md §4 迁移表内，按 §4 规则沿用原点 plugin.manage——
        # 切换的是无请求上下文线程的全局回退身份（identity/base.py 的 _default_role/_default_user_id），
        # 属平台管理动作，不得放宽到按钮编辑级 plugin.edit。
        if effective_require_auth:
            require_permission("plugin.manage")
        async with rt.lock:
            rt.core.identity.set_role(body.role)
        return rt.snapshot()

    @router.post("/api/profile")
    async def api_profile(body: ProfileBody) -> dict[str, Any]:
        # WHTEST-1201：表外路由沿用原点（见 /api/role 注释）；切换方案包会触发整仓运行时重载。
        require_permission("plugin.manage")
        if body.name not in PACK_FILES:
            raise ServiceError("profile_not_found", f"unknown profile: {body.name}", http_status=404)
        deferred_local_ids = sorted(
            pid
            for pid, plug in list(rt.registry.items())
            if getattr(plug, "_deferred_entry", False) and pid in rt.installed_packages
        )
        async with AsyncExitStack() as stack:
            for pid in deferred_local_ids:
                await stack.enter_async_context(rt.plugin_admin_guard(pid))
            async with rt.lock:
                rt.profile_name = body.name if body.name.startswith("pack-") else f"pack-{body.name}"
                rt.runtime_overrides.clear()
                for pid in list(rt.installed_packages):
                    plug = rt.registry.get(pid)
                    is_deferred = plug is None or getattr(plug, "_deferred_entry", False)
                    if is_deferred and rt._is_local_package_enabled(
                        pid, rt.installed_packages.get(pid) or {}
                    ):
                        try:
                            await rt.ensure_local_package_loaded_async(pid)
                        except ServiceError:
                            rt.runtime_overrides[pid] = True
                await rt.reload()
        return rt.snapshot()

    @router.post("/api/plugins/{plugin_id}/toggle")
    async def api_toggle(plugin_id: str, body: ToggleBody) -> dict[str, Any]:
        require_permission("plugin.edit")
        guard_pid = rt.resolve_plugin_id(plugin_id)
        async with rt.plugin_admin_guard(guard_pid), rt.lock:
            pid = rt.resolve_plugin_id(plugin_id)
            if not body.enabled and rt._plugin_kind(pid) == "core":
                raise ServiceError(
                    "core_disable_forbidden",
                    f"Core plugin {pid!r} cannot be disabled",
                    http_status=400,
                )
            prev_catalog = (
                dict(rt.market_state[pid])
                if isinstance(rt.market_state.get(pid), dict)
                else None
            )
            if body.enabled:
                await rt.ensure_local_package_loaded_async(pid)
            rt.runtime_overrides[pid] = not body.enabled
            rt._set_plugin_enabled_patch(pid, body.enabled)
            if pid in rt.market_state:
                rt.market_state[pid]["enabled"] = body.enabled
                if body.enabled:
                    rt.market_state[pid]["installed"] = True
                    rt.market_state[pid]["uninstalled"] = False
            if not body.enabled:
                rt._demote_local_t0_to_deferred(pid)
            await rt.reload()
            entry = next((e for e in (rt.host.entries if rt.host else []) if e.id == pid), None)
            if body.enabled and (entry is None or entry.state != "active"):
                # 激活失败不得留下 enabled=true：回滚运行时覆盖 / 市场状态 / meta。
                rt.runtime_overrides[pid] = True
                if prev_catalog is not None:
                    restored = dict(prev_catalog)
                    restored["enabled"] = False
                    rt.market_state[pid] = restored
                elif pid in rt.market_state:
                    rt.market_state[pid]["enabled"] = False
                rt._set_plugin_enabled_patch(pid, False)
                if pid in rt.installed_packages:
                    rt.installed_packages[pid]["enabled"] = False
                    if rt.plugins_dir is not None:
                        update_local_package_meta(rt.plugins_dir, pid, enabled=False)
                rt._demote_local_t0_to_deferred(pid)
                await rt.reload()
                reason = entry.reason if entry is not None else ""
                raise ServiceError(
                    "plugin_activation_failed" if entry is not None else "plugin_not_loaded",
                    reason or "插件启用后未激活，已回滚为停用状态",
                    http_status=400,
                )
            if pid in rt.installed_packages:
                rt.installed_packages[pid]["enabled"] = body.enabled
                if rt.plugins_dir is not None:
                    update_local_package_meta(rt.plugins_dir, pid, enabled=body.enabled)
        return rt.snapshot()

    @router.get("/api/services")
    async def api_services() -> dict[str, Any]:
        snap = rt.snapshot()
        return {"services": snap["services"]}

    @router.post("/api/services/{service}/{action}")
    async def api_invoke_service(
        service: str,
        action: str,
        request: Request,
        body: InvokeBody | None = None,
    ) -> dict[str, Any]:
        # X-Wharttest-T2-Bridge 为「有则必验」的 T2 来源/防跨插件重放证明（失效返回 403）；
        # 主访问控制仍由会话身份认证 + _authorize_plugin_route 强校验共同完成。
        bridge_project_id: str | None = None
        if "x-wharttest-t2-bridge" in request.headers:
            bridge_claims = await rt.verify_t2_bridge_token_async(
                request.headers.get("x-wharttest-t2-bridge") or "",
                plugin_id=None,
                method="GET" if action in ("list", "count", "get") else "POST",
            )
            bridge_project_id = str(bridge_claims.get("projectId") or "")
        return await rt.invoke_service_action(
            service,
            action,
            body.payload if body else {},
            project_id=bridge_project_id,
        )

    return router
