"""Host-managed file storage client for T1 plugin workers (``ctx.files``).

Calls travel as reverse JSON-RPC requests over the worker's stdio channel; the host resolves
the invoking ``_host`` scope (tenant / project / user), enforces project visibility and stores
or reads the bytes in the base file service. Callers never see host credentials or storage
paths.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable
from typing import Any

from .errors import HostRpcError, PluginError


def _decode_content(value: Any) -> bytes:
    if not isinstance(value, str) or not value.strip():
        return b""
    try:
        return base64.b64decode("".join(value.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PluginError("file_content_invalid", "宿主返回的文件内容不是合法的 base64。") from exc


class HostFilesClient:
    """Typed facade over ``host.files.*`` reverse RPCs."""

    def __init__(self, host_call: Callable[[str, dict[str, Any]], dict[str, Any]]) -> None:
        self._call = host_call

    def _invoke(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return self._call(method, params)

    def put_bytes(
        self,
        filename: str,
        content: bytes,
        content_type: str = "application/octet-stream",
        *,
        purpose: str = "plugin",
    ) -> dict[str, Any]:
        encoded = base64.b64encode(bytes(content or b"")).decode("ascii")
        result = self._invoke(
            "host.files.put",
            {
                "filename": str(filename or "file"),
                "contentType": str(content_type or "application/octet-stream"),
                "purpose": str(purpose or "plugin"),
                "contentBase64": encoded,
            },
        )
        item = result.get("item")
        if not isinstance(item, dict) or not str(item.get("id") or ""):
            raise PluginError("file_upload_failed", "宿主文件服务未返回文件元数据。")
        return dict(item)

    def metadata(self, file_id: str) -> dict[str, Any] | None:
        try:
            result = self._invoke("host.files.get", {"fileId": str(file_id or ""), "includeContent": False})
        except HostRpcError as exc:
            if exc.code == "file_not_found":
                return None
            raise
        item = result.get("item")
        return dict(item) if isinstance(item, dict) else None

    def get_bytes(self, file_id: str) -> tuple[dict[str, Any], bytes] | None:
        try:
            result = self._invoke("host.files.get", {"fileId": str(file_id or ""), "includeContent": True})
        except HostRpcError as exc:
            if exc.code == "file_not_found":
                return None
            raise
        item = result.get("item")
        if not isinstance(item, dict):
            return None
        content = _decode_content(result.get("contentBase64"))
        return dict(item), content

    def list_files(
        self,
        *,
        purpose: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": max(1, min(500, int(limit or 200)))}
        if purpose:
            params["purpose"] = str(purpose)
        result = self._invoke("host.files.list", params)
        items = result.get("items")
        return [dict(item) for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def create_sample_document(
        self,
        *,
        kind: str,
        title: str,
        body: str,
        filename: str = "",
        purpose: str = "api-testing",
    ) -> dict[str, Any]:
        """Create and persist a small sample document (docx / markdown) in the base file store."""
        params: dict[str, Any] = {
            "kind": str(kind or "markdown"),
            "title": str(title or "示例文档"),
            "body": str(body or ""),
            "purpose": str(purpose or "api-testing"),
        }
        if filename:
            params["filename"] = str(filename)
        result = self._invoke("host.files.createSampleDocument", params)
        item = result.get("item")
        if not isinstance(item, dict) or not str(item.get("id") or ""):
            raise PluginError("file_upload_failed", "宿主文件服务未返回文档元数据。")
        return dict(item)

    def delete(self, file_id: str) -> bool:
        try:
            result = self._invoke("host.files.delete", {"fileId": str(file_id or "")})
        except HostRpcError as exc:
            if exc.code == "file_not_found":
                return False
            raise
        return bool(result.get("deleted", True))
