"""UI composition assembly, signed plugin asset URLs, T2 bridge tokens, and host snapshot."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from wharttest_contracts import (
    CompositionProject,
    CompositionResponse,
    CompositionTenant,
    CompositionUser,
    Project,
    ProjectPolicy,
    ServiceError,
)
from wharttest_kernel import Host, Plugin
from wharttest_licensing import LicClaims, PluginSelfLicenseManager
from wharttest_services import (
    CoreServicesContainer,
    PgPluginNavPlacementStore,
    apply_nav_placements_to_composition,
)
from wharttest_services.identity import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

from ..plugin_packages import (
    PLUGIN_ASSET_TOKEN_BUCKET_SECONDS,
    sign_plugin_asset_token,
    sign_t2_bridge_token,
    verify_plugin_asset_token_claims,
)
from ..plugin_packages import (
    verify_t2_bridge_token as _verify_t2_bridge_token_claims,
)
from .common import PACK_LABELS


class RuntimeCompositionTokensMixin:
    """UI composition, signed asset & T2 bridge tokens, and kernel/license snapshot."""

    if TYPE_CHECKING:
        profile_name: str
        deployment_fingerprint: str
        core: CoreServicesContainer
        host: Host | None
        registry: dict[str, Plugin]
        installed_packages: dict[str, dict[str, Any]]
        imported_licenses: dict[str, LicClaims]
        plugin_license_managers: dict[str, PluginSelfLicenseManager]
        plugin_nav_store: PgPluginNavPlacementStore
        events: list[dict[str, Any]]
        _asset_token_secret: bytes
        _asset_secret_fp: str
        _reload_generation: int
        role: str

        def allowed(self, permission: str | None) -> bool: ...
        def resolve_plugin_id(self, plugin_id: str) -> str: ...
        def effective_project_id(self, visible_projects: Sequence[Project] | None = None) -> str: ...
        def _resolve_active_project(
            self, visible_projects: Sequence[Project] | None = None
        ) -> CompositionProject: ...
        def is_core_plugin(self, plugin_id: str) -> bool: ...
        def is_project_scoped_plugin(
            self,
            plugin_id: str,
            *,
            tenant_id: str | None = None,
            overrides: dict[str, dict[str, Any]] | None = None,
        ) -> bool: ...
        def resolve_plugin_placement(
            self,
            plugin_id: str,
            *,
            tenant_id: str | None = None,
            overrides: dict[str, dict[str, Any]] | None = None,
        ) -> dict[str, Any]: ...
        def check_project_plugin_access(
            self,
            plugin_id: str,
            *,
            method: str = "GET",
            project_id: str | None = None,
            nav_overrides: dict[str, dict[str, Any]] | None = None,
        ) -> None: ...
        async def check_project_plugin_access_async(
            self,
            plugin_id: str,
            *,
            method: str = "GET",
            project_id: str | None = None,
        ) -> None: ...
        async def filter_projects_plugin_access(
            self,
            plugin_id: str,
            project_ids: Sequence[str],
            *,
            method: str = "GET",
        ) -> list[str]: ...

    def is_plugin_visible_in_composition(
        self,
        plugin_id: str,
        *,
        comp: CompositionResponse | None = None,
    ) -> bool:
        """Check whether the current principal's composition exposes any contribution from plugin_id."""
        pid = self.resolve_plugin_id(plugin_id)
        effective_comp = comp if comp is not None else self.composition()
        prefix = f"{pid}."
        for slot_list in effective_comp.slots.values():
            for slot in slot_list:
                if slot.id == pid or slot.id.startswith(prefix):
                    return True
                data = slot.data
                if not isinstance(data, dict):
                    continue
                if data.get("pluginId") == pid:
                    return True
                iframe_url = data.get("iframeUrl")
                if isinstance(iframe_url, str) and iframe_url:
                    parsed = self._extract_local_asset_pid_version(iframe_url)
                    if parsed is not None and parsed[0] == pid:
                        return True
                client_obj = data.get("client")
                if isinstance(client_obj, dict):
                    entry = client_obj.get("entry")
                    if isinstance(entry, str) and entry:
                        parsed = self._extract_local_asset_pid_version(entry)
                        if parsed is not None and parsed[0] == pid:
                            return True
        return False

    async def is_plugin_visible_in_composition_async(self, plugin_id: str) -> bool:
        comp = await self.composition_async()
        return self.is_plugin_visible_in_composition(plugin_id, comp=comp)

    def issue_plugin_asset_token(
        self,
        plugin_id: str,
        version: str,
        *,
        project_id: str | None = None,
        user_id: str | None = None,
        tenant_id: str | None = None,
        now: float | None = None,
        exp: int | None = None,
    ) -> str:
        resolved_user = self.core.identity.current_user_id if user_id is None else user_id
        resolved_tenant = self.core.identity.current_tenant_id if tenant_id is None else tenant_id
        resolved_project = self.effective_project_id() if project_id is None else project_id
        return sign_plugin_asset_token(
            self._asset_token_secret,
            plugin_id=plugin_id,
            version=version,
            project_id=resolved_project,
            user_id=resolved_user,
            tenant_id=resolved_tenant,
            now=now,
            exp=exp,
        )

    def _authorize_asset_token_claims(
        self,
        claims: dict[str, Any],
        *,
        plugin_id: str,
        cookie_session_id: str | None = None,
        nav_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        tok_user = str(claims.get("userId") or "")
        tok_tenant = str(claims.get("tenantId") or "")
        tok_project = str(claims.get("projectId") or "").strip()
        if tok_user:
            user = self.core.identity._users.get(tok_user)
            if (
                not isinstance(user, dict)
                or user.get("status") != "active"
                or (tok_tenant and user.get("tenantId") != tok_tenant)
                or self.core.identity._is_user_org_disabled(user)
            ):
                raise ServiceError(
                    "invalid_asset_token",
                    "插件静态资源访问令牌无效或已过期",
                    http_status=401,
                )
            role_perms = self.core.identity._role_permissions_for(str(user.get("role") or ""))
            if "*" not in role_perms and "project.view" not in role_perms:
                raise ServiceError(
                    "permission_denied",
                    f"无权访问插件 {plugin_id!r} 的静态资源",
                    http_status=403,
                )
            if "*" not in role_perms and "plugin.manage" not in role_perms:
                visible = False
                if self.host is not None:
                    for item in self.host.contributions:
                        if item.plugin_id != plugin_id:
                            continue
                        if item.permission is None or item.permission in role_perms:
                            visible = True
                            break
                if not visible:
                    raise ServiceError(
                        "permission_denied",
                        f"无权访问插件 {plugin_id!r} 的静态资源",
                        http_status=403,
                    )
            if cookie_session_id:
                # 浏览器携带会话 Cookie 时强制核对令牌主体与租户一致，阻断复制签名静态资源 URL 跨账号重放。
                try:
                    sess_ctx = self.core.identity.resolve_cookie_session(cookie_session_id)
                except ServiceError:
                    sess_ctx = None
                if sess_ctx is not None and (
                    sess_ctx.user_id != tok_user or (tok_tenant and sess_ctx.tenant_id != tok_tenant)
                ):
                    raise ServiceError(
                        "permission_denied",
                        "无权使用其他用户的插件静态资源访问令牌",
                        http_status=403,
                    )
            effective_tenant = tok_tenant or self.core.identity.current_tenant_id
            # 临时绑定令牌对应的请求身份上下文校验项目可见性，finally 无条件复位，严禁泄漏到外部请求。
            temp_ctx = RequestIdentityContext(
                user_id=tok_user,
                tenant_id=effective_tenant,
                role=str(user.get("role") or ""),
                display_name=str(user.get("displayName") or ""),
                email=str(user.get("email") or ""),
                org_id=str(user.get("orgId") or ""),
            )
            ctx_tok = bind_request_context(temp_ctx)
            try:
                visible_ids = {
                    p.id for p in self.core.identity.list_projects(tenant_id=effective_tenant)
                }
            finally:
                reset_request_context(ctx_tok)
            if (tok_project and tok_project not in visible_ids) or (not tok_project and visible_ids):
                raise ServiceError(
                    "invalid_asset_token",
                    "插件静态资源访问令牌项目上下文无效或已切换",
                    http_status=403,
                )
            self.check_project_plugin_access(
                plugin_id,
                method="GET",
                project_id=tok_project,
                nav_overrides=nav_overrides,
            )
        elif tok_project:
            self.check_project_plugin_access(
                plugin_id,
                method="GET",
                project_id=tok_project,
                nav_overrides=nav_overrides,
            )
        return claims

    def verify_plugin_asset_token(
        self,
        token: str,
        *,
        plugin_id: str,
        version: str,
        now: float | None = None,
        cookie_session_id: str | None = None,
        nav_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> str:
        claims = verify_plugin_asset_token_claims(
            self._asset_token_secret,
            token,
            plugin_id=plugin_id,
            version=version,
            now=now,
        )
        self._authorize_asset_token_claims(
            claims,
            plugin_id=plugin_id,
            cookie_session_id=cookie_session_id,
            nav_overrides=nav_overrides,
        )
        return str(claims["projectId"])

    async def verify_plugin_asset_token_async(
        self,
        token: str,
        *,
        plugin_id: str,
        version: str,
        now: float | None = None,
        cookie_session_id: str | None = None,
    ) -> str:
        claims = verify_plugin_asset_token_claims(
            self._asset_token_secret,
            token,
            plugin_id=plugin_id,
            version=version,
            now=now,
        )
        tok_tenant = str(claims.get("tenantId") or self.core.identity.current_tenant_id or "t-1")
        overrides = (
            None
            if self.is_core_plugin(plugin_id)
            else await self.plugin_nav_store.list_for_tenant_async(tok_tenant)
        )
        self._authorize_asset_token_claims(
            claims,
            plugin_id=plugin_id,
            cookie_session_id=cookie_session_id,
            nav_overrides=overrides,
        )
        return str(claims["projectId"])

    def _parse_plugin_asset_request_path(self, req_path: str) -> tuple[str, str, str]:
        prefix = "/api/v1/plugin-assets/s/"
        if not req_path.startswith(prefix):
            raise ServiceError(
                "invalid_asset_token",
                "插件静态资源访问令牌无效或已过期",
                http_status=401,
            )
        suffix = req_path[len(prefix) :]
        parts = suffix.split("/", 3)
        if len(parts) != 4 or any(not part for part in parts):
            raise ServiceError(
                "invalid_asset_token",
                "插件静态资源访问令牌无效或已过期",
                http_status=401,
            )
        token, raw_pid, version, _asset_path = parts
        try:
            pid = self.resolve_plugin_id(raw_pid)
        except ServiceError:
            pid = raw_pid
        return token, pid, version

    def verify_plugin_asset_request_path(
        self,
        req_path: str,
        *,
        cookie_session_id: str | None = None,
    ) -> str:
        """Verify `/api/v1/plugin-assets/s/{token}/{plugin_id}/{version}/{asset_path}` path tokens."""
        token, pid, version = self._parse_plugin_asset_request_path(req_path)
        return self.verify_plugin_asset_token(
            token,
            plugin_id=pid,
            version=version,
            cookie_session_id=cookie_session_id,
        )

    async def verify_plugin_asset_request_path_async(
        self,
        req_path: str,
        *,
        cookie_session_id: str | None = None,
    ) -> str:
        token, pid, version = self._parse_plugin_asset_request_path(req_path)
        return await self.verify_plugin_asset_token_async(
            token,
            plugin_id=pid,
            version=version,
            cookie_session_id=cookie_session_id,
        )

    def issue_t2_bridge_token(
        self,
        plugin_id: str,
        version: str,
        *,
        project_id: str | None = None,
        now: float | None = None,
        exp: int | None = None,
    ) -> str:
        resolved_project = project_id if project_id is not None else self.effective_project_id()
        return sign_t2_bridge_token(
            self._asset_token_secret,
            plugin_id=plugin_id,
            version=version,
            user_id=self.core.identity.current_user_id,
            tenant_id=self.core.identity.current_tenant_id,
            project_id=resolved_project,
            now=now,
            exp=exp,
        )

    def verify_t2_bridge_token(
        self,
        token: str,
        *,
        plugin_id: str | None = None,
        method: str = "GET",
        now: float | None = None,
        nav_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        claims = _verify_t2_bridge_token_claims(
            self._asset_token_secret,
            token,
            plugin_id=plugin_id,
            user_id=self.core.identity.current_user_id,
            tenant_id=self.core.identity.current_tenant_id,
            project_id=None,
            now=now,
        )
        tok_project = str(claims.get("projectId") or "")
        visible_ids = {p.id for p in self.core.identity.list_projects()}
        if (tok_project and tok_project not in visible_ids) or (not tok_project and visible_ids):
            raise ServiceError(
                "invalid_t2_bridge_token",
                "T2 插件桥接会话项目上下文无效或已切换",
                http_status=403,
            )
        token_pid = str(claims["pluginId"])
        entry = next((e for e in (self.host.entries if self.host else []) if e.id == token_pid), None)
        if entry is None or entry.state != "active":
            raise ServiceError("plugin_not_active", f"插件 {token_pid!r} 未启用", http_status=404)
        active_ver = str(
            (self.installed_packages.get(token_pid) or {}).get("activeVersion")
            or getattr(getattr(entry, "manifest", None), "version", "")
            or ""
        ).strip()
        if active_ver and str(claims.get("version") or "") != active_ver:
            raise ServiceError(
                "invalid_t2_bridge_token",
                "T2 插件已升级或回滚，桥接会话版本已失效",
                http_status=403,
            )
        self.check_project_plugin_access(
            token_pid,
            method=method,
            project_id=tok_project,
            nav_overrides=nav_overrides,
        )
        return claims

    async def verify_t2_bridge_token_async(
        self,
        token: str,
        *,
        plugin_id: str | None = None,
        method: str = "GET",
        now: float | None = None,
    ) -> dict[str, Any]:
        tenant_id = self.core.identity.current_tenant_id or "t-1"
        overrides = await self.plugin_nav_store.list_for_tenant_async(tenant_id)
        return self.verify_t2_bridge_token(
            token,
            plugin_id=plugin_id,
            method=method,
            now=now,
            nav_overrides=overrides,
        )

    def verify_plugin_trace_bridge_token(self, token: str, *, plugin_id: str) -> dict[str, Any]:
        """Standalone ``?bridge=`` verification for cookieless plugin-trace reads (免下载回放).

        请求来自沙箱插件上下文或用户新开的标签页时可能没有会话 Cookie：令牌本身已由
        composition 签发并绑定 user/tenant/project/plugin（HMAC + 短时效），这里做
        standalone 验签（不与请求级身份比对），并要求 claims 带非空 projectId——trace zip
        的归属校验按令牌主体收口（tenant + project 必须与登记行一致）。任何失败统一
        401（认证失败口径），不泄露文件系统路径与存在性。
        """
        try:
            claims = _verify_t2_bridge_token_claims(
                self._asset_token_secret,
                token,
                plugin_id=plugin_id or None,
                user_id=None,
                tenant_id=None,
                project_id=None,
            )
        except ServiceError as exc:
            raise ServiceError(
                "unauthenticated",
                "回放地址已失效，请回到执行详情重新获取。",
                http_status=401,
            ) from exc
        if not str(claims.get("projectId") or "").strip():
            raise ServiceError(
                "unauthenticated",
                "回放地址已失效，请回到执行详情重新获取。",
                http_status=401,
            )
        return claims

    def _extract_local_asset_pid_version(self, raw_url: str) -> tuple[str, str] | None:
        signed_prefix = "/api/v1/plugin-assets/s/"
        plain_prefix = "/api/v1/plugin-assets/"
        if raw_url.startswith(signed_prefix):
            parts = raw_url[len(signed_prefix) :].split("/", 3)
            if len(parts) != 4 or any(not p for p in parts):
                return None
            _tok, raw_pid, version, _rel = parts
        elif raw_url.startswith(plain_prefix):
            parts = raw_url[len(plain_prefix) :].split("/", 2)
            if len(parts) != 3 or any(not p for p in parts):
                return None
            raw_pid, version, _rel = parts
        else:
            return None
        try:
            pid = self.resolve_plugin_id(raw_pid)
        except ServiceError:
            pid = raw_pid
        return pid, version

    def _rewrite_plugin_asset_url(
        self,
        raw_url: str,
        *,
        project_id: str,
        tokens: dict[tuple[str, str], str],
        exp: int | None = None,
    ) -> str:
        prefix = "/api/v1/plugin-assets/"
        if not raw_url.startswith(prefix) or raw_url.startswith(f"{prefix}s/"):
            return raw_url
        remainder = raw_url[len(prefix) :]
        parts = remainder.split("/", 2)
        if len(parts) != 3 or any(not p for p in parts):
            return raw_url
        raw_pid, version, rel_path = parts
        try:
            pid = self.resolve_plugin_id(raw_pid)
        except ServiceError:
            return raw_url
        key = (pid, version)
        token = tokens.get(key)
        if token is None:
            token = self.issue_plugin_asset_token(pid, version, project_id=project_id, exp=exp)
            tokens[key] = token
        return f"/api/v1/plugin-assets/s/{token}/{pid}/{version}/{rel_path}"

    def _sign_composition_asset_urls(
        self,
        comp: CompositionResponse,
        *,
        project_id: str,
        exp: int | None = None,
    ) -> CompositionResponse:
        token_cache: dict[tuple[str, str], str] = {}
        bridge_cache: dict[tuple[str, str], str] = {}
        for slot_list in comp.slots.values():
            for slot in slot_list:
                if not isinstance(slot.data, dict):
                    continue
                data = dict(slot.data)
                iframe_url = data.get("iframeUrl")
                is_local_iframe_url = (
                    isinstance(iframe_url, str) and iframe_url.startswith("/api/v1/plugin-assets/")
                )
                if isinstance(iframe_url, str) and iframe_url:
                    data["iframeUrl"] = self._rewrite_plugin_asset_url(
                        iframe_url,
                        project_id=project_id,
                        tokens=token_cache,
                        exp=exp,
                    )
                    if not is_local_iframe_url:
                        # 外部 iframe 源绝不下发宿主桥接凭证或接口白名单，防止 T2 桥接令牌外泄。
                        data.pop("bridgeToken", None)
                        if "apiAllowlist" in data:
                            data["apiAllowlist"] = []
                client_obj = data.get("client")
                if isinstance(client_obj, dict):
                    # Shallow copy before rewriting so shared Contribution.data['client'] stays clean
                    cloned_client = dict(client_obj)
                    entry = cloned_client.get("entry")
                    if isinstance(entry, str) and entry:
                        is_local_asset = entry.startswith("/api/v1/plugin-assets/")
                        cloned_client["entry"] = self._rewrite_plugin_asset_url(
                            entry,
                            project_id=project_id,
                            tokens=token_cache,
                            exp=exp,
                        )
                        if cloned_client.get("runtime") == "iframe":
                            if is_local_asset:
                                parsed = self._extract_local_asset_pid_version(entry)
                                if parsed is not None:
                                    b_key = parsed
                                    btok = bridge_cache.get(b_key)
                                    if btok is None:
                                        btok = self.issue_t2_bridge_token(
                                            parsed[0],
                                            parsed[1],
                                            project_id=project_id,
                                            exp=exp,
                                        )
                                        bridge_cache[b_key] = btok
                                    cloned_client["bridgeToken"] = btok
                            else:
                                cloned_client["apiAllowlist"] = []
                                cloned_client.pop("bridgeToken", None)
                    data["client"] = cloned_client
                elif isinstance(iframe_url, str) and iframe_url and is_local_iframe_url:
                    parsed_iframe = self._extract_local_asset_pid_version(iframe_url)
                    if parsed_iframe is not None:
                        btok = bridge_cache.get(parsed_iframe)
                        if btok is None:
                            btok = self.issue_t2_bridge_token(
                                parsed_iframe[0],
                                parsed_iframe[1],
                                project_id=project_id,
                                exp=exp,
                            )
                            bridge_cache[parsed_iframe] = btok
                        data["bridgeToken"] = btok
                slot.data = data
        return comp

    async def composition_async(self, *, project_id: str | None = None) -> CompositionResponse:
        tenant_id = self.core.identity.current_tenant_id or "t-1"
        overrides = await self.plugin_nav_store.list_for_tenant_or_fallback_async(tenant_id)
        # WHTEST-1417：快速刷新会把 composition 并发打满——同一（租户 × 用户 × 项目）的构建
        # 在途时合并成一次（single-flight），后到的请求共享同一个任务结果，不再逐请求重建。
        # 构建挪到工作线程执行（asyncio.to_thread）：同步构建整段占住事件循环正是刷新风暴
        # 把页面钉在加载态的原因；并发的跨键构建再用 _composition_build_lock 串行化——
        # composition 会读写运行时共享状态（get_project 回填 owner / members_count、签名
        # 缓存），必须互斥。shield 保证先行请求断开也不取消共享构建，后续请求照样拿到结果。
        key = (tenant_id, str(self.core.identity.current_user_id or ""), project_id or "")
        lock = getattr(self, "_composition_inflight_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._composition_inflight_lock = lock
        inflight: dict[tuple[str, str, str], asyncio.Task[CompositionResponse]] = getattr(
            self, "_composition_inflight", {}
        )
        # getattr 默认值只在首次调用时生效：必须立刻写回实例属性，否则每次调用都拿到
        # 一个全新的空字典，single-flight 永远合并不了并发请求。
        self._composition_inflight = inflight
        async with lock:
            task = inflight.get(key)
            if task is None or task.done():
                task = asyncio.ensure_future(self._composition_build(project_id, overrides))
                inflight[key] = task
        try:
            return await asyncio.shield(task)
        finally:
            async with lock:
                if inflight.get(key) is task and task.done():
                    inflight.pop(key, None)

    async def _composition_build(
        self, project_id: str | None, overrides: dict[str, dict[str, Any]]
    ) -> CompositionResponse:
        """single-flight 的被合并体：一次 composition 构建。

        构建在线程里执行（不占事件循环），跨键并发用构建锁串行化：composition 会
        回填共享的项目对象并写签名缓存，多线程并发执行没有同步保护。
        """
        build_lock = getattr(self, "_composition_build_lock", None)
        if build_lock is None:
            build_lock = asyncio.Lock()
            self._composition_build_lock = build_lock
        async with build_lock:
            return await asyncio.to_thread(
                self.composition,
                project_id=project_id,
                nav_overrides=overrides,
            )

    def composition(
        self,
        *,
        project_id: str | None = None,
        nav_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> CompositionResponse:
        comp, comp_project_id, exp = self._compose(
            project_id=project_id, nav_overrides=nav_overrides
        )
        return self._sign_composition_asset_urls(comp, project_id=comp_project_id, exp=exp)

    def project_plugin_page_slugs(
        self,
        *,
        project_id: str,
        nav_overrides: dict[str, dict[str, Any]],
    ) -> dict[str, str]:
        """项目层插件页的 URL slug（``/app/projects/:projectId/p/<slug>``）：``{页面贡献项 id: slug}``。

        slug 由菜单位置归一分配（显式 ``slug`` 优先、撞名时加插件名前缀改写），不一定等于清单 ``path``
        的末段，只能从 composition 里取——与 ``composition()`` 同一段投影与归一，调用方（如插件通知
        拼链接）拿到的一定是前端在这个项目里认得的那一个。不给资源地址签名；``nav_overrides`` 由调用方
        先行异步读好传入（HTTP 分发用的那一份），本方法只读内存，可以在事件循环线程上直接调。
        """
        comp, _project_id, _exp = self._compose(project_id=project_id, nav_overrides=nav_overrides)
        return {
            item.id: str(item.data["slug"])
            for item in comp.slots.get("project.page.route", ())
            if isinstance(item.data, dict) and item.data.get("slug")
        }

    def _compose(
        self,
        *,
        project_id: str | None = None,
        nav_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[CompositionResponse, str, int]:
        """``composition()`` 的未签名部分：返回 (composition, 项目 id, 资源令牌过期时间桶)。"""
        if not self.host:
            raise ServiceError("runtime_not_ready", "Kernel host is not initialized", http_status=409)
        tenant_id = self.core.identity.current_tenant_id or "t-1"
        overrides = (
            nav_overrides
            if nav_overrides is not None
            else self.plugin_nav_store.list_for_tenant_or_fallback(tenant_id)
        )
        req_pid = str(project_id or "").strip()
        allow_project_plugins = True
        if req_pid:
            try:
                proj = self.core.identity.get_project(req_pid)
            except ServiceError:
                proj = None
            if proj is not None and proj.status != "archived":
                comp_project = CompositionProject(id=proj.id, name=proj.name)
                policy = self.core.identity.get_project_policy(proj.id)
            else:
                # Requested project is missing / forbidden / archived -> fail closed (no project plugins).
                comp_project = CompositionProject(id="", name="")
                policy = ProjectPolicy()
                allow_project_plugins = False
        else:
            comp_project = self._resolve_active_project()
            policy = self.core.identity.get_project_policy(comp_project.id)
            allow_project_plugins = bool(comp_project.id)

        bucket = int(time.time()) // PLUGIN_ASSET_TOKEN_BUCKET_SECONDS
        exp = (bucket + 2) * PLUGIN_ASSET_TOKEN_BUCKET_SECONDS
        active_ver_sig = ",".join(
            sorted(
                f"{e.id}@{e.manifest.version}"
                for e in self.host.entries
                if e.state == "active" and e.manifest is not None
            )
        )
        ver_digest = hashlib.sha256(active_ver_sig.encode("utf-8")).hexdigest()[:12]
        nav_fp = self.plugin_nav_store.fingerprint(overrides)

        def _plugin_allowed(pid: str) -> bool:
            if self.is_core_plugin(pid):
                return True
            if self.is_project_scoped_plugin(pid, tenant_id=tenant_id, overrides=overrides):
                return allow_project_plugins and policy.plugins.is_plugin_allowed(pid, require_opt_in=True)
            return policy.plugins.is_plugin_allowed(pid, require_opt_in=False)

        # project.overview.manage 的项目内身份授予（负责人 / 成员系统角色「管理员」）只在带项目上下文的
        # composition 里追加（前端进入项目层会按 projectId 重取 composition）；平台层不带项目，不下发。
        ui_caps = list(self.core.identity.ui_capabilities())
        if comp_project.id and "project.overview.manage" not in ui_caps:
            try:
                holds_overview_manage = self.core.identity.holds_project_overview_manage(comp_project.id)
            except Exception:  # noqa: BLE001 - 判定异常按未持有降级，不让 composition 整体失败
                holds_overview_manage = False
            if holds_overview_manage:
                ui_caps.append("project.overview.manage")

        comp = self.host.composition(
            user=CompositionUser(
                id=self.core.identity.current_user_id,
                display_name=self.core.identity.current_display_name,
            ),
            tenant=CompositionTenant(
                id=self.core.identity.current_tenant_id,
                name=self.core.identity.current_tenant_name,
            ),
            project=comp_project,
            allow=self.allowed,
            plugin_allowed=_plugin_allowed,
            ui_capabilities=ui_caps,
            # ETag 绑定项目插件策略指纹、菜单位置指纹、时间桶、reload 代次、进程密钥指纹与活跃插件版本，
            # 避免策略变更、菜单位置修改或升级/回滚/重启命中陈旧 304。
            extra_fingerprint=(
                f"pp={policy.plugins.fingerprint()}:nav={nav_fp}:rp={req_pid}:atb={bucket}:exp={exp}"
                f":gen={self._reload_generation}:sk={self._asset_secret_fp}:v={ver_digest}"
            ),
        )
        owner_lookup = {
            (c.point, c.id): c.plugin_id
            for c in (self.host.contributions if self.host else ())
        }
        comp = apply_nav_placements_to_composition(
            comp,
            resolve_placement=lambda pid: (
                self.resolve_plugin_placement(pid, tenant_id=tenant_id, overrides=overrides),
                overrides.get(pid),
            ),
            is_core_plugin=self.is_core_plugin,
            owner_lookup=owner_lookup,
        )
        return comp, comp_project.id, exp

    def service_allowed(self, service: dict[str, Any]) -> bool:
        owner_id = str(service.get("plugin") or "")
        owner = self.registry.get(owner_id)
        if not owner:
            return True
        required = owner.manifest.permissions
        if required and not any(self.allowed(p) for p in required):
            return False
        if not self.is_core_plugin(owner_id):
            comp_project = self._resolve_active_project()
            policy = self.core.identity.get_project_policy(comp_project.id)
            return policy.plugins.is_plugin_allowed(
                owner_id,
                require_opt_in=self.is_project_scoped_plugin(owner_id),
            )
        return True

    def snapshot(self) -> dict[str, Any]:
        if not self.host:
            return {"entries": [], "services": [], "contributions": [], "events": self.events, "totals": {}}
        data = self.host.snapshot(self.allowed)
        data["services"] = [s for s in data.get("services", []) if self.service_allowed(s)]

        for entry in data["entries"]:
            mgr = self.plugin_license_managers.get(entry["id"])
            if mgr:
                try:
                    st = mgr.evaluate_status()
                    entry["licensed"] = st.state in ("active", "grace")
                    entry["licenseState"] = st.state
                except Exception:  # noqa: BLE001 - 单个商业插件授权自检异常按未授权降级，不中断运行时快照
                    entry["licensed"] = False
                    entry["licenseState"] = "unlicensed"
            else:
                entry["licensed"] = entry["state"] != "failed"
                entry["licenseState"] = "free"

        totals = {
            "active": sum(1 for e in data["entries"] if e["state"] == "active"),
            "disabled": sum(1 for e in data["entries"] if e["state"] == "disabled"),
            "denied": sum(1 for e in data["entries"] if e["state"] == "denied"),
            "pending": sum(1 for e in data["entries"] if e["state"] == "pending"),
            "failed": sum(1 for e in data["entries"] if e["state"] == "failed"),
            "services": len(data["services"]),
            "contributions": len(data["contributions"]),
        }

        lic_claims = next(iter(self.imported_licenses.values()), None)
        entitlements_summary: dict[str, Any] = {}
        for pid, mgr in self.plugin_license_managers.items():
            try:
                st = mgr.evaluate_status()
                entitlements_summary[st.sku] = {
                    "pluginId": pid,
                    "licensed": st.state in ("active", "grace"),
                    "state": st.state,
                    "seats": f"{st.seats_used}/{st.seats_total}",
                    "reason": st.reason,
                }
            except Exception as exc:  # noqa: BLE001 - 单个插件授权摘要求值失败仅记入该条目 reason，不阻断整体快照
                entitlements_summary[pid] = {"pluginId": pid, "licensed": False, "reason": str(exc)}

        return {
            **data,
            "profile": self.profile_name,
            "profiles": [{"id": k, "label": v} for k, v in PACK_LABELS.items()],
            "principal": {
                "userId": self.core.identity.current_user_id,
                "tenantId": self.core.identity.current_tenant_id,
                "role": self.role,
                "label": self.core.identity.role_label(self.role),
                "permissions": sorted(self.core.identity.permissions_set()),
                "canManage": self.allowed("plugin.manage"),
            },
            "roles": [{"id": r.id, "label": r.name} for r in self.core.identity._roles.values()],
            "license": {
                "mode": "plugin-self-check (.lic CMS/DER + CBOR)",
                "platformLicense": "WHartTest Open Source License (Apache-2.0 + Additional Terms)",
                "licenseId": lic_claims.id if lic_claims else "NONE",
                "customer": lic_claims.cust if lic_claims else "-",
                "fingerprint": self.deployment_fingerprint,
                "entitlements": entitlements_summary,
            },
            "events": self.events[-40:],
            "totals": totals,
        }
