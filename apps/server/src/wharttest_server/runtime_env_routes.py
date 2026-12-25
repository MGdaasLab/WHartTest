"""Dedicated FastAPI router for isolated plugin Python runtime dependencies (`/api/v1/system/runtime-env/*`)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_runtime_env_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    require_any_permission: Callable[..., None],
) -> APIRouter:
    """Create routes for inspecting and managing `<storage>/plugin-venv` packages & mirror config."""
    router = APIRouter()

    def _current_actor() -> str:
        # 操作人/最近更新人是纯展示字段：记用户名称而非用户 ID（与插件菜单、快捷对话路由同口径）。
        return rt.core.identity.current_display_name or rt.core.identity.current_user_id or "u-admin"

    @router.get("/api/v1/system/runtime-env")
    async def get_runtime_env_overview() -> dict[str, Any]:
        # 只读点放行查看（WHTEST-728）；canManage 仍只按编辑点 system.config.edit 判定，写入口不放宽。
        require_any_permission("system.config.view", "system.config.edit")
        overview = await rt.plugin_runtime_env.get_overview_async()
        overview["canManage"] = rt.allowed("system.config.edit")
        return overview

    @router.post("/api/v1/system/runtime-env/init")
    async def init_runtime_env() -> dict[str, Any]:
        require_permission("system.config.edit")
        result = await rt.plugin_runtime_env.init_venv_async(actor=_current_actor())
        result["overview"]["canManage"] = True
        return result

    @router.put("/api/v1/system/runtime-env/config")
    async def update_runtime_env_config(body: dict[str, Any] | None = None) -> dict[str, Any]:
        require_permission("system.config.edit")
        payload = body or {}
        config = await rt.plugin_runtime_env.update_config_async(
            index_url=payload.get("indexUrl", ""),
            extra_index_url=payload.get("extraIndexUrl", ""),
            actor=_current_actor(),
        )
        return {"config": config}

    @router.post("/api/v1/system/runtime-env/packages")
    async def install_runtime_env_packages(body: dict[str, Any] | None = None) -> dict[str, Any]:
        require_permission("system.config.edit")
        payload = body or {}
        raw_packages = payload.get("packages")
        if isinstance(raw_packages, str):
            packages = [line.strip() for line in raw_packages.splitlines() if line.strip()]
        elif isinstance(raw_packages, list):
            packages = raw_packages
        else:
            packages = []
        result = await rt.plugin_runtime_env.install_packages_async(
            packages=packages,
            actor=_current_actor(),
        )
        result["overview"]["canManage"] = True
        return result

    @router.delete("/api/v1/system/runtime-env/packages/{package_name}")
    async def uninstall_runtime_env_package(package_name: str) -> dict[str, Any]:
        require_permission("system.config.edit")
        result = await rt.plugin_runtime_env.uninstall_package_async(
            package_name=package_name,
            actor=_current_actor(),
        )
        result["overview"]["canManage"] = True
        return result

    @router.get("/api/v1/system/runtime-env/jobs")
    async def list_runtime_env_jobs(limit: int = 30) -> dict[str, Any]:
        require_any_permission("system.config.view", "system.config.edit")
        items = await rt.plugin_runtime_env.list_jobs_async(limit=limit)
        return {"items": items, "total": len(items)}

    @router.get("/api/v1/system/runtime-env/jobs/{job_id}")
    async def get_runtime_env_job(job_id: str) -> dict[str, Any]:
        require_any_permission("system.config.view", "system.config.edit")
        return await rt.plugin_runtime_env.get_job_async(job_id)

    return router
