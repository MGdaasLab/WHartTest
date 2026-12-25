"""服务 · 节点环境初始化包库（离线派发切片一）：上传 / 列表 / 删除 / 节点分片下载。

- 上传 / 删除按 `node.package.manage`（新操作级点，管理员口径）；列表随节点读面（NODE_LIST_READ）。
- 下载只认节点令牌（`Authorization: Bearer <nodeToken>`，处理器内 verify_node_token_async），
  路由挂在 app.py 的 `/api/v1/nodes/env-package-files/` 专用公开前缀下——该前缀下只许注册
  这一条 GET，前缀上其余路径一律没有路由。
- 下载支持 HTTP Range 分片 / 断点（bytes=start-end | start- | -suffix），响应带
  X-Wharttest-Sha256 供节点整包校验；Range 解析 fail-closed，畸形一律 416。
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import StreamingResponse
from wharttest_contracts import ServiceError
from wharttest_services.node_env_packages import (
    MAX_PACKAGE_BYTES,
    PACKAGE_ARCHES,
    PACKAGE_COMPONENTS,
    PACKAGE_OS,
    PACKAGE_VERSION_RE,
    NodeEnvPackageService,
)

from .nodes_routes import NODE_LIST_READ

_DOWNLOAD_CHUNK_BYTES = 1024 * 1024
# 数字段限 18 位：int() 不会爆，杜绝超长数字把解析拖成 500。
_RANGE_RE = re.compile(r"^bytes=(\d{0,18})-(\d{0,18})$")
_DOWNLOAD_MODULE = "nodes"
_DOWNLOAD_ACTION = "node.package.download"


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    """解析单个 Range 规格 → [start, end)（闭端含）。

    支持 bytes=start-end / start- / -suffix 三种形式；畸形、超长、越界一律回 None
    （调用方回 416），绝不抛 500。
    """
    match = _RANGE_RE.match((header or "").strip())
    if match is None:
        return None
    start_text, end_text = match.group(1), match.group(2)
    if start_text == "" and end_text == "":
        return None
    try:
        if start_text == "":
            # bytes=-N：最后 N 字节。
            suffix = int(end_text)
            if suffix <= 0:
                return None
            return (max(size - suffix, 0), size - 1)
        start = int(start_text)
        if start >= size:
            return None
        end = int(end_text) if end_text else size - 1
    except ValueError:
        return None
    if end < start:
        return None
    return (start, min(end, size - 1))


def build_node_env_package_router(
    rt: Any,
    *,
    require_any_permission: Callable[..., None],
    packages: NodeEnvPackageService,
    log_operation: Callable[..., Any],
) -> APIRouter:
    """Create routes for the offline node-environment package library."""
    router = APIRouter()

    @router.post("/api/v1/nodes/env-packages")
    async def upload_node_env_package(request: Request) -> dict[str, Any]:
        require_any_permission("node.package.manage")
        content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if content_type != "multipart/form-data":
            raise ServiceError(
                "node_package_invalid",
                "请使用 multipart/form-data 上传安装包",
                http_status=400,
            )
        # 前置拒收：声明超限直接 413，不让 request.form() 把整包 spool 到磁盘再谈上限；
        # chunked（无 Content-Length）同样拒收——否则上限形同虚设、可无限 spool 耗盘
        # （WHTEST-1651/1661；普通客户端与 curl -F 默认都带 Content-Length）。
        declared = request.headers.get("content-length")
        try:
            if not declared or not str(declared).strip():
                raise ServiceError(
                    "node_package_invalid",
                    "上传必须携带 Content-Length（不支持 chunked）。",
                    http_status=400,
                )
            if int(declared) > MAX_PACKAGE_BYTES + (10 * 1024 * 1024):
                raise ServiceError(
                    "node_package_too_large",
                    f"安装包超出上限（>{MAX_PACKAGE_BYTES // (1024 * 1024)} MB）。",
                    http_status=413,
                )
        except ValueError:
            raise ServiceError(
                "node_package_invalid",
                "Content-Length 非法。",
                http_status=400,
            ) from None
        try:
            form = await request.form()
        except Exception as exc:  # noqa: BLE001 - 畸形 multipart 统一归一为 400
            raise ServiceError("node_package_invalid", "无效的上传请求", http_status=400) from exc
        component = str(form.get("component") or "").strip()
        os_name = str(form.get("os") or "").strip()
        arch = str(form.get("arch") or "").strip()
        version = str(form.get("version") or "").strip()
        note = str(form.get("note") or "").strip()[:300]
        if (
            component not in PACKAGE_COMPONENTS
            or os_name not in PACKAGE_OS
            or arch not in PACKAGE_ARCHES
        ):
            raise ServiceError(
                "node_package_invalid",
                "component / os / arch 必须取封闭词表内的值（nodejs|playwright|browser × windows|linux|darwin × amd64|arm64|loong64）。",
                http_status=400,
            )
        if not version or len(version) > 64:
            raise ServiceError(
                "node_package_invalid", "version 必填且不超过 64 字符。", http_status=400
            )
        # 与节点端 env.init 同一口径（PACKAGE_VERSION_RE）：不合规版本可入库但必被节点拒装，
        # 上传时就拦下（WHTEST-1670）。
        if not PACKAGE_VERSION_RE.fullmatch(version):
            raise ServiceError(
                "node_package_invalid",
                "version 只允许字母数字与 . _ + - 字符，长度 1-64。",
                http_status=400,
            )
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise ServiceError("node_package_invalid", "请选择要上传的安装包文件", http_status=400)
        upload_file = getattr(upload, "file", upload)
        filename = os.path.basename(str(getattr(upload, "filename", "") or "package.bin"))

        def _persist() -> dict[str, Any]:
            # 先分配正式 id 落盘（拿真实大小与校验和），成功后才登记入库——库与文件天然一致；
            # 落盘或登记任一步失败，调用方统一清理半成品文件。
            record = packages.prepare_artifact(
                tenant_id=rt.core.identity.current_tenant_id,
                component=component,
                os_name=os_name,
                arch=arch,
                version=version,
                filename=filename,
                note=note,
                created_by=rt.core.identity.current_user_id,
                source=upload_file,
            )
            return record

        try:
            record = await asyncio.to_thread(_persist)
        except ServiceError:
            raise
        return record

    @router.get("/api/v1/nodes/env-packages")
    async def list_node_env_packages() -> dict[str, Any]:
        require_any_permission(*NODE_LIST_READ)
        tenant_id = rt.core.identity.current_tenant_id
        items = await asyncio.to_thread(packages.list_artifacts, tenant_id)
        return {"items": items, "total": len(items)}

    @router.delete("/api/v1/nodes/env-packages/{artifact_id}")
    async def delete_node_env_package(artifact_id: str) -> dict[str, Any]:
        require_any_permission("node.package.manage")
        tenant_id = rt.core.identity.current_tenant_id
        removed = await asyncio.to_thread(packages.delete_artifact, artifact_id, tenant_id)
        if removed is None:
            raise ServiceError("node_package_not_found", "安装包不存在或已删除。", http_status=404)
        await asyncio.to_thread(
            packages.remove_package_file, f"{removed['id']}__{removed['filename']}"
        )
        return {"ok": True, "id": artifact_id}

    @router.get("/api/v1/nodes/env-package-files/{artifact_id}/download")
    async def download_node_env_package(artifact_id: str, request: Request) -> StreamingResponse:
        # 节点令牌鉴权（本路由在 app.py 的 env-package-files 专用公开前缀下，无会话态）。
        # 数据外发通道，成功与被拒都显式留痕（公开前缀上中间件记不到真实主体）。
        auth_header = (request.headers.get("authorization") or "").strip()
        token = (
            auth_header.removeprefix("Bearer ").strip() if auth_header.startswith("Bearer ") else ""
        )
        node_id = ""
        try:
            credential = await rt.node_gateway.verify_node_token_async(token)
            node_id = credential.node_id
        except ServiceError:
            await log_operation(
                request,
                actor="anonymous",
                module=_DOWNLOAD_MODULE,
                action=_DOWNLOAD_ACTION,
                path=str(request.url.path),
                status="denied",
                status_code=401,
                detail={"artifactId": artifact_id, "reason": "node_token_invalid"},
                anonymous=True,
            )
            raise ServiceError("node_unauthorized", "节点凭证无效。", http_status=401) from None

        # 下载按「节点令牌的租户」过滤：跨租户节点不可见他租户的包（404 不泄露存在性）。
        record = await asyncio.to_thread(packages.get_artifact, artifact_id, credential.tenant_id)
        if record is None:
            raise ServiceError("node_package_not_found", "安装包不存在或已删除。", http_status=404)
        size = int(record["sizeBytes"])
        range_header = request.headers.get("range") or ""
        start, end = 0, size - 1
        status_code = 200
        if range_header:
            parsed = _parse_range(range_header, size)
            if parsed is None:
                raise ServiceError(
                    "node_package_range_invalid",
                    "Range 请求不合法。",
                    http_status=416,
                )
            start, end = parsed
            status_code = 206
        # 先打开文件再留痕 / 发流：包文件缺失在这里就 404，绝不会 200 后截断
        # 或把审计记成成功（WHTEST-1663）。
        try:
            handle = await asyncio.to_thread(packages.open_package_file, f"{record['id']}__{record['filename']}")
        except OSError:
            raise ServiceError("node_package_not_found", "安装包不存在或已删除。", http_status=404) from None

        def _stream() -> Any:
            with handle:
                handle.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = handle.read(min(_DOWNLOAD_CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        headers = {
            "Accept-Ranges": "bytes",
            "Content-Disposition": f'attachment; filename="{record["filename"]}"',
            "X-Wharttest-Sha256": record["sha256"],
            "Content-Length": str(end - start + 1),
        }
        if status_code == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        await log_operation(
            request,
            actor=f"node:{node_id}",
            module=_DOWNLOAD_MODULE,
            action=_DOWNLOAD_ACTION,
            path=str(request.url.path),
            status="success",
            status_code=status_code,
            detail={
                "artifactId": record["id"],
                "component": record["component"],
                "os": record["os"],
                "arch": record["arch"],
                "version": record["version"],
                "bytes": end - start + 1,
                "range": range_header or "full",
            },
            anonymous=True,
        )
        return StreamingResponse(
            _stream(),
            status_code=status_code,
            media_type="application/octet-stream",
            headers=headers,
        )

    return router
