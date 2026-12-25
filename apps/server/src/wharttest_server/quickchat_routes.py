"""Dedicated FastAPI router for Quick Chat entry settings & custom avatars (`/api/v1/ai/quickchat-config*`)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter
from wharttest_services.ai_gateway import _AVATAR_UNSET

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_quickchat_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    """Create routes for per-user Quick Chat configuration and custom avatar CRUD."""
    router = APIRouter()

    def _resolve_quickchat_uid(requested_uid: str | None) -> str:
        cur_uid = rt.core.identity.current_user_id
        if requested_uid and str(requested_uid) != cur_uid:
            # 代管他人快捷对话配置归 user.edit；个人配置是登录用户的自助能力，不设点。
            require_permission("user.edit")
            return str(requested_uid)
        return cur_uid

    @router.get("/api/v1/ai/quickchat-config")
    async def get_quickchat_config(user_id: str | None = None) -> dict[str, Any]:
        uid = _resolve_quickchat_uid(user_id)
        return rt.core.ai_gateway.get_quickchat_config(user_id=uid)

    @router.put("/api/v1/ai/quickchat-config")
    async def update_quickchat_config(body: dict[str, Any]) -> dict[str, Any]:
        uid = _resolve_quickchat_uid(body.get("userId"))
        return rt.core.ai_gateway.update_quickchat_config(
            user_id=uid,
            mode=body.get("mode"),
            avatar_id=body.get("avatarId"),
        )

    @router.post("/api/v1/ai/quickchat-config/generate-avatar")
    async def generate_quickchat_avatar(body: dict[str, Any]) -> dict[str, Any]:
        uid = _resolve_quickchat_uid(body.get("userId"))
        return rt.core.ai_gateway.generate_custom_avatar(str(body.get("prompt", "")), user_id=uid)

    @router.post("/api/v1/ai/quickchat-config/reset")
    async def reset_quickchat_config(user_id: str | None = None) -> dict[str, Any]:
        uid = _resolve_quickchat_uid(user_id)
        return rt.core.ai_gateway.reset_quickchat_config(user_id=uid)

    @router.post("/api/v1/ai/quickchat-config/avatars", status_code=201)
    async def create_quickchat_avatar(body: dict[str, Any]) -> dict[str, Any]:
        uid = _resolve_quickchat_uid(body.get("userId"))
        return rt.core.ai_gateway.create_custom_quickchat_avatar(
            user_id=uid,
            name=body.get("name"),
            render_type=body.get("renderType", "html"),
            shape=body.get("shape"),
            icon=body.get("icon"),
            color=body.get("color"),
            size=body.get("size"),
            width=body.get("width"),
            height=body.get("height"),
            code=body.get("code"),
            image_url=body.get("imageUrl"),
            description=body.get("description"),
            activate=bool(body.get("activate", True)),
        )

    @router.put("/api/v1/ai/quickchat-config/avatars/{avatar_id}")
    async def update_quickchat_avatar(avatar_id: str, body: dict[str, Any]) -> dict[str, Any]:
        uid = _resolve_quickchat_uid(body.get("userId"))
        return rt.core.ai_gateway.update_custom_quickchat_avatar(
            avatar_id,
            user_id=uid,
            name=body["name"] if "name" in body else _AVATAR_UNSET,
            render_type=body["renderType"] if "renderType" in body else _AVATAR_UNSET,
            shape=body["shape"] if "shape" in body else _AVATAR_UNSET,
            icon=body["icon"] if "icon" in body else _AVATAR_UNSET,
            color=body["color"] if "color" in body else _AVATAR_UNSET,
            size=body["size"] if "size" in body else _AVATAR_UNSET,
            width=body["width"] if "width" in body else _AVATAR_UNSET,
            height=body["height"] if "height" in body else _AVATAR_UNSET,
            code=body["code"] if "code" in body else _AVATAR_UNSET,
            image_url=body["imageUrl"] if "imageUrl" in body else _AVATAR_UNSET,
            description=body["description"] if "description" in body else _AVATAR_UNSET,
            activate=bool(body.get("activate", False)),
        )

    @router.delete("/api/v1/ai/quickchat-config/avatars/{avatar_id}")
    async def delete_quickchat_avatar(avatar_id: str, user_id: str | None = None) -> dict[str, Any]:
        uid = _resolve_quickchat_uid(user_id)
        return rt.core.ai_gateway.delete_custom_quickchat_avatar(avatar_id, user_id=uid)

    return router
