"""Host-side reverse RPC handlers for T1 plugin file access (`ctx.files`).

Every call is scoped by the authoritative ``_host`` context of the in-flight T1 invoke
(``tenantId`` / ``projectId`` / ``userId``): plugins can only read or write files of the
project they are currently running in, and only when the invoking user can still see that
project. Nothing here trusts payload-supplied tenant/project/user identifiers.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from typing import TYPE_CHECKING, Any

from wharttest_contracts import ServiceError
from wharttest_services.document_parser import (
    build_sample_docx,
    build_sample_markdown,
    canonical_document_media_type,
)
from wharttest_services.files import MAX_FILE_BYTES

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

_FILE_RPC_METHODS = frozenset(
    {
        "host.files.put",
        "host.files.get",
        "host.files.list",
        "host.files.delete",
        "host.files.createSampleDocument",
    }
)


def _resolve_scope(rt: PlatformRuntime, scope: dict[str, Any]) -> tuple[str, str, str]:
    tenant_id = str(scope.get("tenantId") or "").strip()
    project_id = str(scope.get("projectId") or "").strip()
    user_id = str(scope.get("userId") or "").strip()
    if not project_id:
        raise ServiceError("project_required", "缺少项目上下文，无法访问项目文件。", http_status=400)
    if not tenant_id:
        raise ServiceError("invalid_input", "缺少租户上下文。", http_status=400)
    if not user_id:
        raise ServiceError("permission_denied", "缺少操作人身份。", http_status=403)
    rt.core.identity.get_project(project_id, tenant_id=tenant_id, apply_scope=False)
    if not rt.core.identity.project_visible_to_user(project_id, user_id):
        raise ServiceError("file_not_found", "文件不存在或已被删除。", http_status=404)
    return tenant_id, project_id, user_id


def _decode_b64(raw: Any, *, max_bytes: int) -> bytes:
    if not isinstance(raw, str) or not raw.strip():
        raise ServiceError("invalid_input", "缺少文件内容。", http_status=400)
    cleaned = "".join(raw.split())
    if len(cleaned) > (max_bytes // 3 + 1) * 4 + 16:
        raise ServiceError("file_too_large", "文件大小超过上限。", http_status=413)
    try:
        data = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ServiceError("invalid_input", "文件内容不是合法的 base64 编码。", http_status=400) from exc
    if len(data) > max_bytes:
        raise ServiceError("file_too_large", "文件大小超过上限。", http_status=413)
    return data


async def _require_project_file(
    rt: PlatformRuntime, *, tenant_id: str, project_id: str, file_id: str
) -> dict[str, Any]:
    meta = await asyncio.to_thread(rt.core.files.get_meta, file_id, tenant_id=tenant_id)
    if meta is None or str(meta.get("projectId") or "") != project_id:
        raise ServiceError("file_not_found", "文件不存在或已被删除。", http_status=404)
    return meta


async def handle_host_file_rpc(
    rt: PlatformRuntime,
    plugin_id: str,
    method: str,
    params: dict[str, Any],
    scope: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch one reverse host RPC from a T1 plugin worker; returns a JSON-RPC result dict."""
    del plugin_id  # scope is authoritative; kept for diagnostics / future per-plugin policy
    if method not in _FILE_RPC_METHODS:
        raise ServiceError("method_not_found", f"未知的宿主文件接口：{method}", http_status=404)
    tenant_id, project_id, user_id = _resolve_scope(rt, scope)
    files = rt.core.files

    if method == "host.files.put":
        raw = _decode_b64(params.get("contentBase64"), max_bytes=MAX_FILE_BYTES)
        meta = await asyncio.to_thread(
            files.put_bytes,
            tenant_id=tenant_id,
            project_id=project_id,
            owner_user_id=user_id,
            purpose=str(params.get("purpose") or "plugin"),
            filename=str(params.get("filename") or "file"),
            content_type=str(params.get("contentType") or "application/octet-stream"),
            content=raw,
        )
        return {"item": meta}

    if method == "host.files.get":
        file_id = str(params.get("fileId") or "").strip()
        if not file_id:
            raise ServiceError("invalid_input", "缺少 fileId。", http_status=400)
        meta = await _require_project_file(
            rt, tenant_id=tenant_id, project_id=project_id, file_id=file_id
        )
        include_content = params.get("includeContent", True) is not False
        if not include_content:
            return {"item": meta}
        loaded = await asyncio.to_thread(files.read_file, file_id, tenant_id=tenant_id)
        if loaded is None:
            raise ServiceError("file_not_found", "文件不存在或已被删除。", http_status=404)
        _meta, raw = loaded
        return {
            "item": meta,
            "contentBase64": base64.b64encode(raw).decode("ascii"),
        }

    if method == "host.files.list":
        purpose = str(params.get("purpose") or "").strip() or None
        limit_raw = params.get("limit")
        try:
            limit = int(limit_raw) if limit_raw is not None else 200
        except (TypeError, ValueError):
            limit = 200
        items = await asyncio.to_thread(
            files.list_files,
            tenant_id=tenant_id,
            project_id=project_id,
            purpose=purpose,
            limit=limit,
        )
        return {"items": items}

    if method == "host.files.delete":
        file_id = str(params.get("fileId") or "").strip()
        if not file_id:
            raise ServiceError("invalid_input", "缺少 fileId。", http_status=400)
        meta = await _require_project_file(
            rt, tenant_id=tenant_id, project_id=project_id, file_id=file_id
        )
        if str(meta.get("ownerUserId") or "") not in ("", user_id):
            raise ServiceError("permission_denied", "只能删除自己上传的文件。", http_status=403)
        deleted = await asyncio.to_thread(files.delete_file, file_id, tenant_id=tenant_id)
        return {"deleted": deleted is not None}

    # host.files.createSampleDocument
    kind = str(params.get("kind") or "markdown").strip().lower()
    title = str(params.get("title") or "示例文档").strip()[:120] or "示例文档"
    body = str(params.get("body") or "")
    if kind == "docx":
        content = build_sample_docx(title, body)
        default_name = f"{title}.docx".replace("/", "_")
        content_type = canonical_document_media_type("docx")
    elif kind in ("markdown", "md"):
        kind = "markdown"
        content = build_sample_markdown(title, body)
        default_name = f"{title}.md".replace("/", "_")
        content_type = canonical_document_media_type("markdown")
    else:
        raise ServiceError("unsupported_file", "仅支持生成 docx 或 markdown 样本文档。", http_status=400)
    filename = str(params.get("filename") or "").strip() or default_name
    meta = await asyncio.to_thread(
        files.put_bytes,
        tenant_id=tenant_id,
        project_id=project_id,
        owner_user_id=user_id,
        purpose=str(params.get("purpose") or "plugin"),
        filename=filename,
        content_type=content_type,
        content=content,
    )
    return {"item": meta}
