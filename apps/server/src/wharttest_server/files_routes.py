"""Base file management HTTP API (`/api/v1/files`).

Access rules (fail-closed, no existence leaks):
- project-scoped files (``projectId`` non-empty) are visible to users who can see that project;
- user-private files (``projectId`` empty, e.g. platform-layer chat attachments) are visible
  only to their uploader or a platform administrator (``*``);
- metadata responses never expose the internal storage path; bytes are streamed from the
  dedicated ``/content`` route with ``nosniff`` and no-store caching;
- delete is owner-only (or platform admin) for user-private files and project manager
  (``project.repo.manage`` / owner / admin? here: uploader or admin) — the uploader can always
  remove a file they uploaded.

Upload bodies are omitted from operation logs (`oplogs._BODY_OMITTED_PATTERNS`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import Response
from wharttest_contracts import ServiceError
from wharttest_services.document_parser import parse_document_bytes
from wharttest_services.files import MAX_FILE_BYTES

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

_MULTIPART_ENVELOPE_BYTES = 1024 * 1024
_UPLOAD_READ_CHUNK = 128 * 1024


def _reject_oversized_upload(headers: Any) -> None:
    declared = headers.get("content-length") if headers is not None else None
    if declared is None:
        raise ServiceError(
            "upload_length_required",
            "文件上传必须声明 Content-Length",
            http_status=411,
        )
    try:
        declared_len = int(str(declared).strip())
    except (TypeError, ValueError) as exc:
        raise ServiceError("invalid_content_length", "Content-Length 头部无效", http_status=400) from exc
    if declared_len > MAX_FILE_BYTES + _MULTIPART_ENVELOPE_BYTES:
        raise ServiceError(
            "file_too_large",
            f"文件大小不能超过 {MAX_FILE_BYTES // (1024 * 1024)} MB。",
            http_status=413,
        )


async def _read_upload_capped(upload: Any, max_bytes: int) -> bytes:
    buf = bytearray()
    while True:
        chunk = await upload.read(_UPLOAD_READ_CHUNK)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ServiceError(
                "file_too_large",
                f"文件大小不能超过 {max_bytes // (1024 * 1024)} MB。",
                http_status=413,
            )
    return bytes(buf)


def _content_disposition(filename: str) -> str:
    ascii_fallback = "".join(
        ch if 32 <= ord(ch) < 127 and ch not in '"\\' else "_" for ch in filename
    ) or "file"
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


def build_files_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    router = APIRouter()

    def _identity() -> tuple[str, str, bool]:
        identity = rt.core.identity
        tenant_id = identity.current_tenant_id or "t-1"
        user_id = identity.current_user_id or "u-admin"
        is_admin = "*" in identity.permissions_set()
        return tenant_id, user_id, is_admin

    def _visible_meta(file_id: str, *, tenant_id: str, user_id: str, is_admin: bool) -> dict[str, Any]:
        meta = rt.core.files.get_meta(file_id, tenant_id=tenant_id)
        if meta is None:
            raise ServiceError("file_not_found", "文件不存在或已被删除。", http_status=404)
        project_id = str(meta.get("projectId") or "")
        if project_id:
            if not is_admin and not rt.core.identity.project_visible_to_user(project_id, user_id):
                raise ServiceError("file_not_found", "文件不存在或已被删除。", http_status=404)
            return meta
        if not is_admin and str(meta.get("ownerUserId") or "") != user_id:
            raise ServiceError("file_not_found", "文件不存在或已被删除。", http_status=404)
        return meta

    @router.post("/api/v1/files", status_code=201)
    async def upload_file(request: Request) -> dict[str, Any]:
        require_permission("project.view")
        content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if content_type != "multipart/form-data":
            raise ServiceError(
                "invalid_input",
                "请使用 multipart/form-data 上传文件。",
                http_status=400,
            )
        _reject_oversized_upload(request.headers)
        try:
            form = await request.form()
        except Exception as exc:  # noqa: BLE001 - malformed multipart normalizes to 400
            raise ServiceError("invalid_input", "无效的文件上传请求。", http_status=400) from exc
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise ServiceError("invalid_input", "请选择要上传的文件。", http_status=400)
        project_id = str(form.get("projectId") or "").strip()
        purpose = str(form.get("purpose") or "general").strip() or "general"
        tenant_id, user_id, _is_admin = _identity()
        if project_id:
            project = rt.core.identity.get_project(project_id)
            if project.status == "archived":
                raise ServiceError("project_archived", "项目已归档，恢复后才能修改", http_status=400)
        try:
            raw = await _read_upload_capped(upload, MAX_FILE_BYTES)
            filename = str(getattr(upload, "filename", "") or "file")
            declared_type = getattr(upload, "content_type", None)
        finally:
            close_fn = getattr(upload, "close", None)
            if callable(close_fn):
                await close_fn()
        meta = await asyncio.to_thread(
            rt.core.files.put_bytes,
            tenant_id=tenant_id,
            project_id=project_id,
            owner_user_id=user_id,
            purpose=purpose,
            filename=filename,
            content_type=declared_type or "application/octet-stream",
            content=raw,
        )
        return {"item": meta}

    @router.get("/api/v1/projects/{project_id}/files")
    async def list_project_files(
        project_id: str,
        purpose: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        require_permission("project.view")
        rt.core.identity.get_project(project_id)
        tenant_id, _user_id, _is_admin = _identity()
        items = await asyncio.to_thread(
            rt.core.files.list_files,
            tenant_id=tenant_id,
            project_id=project_id,
            purpose=str(purpose).strip() if purpose and purpose.strip() else None,
            limit=limit,
        )
        return {"items": items, "total": len(items)}

    @router.get("/api/v1/files/{file_id}")
    async def get_file_meta(file_id: str) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id, user_id, is_admin = _identity()
        meta = await asyncio.to_thread(
            _visible_meta, file_id, tenant_id=tenant_id, user_id=user_id, is_admin=is_admin
        )
        return {"item": meta}

    @router.get("/api/v1/files/{file_id}/content")
    async def get_file_content(file_id: str) -> Response:
        require_permission("project.view")
        tenant_id, user_id, is_admin = _identity()
        meta = await asyncio.to_thread(
            _visible_meta, file_id, tenant_id=tenant_id, user_id=user_id, is_admin=is_admin
        )
        loaded = await asyncio.to_thread(rt.core.files.read_file, file_id, tenant_id=tenant_id)
        if loaded is None:
            raise ServiceError("file_not_found", "文件不存在或已被删除。", http_status=404)
        _meta, raw = loaded
        return Response(
            content=raw,
            media_type=str(meta.get("contentType") or "application/octet-stream"),
            headers={
                "Content-Disposition": _content_disposition(str(meta.get("filename") or "file")),
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'",
                "Cross-Origin-Resource-Policy": "same-origin",
            },
        )

    @router.post("/api/v1/files/{file_id}/parse")
    async def parse_file_document(file_id: str) -> dict[str, Any]:
        """Validate and parse an uploaded document without exposing its text in the response."""
        require_permission("project.view")
        tenant_id, user_id, is_admin = _identity()
        meta = await asyncio.to_thread(
            _visible_meta, file_id, tenant_id=tenant_id, user_id=user_id, is_admin=is_admin
        )
        loaded = await asyncio.to_thread(rt.core.files.read_file, file_id, tenant_id=tenant_id)
        if loaded is None:
            raise ServiceError("file_not_found", "文件不存在或已被删除。", http_status=404)
        _meta, raw = loaded
        parsed = await asyncio.to_thread(
            parse_document_bytes,
            str(meta.get("filename") or "file"),
            raw,
            str(meta.get("contentType") or ""),
        )
        return {
            "kind": parsed.kind,
            "mediaType": parsed.media_type,
            "chars": parsed.chars,
            "truncated": parsed.truncated,
        }

    @router.delete("/api/v1/files/{file_id}")
    async def delete_file(file_id: str) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id, user_id, is_admin = _identity()
        meta = await asyncio.to_thread(
            _visible_meta, file_id, tenant_id=tenant_id, user_id=user_id, is_admin=is_admin
        )
        if not is_admin and str(meta.get("ownerUserId") or "") != user_id:
            raise ServiceError("permission_denied", "只能删除自己上传的文件。", http_status=403)
        deleted = await asyncio.to_thread(rt.core.files.delete_file, file_id, tenant_id=tenant_id)
        if deleted is None:
            raise ServiceError("file_not_found", "文件不存在或已被删除。", http_status=404)
        return {"ok": True}

    return router
