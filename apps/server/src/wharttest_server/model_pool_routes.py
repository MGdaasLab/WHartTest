"""Dedicated FastAPI router for the platform model pool providers (`/api/v1/ai/providers`).

- 判权用模型池的按钮级操作点（docs/PERMISSION-ACTIONS.md §2「智能中心 · ai.model」，与
  /api/v1/ai/models 同一口径）：读 = ai.model.view，新建服务商 / 批量加模型 = ai.model.create，
  修改 = ai.model.edit，删除 = ai.model.delete，探活 = ai.model.test，拉取上游模型列表 =
  ai.model.create 或 ai.model.edit。旧的 ai.model.manage / plugin.manage 持有者加载时已换算出这些点。
  服务商读接口回的是密钥掩码（hasApiKey / apiKeyMasked / customHeadersMasked），同样只给 ai.model.view。
- 池读写是同步 PG IO（每次建连）：一律经 asyncio.to_thread 进工作线程，不占事件循环。
- 请求体不建 pydantic 模型（`body: Any = Body(...)`），形状在服务层校验，避免 422 回显 API Key；
- 路径命中 `oplogs._BODY_OMITTED_PATTERNS`，写与探活请求体整包省略、绝不进操作日志。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_model_pool_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    require_any_permission: Callable[..., None],
) -> APIRouter:
    """Create routes for platform model-pool providers (list/CRUD/probe/fetch/batch models)."""
    router = APIRouter()

    def _actor() -> tuple[str, str]:
        identity = rt.core.identity
        return identity.current_user_id, identity.current_display_name

    @router.get("/api/v1/ai/providers")
    async def list_ai_providers() -> dict[str, Any]:
        require_permission("ai.model.view")
        return await asyncio.to_thread(rt.core.ai_gateway.list_providers)

    @router.post("/api/v1/ai/providers", status_code=201)
    async def create_ai_provider(body: Any = Body(...)) -> dict[str, Any]:
        require_permission("ai.model.create")
        actor, actor_name = _actor()
        return await asyncio.to_thread(rt.core.ai_gateway.create_provider, body, actor=actor, actor_name=actor_name)

    @router.get("/api/v1/ai/providers/{provider_id}")
    async def get_ai_provider(provider_id: str) -> dict[str, Any]:
        require_permission("ai.model.view")
        return await asyncio.to_thread(rt.core.ai_gateway.get_provider, provider_id)

    @router.put("/api/v1/ai/providers/{provider_id}")
    async def update_ai_provider(provider_id: str, body: Any = Body(...)) -> dict[str, Any]:
        require_permission("ai.model.edit")
        actor, actor_name = _actor()
        return await asyncio.to_thread(
            rt.core.ai_gateway.update_provider,
            provider_id,
            body,
            actor=actor,
            actor_name=actor_name,
        )

    @router.delete("/api/v1/ai/providers/{provider_id}")
    async def delete_ai_provider(provider_id: str) -> dict[str, Any]:
        # 服务商级联删除其下全部模型（服务层同一写锁内完成，与删单个模型同一引用口径）。
        require_permission("ai.model.delete")
        return await asyncio.to_thread(rt.core.ai_gateway.delete_provider, provider_id)

    @router.post("/api/v1/ai/providers/{provider_id}/test")
    async def test_ai_provider(provider_id: str) -> dict[str, Any]:
        require_permission("ai.model.test")
        actor, actor_name = _actor()
        return await asyncio.to_thread(
            rt.core.ai_gateway.test_provider, provider_id, actor=actor, actor_name=actor_name
        )

    @router.post("/api/v1/ai/providers/{provider_id}/fetch-models")
    async def fetch_ai_provider_models(provider_id: str) -> dict[str, Any]:
        # 与 /api/v1/ai/models/fetch-models 同口径：带着已保存的服务商凭据出网，只认新建 / 编辑两个点。
        require_any_permission("ai.model.create", "ai.model.edit")
        return await asyncio.to_thread(rt.core.ai_gateway.fetch_provider_models, provider_id)

    @router.post("/api/v1/ai/providers/{provider_id}/models/batch", status_code=201)
    async def add_ai_provider_models(
        provider_id: str, body: Any = Body(...)
    ) -> dict[str, Any]:
        require_permission("ai.model.create")
        actor, actor_name = _actor()
        return await asyncio.to_thread(
            rt.core.ai_gateway.add_provider_models,
            provider_id,
            body,
            actor=actor,
            actor_name=actor_name,
        )

    return router
