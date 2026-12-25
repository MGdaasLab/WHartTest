"""Dedicated FastAPI router for Workflow SOPs (流程 SOP) persisted in PostgreSQL."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter
from pydantic import BaseModel

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


class _SopScopeBody(BaseModel):
    scope: str


def build_sop_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    """Create CRUD routes for platform Workflow SOPs (backed directly by core_ai_sops).

    按租户隔离 + 公共 / 私有可见范围（WHTEST-949，口径同 Skill / 外部 MCP）：每个请求都把当前租户、
    当前用户与本次操作对应的操作级点交给服务层按记录逐条判定——写接口不整体要求管理点：任何登录用户
    都可建私有流程、改删自己的私有项；公共流程的创建 / 修改 / 删除分别需要 sop.create / sop.edit /
    sop.delete（docs/PERMISSION-ACTIONS.md §4；旧的 ai.model.manage、plugin.manage 持有者加载时已
    换算出这些点），否则 403 public_item_forbidden / sop_default_forbidden，不可见一律 404 sop_not_found。
    """
    router = APIRouter()

    def _tenant_id() -> str:
        return rt.core.identity.current_tenant_id

    def _current_user() -> str:
        return str(rt.core.identity.current_user_id or "").strip()

    def _may(point: str) -> bool:
        """按钮级流程判权（docs/PERMISSION-ACTIONS.md §4）：公共流程的写操作按本次操作对应的操作级点判。"""
        return bool(rt.allowed(point))

    @router.get("/api/v1/ai/sops")
    async def list_ai_sops(scope: str | None = None) -> dict[str, Any]:
        # WHTEST-1076：SOP 清单属智能中心管理读，按 sop.view 放行（写按按钮见下方各路由）。
        require_permission("sop.view")
        return await rt.core.sops.list_sops_async(
            tenant_id=_tenant_id(), user_id=_current_user(), scope_filter=scope or "all"
        )

    @router.get("/api/v1/ai/sops/{sop_id}")
    async def get_ai_sop(sop_id: str) -> dict[str, Any]:
        require_permission("sop.view")
        return await rt.core.sops.get_sop_async(sop_id, tenant_id=_tenant_id(), user_id=_current_user())

    @router.post("/api/v1/ai/sops", status_code=201)
    async def create_ai_sop(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        return await rt.core.sops.save_sop_async(
            body, tenant_id=_tenant_id(), user_id=_current_user(), can_manage=_may("sop.create")
        )

    @router.put("/api/v1/ai/sops/{sop_id}")
    async def update_ai_sop(sop_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        return await rt.core.sops.save_sop_async(
            body, sop_id=sop_id, tenant_id=_tenant_id(), user_id=_current_user(), can_manage=_may("sop.edit")
        )

    @router.post("/api/v1/ai/sops/{sop_id}/default")
    async def set_default_ai_sop(sop_id: str) -> dict[str, Any]:
        # 「设为默认」是编辑按钮的一种（docs/PERMISSION-ACTIONS.md §2）：按 sop.edit 判。
        require_permission("project.view")
        return await rt.core.sops.set_default_sop_async(
            sop_id, tenant_id=_tenant_id(), user_id=_current_user(), can_manage=_may("sop.edit")
        )

    @router.post("/api/v1/ai/sops/{sop_id}/duplicate", status_code=201)
    async def duplicate_ai_sop(
        sop_id: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        require_permission("project.view")
        return await rt.core.sops.duplicate_sop_async(
            sop_id, body, tenant_id=_tenant_id(), user_id=_current_user(), can_manage=_may("sop.create")
        )

    @router.post("/api/v1/ai/sops/{sop_id}/scope")
    async def set_ai_sop_scope(sop_id: str, body: _SopScopeBody) -> dict[str, Any]:
        require_permission("project.view")
        return await rt.core.sops.set_sop_scope_async(
            sop_id, body.scope, tenant_id=_tenant_id(), user_id=_current_user(), can_manage=_may("sop.edit")
        )

    @router.delete("/api/v1/ai/sops/{sop_id}")
    async def delete_ai_sop(sop_id: str) -> dict[str, Any]:
        require_permission("project.view")
        return await rt.core.sops.delete_sop_async(
            sop_id, tenant_id=_tenant_id(), user_id=_current_user(), can_manage=_may("sop.delete")
        )

    return router
