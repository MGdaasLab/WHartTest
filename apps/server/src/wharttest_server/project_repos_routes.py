"""Dedicated FastAPI router for project code repositories (`/api/v1/projects/{project_id}/repos`).

判定顺序逐级短路：权限 403 → 项目可见 404 → 归档 400 → 子资源 404 → 400 校验 → 409 冲突 → 502 / 503。
请求体不建 pydantic 模型（``body: Any = Body(...)``）：形状由服务层的 ``_object()`` 判（排在子资源 404 之后）。
``POST /repos/refs`` 与 ``POST /repos/commits`` 是用 POST 表达的只读出网解析（自动留痕、归档项目拒绝）：
不落库，成功后不落 L1 快照（``app._READ_ONLY_POST_SUFFIXES``）。
同步入口在版本上（``POST /versions/{id}/sync``，见 ``project_versions_routes.py``）；仓库级的手动同步与
仓库 Webhook（``/repos/{id}/hook``）已删除——Webhook 挂到「版本 × 仓库」（``project_versions_routes.py`` 的
``/versions/{id}/hooks/{repo_id}`` 与公开入口 ``project_hooks_routes.py``）。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body

from .project_config_routes import _config_actor, _config_project, _config_recheck

# 仓库列表读（WHTEST-728）：按「页面按钮同一权限点」放行，不再随 project.view 放开。
# 版本锚点表（新建 / 编辑版本弹窗）要列仓库，所以 version.manage 同样放行；
# repo.manage 本是 repo.view 的超集，仍显式列出是因为 API Key 范围是收窄层、不补蕴含的 view；
# 密钥列表读的交叉放行（仓库关联弹窗的凭据选择器）见 project_config_routes.SECRET_READ。
REPO_READ = ("project.repo.view", "project.repo.manage", "project.version.manage")

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_project_repos_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    require_any_permission: Callable[..., None],
) -> APIRouter:
    """Create the project repository routes (read: ``REPO_READ``; write: ``project.repo.manage``)."""
    router = APIRouter()

    @router.get("/api/v1/projects/{project_id}/repos")
    async def list_project_repos(project_id: str) -> dict[str, Any]:
        # WHTEST-728：仓库列表不再随 project.view 放开——代码仓库页按按钮同一权限点放行，
        # 版本锚点表按版本管理点放行（SECRET_READ 不含 version.manage：凭据配置页仍只认 secret.view）。
        require_any_permission(*REPO_READ)
        tenant_id = _config_project(rt, project_id, writable=False)
        items = await rt.core.project_config.list_repos(tenant_id, project_id)
        return {"items": items, "total": len(items)}

    @router.post("/api/v1/projects/{project_id}/repos", status_code=201)
    async def create_project_repo(project_id: str, body: Any = Body(...)) -> dict[str, Any]:
        require_permission("project.repo.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.create_repo(
            tenant_id, project_id, _config_actor(rt), body, recheck=_config_recheck(rt, project_id)
        )

    @router.post("/api/v1/projects/{project_id}/repos/refs")
    async def project_repo_refs(project_id: str) -> dict[str, Any]:
        """出网读：对项目全部仓库各解析一次，逐行返回（POST 自动留痕）。版本弹窗选引用用，按版本写权限判。"""
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return {"items": await rt.core.project_config.repo_refs(tenant_id, project_id)}

    @router.post("/api/v1/projects/{project_id}/repos/commits")
    async def project_repo_commits(project_id: str, body: Any = Body(...)) -> dict[str, Any]:
        """出网读：某仓库某引用最近的提交，分页返回（POST 自动留痕、不落库）。按版本写权限判。"""
        require_permission("project.version.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.repo_commits(tenant_id, project_id, body)

    @router.put("/api/v1/projects/{project_id}/repos/{repo_id}")
    async def update_project_repo(project_id: str, repo_id: str, body: Any = Body(...)) -> dict[str, Any]:
        require_permission("project.repo.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.update_repo(tenant_id, project_id, _config_actor(rt), repo_id, body)

    @router.delete("/api/v1/projects/{project_id}/repos/{repo_id}")
    async def delete_project_repo(project_id: str, repo_id: str) -> dict[str, Any]:
        require_permission("project.repo.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.delete_repo(tenant_id, project_id, repo_id)

    return router
