"""Dedicated FastAPI router for plugin navigation scope & placement overrides.

Endpoints:
- `GET    /api/v1/plugins/{plugin_id}/placement` — read default, override, effective placement & group options
- `PUT    /api/v1/plugins/{plugin_id}/placement` — save admin override (requires `plugin.edit`)
- `DELETE /api/v1/plugins/{plugin_id}/placement` — reset to manifest defaults (requires `plugin.edit`)
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter
from wharttest_contracts import ServiceError
from wharttest_services import available_nav_groups

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_plugin_nav_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    """Create `/api/v1/plugins/{plugin_id}/placement` routes."""
    router = APIRouter()

    def _tenant_and_actor() -> tuple[str, str]:
        tenant_id = rt.core.identity.current_tenant_id or "t-1"
        actor = rt.core.identity.current_display_name or rt.core.identity.current_user_id or "u-admin"
        return tenant_id, actor

    def _resolve_existing_plugin(plugin_id: str) -> str:
        pid = rt.resolve_plugin_id(plugin_id)
        if pid not in rt.registry and pid not in rt.market_state:
            raise ServiceError("plugin_not_found", f"插件 {plugin_id!r} 未找到。", http_status=404)
        return pid

    @router.get("/api/v1/plugins/{plugin_id}/placement")
    async def get_plugin_placement(plugin_id: str) -> dict[str, Any]:
        require_permission("project.view")
        pid = _resolve_existing_plugin(plugin_id)
        # 管理视图（plugin.view）不受项目插件可见性收窄；其余调用方仍按 composition 可见性判。
        if not rt.allowed("plugin.view") and not await rt.is_plugin_visible_in_composition_async(pid):
            raise ServiceError("permission_denied", "无权查看该插件的菜单配置。", http_status=403)
        tenant_id, _ = _tenant_and_actor()
        default_place = rt.default_plugin_placement(pid)
        override = await rt.plugin_nav_store.get_or_fallback_async(tenant_id, pid)
        effective = rt.merge_plugin_placement(default_place, override)
        return {
            "pluginId": pid,
            "isCore": rt.is_core_plugin(pid),
            "defaultPlacement": default_place,
            "override": override,
            "effective": effective,
            "availableGroups": available_nav_groups(),
        }

    @router.put("/api/v1/plugins/{plugin_id}/placement")
    async def update_plugin_placement(plugin_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require_permission("plugin.edit")
        pid = _resolve_existing_plugin(plugin_id)
        if rt.is_core_plugin(pid):
            raise ServiceError(
                "core_plugin_placement_immutable",
                "核心系统插件不支持修改菜单挂载位置。",
                http_status=400,
            )
        tenant_id, actor = _tenant_and_actor()
        default_place = rt.default_plugin_placement(pid)
        payload = dict(body or {})
        if not payload.get("scope"):
            payload["scope"] = default_place["scope"]
        override = await rt.plugin_nav_store.upsert_async(
            tenant_id,
            pid,
            payload,
            updated_by=actor,
        )
        effective = rt.merge_plugin_placement(default_place, override)
        return {
            "ok": True,
            "pluginId": pid,
            "defaultPlacement": default_place,
            "override": override,
            "effective": effective,
            "availableGroups": available_nav_groups(),
        }

    @router.delete("/api/v1/plugins/{plugin_id}/placement")
    async def reset_plugin_placement(plugin_id: str) -> dict[str, Any]:
        require_permission("plugin.edit")
        pid = _resolve_existing_plugin(plugin_id)
        if rt.is_core_plugin(pid):
            raise ServiceError(
                "core_plugin_placement_immutable",
                "核心系统插件不支持修改菜单挂载位置。",
                http_status=400,
            )
        tenant_id, _ = _tenant_and_actor()
        await rt.plugin_nav_store.delete_async(tenant_id, pid)
        default_place = rt.default_plugin_placement(pid)
        return {
            "ok": True,
            "pluginId": pid,
            "defaultPlacement": default_place,
            "override": None,
            "effective": default_place,
            "availableGroups": available_nav_groups(),
        }

    return router
