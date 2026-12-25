"""Dedicated FastAPI router for users, organizations, RBAC roles/permissions, and UI composition/storage."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from wharttest_contracts import (
    AdminResetPasswordRequest,
    OrganizationCreateRequest,
    OrganizationUpdateRequest,
    RoleCreateRequest,
    RoleUpdateRequest,
    ServiceError,
    UserInviteRequest,
    UserUpdateRequest,
)
from wharttest_services.identity.avatar_store import MAX_USER_AVATAR_BYTES

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

_AVATAR_MULTIPART_ENVELOPE_BYTES = 256 * 1024

# 治理三页（成员 / 组织 / 角色）互相引用对方的列表做筛选与统计：三个管理点历来共享读口径，
# 任一管理点即可读全部治理读接口。WHTEST-730 保留这一兼容口径，既有管理角色的可见面不变。
# 按钮级权限（docs/PERMISSION-ACTIONS.md §4）后「管理点」是各资源的写动作：旧的模块级
# user.manage / org.manage / role.manage 持有者加载时已换算成下面这些点，可见面不变。
_GOVERNANCE_WRITE_POINTS = (
    "user.create",
    "user.edit",
    "user.export",
    "user.delete",
    "org.create",
    "org.edit",
    "org.export",
    "org.delete",
    "role.create",
    "role.edit",
    "role.delete",
)
# 只读点按模块收窄（WHTEST-730）：注册表把 user.view / org.view / role.view 描述为模块内只读，
# 故各只读点仅放行本模块的读接口，不再跨模块放行（仅看角色不再暴露成员通讯录与组织架构）；
# 写操作按按钮各自收口在 user.* / org.* / role.* 的操作级点。前端跨页筛选对缺点接口自行降级。
_USERS_READ_POINTS = ("user.view", *_GOVERNANCE_WRITE_POINTS)
_ORGS_READ_POINTS = ("org.view", *_GOVERNANCE_WRITE_POINTS)
_ROLES_READ_POINTS = ("role.view", *_GOVERNANCE_WRITE_POINTS)


def _reject_oversized_avatar_multipart(headers: Any) -> None:
    declared = headers.get("content-length") if headers is not None else None
    if declared is None:
        raise ServiceError(
            "upload_length_required",
            "头像上传必须声明 Content-Length",
            http_status=411,
        )
    try:
        declared_len = int(str(declared).strip())
    except (TypeError, ValueError) as exc:
        raise ServiceError("invalid_content_length", "Content-Length 头部无效", http_status=400) from exc
    if declared_len > MAX_USER_AVATAR_BYTES + _AVATAR_MULTIPART_ENVELOPE_BYTES:
        raise ServiceError("avatar_too_large", "头像图片大小不能超过 2 MB", http_status=400)


async def _read_upload_capped(upload: Any, max_bytes: int) -> bytes:
    buf = bytearray()
    while True:
        chunk = await upload.read(64 * 1024)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ServiceError("avatar_too_large", "头像图片大小不能超过 2 MB", http_status=400)
    return bytes(buf)


def build_identity_ui_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    require_any_permission: Callable[..., None],
) -> APIRouter:
    """Create routes for users, organizations, RBAC roles/permissions, UI composition (C1), and UI storage."""
    router = APIRouter()

    # ------------------------------------------------------------------
    # Base 1.2: Users, Organizations & RBAC Roles / Permissions
    # ------------------------------------------------------------------
    @router.get("/api/v1/users")
    async def list_users(
        keyword: str | None = None,
        org: str | None = None,
        role: str | None = None,
        presence: str | None = None,
        status: str | None = None,
        sort_by: str = Query(default="createdAt", max_length=32),
        sort_dir: str = Query(default="desc", max_length=8),
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        require_any_permission(*_USERS_READ_POINTS)
        return rt.core.identity.list_users(
            keyword=keyword,
            org=org,
            role=role,
            presence=presence,
            status=status,
            sort_by=sort_by,
            sort_dir=sort_dir,
            page=page,
            page_size=page_size,
        )

    @router.post("/api/v1/users/invite")
    async def invite_user(body: UserInviteRequest) -> dict[str, Any]:
        require_permission("user.create")
        return rt.core.identity.invite_user_payload(body)

    @router.get("/api/v1/users/export")
    async def export_users_csv() -> Response:
        require_permission("user.export")
        csv_text = rt.core.identity.export_users_csv()
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="wharttest-users.csv"'},
        )

    @router.put("/api/v1/users/{user_id}")
    @router.patch("/api/v1/users/{user_id}")
    async def update_user(user_id: str, body: UserUpdateRequest) -> dict[str, Any]:
        require_permission("user.edit")
        user = rt.core.identity.update_user(user_id, body)
        return user.model_dump(by_alias=True)

    @router.post("/api/v1/users/{user_id}/reset-password")
    async def admin_reset_user_password(
        user_id: str,
        body: AdminResetPasswordRequest | None = None,
    ) -> dict[str, Any]:
        require_permission("user.edit")
        return rt.core.identity.admin_reset_password(
            user_id,
            body.new_password if body else None,
        )

    @router.delete("/api/v1/users/{user_id}")
    async def delete_user(user_id: str) -> dict[str, Any]:
        require_permission("user.delete")
        # 删用户联动清理 API Key（PG 直写）与头像文件：同步 IO 挪到工作线程，不占事件循环。
        return await asyncio.to_thread(rt.core.identity.delete_user, user_id)

    @router.get("/api/v1/users/{user_id}/avatar")
    async def get_user_avatar(user_id: str) -> Response:
        media_type, raw_bytes = await asyncio.to_thread(rt.core.identity.get_user_avatar, user_id)
        return Response(
            content=raw_bytes,
            media_type=media_type,
            headers={
                "Cache-Control": "private, max-age=86400, immutable",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'",
                "Cross-Origin-Resource-Policy": "same-origin",
            },
        )

    @router.post("/api/v1/users/{user_id}/avatar")
    async def upload_user_avatar(user_id: str, request: Request) -> dict[str, Any]:
        require_permission("user.edit")
        content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if content_type != "multipart/form-data":
            raise ServiceError(
                "invalid_avatar",
                "请使用 multipart/form-data 上传头像图片",
                http_status=400,
            )
        _reject_oversized_avatar_multipart(request.headers)
        try:
            form = await request.form()
        except Exception as exc:  # noqa: BLE001 - 畸形 multipart 统一归一为 400
            raise ServiceError("invalid_avatar", "无效的头像上传请求", http_status=400) from exc
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise ServiceError("invalid_avatar", "请选择要上传的头像图片", http_status=400)
        try:
            raw_bytes = await _read_upload_capped(upload, MAX_USER_AVATAR_BYTES)
            declared_type = getattr(upload, "content_type", None)
        finally:
            close_fn = getattr(upload, "close", None)
            if callable(close_fn):
                await close_fn()
        user = await asyncio.to_thread(
            rt.core.identity.upload_user_avatar,
            user_id,
            raw_bytes,
            content_type=declared_type,
        )
        return user.model_dump(by_alias=True)

    @router.delete("/api/v1/users/{user_id}/avatar")
    async def delete_user_avatar(user_id: str) -> dict[str, Any]:
        require_permission("user.edit")
        user = await asyncio.to_thread(rt.core.identity.delete_user_avatar, user_id)
        return user.model_dump(by_alias=True)

    @router.get("/api/v1/organizations")
    async def list_organizations(
        keyword: str | None = None, status: str | None = None
    ) -> dict[str, Any]:
        require_any_permission(*_ORGS_READ_POINTS)
        return rt.core.identity.list_organizations(keyword=keyword, status=status)

    @router.post("/api/v1/organizations")
    async def create_organization(body: OrganizationCreateRequest) -> dict[str, Any]:
        require_permission("org.create")
        org = rt.core.identity.create_organization(body)
        return org.model_dump(by_alias=True)

    @router.get("/api/v1/organizations/export")
    async def export_organizations_csv() -> Response:
        require_permission("org.export")
        csv_text = rt.core.identity.export_organizations_csv()
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="wharttest-organizations.csv"'},
        )

    @router.put("/api/v1/organizations/{org_id}")
    async def update_organization(org_id: str, body: OrganizationUpdateRequest) -> dict[str, Any]:
        require_permission("org.edit")
        org = rt.core.identity.update_organization(org_id, body)
        return org.model_dump(by_alias=True)

    @router.delete("/api/v1/organizations/{org_id}")
    async def delete_organization(org_id: str) -> dict[str, Any]:
        require_permission("org.delete")
        return rt.core.identity.delete_organization(org_id)

    @router.get("/api/v1/roles")
    async def list_roles(keyword: str | None = None, role_type: str | None = None) -> dict[str, Any]:
        require_any_permission(*_ROLES_READ_POINTS)
        return rt.core.identity.list_roles(keyword=keyword, role_type=role_type)

    @router.post("/api/v1/roles")
    async def create_role(body: RoleCreateRequest) -> dict[str, Any]:
        require_permission("role.create")
        role = rt.core.identity.create_role(body)
        return role.model_dump(by_alias=True)

    @router.put("/api/v1/roles/{role_id}")
    async def update_role(role_id: str, body: RoleUpdateRequest) -> dict[str, Any]:
        require_permission("role.edit")
        role = rt.core.identity.update_role(role_id, body)
        return role.model_dump(by_alias=True)

    @router.delete("/api/v1/roles/{role_id}")
    async def delete_role(role_id: str) -> dict[str, Any]:
        require_permission("role.delete")
        return rt.core.identity.delete_role(role_id)

    @router.get("/api/v1/permissions")
    @router.get("/api/v1/permissions/matrix")
    async def get_permission_matrix() -> dict[str, Any]:
        require_any_permission(*_ROLES_READ_POINTS)
        return rt.core.identity.permission_matrix()

    @router.get("/api/v1/role-bindings")
    async def list_role_bindings() -> dict[str, Any]:
        """角色绑定列表：role.view 可读绑定映射，但成员邮箱与组织归属仅管理态保留。

        只读调用方（仅 role.view）只拿 userId/displayName→角色映射——绑定展示够用即可；
        邮箱与组织归属属于成员通讯录敏感信息，三个治理管理点共享读口径不变（WHTEST-735）。
        """
        require_any_permission(*_ROLES_READ_POINTS)
        items = rt.core.identity.list_role_bindings(
            include_contact=any(rt.allowed(point) for point in _GOVERNANCE_WRITE_POINTS),
        )
        return {"items": items, "total": len(items)}

    # ------------------------------------------------------------------
    # C1. Composition v1 (Frontend Single Source of Truth)
    # ------------------------------------------------------------------
    @router.get("/api/ui/composition")
    @router.get("/api/v1/ui/composition")
    async def get_ui_composition(
        projectId: str | None = None,
        if_none_match: str | None = Header(default=None),
    ) -> Response:
        comp = await rt.composition_async(project_id=projectId)
        headers = {"ETag": comp.etag, "Cache-Control": "no-cache, private"}
        if if_none_match and if_none_match == comp.etag:
            return Response(status_code=304, headers=headers)
        return JSONResponse(
            content=comp.model_dump(by_alias=True, exclude_none=True),
            headers=headers,
        )

    @router.get("/api/v1/ui/storage")
    async def get_ui_storage() -> dict[str, Any]:
        # WHTEST-1076：UI 存储清单属系统管理读，按 system.config 的查看 / 编辑点放行
        # （旧 system.config.manage、plugin.manage 持有者加载时已换算出 system.config.edit）。
        require_any_permission("system.config.view", "system.config.edit")
        return {"items": dict(rt.ui_storage)}

    @router.put("/api/v1/ui/storage")
    async def put_ui_storage(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.edit")
        if body.get("clearAll"):
            rt.ui_storage.clear()
        stale_markers = (
            "AP-2026-0142",
            "TP-2026-0118",
            "REQ-2026-0186",
            "电商平台自动化测试",
            "用户中心 2.0",
            "支付网关回归",
            "BUG-2026-0312",
            "worker-01",
            "支付链路用例生成",
            "支付链路重构",
            "ORG-PAY",
            "支付组",
            "PRD 拆解与用例生成",
            "1.02M",
        )
        items = body.get("items")
        if isinstance(items, dict):
            for k, v in items.items():
                if isinstance(k, str) and (k.startswith("wharttest.") or k.startswith("whart-")):
                    val_str = str(v)
                    if any(m in val_str for m in stale_markers):
                        continue
                    rt.ui_storage[k] = val_str
        removed = body.get("remove")
        if isinstance(removed, list):
            for k in removed:
                rt.ui_storage.pop(str(k), None)
        return {"ok": True, "count": len(rt.ui_storage)}

    return router
