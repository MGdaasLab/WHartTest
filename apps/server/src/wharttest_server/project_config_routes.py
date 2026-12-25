"""Dedicated FastAPI router for project configuration secrets (`/api/v1/projects/{project_id}/secrets`).

判定顺序逐级短路：权限 403 → 项目可见 404 → 归档 400 → 子资源 404 → 400 校验 → 409 冲突 → 502 / 503。
请求体不建 pydantic 模型（``body: Any = Body(...)``）：写成 ``dict[str, Any]`` 会让非对象请求体在进函数前被判成 422
并回显整包 input；形状由服务层的 ``_object()`` 判（排在子资源 404 之后）。密钥写请求体整包不进操作日志
（``oplogs.is_body_omitted_path``）。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body
from wharttest_contracts import ServiceError

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def _config_project(rt: PlatformRuntime, project_id: str, *, writable: bool) -> str:
    """权限之后的两级判定：项目可见（404）→ 未归档（400，仅写接口）；返回 tenant_id。"""
    project = rt.core.identity.get_project(project_id)
    if writable and project.status == "archived":
        raise ServiceError("project_archived", "项目已归档，恢复后才能修改", http_status=400)
    return rt.core.identity.current_tenant_id


def _config_actor(rt: PlatformRuntime) -> tuple[str, str]:
    """操作人 (user_id, 显示名)：身份字典不是线程安全的，必须在事件循环线程上取好再交给服务。"""
    identity = rt.core.identity
    return identity.current_user_id, identity.current_display_name


def _config_recheck(rt: PlatformRuntime, project_id: str) -> Callable[[], str]:
    """创建类请求写库前的复查：服务在互斥区内、事件循环线程上调用，判定与入口相同（可见 404 → 归档 400）。"""
    return lambda: _config_project(rt, project_id, writable=True)


# 按钮级权限（docs/PERMISSION-ACTIONS.md §4）：仓库 / 版本 / 环境 / 密钥的写路由只认各自的 manage 点
# （密钥无超集，单独授予），旧的模块级 project.write 持有者加载时已换算出这些点。
#
# 读列表按「页面按钮同一管理点」放行（WHTEST-728），不再随 project.view 放开：
# - 密钥列表：凭据配置页要 secret.view；仓库关联弹窗的凭据选择器要 repo.manage / environment.manage。
#   manage 本是 view 的超集，这里仍显式列出，是因为 API Key 范围属于收窄层、不补蕴含的 view。
#   只回名称 / origin 等元数据，凭据值仍只写不读。
# - 仓库列表在仓库路由上：版本锚点表要列仓库，见 project_repos_routes.REPO_READ。
SECRET_READ = (
    "project.secret.view",
    "project.secret.manage",
    "project.repo.manage",
    "project.environment.manage",
)


def build_project_secrets_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    require_any_permission: Callable[..., None],
) -> APIRouter:
    """Create the project secrets routes (read: ``SECRET_READ``; write: ``project.secret.manage``, no superset)."""
    router = APIRouter()

    @router.get("/api/v1/projects/{project_id}/secrets")
    async def list_project_secrets(project_id: str) -> dict[str, Any]:
        # WHTEST-728：密钥列表不再随 project.view 放开——凭据配置页（secret.view）与凭据选择器
        # （repo.manage / environment.manage）按页面按钮同一权限点放行。
        require_any_permission(*SECRET_READ)
        tenant_id = _config_project(rt, project_id, writable=False)
        items = await rt.core.project_config.list_secrets(tenant_id, project_id)
        return {"items": items, "total": len(items)}

    @router.post("/api/v1/projects/{project_id}/secrets", status_code=201)
    async def create_project_secret(project_id: str, body: Any = Body(...)) -> dict[str, Any]:
        require_permission("project.secret.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.create_secret(
            tenant_id, project_id, _config_actor(rt), body, recheck=_config_recheck(rt, project_id)
        )

    @router.put("/api/v1/projects/{project_id}/secrets/{secret_id}")
    async def update_project_secret(
        project_id: str, secret_id: str, body: Any = Body(...)
    ) -> dict[str, Any]:
        require_permission("project.secret.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.update_secret(
            tenant_id, project_id, _config_actor(rt), secret_id, body
        )

    @router.delete("/api/v1/projects/{project_id}/secrets/{secret_id}")
    async def delete_project_secret(project_id: str, secret_id: str) -> dict[str, Any]:
        require_permission("project.secret.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.delete_secret(tenant_id, project_id, secret_id)

    return router
