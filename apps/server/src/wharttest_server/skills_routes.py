"""Dedicated FastAPI router for Skills management, package/folder import, and file preview."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException
from wharttest_contracts import ServiceError
from wharttest_services.oplogs import annotate_operation
from wharttest_services.skill_packages import MAX_SKILL_PACKAGE_FILES, MAX_SKILL_UPLOAD_BYTES

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

_MULTIPART_ENVELOPE_ALLOWANCE = 2 * 1024 * 1024
_TRUTHY_STRINGS = frozenset({"1", "true", "yes", "on", "y", "t"})


class _SkillToggleBody(BaseModel):
    enabled: bool = True


class _SkillScopeBody(BaseModel):
    scope: str


def _reject_oversized_skill_upload(headers: Any) -> None:
    """Enforce Content-Length ceiling before Starlette spools multipart upload to disk."""
    declared = headers.get("content-length") if headers is not None else None
    if declared is None:
        raise ServiceError(
            "upload_length_required",
            "技能包上传必须声明 Content-Length。",
            http_status=411,
        )
    try:
        declared_len = int(str(declared).strip())
    except (TypeError, ValueError) as exc:
        raise ServiceError("invalid_content_length", "Content-Length 头部无效。", http_status=400) from exc
    if declared_len > MAX_SKILL_UPLOAD_BYTES + _MULTIPART_ENVELOPE_ALLOWANCE:
        raise ServiceError(
            "skill_package_too_large",
            f"技能包上传体积超过 {MAX_SKILL_UPLOAD_BYTES // (1024 * 1024)}MB 上限。",
            http_status=400,
        )


async def _read_upload_bounded(upload: Any, *, remaining_budget: int) -> bytes:
    """Read an UploadFile with strict streaming byte cap."""
    buf = bytearray()
    while True:
        chunk = await upload.read(512 * 1024)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > remaining_budget:
            raise ServiceError(
                "skill_package_too_large",
                f"技能包上传体积超过 {MAX_SKILL_UPLOAD_BYTES // (1024 * 1024)}MB 上限。",
                http_status=400,
            )
    return bytes(buf)


def build_skills_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    """Build `/api/v1/ai/skills*` routes.

    单段静态子路由（如 `/store`、`/import`）必须同步登记进 `skillhub.RESERVED_SKILL_IDS`，
    防止本地创建或导入同名技能被静态路由遮蔽；同时暴露 `/{skill_id}/detail` 无遮蔽详情入口。
    """
    router = APIRouter()

    def _current_user() -> str:
        return str(rt.core.identity.current_user_id or "").strip()

    def _may(point: str) -> bool:
        """按钮级技能判权（docs/PERMISSION-ACTIONS.md §4）：按本次操作对应的操作级点判——公共项的
        新建 / 导入 / 安装、修改 / 启停 / 范围、删除分别要 ai.skill.create / edit / delete。旧的
        ai.skill.manage、plugin.manage 持有者加载时已换算出全部点，能力不变。"""
        return bool(rt.allowed(point))

    # 写接口不整体要求管理点：任何登录用户都可建私有技能、改删开关自己的私有项；
    # 公共项按按钮要对应的操作级点，权限与归属由网关按记录逐条判定
    # （403 public_item_forbidden / 404 skill_not_found）。
    @router.get("/api/v1/ai/skills")
    async def list_ai_skills(
        category: str | None = None,
        keyword: str | None = None,
        scope: str | None = None,
    ) -> dict[str, Any]:
        # WHTEST-1076：Skills 清单属智能中心管理读，按 ai.skill.view 放行（写按按钮见下方各路由）。
        require_permission("ai.skill.view")
        return await asyncio.to_thread(
            rt.core.ai_gateway.list_skills,
            category=category,
            keyword=keyword,
            user_id=_current_user(),
            scope_filter=scope or "all",
        )

    @router.post("/api/v1/ai/skills")
    async def create_ai_skill(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        return await asyncio.to_thread(
            rt.core.ai_gateway.create_skill,
            body,
            user_id=_current_user(),
            can_manage=_may("ai.skill.create"),
        )

    @router.post("/api/v1/ai/skills/import")
    async def import_ai_skill_package(request: Request) -> dict[str, Any]:
        require_permission("project.view")
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type != "multipart/form-data":
            raise ServiceError(
                "invalid_request_body",
                "请使用 multipart/form-data 上传技能压缩包或技能文件夹。",
                http_status=400,
            )
        _reject_oversized_skill_upload(request.headers)
        try:
            form = await request.form(
                max_files=MAX_SKILL_PACKAGE_FILES + 10,
                max_fields=MAX_SKILL_PACKAGE_FILES + 20,
                max_part_size=2 * 1024 * 1024,
            )
        except ServiceError:
            raise
        except (MultiPartException, StarletteHTTPException) as exc:
            detail = str(getattr(exc, "detail", None) or exc).lower()
            if "too many files" in detail or "too many fields" in detail:
                raise ServiceError(
                    "skill_package_too_many_files",
                    f"技能文件夹内文件数超过 {MAX_SKILL_PACKAGE_FILES} 个上限，已拒绝导入。",
                    http_status=400,
                ) from exc
            if "maximum size" in detail:
                raise ServiceError(
                    "skill_package_too_large",
                    "技能上传表单单字段体积超过上限，已拒绝导入。",
                    http_status=400,
                ) from exc
            raise ServiceError("invalid_request_body", "无效的表单上传请求。", http_status=400) from exc
        except Exception as exc:  # noqa: BLE001 - 畸形 multipart 统一归一为 400
            raise ServiceError("invalid_request_body", "无效的表单上传请求。", http_status=400) from exc

        try:
            skill_id = str(form.get("skillId") or "").strip() or None
            category = str(form.get("category") or "").strip() or None
            overwrite = str(form.get("overwrite") or "").strip().lower() in _TRUTHY_STRINGS
            scope = str(form.get("scope") or "").strip() or None
            current_user = _current_user()
            can_manage = _may("ai.skill.create")

            archive_upload = form.get("file")
            if archive_upload is not None and hasattr(archive_upload, "read"):
                raw_bytes = await _read_upload_bounded(
                    archive_upload, remaining_budget=MAX_SKILL_UPLOAD_BYTES
                )
                filename = str(getattr(archive_upload, "filename", "") or "").strip()
                result = await asyncio.to_thread(
                    rt.core.ai_gateway.import_skill_archive,
                    filename,
                    raw_bytes,
                    skill_id=skill_id,
                    category=category,
                    overwrite=overwrite,
                    user_id=current_user,
                    can_manage=can_manage,
                    scope=scope,
                )
                annotate_operation(
                    request.scope,
                    skillId=result.get("id"),
                    version=result.get("version"),
                    mode="archive",
                    filename=filename[:120],
                    fileCount=result.get("fileCount"),
                    overwrite=overwrite,
                )
                return result

            folder_uploads = [item for item in form.getlist("files") if hasattr(item, "read")]
            if not folder_uploads:
                raise ServiceError(
                    "skill_package_file_required",
                    "请上传技能压缩包（file）或技能文件夹文件列表（files）。",
                    http_status=400,
                )
            if len(folder_uploads) > MAX_SKILL_PACKAGE_FILES:
                raise ServiceError(
                    "skill_package_too_many_files",
                    f"技能文件夹内文件数超过 {MAX_SKILL_PACKAGE_FILES} 个上限，已拒绝导入。",
                    http_status=400,
                )

            raw_paths_json = str(form.get("pathsJson") or "").strip()
            rel_paths: list[str] = []
            if raw_paths_json:
                try:
                    decoded = json.loads(raw_paths_json)
                except (ValueError, RecursionError) as exc:
                    raise ServiceError("invalid_request_body", "pathsJson 格式无效。", http_status=400) from exc
                if not isinstance(decoded, list) or len(decoded) != len(folder_uploads):
                    raise ServiceError(
                        "invalid_request_body", "文件路径清单与文件数量不匹配。", http_status=400
                    )
                rel_paths = [str(p or "").strip() for p in decoded]
            else:
                form_paths = [str(p or "").strip() for p in form.getlist("paths")]
                if form_paths and len(form_paths) == len(folder_uploads):
                    rel_paths = form_paths
                else:
                    rel_paths = [
                        str(getattr(up, "filename", "") or "").strip() for up in folder_uploads
                    ]

            entries: list[tuple[str, bytes]] = []
            remaining = MAX_SKILL_UPLOAD_BYTES
            top_folders: set[str] = set()
            for rel_p, up in zip(rel_paths, folder_uploads, strict=True):
                data = await _read_upload_bounded(up, remaining_budget=remaining)
                remaining -= len(data)
                entries.append((rel_p, data))
                norm_parts = PurePosixPath(rel_p.replace("\\", "/")).parts
                if len(norm_parts) > 1:
                    top_folders.add(norm_parts[0])

            folder_hint = str(form.get("folderName") or "").strip()
            if not folder_hint and len(top_folders) == 1:
                folder_hint = next(iter(top_folders))

            result = await asyncio.to_thread(
                rt.core.ai_gateway.import_skill_folder,
                entries,
                folder_name=folder_hint,
                skill_id=skill_id,
                category=category,
                overwrite=overwrite,
                user_id=current_user,
                can_manage=can_manage,
                scope=scope,
            )
            annotate_operation(
                request.scope,
                skillId=result.get("id"),
                version=result.get("version"),
                mode="folder",
                folderName=folder_hint[:120],
                fileCount=result.get("fileCount"),
                overwrite=overwrite,
            )
            return result
        finally:
            await form.close()

    @router.get("/api/v1/ai/skills/store")
    async def list_skill_store(category: str | None = None, keyword: str | None = None) -> dict[str, Any]:
        require_permission("ai.skill.view")
        return await asyncio.to_thread(
            rt.core.ai_gateway.list_skill_store,
            category=category,
            keyword=keyword,
            user_id=_current_user(),
        )

    @router.get("/api/v1/ai/skills/store/settings")
    async def get_skillhub_settings() -> dict[str, Any]:
        require_permission("ai.skill.view")
        return rt.core.ai_gateway.get_skillhub_settings()

    @router.put("/api/v1/ai/skills/store/settings")
    async def update_skillhub_settings(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("ai.skill.edit")
        return rt.core.ai_gateway.update_skillhub_settings(body)

    @router.post("/api/v1/ai/skills/store/settings/test")
    async def test_skillhub_settings(body: dict[str, Any] | None = None) -> dict[str, Any]:
        require_permission("ai.skill.test")
        return await asyncio.to_thread(rt.core.ai_gateway.test_skillhub_settings, body or {})

    @router.post("/api/v1/ai/skills/store/{skill_id}/install")
    async def install_skill_from_store(
        skill_id: str, scope: str | None = None, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        require_permission("project.view")
        requested_scope = scope or (str((body or {}).get("scope") or "").strip() or None)
        return await asyncio.to_thread(
            rt.core.ai_gateway.install_from_skill_store,
            skill_id,
            user_id=_current_user(),
            can_manage=_may("ai.skill.create"),
            scope=requested_scope,
        )

    @router.get("/api/v1/ai/skills/{skill_id}/detail")
    @router.get("/api/v1/ai/skills/{skill_id}")
    async def get_ai_skill_detail(skill_id: str) -> dict[str, Any]:
        require_permission("ai.skill.view")
        return await asyncio.to_thread(
            rt.core.ai_gateway.get_skill_detail, skill_id, user_id=_current_user()
        )

    @router.get("/api/v1/ai/skills/{skill_id}/files")
    async def get_ai_skill_file_content(skill_id: str, path: str) -> dict[str, Any]:
        require_permission("ai.skill.view")
        return await asyncio.to_thread(
            rt.core.ai_gateway.read_skill_file, skill_id, path, user_id=_current_user()
        )

    @router.post("/api/v1/ai/skills/{skill_id}/toggle")
    async def toggle_ai_skill(skill_id: str, body: _SkillToggleBody) -> dict[str, Any]:
        require_permission("project.view")
        return rt.core.ai_gateway.toggle_skill(
            skill_id, body.enabled, user_id=_current_user(), can_manage=_may("ai.skill.edit")
        )

    @router.post("/api/v1/ai/skills/{skill_id}/scope")
    async def set_ai_skill_scope(skill_id: str, body: _SkillScopeBody) -> dict[str, Any]:
        # 行内切换可见范围：本人私有项可改，公共项 / 改成公共需管理权限，权限在服务层按记录逐条判定
        # （403 public_item_forbidden / 404 skill_not_found）。纯内存写，与 toggle 一样不进线程池。
        require_permission("project.view")
        return rt.core.ai_gateway.set_skill_scope(
            skill_id, body.scope, user_id=_current_user(), can_manage=_may("ai.skill.edit")
        )

    @router.delete("/api/v1/ai/skills/{skill_id}")
    async def delete_ai_skill(skill_id: str) -> dict[str, Any]:
        require_permission("project.view")
        return await asyncio.to_thread(
            rt.core.ai_gateway.delete_skill,
            skill_id,
            user_id=_current_user(),
            can_manage=_may("ai.skill.delete"),
        )

    return router
