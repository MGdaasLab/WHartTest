"""Dedicated FastAPI router for project-scoped private custom LLM models (`/api/v1/projects/{project_id}/models`).

判定顺序逐级短路：权限 403 → 项目可见 404 → 归档 400 → 子资源 404 → 400 校验 → 409 冲突 → 503。
- 列表读接口（GET）仅返回脱敏字段（`hasApiKey` / `apiKeyMasked` / `customHeadersMasked`），需 `project.view`；
- 写接口与探活（POST/PUT/DELETE/test/fetch-models）需 `project.policy.manage`，与项目管理抽屉「大模型」页签口径一致；
- 请求体一律不建 pydantic 模型（`body: Any = Body(...)`），形状在服务层 `_object()` 校验，避免 422 回显 API Key；
- 路径命中 `oplogs._BODY_OMITTED_PATTERNS`，所有写与探活请求体整包省略、绝不进操作日志。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body
from wharttest_services.ai_gateway.common import PROVIDER_REASONING_PRESETS

from .project_config_routes import _config_actor, _config_project, _config_recheck

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_project_models_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    """Create routes for project-scoped private custom LLM model CRUD & endpoint probes."""
    router = APIRouter()

    @router.get("/api/v1/projects/{project_id}/models")
    async def list_project_models(project_id: str) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id = _config_project(rt, project_id, writable=False)
        items = await rt.core.project_config.list_project_models(tenant_id, project_id)
        return {
            "items": items,
            "total": len(items),
            "providers": list(PROVIDER_REASONING_PRESETS.keys()),
        }

    @router.post("/api/v1/projects/{project_id}/models", status_code=201)
    async def create_project_model(project_id: str, body: Any = Body(...)) -> dict[str, Any]:
        require_permission("project.policy.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.create_project_model(
            tenant_id,
            project_id,
            _config_actor(rt),
            body,
            recheck=_config_recheck(rt, project_id),
            platform_models=rt.core.ai_gateway.legacy_projection(),
        )

    @router.post("/api/v1/projects/{project_id}/models/test")
    async def test_project_model_draft(project_id: str, body: Any = Body(...)) -> dict[str, Any]:
        require_permission("project.policy.manage")
        tenant_id = _config_project(rt, project_id, writable=False)
        return await rt.core.project_config.test_project_model_draft(
            tenant_id,
            project_id,
            body,
            probe_fn=rt.core.ai_gateway.test_model_connection,
        )

    @router.post("/api/v1/projects/{project_id}/models/fetch-models")
    async def fetch_project_remote_models(project_id: str, body: Any = Body(...)) -> dict[str, Any]:
        require_permission("project.policy.manage")
        tenant_id = _config_project(rt, project_id, writable=False)
        return await rt.core.project_config.fetch_project_remote_models(
            tenant_id,
            project_id,
            body,
            fetch_fn=rt.core.ai_gateway.fetch_remote_models,
        )

    @router.put("/api/v1/projects/{project_id}/models/{model_id}")
    async def update_project_model(
        project_id: str, model_id: str, body: Any = Body(...)
    ) -> dict[str, Any]:
        require_permission("project.policy.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        return await rt.core.project_config.update_project_model(
            tenant_id,
            project_id,
            _config_actor(rt),
            model_id,
            body,
            recheck=_config_recheck(rt, project_id),
            platform_models=rt.core.ai_gateway.legacy_projection(),
        )

    @router.post("/api/v1/projects/{project_id}/models/{model_id}/test")
    async def test_project_model(project_id: str, model_id: str) -> dict[str, Any]:
        require_permission("project.policy.manage")
        tenant_id = _config_project(rt, project_id, writable=False)
        return await rt.core.project_config.test_project_model(
            tenant_id,
            project_id,
            model_id,
            probe_fn=rt.core.ai_gateway.test_model_connection,
        )

    @router.delete("/api/v1/projects/{project_id}/models/{model_id}")
    async def delete_project_model(project_id: str, model_id: str) -> dict[str, Any]:
        require_permission("project.policy.manage")
        tenant_id = _config_project(rt, project_id, writable=True)
        result = await rt.core.project_config.delete_project_model(
            tenant_id,
            project_id,
            model_id,
            recheck=_config_recheck(rt, project_id),
        )
        # 若该项目的策略把刚删除的私有模型设为了默认模型或放进白名单，顺手清掉悬空引用。
        policy = rt.core.identity.get_project_policy(project_id)
        changed = False
        next_default = policy.models.default_model_id
        next_allowed = list(policy.models.allowed_model_ids)
        if next_default == model_id:
            next_default = ""
            changed = True
        if model_id in next_allowed:
            next_allowed = [mid for mid in next_allowed if mid != model_id]
            changed = True
        if changed:
            updated_policy = policy.model_copy(
                update={
                    "models": policy.models.model_copy(
                        update={
                            "default_model_id": next_default,
                            "allowed_model_ids": next_allowed,
                        }
                    )
                }
            )
            rt.core.identity.update_project_policy(project_id, updated_policy)
        return result

    return router
