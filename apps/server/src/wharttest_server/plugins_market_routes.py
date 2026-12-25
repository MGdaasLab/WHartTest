"""Dedicated FastAPI router for plugin management, market, offline packages, T2 assets, HTTP dispatch, and `.lic` licensing."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from wharttest_contracts import (
    Patch,
    PluginConfigPatchRequest,
    PluginInstallRequest,
    PluginUninstallRequest,
    ServiceError,
)
from wharttest_licensing import PluginSelfLicenseManager, verify_lic_file
from wharttest_services import annotate_operation

from .plugin_ai_jobs import decorate_plugin_ai_job, on_plugin_action
from .plugin_packages import (
    effective_max_plugin_upload_bytes,
    resolve_plugin_asset_file,
    update_local_package_meta,
)
from .route_models import LicenseImportBody, SeatAssignBody, SeatReclaimBody, UpgradeBody

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_plugins_market_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    is_plugin_active: Callable[[str], bool],
    extract_cookie: Callable[[str | None, str], str | None],
    reject_oversized_multipart: Callable[[Any], None],
) -> APIRouter:
    """Create routes for plugin lifecycle, market catalog, T2 sandboxed assets, HTTP dispatch, and self-licensing."""
    router = APIRouter()

    # ------------------------------------------------------------------
    # C10. Plugin Management API v1
    # ------------------------------------------------------------------
    @router.get("/api/v1/plugins")
    @router.get("/api/v1/plugins/inventory")
    async def list_plugins_inventory() -> dict[str, Any]:
        snap = rt.snapshot()
        return {"items": snap["entries"], "totals": snap["totals"]}

    @router.post("/api/v1/plugins/install")
    async def install_plugin(body: PluginInstallRequest) -> dict[str, Any]:
        # 按钮级权限（docs/PERMISSION-ACTIONS.md §4）：安装 / 升级 / 回滚归 plugin.install，启停 / 配置 /
        # 重试初始化归 plugin.edit，卸载归 plugin.delete；旧的 plugin.manage 持有者加载时已换算出全部点。
        require_permission("plugin.install")
        async with rt.plugin_admin_guard(body.plugin_id), rt.lock:
            job = await rt.install_plugin(body)
        payload = job.model_dump(by_alias=True)
        # 兼容保留的 JSON 元数据安装路径：语义已收紧（忽略客户端 signed 声明、已安装
        # 409、激活失败 400），响应里显式标注 deprecated，引导改走离线包上传。
        payload["deprecated"] = True
        payload["deprecatedHint"] = (
            "JSON 元数据安装已废弃：客户端 signed 声明会被忽略、已安装插件返回 409、"
            "激活失败返回 400；请改用 /api/v1/plugins/install-offline 上传插件包"
        )
        return payload

    @router.post("/api/v1/plugins/{plugin_id}/enable")
    async def enable_plugin(plugin_id: str) -> dict[str, Any]:
        require_permission("plugin.edit")
        guard_pid = rt.resolve_plugin_id(plugin_id)
        # 锁序：按插件安装锁 → rt.lock（与安装 / 回滚 / 卸载 / 批量 / setup-retry 一致）。
        # 释放 rt.lock 后仍在 plugin_admin_guard 内调用 schedule_plugin_setup_async，
        # 串行化并发 enable 与 setup-retry，避免竞争触发重复依赖准备任务。
        async with rt.plugin_admin_guard(guard_pid):
            async with rt.lock:
                pid = rt.resolve_plugin_id(plugin_id)
                await rt.ensure_local_package_loaded_async(pid)
                catalog = rt.market_state.get(pid)
                prev_catalog = dict(catalog) if isinstance(catalog, dict) else None
                rt._set_plugin_enabled_patch(pid, True)
                rt.runtime_overrides[pid] = False
                if catalog is not None:
                    catalog["installed"] = True
                    catalog["enabled"] = True
                    catalog["uninstalled"] = False
                await rt.reload()
                entry = next((e for e in (rt.host.entries if rt.host else []) if e.id == pid), None)
                # 只有真的 active 才算启用成功：entry 缺失 / 仍是 failed 都是假成功，必须
                # 回滚 meta 里的 enabled、运行时覆盖与租户策略，再返回明确错误。
                if entry is None or entry.state != "active":
                    rt.runtime_overrides[pid] = True
                    if prev_catalog is not None:
                        restored = dict(prev_catalog)
                        restored["enabled"] = False
                        rt.market_state[pid] = restored
                    elif pid in rt.market_state:
                        rt.market_state[pid]["enabled"] = False
                    if pid in rt.installed_packages:
                        rt.installed_packages[pid]["enabled"] = False
                    if pid in rt.tenant_patches or pid in rt.installed_packages:
                        rt._set_plugin_enabled_patch(pid, False)
                    if pid in rt.installed_packages and rt.plugins_dir is not None:
                        update_local_package_meta(rt.plugins_dir, pid, enabled=False)
                    rt._demote_local_t0_to_deferred(pid)
                    await rt.reload()
                    reason = entry.reason if entry is not None else ""
                    raise ServiceError(
                        "plugin_activation_failed" if entry is not None else "plugin_not_loaded",
                        reason or "插件启用后未出现在内核装载结果里（未激活），已回滚为停用状态",
                        http_status=400,
                    )
                if pid in rt.installed_packages:
                    rt.installed_packages[pid]["enabled"] = True
                    if rt.plugins_dir is not None:
                        # 同上：meta.json 的 enabled 写入在 rt.lock 内完成，杜绝与安装
                        # 事务并发时的丢失更新。
                        update_local_package_meta(rt.plugins_dir, pid, enabled=True)
            setup_status = await rt.schedule_plugin_setup_async(
                pid,
                actor=rt.core.identity.current_display_name or rt.core.identity.current_user_id or "u-admin",
            )
        return {
            "ok": True,
            "pluginId": pid,
            "state": entry.state if entry else "active",
            "setup": setup_status,
        }

    @router.post("/api/v1/plugins/{plugin_id}/disable")
    async def disable_plugin(plugin_id: str) -> dict[str, Any]:
        require_permission("plugin.edit")
        guard_pid = rt.resolve_plugin_id(plugin_id)
        if rt._plugin_kind(guard_pid) == "core":
            async with rt.plugin_admin_guard(guard_pid), rt.lock:
                await rt._ensure_host_consistent_locked()
            raise ServiceError(
                "core_disable_forbidden",
                f"Core plugin {guard_pid!r} cannot be disabled",
                http_status=400,
            )
        await rt.dep_provisioner.cancel(guard_pid)
        async with rt.plugin_admin_guard(guard_pid), rt.lock:
            await rt._ensure_host_consistent_locked()
            pid = rt.resolve_plugin_id(plugin_id)
            if rt._plugin_kind(pid) == "core":
                raise ServiceError(
                    "core_disable_forbidden",
                    f"Core plugin {pid!r} cannot be disabled",
                    http_status=400,
                )
            rt.runtime_overrides[pid] = True
            rt._set_plugin_enabled_patch(pid, False)
            if pid in rt.market_state:
                rt.market_state[pid]["enabled"] = False
            if pid in rt.installed_packages:
                rt.installed_packages[pid]["enabled"] = False
                if rt.plugins_dir is not None:
                    update_local_package_meta(rt.plugins_dir, pid, enabled=False)
            rt._demote_local_t0_to_deferred(pid)
            await rt.reload()
        await rt.dep_provisioner.cancel(pid)
        return {"ok": True, "pluginId": pid, "state": "disabled"}

    @router.get("/api/v1/market/plugins")
    async def list_market_plugins(
        view: str = "market",
        kind: str = "all",
        keyword: str | None = None,
        compat_only: bool = False,
        sort_by: str = "recommend",
    ) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id = rt.core.identity.current_tenant_id or "t-1"
        overrides = await rt.plugin_nav_store.list_for_tenant_or_fallback_async(tenant_id)
        return rt.list_market_plugins(
            view=view,
            kind=kind,
            keyword=keyword,
            compat_only=compat_only,
            sort_by=sort_by,
            nav_overrides=overrides,
        )

    @router.get("/api/v1/market/plugins/{plugin_id}")
    @router.get("/api/v1/plugins/{plugin_id}/detail")
    async def get_market_plugin_detail(plugin_id: str) -> dict[str, Any]:
        require_permission("project.view")
        pid = rt.resolve_plugin_id(plugin_id)
        tenant_id = rt.core.identity.current_tenant_id or "t-1"
        override = await rt.plugin_nav_store.get_or_fallback_async(tenant_id, pid)
        return rt.get_market_plugin_detail(
            plugin_id,
            nav_override=override,
            nav_override_loaded=True,
        )

    @router.post("/api/v1/plugins/batch")
    async def batch_operate_plugins(body: dict[str, Any]) -> dict[str, Any]:
        # 批量启停归 plugin.edit、批量卸载归 plugin.delete；非法动作由运行时判 400。
        action = str(body.get("action", "enable"))
        require_permission("plugin.delete" if action == "uninstall" else "plugin.edit")
        plugin_ids = list(body.get("pluginIds", []))
        retention = str(body.get("retention", "keep"))
        # batch 内部自己按锁序取（按插件文件锁 → rt.lock），路由层不要再持 rt.lock。
        return await rt.batch_operate_plugins(
            action,
            plugin_ids,
            retention=retention,
        )

    @router.post("/api/v1/plugins/check-updates")
    async def check_market_updates(body: dict[str, Any] | None = None) -> dict[str, Any]:
        require_permission("project.view")
        sim = bool((body or {}).get("simulateUpdates", False))
        return rt.check_market_updates(simulate_updates=sim)

    @router.post("/api/v1/plugins/upgrade-all")
    async def upgrade_all_market_plugins() -> dict[str, Any]:
        require_permission("plugin.install")
        async with rt.lock:
            return await rt.upgrade_all_market_plugins()

    @router.post("/api/v1/plugins/{plugin_id}/rollback")
    async def rollback_plugin_version(
        plugin_id: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        require_permission("plugin.install")
        target = (body or {}).get("targetVersion")
        # rollback 在 runtime 里先取按插件安装锁、再取运行时锁（与安装事务同序），
        # 这里不能再持 rt.lock，否则会和安装线程形成反向锁序。
        return await rt.rollback_plugin_version(plugin_id, target_version=target)

    @router.post("/api/v1/plugins/install-offline")
    async def install_offline_package(request: Request) -> dict[str, Any]:
        require_permission("plugin.install")
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type == "multipart/form-data":
            reject_oversized_multipart(request.headers)
            try:
                form = await request.form()
            except ServiceError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ServiceError(
                    "invalid_request_body",
                    "无效的 multipart 表单请求",
                    http_status=400,
                ) from exc
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise ServiceError(
                    "offline_package_file_required",
                    "请上传插件压缩包文件（file 字段）",
                    http_status=400,
                )
            buf = bytearray()
            max_upload_bytes = effective_max_plugin_upload_bytes()
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > max_upload_bytes:
                    raise ServiceError(
                        "offline_package_too_large",
                        f"插件包体积超过 {max_upload_bytes // (1024 * 1024)}MB 上限",
                        http_status=400,
                    )
            raw_bytes = bytes(buf)
            filename = str(getattr(upload, "filename", "") or "").strip()
            plugin_id = str(form.get("pluginId") or "").strip() or None
            version = str(form.get("version") or "").strip() or None
            # 解压在事件循环外的工作线程完成；install_offline_archive 只对
            # 「内存状态变更 + reload」加锁，这里不再持外层插件锁（避免阻塞全部请求）。
            result = await rt.install_offline_archive(
                filename,
                raw_bytes,
                plugin_id=plugin_id,
                version=version,
            )
            annotate_operation(
                request.scope,
                pluginId=result.get("pluginId"),
                version=result.get("version"),
                filename=filename[:120],
            )
            return result

        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise ServiceError("invalid_request_body", "无效的 JSON 请求体", http_status=400) from exc
        if not isinstance(body, dict):
            raise ServiceError("invalid_request_body", "请求体必须为 JSON 对象", http_status=400)
        filename = str(body.get("filename", "custom-plugin-1.0.0.whl"))
        plugin_id = body.get("pluginId")
        version = str(body.get("version", "1.0.0"))
        _, target_pid = rt._validate_offline_package(
            filename,
            plugin_id=plugin_id,
            version=version,
        )
        async with rt.plugin_admin_guard(target_pid), rt.lock:
            return await rt.install_offline_package(
                filename,
                plugin_id=plugin_id,
                version=version,
            )

    async def _build_plugin_asset_response(
        *,
        pid: str,
        version: str,
        asset_path: str,
        project_id: str | None,
    ) -> Response:
        if not is_plugin_active(pid) or rt.plugins_dir is None:
            raise ServiceError("plugin_not_active", f"插件 {pid!r} 未启用", http_status=404)
        active_ver = str(
            (rt.installed_packages.get(pid) or {}).get("activeVersion")
            or getattr(getattr(rt.registry.get(pid), "manifest", None), "version", "")
            or ""
        ).strip()
        if active_ver and version != active_ver:
            raise ServiceError(
                "plugin_asset_version_inactive",
                f"插件 {pid!r} 的版本 {version!r} 不是当前激活版本",
                http_status=404,
            )
        await rt.check_project_plugin_access_async(pid, method="GET", project_id=project_id)
        file_path = resolve_plugin_asset_file(rt.plugins_dir, pid, version, asset_path)
        suffix = file_path.suffix.lower()
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-cache, private",
            # T2 页面固定运行在 sandbox="allow-scripts"（无 allow-same-origin）里，
            # 文档 origin 是 opaque null。Vite 生成的 module script / stylesheet 按 CORS
            # 模式取数；这里不携带 Cookie（授权走短寿命签名 token），因此对 GET/HEAD
            # 资源放行任意 Origin 是安全的。
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, HEAD",
            # sandbox iframe 使用 opaque ("null") origin，iframe 内的 JS/CSS/图/字体请求
            # 对本响应而言属于跨源 no-cors 请求；same-site 会阻断资源执行，必须为 cross-origin。
            "Cross-Origin-Resource-Policy": "cross-origin",
        }
        media_type: str | None = None
        if suffix in (".html", ".htm"):
            headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob:; "
                "font-src 'self' data:; "
                "connect-src 'none'; "
                "object-src 'none'; "
                "base-uri 'none'; "
                "form-action 'none'; "
                "frame-ancestors 'self'; "
                # CSP sandbox（不含 allow-same-origin）：即使插件 HTML 被顶层直接打开，
                # 文档也降级为 opaque origin —— 拿不到宿主 cookie / 登录态，也调不动同源 API；
                # 在 iframe 内 allow-scripts 仍保证插件脚本可执行。
                "sandbox allow-scripts"
            )
        elif suffix == ".svg":
            # SVG 可以内嵌脚本：强制 image/svg+xml + 最严格 sandbox（无 allow-scripts）
            # + default-src 'none'，既不能当文档执行脚本，也不能外联加载资源。
            media_type = "image/svg+xml"
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        else:
            # 其余静态资源（js / css / json / 图片等）：nosniff + 最严格 CSP，
            # 避免被浏览器当作文档（或嗅探成 HTML）在宿主源执行。
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        return FileResponse(file_path, headers=headers, media_type=media_type)

    @router.get("/api/v1/plugin-assets/s/{asset_token}/{plugin_id}/{version}/{asset_path:path}")
    async def serve_signed_plugin_asset(
        asset_token: str,
        plugin_id: str,
        version: str,
        asset_path: str,
        request: Request,
    ) -> Response:
        try:
            pid = rt.resolve_plugin_id(plugin_id)
        except ServiceError:
            pid = plugin_id
        cookie_sid = extract_cookie(request.headers.get("cookie"), "wharttest_session")
        bound_project_id = await rt.verify_plugin_asset_token_async(
            asset_token,
            plugin_id=pid,
            version=version,
            cookie_session_id=cookie_sid,
        )
        pid = rt.resolve_plugin_id(pid)
        return await _build_plugin_asset_response(
            pid=pid,
            version=version,
            asset_path=asset_path,
            project_id=bound_project_id,
        )

    @router.get("/api/v1/plugin-assets/{plugin_id}/{version}/{asset_path:path}")
    async def serve_plugin_asset(plugin_id: str, version: str, asset_path: str) -> Response:
        require_permission("project.view")
        pid = rt.resolve_plugin_id(plugin_id)
        if not is_plugin_active(pid) or rt.plugins_dir is None:
            raise ServiceError("plugin_not_active", f"插件 {pid!r} 未启用", http_status=404)
        # 管理视图（plugin.view）不受项目插件可见性收窄；其余调用方仍按 composition 可见性判。
        if not rt.allowed("plugin.view") and not await rt.is_plugin_visible_in_composition_async(pid):
            raise ServiceError(
                "permission_denied",
                f"无权访问插件 {pid!r} 的静态资源",
                http_status=403,
            )
        return await _build_plugin_asset_response(
            pid=pid,
            version=version,
            asset_path=asset_path,
            project_id=rt.effective_project_id(),
        )

    @router.api_route("/api/v1/x/{plugin_id}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    @router.api_route(
        "/api/v1/x/{plugin_id}/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"]
    )
    async def dispatch_plugin_endpoint(
        plugin_id: str,
        request: Request,
        subpath: str = "",
    ) -> Any:
        # X-Wharttest-T2-Bridge 为「有则必验」的 T2 来源/防跨插件重放证明（失效返回 403）；
        # 主访问控制仍由会话身份认证 + _authorize_plugin_route 强校验共同完成。
        bridge_project_id: str | None = None
        if "x-wharttest-t2-bridge" in request.headers:
            pid = rt.resolve_plugin_id(plugin_id)
            bridge_claims = await rt.verify_t2_bridge_token_async(
                request.headers.get("x-wharttest-t2-bridge") or "",
                plugin_id=pid,
                method=request.method,
            )
            bridge_project_id = str(bridge_claims.get("projectId") or "")
        body: Any = None
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            raw = await request.body()
            if raw:
                ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
                if ctype == "application/json" or raw.lstrip().startswith((b"{", b"[")):
                    try:
                        body = json.loads(raw)
                    except (ValueError, RecursionError) as exc:
                        raise ServiceError("invalid_json", "无效的 JSON 请求体", http_status=400) from exc
                else:
                    body = raw.decode("utf-8", errors="replace")
        result = await rt.dispatch_plugin_http(
            plugin_id,
            request.method,
            subpath,
            query=dict(request.query_params),
            body=body,
            headers=dict(request.headers),
            project_id=bridge_project_id,
        )
        if isinstance(result, Response):
            return result
        if isinstance(result, dict) and result.get("ok") is not False:
            # A page that starts / resumes / cancels a server-driven AI job only flips the plugin
            # state; the durable loop lives in the control plane (docs/FRONTEND-PLUGIN-CONTRACT.md
            # §8). The hook is a no-op for every other action.
            on_plugin_action(
                rt,
                plugin_id=rt.resolve_plugin_id(plugin_id),
                action=subpath,
                payload=body if isinstance(body, dict) else {},
                result=result,
                tenant_id=rt.core.identity.current_tenant_id or "t-1",
                user_id=rt.core.identity.current_user_id or "u-admin",
                project_id=bridge_project_id or rt.effective_project_id(),
            )
            # A job view also carries the system chat sessions its live run has opened, so the
            # page can bring the AI conversation up on the turn that is running (no-op otherwise).
            decorate_plugin_ai_job(rt, plugin_id=rt.resolve_plugin_id(plugin_id), result=result)
        return JSONResponse(content=result)

    @router.post("/api/v1/plugins/{plugin_id}/config")
    @router.put("/api/v1/plugins/{plugin_id}/config")
    async def configure_plugin_patch(plugin_id: str, body: PluginConfigPatchRequest) -> dict[str, Any]:
        require_permission("plugin.edit")
        guard_pid = rt.resolve_plugin_id(plugin_id)
        async with rt.plugin_admin_guard(guard_pid), rt.lock:
            pid = rt.resolve_plugin_id(plugin_id)
            if body.disabled is False:
                await rt.ensure_local_package_loaded_async(pid)
            rt.project_patches[(body.project_id, pid)] = Patch(
                id=pid,
                config=dict(body.config),
                disabled=body.disabled,
                layer="project_patch",
            )
            await rt.reload()
        return {"ok": True, "pluginId": pid, "projectId": body.project_id, "config": body.config}

    @router.post("/api/v1/plugins/{plugin_id}/upgrade")
    async def upgrade_plugin(plugin_id: str, body: UpgradeBody | None = None) -> dict[str, Any]:
        require_permission("plugin.install")
        ver = body.version if body else "2.0.0"
        async with rt.lock:
            job = await rt.upgrade_plugin(plugin_id, new_version=ver)
        return job.model_dump(by_alias=True)

    @router.post("/api/v1/plugins/{plugin_id}/uninstall")
    @router.delete("/api/v1/plugins/{plugin_id}")
    async def uninstall_plugin(
        plugin_id: str, body: PluginUninstallRequest | None = None
    ) -> dict[str, Any]:
        require_permission("plugin.delete")
        req = body or PluginUninstallRequest()
        # 卸载与安装 / 回滚 / 启停共享按插件安装锁，锁由 runtime 内部按固定锁序获取。
        return await rt.uninstall_plugin(plugin_id, req)

    @router.get("/api/v1/plugins/{plugin_id}/diagnostics")
    async def plugin_diagnostics(plugin_id: str) -> dict[str, Any]:
        diag = rt.diagnostics(plugin_id)
        return diag.model_dump(by_alias=True)

    @router.get("/api/v1/plugins/{plugin_id}/setup-status")
    async def plugin_setup_status(plugin_id: str) -> dict[str, Any]:
        require_permission("project.view")
        pid = rt.resolve_plugin_id(plugin_id)
        if pid not in rt.registry:
            raise ServiceError("plugin_not_found", f"插件 {pid!r} 不存在", http_status=404)
        if not rt.allowed("plugin.view") and not await rt.is_plugin_visible_in_composition_async(pid):
            raise ServiceError(
                "permission_denied",
                f"无权查看插件 {pid!r} 的准备状态",
                http_status=403,
            )
        return await rt.get_plugin_setup_status_async(pid)

    @router.post("/api/v1/plugins/{plugin_id}/setup-retry")
    async def retry_plugin_setup(plugin_id: str) -> dict[str, Any]:
        require_permission("plugin.edit")
        guard_pid = rt.resolve_plugin_id(plugin_id)
        # WHTEST-904：这里只做鉴权、确认已启用与登记后台任务（受理即返回，不等依赖探测）；
        # 请求路径上不要再加等待——插件页面自己的 RPC 超时很短，进度靠轮询 setup-status。
        async with rt.plugin_admin_guard(guard_pid):
            async with rt.lock:
                pid = rt.resolve_plugin_id(plugin_id)
                entry = next((e for e in (rt.host.entries if rt.host else []) if e.id == pid), None)
                if entry is None or entry.state != "active":
                    raise ServiceError("plugin_not_active", f"插件 {pid!r} 未启用", http_status=400)
            setup_status = await rt.schedule_plugin_setup_async(
                pid,
                actor=rt.core.identity.current_display_name or rt.core.identity.current_user_id or "u-admin",
                force=True,
            )
        return {"ok": True, "pluginId": pid, "setup": setup_status}

    @router.get("/api/v1/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, Any]:
        job = rt.jobs.get(job_id)
        if not job:
            raise ServiceError("job_not_found", f"Job {job_id!r} not found", http_status=404)
        return job.model_dump(by_alias=True)

    # ------------------------------------------------------------------
    # LICENSE-FILE-SPEC.md §9.1: Plugin .lic & Seat APIs
    # ------------------------------------------------------------------
    @router.post("/api/v1/licenses/import")
    async def import_lic(body: LicenseImportBody) -> dict[str, Any]:
        require_permission("license.edit")
        raw_bytes = base64.b64decode(body.licBase64)
        claims = verify_lic_file(raw_bytes, expected_fingerprint=rt.deployment_fingerprint)
        rt.imported_licenses[claims.id] = claims
        rt.default_lic_blob = raw_bytes
        if raw_bytes not in rt.imported_lic_blobs:
            rt.imported_lic_blobs.append(raw_bytes)
        for p_claim in claims.plugins:
            mgr = rt.plugin_license_managers.setdefault(
                p_claim.id,
                PluginSelfLicenseManager(plugin_id=p_claim.id),
            )
            mgr.import_lic(raw_bytes, expected_fingerprint=rt.deployment_fingerprint)
        return {
            "licenseId": claims.id,
            "customer": claims.cust,
            "fingerprint": claims.fingerprint,
            "plugins": [p.model_dump(by_alias=True) for p in claims.plugins],
        }

    @router.get("/api/v1/licenses/{license_id}")
    async def get_license_summary(license_id: str) -> dict[str, Any]:
        claims = rt.imported_licenses.get(license_id)
        if not claims:
            raise ServiceError("license_not_found", f"License {license_id!r} not found", http_status=404)
        return claims.model_dump(by_alias=True)

    @router.get("/api/v1/plugins/{plugin_id}/entitlement")
    async def get_plugin_entitlement(plugin_id: str) -> dict[str, Any]:
        pid = rt.resolve_plugin_id(plugin_id)
        mgr = rt.plugin_license_managers.get(pid)
        if not mgr:
            return {"pluginId": pid, "free": True, "state": "active"}
        return mgr.evaluate_status().to_dict()

    @router.get("/api/v1/plugins/{plugin_id}/seats")
    async def get_plugin_seats(plugin_id: str) -> dict[str, Any]:
        pid = rt.resolve_plugin_id(plugin_id)
        mgr = rt.plugin_license_managers.get(pid)
        if not mgr:
            return {"pluginId": pid, "seats": [], "used": 0, "total": 0}
        st = mgr.evaluate_status()
        return {
            "pluginId": pid,
            "seatMode": st.seat_mode,
            "used": st.seats_used,
            "total": st.seats_total,
            "seats": mgr.list_seats(),
        }

    @router.post("/api/v1/plugins/{plugin_id}/seats/assign")
    async def assign_plugin_seat(plugin_id: str, body: SeatAssignBody) -> dict[str, Any]:
        require_permission("license.edit")
        pid = rt.resolve_plugin_id(plugin_id)
        mgr = rt.plugin_license_managers.get(pid)
        if not mgr:
            raise ServiceError(
                "plugin_no_seat_model", f"Plugin {pid!r} is free/source and does not use seats"
            )
        seat = mgr.assign_seat(body.tenantId, body.userId)
        return seat.model_dump(by_alias=True)

    @router.delete("/api/v1/plugins/{plugin_id}/seats/{user_id}")
    async def release_plugin_seat(
        plugin_id: str, user_id: str, tenant_id: str = "t-1"
    ) -> dict[str, Any]:
        require_permission("license.edit")
        pid = rt.resolve_plugin_id(plugin_id)
        mgr = rt.plugin_license_managers.get(pid)
        if not mgr:
            raise ServiceError("plugin_no_seat_model", f"Plugin {pid!r} does not use seats")
        released = mgr.release_seat(tenant_id, user_id)
        return {"ok": released, "pluginId": pid, "userId": user_id}

    @router.post("/api/v1/plugins/{plugin_id}/seats/reclaim")
    async def reclaim_plugin_seats(
        plugin_id: str, body: SeatReclaimBody | None = None
    ) -> dict[str, Any]:
        require_permission("license.edit")
        pid = rt.resolve_plugin_id(plugin_id)
        mgr = rt.plugin_license_managers.get(pid)
        if not mgr:
            return {"reclaimed": []}
        days = body.inactiveDays if body else 60
        reclaimed = mgr.reclaim_inactive_seats(inactive_days=days)
        return {"pluginId": pid, "reclaimed": reclaimed}

    @router.get("/api/v1/plugins/{plugin_id}/usage")
    async def get_plugin_usage(plugin_id: str) -> dict[str, Any]:
        pid = rt.resolve_plugin_id(plugin_id)
        mgr = rt.plugin_license_managers.get(pid)
        return {"pluginId": pid, "events": mgr.list_usage() if mgr else []}

    return router
