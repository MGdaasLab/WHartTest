"""Read-only trace replay routes for T1 UI-automation plugins (在线回放，免下载).

失败用例留存的 Playwright trace zip 已经按「文件 + 登记」落在插件数据目录
（artifacts 表 storage='file'），这里的两条只读路由让它可以在平台内直接回放：

- GET /api/v1/plugin-trace/{pid}/viewer/{asset_path:path}：提供插件数据目录
  trace-viewer/ 下的 Playwright 网页版 trace viewer 静态资源（worker 在
  trace/viewer-prepare 里从本机 playwright 驱动包幂等复制）；
- GET /api/v1/plugin-trace/{pid}/artifact/{filename}：按 artifacts 表校验
  （id 存在、storage='file'、application/zip、归属当前租户与项目）后，
  以 application/zip 流式返回登记文件。

安全口径（fail-closed，失败只回同一个 404/401，不泄露文件系统路径与存在性）：

- viewer 静态资源公开可读（playwright 框架自有代码，无用户数据；认证由中间件直接放行）；
- zip 鉴权二选一：会话 Cookie（未登录 401 → project.view 403 → 归属 404）**或** 查询参数
  bridge=<T2 桥令牌>（无 Cookie 的插件上下文；中间件 standalone 验签后，路由按令牌 claims
  收口归属——tenant 与 project 必须与登记行一致，失败 404；令牌无效中间件统一 401）；
- 插件必须在宿主里处于 active（停用 / 卸载 / 未知的 pid 一律 404）；
- 路径严格 jail：viewer 资源限定在 <data_dir>/trace-viewer/ 内、zip 限定在
  <data_dir>/artifacts/ 内，".." / 软链逃逸 / 未登记 id 一律 404；
- zip 只允许读 artifacts 表登记过的 id 对应文件，下载名只来自登记的 filename 列
  （插件写入时已清洗），绝不回显 rel_path 或绝对路径；
- viewer 资源目录与 zip 目录严格分离，mime 刻意收窄为 viewer 静态资源实际会出现的类型。
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter
from fastapi.responses import FileResponse, Response
from wharttest_contracts import ServiceError

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

# 与 bundled-plugins/ui-automation/backend/store.py 的 DB_FILENAME 对齐：插件自登记的产物库。
_PLUGIN_DB_FILENAME = "ui_automation.sqlite3"
# zip 文件名只接受 <artifactId>.zip；artifactId 沿用 save_artifact 的 art- 前缀生成规则。
_ARTIFACT_FILENAME_RE = re.compile(r"^(art-[0-9a-z]+)\.zip$")
# 插件 id 的形态闸门（数据目录解析还会再做一次字符清洗，这里先挡明显恶意段）。
_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
# viewer 静态资源实际会出现的类型；不在表内的后缀一律 404（fail-closed）。
_VIEWER_MIME: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".webmanifest": "application/manifest+json",
    ".ttf": "font/ttf",
    ".woff2": "font/woff2",
    ".json": "application/json",
    ".map": "application/json",
    ".txt": "text/plain; charset=utf-8",
}


def _not_found() -> ServiceError:
    # 统一静态文案：不带任何路径 / id 细节，避免泄露存在性（AGENTS.md §7）。
    return ServiceError("trace_not_found", "回放资源不存在或无权访问。", http_status=404)


def _plugin_data_dir(rt: PlatformRuntime, pid: str) -> Path:
    """Resolve the plugin's managed data dir; anything unknown fails closed with 404."""
    if not _PLUGIN_ID_RE.fullmatch(pid or ""):
        raise _not_found()
    resolver = getattr(rt, "_resolve_plugin_data_dir", None)
    raw = resolver(pid) if callable(resolver) else None
    if not raw:
        raise _not_found()
    data_dir = Path(raw)
    if not data_dir.is_dir():
        raise _not_found()
    return data_dir


def _require_active_plugin(rt: PlatformRuntime, pid: str) -> None:
    """插件访问校验：宿主里必须存在该插件且处于 active（fail-closed）。

    宿主未就绪（host=None）或插件不在 entries 里时同样 404，不区分「未安装」与「已停用」。
    """
    host = getattr(rt, "host", None)
    entries = list(getattr(host, "entries", None) or []) if host is not None else []
    entry = next((e for e in entries if getattr(e, "id", "") == pid), None)
    if entry is None or getattr(entry, "state", "") != "active":
        raise _not_found()


def _lookup_zip_artifact_row(data_dir: Path, artifact_id: str) -> dict[str, Any] | None:
    """Read one registered trace zip row from the plugin's artifact DB (read-only, in-thread)."""
    db_path = data_dir / _PLUGIN_DB_FILENAME
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect("file:" + str(db_path) + "?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return None
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, tenant_id, project_id, mime_type, rel_path, size_bytes, filename, storage "
            "FROM artifacts WHERE id = ?",
            (artifact_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if row is None:
        return None
    # 只放行「文件 + 登记」形态的 trace zip：storage / mime 任一不符都不回内容。
    if str(row["storage"] or "file") != "file" or str(row["mime_type"]) != "application/zip":
        return None
    return dict(row)


def build_plugin_trace_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    """Create the read-only plugin trace replay routes (session auth handled by middleware)."""
    router = APIRouter()

    @router.get("/api/v1/plugin-trace/{pid}/viewer/{asset_path:path}")
    async def serve_trace_viewer_asset(pid: str, asset_path: str) -> Response:
        # 公开可读（认证由中间件直接放行）：内容是 playwright 驱动包自带的框架静态代码，
        # 无用户数据；安全收口只剩插件 active 校验（WHTEST-1411：与模块 docstring 的
        # fail-closed 承诺对齐——停用 / 卸载 / 未知 pid 一律 404，即使是静态框架资源）、
        # 数据目录解析、path jail 与 mime 白名单。
        _require_active_plugin(rt, pid)
        data_dir = _plugin_data_dir(rt, pid)
        root = (data_dir / "trace-viewer").resolve()
        if not asset_path or not root.is_dir():
            raise _not_found()
        # jail：先按字面拼路径再 resolve，符号链接与 .. 都会在比对时暴露为逃逸（404）。
        target = (root / asset_path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise _not_found()
        mime = _VIEWER_MIME.get(target.suffix.lower())
        if mime is None:
            raise _not_found()
        content = await asyncio.to_thread(target.read_bytes)
        # viewer 静态资源不缓存：升级 / 重新复制后必须立刻生效。
        return Response(content=content, media_type=mime, headers={"Cache-Control": "no-cache"})

    @router.get("/api/v1/plugin-trace/{pid}/artifact/{filename}")
    async def serve_trace_artifact(pid: str, filename: str, bridge: str = "") -> FileResponse:
        """Serve one registered trace zip; session cookie OR ?bridge=<T2 token> (二选一).

        bridge 令牌先按 standalone 口径验签（无会话上下文也可用）；验签失败回落会话
        鉴权——用户在新标签页里打开携带过期令牌的地址时，Cookie 会话仍然有效。
        """
        _require_active_plugin(rt, pid)
        data_dir = _plugin_data_dir(rt, pid)
        matched = _ARTIFACT_FILENAME_RE.fullmatch(filename or "")
        if not matched:
            raise _not_found()
        artifact_id = matched.group(1)
        row = await asyncio.to_thread(_lookup_zip_artifact_row, data_dir, artifact_id)
        if row is None:
            raise _not_found()
        claims: dict[str, Any] | None = None
        bridge_token = str(bridge or "").strip()
        if bridge_token:
            try:
                claims = rt.verify_plugin_trace_bridge_token(bridge_token, plugin_id=pid)
            except ServiceError:
                # 令牌失效 / 过期：回落到会话鉴权（无会话时由 require_permission 拒绝）。
                claims = None
        if claims is None:
            # 会话路径：认证由中间件完成（未登录 401）→ 权限点 403 → 归属 404。
            require_permission("project.view")
            # 归属校验：租户一致 + 项目对当前用户可见（不可见 / 跨租户一律 404，不泄露存在性）。
            if str(row["tenant_id"]) != rt.core.identity.current_tenant_id:
                raise _not_found()
            rt.core.identity.get_project(str(row["project_id"]))
        else:
            # 令牌路径：claims 在验签时已绑定 plugin 与非空 project；归属按令牌主体收口。
            if str(row["tenant_id"]) != str(claims.get("tenantId") or "") or str(
                row["project_id"]
            ) != str(claims.get("projectId") or ""):
                raise _not_found()
        artifacts_root = (data_dir / "artifacts").resolve()
        target = (artifacts_root / str(row["rel_path"])).resolve()
        if not target.is_relative_to(artifacts_root) or not target.is_file():
            raise _not_found()
        # 下载名只来自登记的 filename（插件写入时已清洗），绝不回显文件系统路径。
        download_name = str(row["filename"] or "") or artifact_id + ".zip"
        return FileResponse(
            target,
            media_type="application/zip",
            filename=download_name,
            headers={"Cache-Control": "no-store"},
        )

    return router
