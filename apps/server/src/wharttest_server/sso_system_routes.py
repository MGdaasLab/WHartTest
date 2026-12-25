"""Dedicated FastAPI router for SSO provider management and system configuration (`/api/v1/sso/providers*`, `/api/v1/system/*`)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter
from wharttest_contracts import ServiceError, SsoProviderSaveRequest, SsoTestConnectionRequest

from .route_models import ToggleBody

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_sso_system_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    require_any_permission: Callable[..., None],
    is_plugin_active: Callable[[str], bool],
) -> APIRouter:
    """Create routes for SSO provider configuration and system appearance/update settings."""
    router = APIRouter()

    def _require_sso_plugin() -> None:
        if not is_plugin_active("wharttest.integration.sso"):
            raise ServiceError(
                "plugin_not_active",
                "单点登录（SSO）插件未启用，请先在插件市场安装并启用 wharttest.integration.sso",
                http_status=404,
            )

    @router.get("/api/v1/sso/providers")
    async def list_sso_providers() -> dict[str, Any]:
        # 读接口按 sso.view 放行（WHTEST-728：编辑点是 view 的超集，旧 sso.manage 持有者加载时已换算出
        # view 与 edit）；提供方配置不含密钥字段，写操作按按钮只认 sso.edit。
        require_permission("sso.view")
        sso_active = is_plugin_active("wharttest.integration.sso")
        if not sso_active:
            return {"ssoPluginActive": False, "items": [], "total": 0}
        items = [p.model_dump(by_alias=True) for p in rt.core.identity.list_sso_providers()]
        return {"ssoPluginActive": True, "items": items, "total": len(items)}

    @router.get("/api/v1/sso/providers/{provider_id}")
    async def get_sso_provider(provider_id: str) -> dict[str, Any]:
        require_permission("sso.view")
        _require_sso_plugin()
        return rt.core.identity.get_sso_provider(provider_id).model_dump(by_alias=True)

    @router.post("/api/v1/sso/providers/test")
    async def test_sso_provider_draft(body: SsoTestConnectionRequest) -> dict[str, Any]:
        require_permission("sso.edit")
        _require_sso_plugin()
        return rt.core.identity.test_sso_connection(body)

    @router.post("/api/v1/sso/providers")
    async def create_sso_provider(body: SsoProviderSaveRequest) -> dict[str, Any]:
        require_permission("sso.edit")
        _require_sso_plugin()
        cfg = rt.core.identity.save_sso_provider(body)
        return cfg.model_dump(by_alias=True)

    @router.put("/api/v1/sso/providers/{provider_id}")
    async def update_sso_provider(provider_id: str, body: SsoProviderSaveRequest) -> dict[str, Any]:
        require_permission("sso.edit")
        _require_sso_plugin()
        cfg = rt.core.identity.save_sso_provider(body, provider_id=provider_id)
        return cfg.model_dump(by_alias=True)

    @router.post("/api/v1/sso/providers/{provider_id}/toggle")
    async def toggle_sso_provider(provider_id: str, body: ToggleBody) -> dict[str, Any]:
        require_permission("sso.edit")
        _require_sso_plugin()
        cfg = rt.core.identity.toggle_sso_provider(provider_id, body.enabled)
        return cfg.model_dump(by_alias=True)

    @router.post("/api/v1/sso/providers/{provider_id}/default")
    async def set_default_sso_provider(provider_id: str) -> dict[str, Any]:
        require_permission("sso.edit")
        _require_sso_plugin()
        cfg = rt.core.identity.set_default_sso_provider(provider_id)
        return cfg.model_dump(by_alias=True)

    @router.delete("/api/v1/sso/providers/{provider_id}")
    async def delete_sso_provider(provider_id: str) -> dict[str, Any]:
        require_permission("sso.edit")
        _require_sso_plugin()
        return rt.core.identity.delete_sso_provider(provider_id)

    @router.get("/api/v1/system/config")
    async def get_system_config() -> dict[str, Any]:
        # 读权限范围不回退：project.view 也放行（外观曾是全站 ThemeProvider 的只读来源），系统配置读权限持有者
        # （存储与数据页）同样可读。界面外观已改为按账号存的个人偏好（/api/v1/me/ui-prefs/appearance），
        # 这里的 theme / density / dateFormat 不再影响任何人的界面；language 仍是通知文案的平台语言。
        # 写按按钮只认 system.config.edit。
        require_any_permission("project.view", "system.config.view", "system.config.edit")
        return rt.core.identity.get_system_config().model_dump(by_alias=True)

    @router.put("/api/v1/system/config")
    async def update_system_config(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("system.config.edit")
        return rt.core.identity.update_system_config(body).model_dump(by_alias=True)

    @router.post("/api/v1/system/config/reset")
    async def reset_system_config() -> dict[str, Any]:
        require_permission("system.config.edit")
        return rt.core.identity.reset_system_config().model_dump(by_alias=True)

    @router.post("/api/v1/system/check-update")
    async def check_system_update() -> dict[str, Any]:
        # WHTEST-1076：版本更新检查属系统管理读，按 system.config 的查看 / 编辑点放行
        # （旧 system.config.manage、plugin.manage 持有者加载时已换算出 system.config.edit）。
        require_any_permission("system.config.view", "system.config.edit")
        return rt.core.identity.check_system_update()

    return router
