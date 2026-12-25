"""Project scope/nav placement resolution, project policy options, and dashboard overview aggregation."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

from wharttest_contracts import (
    CompositionProject,
    PluginManifest,
    Project,
    ServiceError,
)
from wharttest_kernel import Plugin
from wharttest_services import (
    CoreServicesContainer,
    NodeGatewayService,
    PgPluginNavPlacementStore,
    derive_manifest_nav_placement,
)


class RuntimeOverviewPolicyMixin:
    """Plugin scope & placement resolution, project policy options, and dashboard overview."""

    if TYPE_CHECKING:
        core: CoreServicesContainer
        registry: dict[str, Plugin]
        builtin_plugin_ids: set[str]
        plugin_nav_store: PgPluginNavPlacementStore
        node_gateway: NodeGatewayService

        def allowed(self, permission: str | None) -> bool: ...
        def resolve_plugin_id(self, plugin_id: str) -> str: ...
        def _manifest_view(self, plugin_id: str) -> PluginManifest | None: ...
        def list_market_plugins(
            self,
            *,
            view: str = "market",
            kind: str = "all",
            keyword: str | None = None,
            compat_only: bool = False,
            sort_by: str = "recommend",
            nav_overrides: dict[str, dict[str, Any]] | None = None,
        ) -> dict[str, Any]: ...
        def is_plugin_visible_in_composition(
            self,
            plugin_id: str,
            *,
            comp: Any | None = None,
        ) -> bool: ...
        def composition(
            self,
            *,
            project_id: str | None = None,
            nav_overrides: dict[str, dict[str, Any]] | None = None,
        ) -> Any: ...

    def is_core_plugin(self, plugin_id: str) -> bool:
        if plugin_id in getattr(self, "builtin_plugin_ids", ()):
            return True
        plugin = self.registry.get(plugin_id)
        return bool(plugin is not None and plugin.manifest.kind == "core")

    def _resolve_active_project(
        self, visible_projects: Sequence[Project] | None = None
    ) -> CompositionProject:
        cur_pid = self.core.identity.current_project_id
        # ``visible_projects``：调用方手里已有当前用户的可见项目列表（``list_projects()`` 的结果）时传进来复用，
        # 不必为一个 id 把整份列表重新装配一遍。
        if visible_projects is None:
            visible_projects = self.core.identity.list_projects()
        visible_by_id = {p.id: p for p in visible_projects}
        if cur_pid and cur_pid in visible_by_id:
            proj = visible_by_id[cur_pid]
            return CompositionProject(id=proj.id, name=proj.name)
        if visible_projects:
            first_proj = visible_projects[0]
            return CompositionProject(id=first_proj.id, name=first_proj.name)
        return CompositionProject(id="", name="未创建项目")

    def effective_project_id(self, visible_projects: Sequence[Project] | None = None) -> str:
        return self._resolve_active_project(visible_projects).id

    def default_plugin_placement(self, plugin_id: str) -> dict[str, Any]:
        pid = self.resolve_plugin_id(plugin_id)
        plugin_obj = self.registry.get(pid)
        manifest = plugin_obj.manifest if plugin_obj is not None else None
        if manifest is None:
            try:
                manifest = self._manifest_view(pid)
            except ServiceError:
                manifest = None
        return derive_manifest_nav_placement(manifest)

    @staticmethod
    def merge_plugin_placement(
        default_place: dict[str, Any],
        override: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if not override:
            return dict(default_place)
        return {
            "scope": str(override.get("scope") or default_place.get("scope") or "platform"),
            "mode": str(override.get("mode") or default_place.get("mode") or "group"),
            "groupKey": str(override.get("groupKey") or ""),
            "label": str(override.get("label") or default_place.get("label") or ""),
            "icon": str(override.get("icon") or default_place.get("icon") or ""),
            "order": (
                override["order"]
                if override.get("order") is not None
                else default_place.get("order")
            ),
        }

    def resolve_plugin_placement(
        self,
        plugin_id: str,
        *,
        tenant_id: str | None = None,
        overrides: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        pid = self.resolve_plugin_id(plugin_id)
        default_place = self.default_plugin_placement(pid)
        if overrides is not None:
            override = overrides.get(pid)
        else:
            tid = tenant_id or self.core.identity.current_tenant_id or "t-1"
            override = self.plugin_nav_store.get(tid, pid)
        return self.merge_plugin_placement(default_place, override)

    def is_project_scoped_plugin(
        self,
        plugin_id: str,
        *,
        tenant_id: str | None = None,
        overrides: dict[str, dict[str, Any]] | None = None,
    ) -> bool:
        pid = self.resolve_plugin_id(plugin_id)
        if not pid or self.is_core_plugin(pid):
            return False
        eff = self.resolve_plugin_placement(pid, tenant_id=tenant_id, overrides=overrides)
        return eff.get("scope") == "project"

    def project_scoped_plugin_ids(self, tenant_id: str | None = None) -> set[str]:
        tid = tenant_id or self.core.identity.current_tenant_id or "t-1"
        overrides = self.plugin_nav_store.list_for_tenant_authoritative(tid)
        result: set[str] = set()
        for pid in list(self.registry.keys()):
            if self.is_project_scoped_plugin(pid, tenant_id=tid, overrides=overrides):
                result.add(pid)
        return result

    def check_project_plugin_access(
        self,
        plugin_id: str,
        *,
        method: str = "GET",
        project_id: str | None = None,
        nav_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        # L1 core 服务插件全局放行；项目级插件（scope=project）强制显式勾选授权（fail-closed），
        # readonly 授权仅放行幂等读方法（GET / HEAD / OPTIONS）。
        if self.is_core_plugin(plugin_id):
            return
        effective_pid = (
            project_id.strip()
            if isinstance(project_id, str) and project_id.strip()
            else self.effective_project_id()
        )
        tid = self.core.identity.current_tenant_id or "t-1"
        require_opt_in = self.is_project_scoped_plugin(
            plugin_id,
            tenant_id=tid,
            overrides=nav_overrides,
        )
        policy = self.core.identity.get_project_policy(effective_pid)
        access = policy.plugins.plugin_access(plugin_id, require_opt_in=require_opt_in)
        if access == "deny":
            raise ServiceError(
                "plugin_denied_by_project",
                f"插件 {plugin_id!r} 未在当前项目中授权使用",
                http_status=403,
            )
        if access == "readonly" and method.upper() not in ("GET", "HEAD", "OPTIONS"):
            raise ServiceError(
                "plugin_readonly_in_project",
                f"插件 {plugin_id!r} 在当前项目中仅允许只读访问",
                http_status=403,
            )

    async def check_project_plugin_access_async(
        self,
        plugin_id: str,
        *,
        method: str = "GET",
        project_id: str | None = None,
    ) -> None:
        if self.is_core_plugin(plugin_id):
            return
        tid = self.core.identity.current_tenant_id or "t-1"
        overrides = await self.plugin_nav_store.list_for_tenant_async(tid)
        self.check_project_plugin_access(
            plugin_id,
            method=method,
            project_id=project_id,
            nav_overrides=overrides,
        )

    async def filter_projects_plugin_access(
        self,
        plugin_id: str,
        project_ids: Sequence[str],
        *,
        method: str = "GET",
    ) -> list[str]:
        """The projects a multi-project plugin call may cover.

        Same decision per project as ``check_project_plugin_access`` (one nav read for the whole
        batch). A project the plugin is not authorized for is dropped instead of failing the batch,
        so the caller can still use the plugin for the rest. A blank id is dropped too: it must not
        fall through to the effective project the way the single-project check treats it.
        """
        tid = self.core.identity.current_tenant_id or "t-1"
        overrides = await self.plugin_nav_store.list_for_tenant_async(tid)
        allowed: list[str] = []
        for raw_id in project_ids:
            project_id = str(raw_id or "").strip()
            if not project_id:
                continue
            try:
                self.check_project_plugin_access(
                    plugin_id, method=method, project_id=project_id, nav_overrides=overrides
                )
            except ServiceError:
                continue
            allowed.append(project_id)
        return allowed

    def list_project_policy_options(
        self,
        *,
        nodes: list[dict[str, Any]] | None = None,
        nav_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        can_manage_members = self.allowed("project.member.manage")
        can_manage_policy = self.allowed("project.policy.manage")
        users = self.core.identity.list_project_member_candidates() if can_manage_members else []
        if not can_manage_policy:
            return {
                "users": users,
                "models": [],
                "mcpServers": [],
                "platformTools": [],
                "skills": [],
                "plugins": [],
                "nodes": [],
            }
        # 策略选项在请求上下文里计算：Skill / MCP 候选只列当前用户可见的（公共 + 本人私有）。
        viewer_user_id = str(self.core.identity.current_user_id or "").strip()
        models = [
            {
                "id": str(m.get("id") or ""),
                "name": str(m.get("name") or ""),
                "provider": str(m.get("provider") or ""),
                "modelId": str(m.get("modelId") or ""),
                "modelType": str(m.get("modelType") or "chat"),
                "enabled": bool(m.get("enabled", True)),
                "isDefault": bool(m.get("isDefault", False)),
                # WHTEST-1321/1322: 服务商身份随条目下发——项目编辑页的指定模型树与默认对话模型
                # 两级选择都按「服务商（providerId 优先）」分组，与模型配置页同一口径。
                "providerId": str(m.get("providerId") or ""),
                "providerName": str(m.get("providerName") or ""),
            }
            for m in self.core.ai_gateway.list_models().get("items", [])
            if str(m.get("id") or "").strip()
        ]
        mcp_servers = [
            {
                "id": str(srv.get("id") or ""),
                "name": str(srv.get("name") or srv.get("id") or ""),
                "transport": str(srv.get("transport") or "HTTP"),
                "status": str(srv.get("status") or ""),
                "enabled": bool(srv.get("enabled", False)),
                "tools": [
                    {
                        "name": str(tool.get("name") or ""),
                        "description": str(tool.get("description") or ""),
                    }
                    for tool in (srv.get("tools") or [])
                    if isinstance(tool, dict) and str(tool.get("name") or "").strip()
                ],
            }
            for srv in self.core.ai_gateway.list_external_mcp(user_id=viewer_user_id).get(
                "items", []
            )
            if str(srv.get("id") or "").strip()
        ]
        platform_tools: list[dict[str, Any]] = []
        seen_tools: set[str] = set()
        for raw_tool in self.core.ai_gateway.platform_tools():
            if not isinstance(raw_tool, dict):
                continue
            tname = str(raw_tool.get("name") or "").strip()
            if not tname or tname in seen_tools:
                continue
            seen_tools.add(tname)
            platform_tools.append(
                {
                    "name": tname,
                    "description": str(raw_tool.get("description") or ""),
                    "mode": str(raw_tool.get("mode") or "读"),
                    "exposed": bool(raw_tool.get("exposed", True)),
                }
            )
        try:
            from wharttest_ai import list_builtin_tool_metadata

            for raw_builtin in list_builtin_tool_metadata(project_mcp_only=True):
                if not isinstance(raw_builtin, dict):
                    continue
                tname = str(raw_builtin.get("name") or "").strip()
                if not tname or tname in seen_tools:
                    continue
                seen_tools.add(tname)
                platform_tools.append(
                    {
                        "name": tname,
                        "description": str(raw_builtin.get("description") or ""),
                        "mode": str(raw_builtin.get("mode") or "读"),
                        "exposed": True,
                    }
                )
        except Exception:  # noqa: BLE001 - AI 内置工具元数据可选枚举异常时降级跳过，不阻断项目策略选项接口
            pass

        skills = [
            {
                "id": str(skill.get("id") or ""),
                "name": str(skill.get("name") or skill.get("id") or ""),
                "category": str(skill.get("category") or "other"),
                "categoryLabel": str(skill.get("categoryLabel") or ""),
                "version": str(skill.get("version") or "1.0.0"),
                "description": str(skill.get("description") or ""),
                "enabled": bool(skill.get("enabled", True)),
            }
            for skill in self.core.ai_gateway.list_skills(user_id=viewer_user_id).get("items", [])
            if str(skill.get("id") or "").strip()
        ]
        tenant_id = self.core.identity.current_tenant_id or "t-1"
        overrides = (
            nav_overrides
            if nav_overrides is not None
            else self.plugin_nav_store.list_for_tenant_or_fallback(tenant_id)
        )
        plugins = []
        for item in self.list_market_plugins(view="installed", nav_overrides=overrides).get("items", []):
            pid = str(item.get("pluginId") or "").strip()
            if not pid or self.is_core_plugin(pid):
                continue
            # WHTEST-1477: 已停用的插件不在项目管理里展示（项目插件授权只面向可启用的插件）。
            if not bool(item.get("enabled", False)):
                continue
            placement = self.resolve_plugin_placement(pid, tenant_id=tenant_id, overrides=overrides)
            plugins.append(
            {
                "id": pid,
                "name": str(item.get("name") or pid),
                # 英文名 / 描述随条目下发：英文界面由前端按语言取（WHTEST-2580）。
                "nameEn": str(item.get("nameEn") or ""),
                "version": str(item.get("version") or ""),
                "kind": str(item.get("kind") or "functional"),
                "trust": str(item.get("trust") or ""),
                "enabled": bool(item.get("enabled", False)),
                "description": str(item.get("desc") or ""),
                "descriptionEn": str(item.get("descEn") or ""),
                "entry": str(item.get("entry") or ""),
                "scope": str(placement.get("scope") or "platform"),
                "placement": placement,
            }
            )
        raw_nodes = (
            nodes
            if nodes not in (None,)
            else self.node_gateway.list_nodes(tenant_id=self.core.identity.current_tenant_id)
        )
        node_options = [
            {
                "id": str(item.get("nodeId") or ""),
                "name": str(item.get("name") or item.get("nodeId") or ""),
                "osName": str(item.get("osName") or "posix"),
                "distro": str(item.get("distro") or ""),
                "arch": str(item.get("arch") or ""),
                "status": str(item.get("status") or "offline"),
                "readOnly": bool(item.get("readOnly", False)),
            }
            for item in (raw_nodes or [])
            if str(item.get("nodeId") or "").strip()
        ]
        return {
            "users": users,
            "models": models,
            "mcpServers": mcp_servers,
            "platformTools": platform_tools,
            "skills": skills,
            "plugins": plugins,
            "nodes": node_options,
        }

    def get_projects_overview(
        self,
        *,
        operational: dict[str, Any] | None = None,
        nav_overrides: dict[str, dict[str, Any]] | None = None,
        tz_offset_minutes: int | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> dict[str, Any]:
        """聚合项目管理页与平台仪表盘的真实平台运行统计（按角色、租户、项目策略与日期范围收口）。"""
        from wharttest_ai import (
            get_platform_tool_owner,
            is_platform_tool_allowed_by_policy,
            list_builtin_tool_metadata,
        )
        from wharttest_ai.mcp_bridge import resolve_mcp_server_policy
        from wharttest_services.chat import CoreChatService
        from wharttest_services.chat.common import session_updated_dt

        from ..dashboard_metrics import (
            collect_operational_overview_sync,
            resolve_date_range_bounds,
        )

        date_bounds = resolve_date_range_bounds(start_date, end_date, tz_offset_minutes)

        def _session_in_date_range(sess: dict[str, Any]) -> bool:
            if date_bounds is None:
                return True
            # 与侧栏 refresh_session_time_label 同一回退链（updatedAtTs → updatedAtIso →
            # 最后一条消息 timestamp），仅有消息时间戳的旧会话不被区间过滤丢弃（WHTEST-768）。
            parsed = session_updated_dt(sess)
            if parsed is None:
                return False
            return date_bounds[0] <= parsed.astimezone(UTC) <= date_bounds[1]

        owner_uid = self.core.identity.current_user_id
        tenant_id = self.core.identity.current_tenant_id
        eff_tid = tenant_id or "t-1"
        overrides = (
            nav_overrides
            if nav_overrides is not None
            else self.plugin_nav_store.list_for_tenant_or_fallback(eff_tid)
        )
        is_admin = "*" in self.core.identity.permissions_set()
        can_manage_models = is_admin or self.allowed("ai.model.manage")
        can_manage_mcp = is_admin or self.allowed("ai.mcp.manage") or self.allowed("plugin.manage")
        can_manage_skills = is_admin or self.allowed("ai.skill.manage") or self.allowed("plugin.manage")
        can_manage_plugins = is_admin or self.allowed("plugin.manage")
        can_view_org = is_admin or any(
            self.allowed(p)
            for p in ("user.manage", "org.manage", "role.manage", "user.view", "org.view", "role.view")
        )
        can_view_global_ai = (
            is_admin
            or self.allowed("dashboard.token")
            or self.allowed("dashboard.audit")
            or self.allowed("ai.model.manage")
        )

        proj_summary = self.core.identity.projects_summary()
        current_project_id = self.effective_project_id()
        active_policy = self.core.identity.get_project_policy(current_project_id)
        active_policy_dict = active_policy.model_dump(by_alias=True)
        mcp_policy_dict = active_policy_dict.get("mcp") if isinstance(active_policy_dict, dict) else None
        visible_projects = self.core.identity.list_projects()
        current_project_name = next(
            (p.name for p in visible_projects if p.id == current_project_id),
            "",
        )
        projects = {
            "total": int(proj_summary.get("totalProjects", 0) or 0),
            "active": int(proj_summary.get("activeProjects", 0) or 0),
            "archived": int(proj_summary.get("archivedProjects", 0) or 0),
            "currentName": current_project_name,
        }
        recent_projects = [
            {
                "id": p.id,
                "name": p.name,
                "status": p.status,
                "membersCount": p.members_count,
                "updatedAt": p.updated_at,
                "isCurrent": p.id == current_project_id,
            }
            for p in visible_projects[:5]
        ]

        allowed_skill_ids = (
            set(active_policy.skills.allowed_skill_ids)
            if active_policy.skills.mode == "custom"
            else None
        )
        skill_records: dict[str, dict[str, Any]] = {}
        skills_enabled = 0
        # 概览按请求者可见集合统计（owner_uid 即当前登录用户）；他人私有 Skill / MCP 不计入任何卡片。
        for skill in self.core.ai_gateway.list_skills(user_id=owner_uid).get("items", []):
            if not isinstance(skill, dict):
                continue
            sid = str(skill.get("id") or "").strip()
            if not sid:
                continue
            if not can_manage_skills and allowed_skill_ids is not None and sid not in allowed_skill_ids:
                continue
            if sid not in skill_records:
                skill_records[sid] = skill
                if bool(skill.get("enabled", True)):
                    skills_enabled += 1

        ops = (
            operational
            if operational is not None
            else collect_operational_overview_sync(
                self,
                tz_offset_minutes=tz_offset_minutes,
                start_date=start_date,
                end_date=end_date,
            )
        )
        nodes_ops = ops.get("nodes") if isinstance(ops, dict) else None
        has_visible_nodes = bool(
            isinstance(nodes_ops, dict) and int(nodes_ops.get("total") or 0) > 0
        )
        can_use_nodes = (
            is_admin or self.allowed("node.manage") or self.allowed("node.exec")
        ) and has_visible_nodes
        has_enabled_skills = skills_enabled > 0

        def _plugin_tool_allowed(tool_name: str, tool_mode: str) -> bool:
            if can_manage_mcp:
                return True
            if not is_platform_tool_allowed_by_policy(tool_name, mcp_policy_dict):
                return False
            tool_owner = get_platform_tool_owner(tool_name)
            if tool_owner and not self.is_core_plugin(tool_owner):
                access = active_policy.plugins.plugin_access(
                    tool_owner,
                    require_opt_in=self.is_project_scoped_plugin(
                        tool_owner,
                        tenant_id=eff_tid,
                        overrides=overrides,
                    ),
                )
                if access == "deny":
                    return False
                if access == "readonly" and tool_mode == "写":
                    return False
            return True

        builtin_names: set[str] = set()
        try:
            for raw_builtin in list_builtin_tool_metadata():
                if not isinstance(raw_builtin, dict):
                    continue
                tname = str(raw_builtin.get("name") or "").strip()
                tmode = str(raw_builtin.get("mode") or "读")
                bscope = str(raw_builtin.get("scope") or "quickchat")
                if not tname:
                    continue
                if bscope == "plugin_builder":
                    if can_manage_plugins:
                        builtin_names.add(tname)
                elif bscope == "node":
                    if can_use_nodes:
                        builtin_names.add(tname)
                elif bscope == "skill":
                    if tname == "wharttest__skill_sync_to_node":
                        if has_enabled_skills and can_use_nodes and _plugin_tool_allowed(tname, tmode):
                            builtin_names.add(tname)
                    elif has_enabled_skills and _plugin_tool_allowed(tname, tmode):
                        builtin_names.add(tname)
                elif _plugin_tool_allowed(tname, tmode):
                    builtin_names.add(tname)
        except Exception:  # noqa: BLE001 - 内置工具目录读取异常时降级跳过内置计数，不阻断平台概览聚合
            pass

        platform_mcp_keys: set[str] = set()
        for raw_tool in self.core.ai_gateway.platform_tools():
            if not isinstance(raw_tool, dict):
                continue
            tname = str(raw_tool.get("name") or "").strip()
            tmode = str(raw_tool.get("mode") or "读")
            if tname and tname not in builtin_names and _plugin_tool_allowed(tname, tmode):
                platform_mcp_keys.add(tname)

        ext_mcp_resp = self.core.ai_gateway.list_external_mcp(user_id=owner_uid)
        raw_external_servers = [
            srv
            for srv in ext_mcp_resp.get("items", [])
            if isinstance(srv, dict) and str(srv.get("id") or "").strip()
        ]
        external_servers: list[dict[str, Any]] = []
        external_mcp_keys: set[str] = set()
        external_mcp_labels: dict[str, str] = {}
        mcp_servers_connected = 0
        for srv in raw_external_servers:
            srv_id = str(srv.get("id") or "").strip()
            allowed_srv, allowed_tool_names = resolve_mcp_server_policy(
                srv_id, None if can_manage_mcp else mcp_policy_dict
            )
            if not allowed_srv:
                continue
            external_servers.append(srv)
            if bool(srv.get("enabled", False)) and str(srv.get("status") or "") == "已连接":
                mcp_servers_connected += 1
            for tool in srv.get("tools") or []:
                if not isinstance(tool, dict):
                    continue
                tool_name = str(tool.get("name") or "").strip()
                if not tool_name:
                    continue
                if allowed_tool_names is not None and tool_name not in allowed_tool_names:
                    continue
                ext_key = f"{srv_id}:{tool_name}"
                external_mcp_keys.add(ext_key)
                external_mcp_labels[ext_key] = tool_name

        mcp_avg_latency = (
            ext_mcp_resp.get("summary", {}).get("avgLatencyMs")
            if isinstance(ext_mcp_resp.get("summary"), dict) and (can_manage_mcp or external_servers)
            else None
        )

        tools = {
            "total": len(builtin_names) + len(platform_mcp_keys) + len(external_mcp_keys) + len(skill_records),
            "builtin": len(builtin_names),
            "platformMcp": len(platform_mcp_keys),
            "externalMcp": len(external_mcp_keys),
            "skills": len(skill_records),
            "skillsEnabled": skills_enabled,
            "mcpServers": len(external_servers),
            "mcpServersConnected": mcp_servers_connected,
            "mcpAvgLatencyMs": mcp_avg_latency if isinstance(mcp_avg_latency, int) else None,
        }

        cached_comp: Any | None = None
        installed_plugins: list[dict[str, Any]] = []
        for item in self.list_market_plugins(view="installed", nav_overrides=overrides).get("items", []):
            if not isinstance(item, dict):
                continue
            pid_val = str(item.get("pluginId") or "").strip()
            if not pid_val or self.is_core_plugin(pid_val):
                continue
            if can_manage_plugins:
                installed_plugins.append(item)
                continue
            if not active_policy.plugins.is_plugin_allowed(
                pid_val,
                require_opt_in=self.is_project_scoped_plugin(
                    pid_val,
                    tenant_id=eff_tid,
                    overrides=overrides,
                ),
            ):
                continue
            if bool(item.get("enabled", False)):
                if cached_comp is None:
                    cached_comp = self.composition(nav_overrides=overrides)
                if not self.is_plugin_visible_in_composition(pid_val, comp=cached_comp):
                    continue
            installed_plugins.append(item)
        plugins_enabled = sum(1 for item in installed_plugins if bool(item.get("enabled", False)))
        plugins = {
            "installed": len(installed_plugins),
            "enabled": plugins_enabled,
            "disabled": max(0, len(installed_plugins) - plugins_enabled),
        }

        rules_snapshot = self.core.ai_gateway.get_tool_approval_rules()
        raw_call_counts = rules_snapshot.get("callCountMap")
        call_count_map = raw_call_counts if isinstance(raw_call_counts, dict) else {}

        def _non_neg_count(raw: Any) -> int:
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
            return 0

        sessions = [
            s
            for s in (getattr(self.core.chat, "_sessions", None) or [])
            if isinstance(s, dict)
            and self.core.chat._session_visible(
                s,
                owner_user_id=owner_uid,
                tenant_id=tenant_id,
                is_admin=is_admin,
            )
            and _session_in_date_range(s)
        ]
        session_tool_calls = sum(
            _non_neg_count((s.get("stats") or {}).get("toolCalls"))
            for s in sessions
            if isinstance(s.get("stats"), dict)
        )

        def _is_real_telemetry_session(s: dict[str, Any]) -> bool:
            msgs = s.get("messages")
            if isinstance(msgs, list) and any(
                isinstance(m, dict) and m.get("realLlm") is True for m in msgs
            ):
                return True
            return bool(s.get("ownerUserId") and not str(s.get("id") or "").startswith("sess-00"))

        tenant_sessions = [
            s
            for s in (getattr(self.core.chat, "_sessions", None) or [])
            if isinstance(s, dict) and (not tenant_id or s.get("tenantId", "t-1") == tenant_id)
        ]
        real_tenant_sessions = [s for s in tenant_sessions if _is_real_telemetry_session(s)]
        tenant_session_tool_calls = sum(
            _non_neg_count((s.get("stats") or {}).get("toolCalls"))
            for s in real_tenant_sessions
            if isinstance(s.get("stats"), dict)
        )
        sess_split_in = 0
        sess_split_out = 0
        sess_split_cr = 0
        sess_split_cw = 0
        sess_split_total = 0
        sess_split_calls = 0
        legacy_unsplit_tokens = 0
        legacy_unsplit_calls = 0
        for s in real_tenant_sessions:
            s_stats = s.get("stats") if isinstance(s.get("stats"), dict) else {}
            s_tot = CoreChatService._session_token_total(s)
            s_in = _non_neg_count(s_stats.get("inputTokens"))
            s_out = _non_neg_count(s_stats.get("outputTokens"))
            s_cr = _non_neg_count(s_stats.get("cacheReadTokens"))
            s_cw = _non_neg_count(s_stats.get("cacheWriteTokens"))
            s_real_calls = sum(
                1
                for m in (s.get("messages") or [])
                if isinstance(m, dict) and m.get("role") == "assistant" and m.get("realLlm") is True
            )
            if s_in + s_out > 0:
                sess_split_in += s_in
                sess_split_out += s_out
                sess_split_cr += s_cr
                sess_split_cw += s_cw
                sess_split_total += max(s_tot, s_in + s_out)
                sess_split_calls += s_real_calls
            elif s_tot > 0:
                legacy_unsplit_tokens += s_tot
                legacy_unsplit_calls += max(1, s_real_calls)
            else:
                sess_split_calls += s_real_calls

        active_tools = 0
        top_tools: list[dict[str, Any]] = []
        approval_rules_count = 0
        gw_usage = self.core.ai_gateway.get_usage_summary(
            start_date=start_date,
            end_date=end_date,
            tz_offset_minutes=tz_offset_minutes,
        )
        range_summary = (
            gw_usage.get("rangeSummary")
            if isinstance(gw_usage.get("rangeSummary"), dict)
            else None
        )

        if can_view_global_ai:
            # 区间模式排行/活跃工具取区间内日桶分项之和，与区间总数同口径；全量视图保持累计口径。
            if range_summary is not None:
                raw_range_counts = range_summary.get("toolCounts")
                tool_count_source = raw_range_counts if isinstance(raw_range_counts, dict) else {}
            else:
                tool_count_source = call_count_map
            for bname in builtin_names:
                cnt = _non_neg_count(tool_count_source.get(bname)) + _non_neg_count(
                    tool_count_source.get(f"node:{bname}")
                )
                if cnt > 0:
                    active_tools += 1
                    top_tools.append({"key": bname, "label": bname, "source": "builtin", "count": cnt})
            for pname in platform_mcp_keys:
                cnt = _non_neg_count(tool_count_source.get(pname))
                if cnt > 0:
                    active_tools += 1
                    top_tools.append({"key": pname, "label": pname, "source": "platform_mcp", "count": cnt})
            for ext_key in external_mcp_keys:
                cnt = _non_neg_count(tool_count_source.get(ext_key))
                if cnt > 0:
                    active_tools += 1
                    top_tools.append(
                        {
                            "key": ext_key,
                            "label": external_mcp_labels.get(ext_key, ext_key),
                            "source": "external_mcp",
                            "count": cnt,
                        }
                    )
            for sid, skill in skill_records.items():
                skill_calls = max(
                    _non_neg_count(tool_count_source.get(f"skill:{sid}")),
                    _non_neg_count(tool_count_source.get(sid)),
                )
                if range_summary is None:
                    skill_calls = max(skill_calls, _non_neg_count(skill.get("calls")))
                if skill_calls > 0:
                    active_tools += 1
                    top_tools.append(
                        {
                            "key": f"skill:{sid}",
                            "label": str(skill.get("name") or sid),
                            "source": "skill",
                            "count": skill_calls,
                        }
                    )
            top_tools.sort(key=lambda item: (-int(item["count"]), str(item["key"])))
            all_tool_calls_sum = sum(int(item["count"]) for item in top_tools)
            top_tools = top_tools[:6]

            raw_rules = rules_snapshot.get("rules") if isinstance(rules_snapshot.get("rules"), list) else []
            for rule in raw_rules:
                if not isinstance(rule, dict):
                    continue
                r_tool = str(rule.get("tool") or "").strip()
                if not r_tool or r_tool.startswith("__meta__:"):
                    continue
                # 前缀规则（prefix:* / prefix-off:*）已随 WHTEST-1348 下线：存量规则行不再计数，
                # 也不许混进显式规则数里；cmd: 是更早的遗留命名空间，同样跳过。
                if r_tool.startswith(("prefix:", "prefix-off:", "cmd:")):
                    continue
                approval_rules_count += 1

            # 全局工具调用次数：指定日期范围时取区间每日汇总，全量视图与活跃工具及租户真实会话对账取上界。
            tool_calls_total = (
                _non_neg_count(range_summary.get("toolCalls"))
                if range_summary is not None
                else max(
                    _non_neg_count(gw_usage.get("toolTotalCalls")),
                    all_tool_calls_sum,
                    tenant_session_tool_calls,
                )
            )
        else:
            tool_calls_total = session_tool_calls

        tool_calls = {
            "total": tool_calls_total,
            "activeTools": active_tools,
            "topTools": top_tools,
            "approvalRulesCount": approval_rules_count,
            "defaultPolicy": str(rules_snapshot.get("defaultPolicy") or "写操作需审批"),
            # 区间内存在无分项的历史日桶：排行只覆盖有明细的调用，前端显式提示（WHTEST-782）。
            "breakdownIncomplete": bool(
                range_summary is not None and range_summary.get("toolCountsIncomplete")
            ),
        }

        models_resp = self.core.ai_gateway.list_models(
            project_policy=None if can_manage_models else active_policy
        )
        models = [m for m in models_resp.get("items", []) if isinstance(m, dict)]

        raw_trend = gw_usage.get("dailyTrend") if isinstance(gw_usage.get("dailyTrend"), list) else []
        if can_view_global_ai:
            if range_summary is not None:
                # 显式日期范围筛选：以该区间内真实日桶汇总为唯一事实源，与折线趋势严格对账。
                # 对话/摘要分项取日桶按模块计数；旧快照日桶无分项时保持 0，不把总数全标为对话。
                total_ai_calls = _non_neg_count(range_summary.get("aiCalls"))
                chat_calls = _non_neg_count(range_summary.get("chatCalls"))
                summary_calls = _non_neg_count(range_summary.get("summaryCalls"))
                in_tokens = _non_neg_count(range_summary.get("inputTokens"))
                out_tokens = _non_neg_count(range_summary.get("outputTokens"))
                cache_read = _non_neg_count(range_summary.get("cacheReadTokens"))
                cache_write = _non_neg_count(range_summary.get("cacheWriteTokens"))
                io_sum = in_tokens + out_tokens
                total_tokens = max(_non_neg_count(range_summary.get("tokens")), io_sum)
                unsplit_tokens = max(0, total_tokens - io_sum)
            else:
                # 全局 AI 调用与 Token 明细统一以 ai_gateway._ai_usage_stats 为主并与租户真实会话分项对账对齐，
                # 保证总消耗、输入/输出拆分、缓存命中率、按模型分布、7 日趋势与单次均耗严格一致。
                calls_by_module = gw_usage.get("callsByModule") if isinstance(gw_usage.get("callsByModule"), dict) else {}
                gw_chat_calls = _non_neg_count(calls_by_module.get("llm_chat"))
                summary_calls = _non_neg_count(calls_by_module.get("chat_title_summary"))
                gw_calls = max(_non_neg_count(gw_usage.get("totalCalls")), gw_chat_calls + summary_calls)
                chat_calls = max(gw_chat_calls, sess_split_calls) + legacy_unsplit_calls
                total_ai_calls = max(gw_calls + legacy_unsplit_calls, chat_calls + summary_calls)

                in_tokens = max(_non_neg_count(gw_usage.get("inputTokens")), sess_split_in)
                out_tokens = max(_non_neg_count(gw_usage.get("outputTokens")), sess_split_out)
                cache_read = max(_non_neg_count(gw_usage.get("cacheReadTokens")), sess_split_cr)
                cache_write = max(_non_neg_count(gw_usage.get("cacheWriteTokens")), sess_split_cw)
                io_sum = in_tokens + out_tokens
                split_total_tokens = max(_non_neg_count(gw_usage.get("totalTokens")), io_sum, sess_split_total)
                unsplit_tokens = max(0, split_total_tokens - io_sum) + legacy_unsplit_tokens
                total_tokens = io_sum + unsplit_tokens

            hit_denom = in_tokens if in_tokens >= cache_read else in_tokens + cache_read
            cache_hit_rate = round((cache_read / hit_denom) * 100, 1) if hit_denom > 0 and cache_read > 0 else 0.0
            input_ratio = round((in_tokens / total_tokens) * 100, 1) if total_tokens > 0 and io_sum > 0 else 0.0
            output_ratio = (
                round(100.0 - input_ratio, 1)
                if unsplit_tokens == 0 and io_sum > 0
                else (round((out_tokens / total_tokens) * 100, 1) if total_tokens > 0 and io_sum > 0 else 0.0)
            )
            unsplit_ratio = (
                round(max(0.0, 100.0 - input_ratio - output_ratio), 1)
                if unsplit_tokens > 0 and total_tokens > 0
                else 0.0
            )
            avg_tokens_per_call = (
                round(total_tokens / total_ai_calls) if total_ai_calls > 0 and total_tokens > 0 else 0
            )

            # 区间模式按模型分布同样取区间日桶分项，避免环形图累计值大于区间 tokens.total。
            raw_model_usage = (
                range_summary.get("modelUsage")
                if range_summary is not None
                else gw_usage.get("modelUsage")
            )
            if not isinstance(raw_model_usage, dict):
                raw_model_usage = {}
            model_usage: list[dict[str, Any]] = []
            for m_name, m_bucket in raw_model_usage.items():
                if not isinstance(m_bucket, dict):
                    continue
                m_in = _non_neg_count(m_bucket.get("inputTokens"))
                m_out = _non_neg_count(m_bucket.get("outputTokens"))
                m_cr = _non_neg_count(m_bucket.get("cacheReadTokens"))
                m_tot = max(_non_neg_count(m_bucket.get("totalTokens")), m_in + m_out)
                m_calls = _non_neg_count(m_bucket.get("calls"))
                m_denom = m_in if m_in >= m_cr else m_in + m_cr
                m_hit = round((m_cr / m_denom) * 100, 1) if m_denom > 0 and m_cr > 0 else 0.0
                model_usage.append(
                    {
                        "name": str(m_name),
                        "calls": m_calls,
                        "inputTokens": m_in,
                        "outputTokens": m_out,
                        "cacheReadTokens": m_cr,
                        "totalTokens": m_tot,
                        "cacheHitRate": m_hit,
                    }
                )
            model_usage.sort(key=lambda item: (-int(item["totalTokens"]), -int(item["calls"]), str(item["name"])))
            model_usage = model_usage[:6]
            daily_trend = list(raw_trend)
        else:
            hist_real_chat_calls = sum(
                max(
                    1
                    if CoreChatService._session_token_total(s) > 0
                    and _non_neg_count((s.get("stats") or {}).get("inputTokens"))
                    + _non_neg_count((s.get("stats") or {}).get("outputTokens"))
                    == 0
                    else 0,
                    sum(
                        1
                        for m in (s.get("messages") or [])
                        if isinstance(m, dict) and m.get("role") == "assistant" and m.get("realLlm") is True
                    ),
                )
                for s in sessions
            )
            hist_tokens = sum(CoreChatService._session_token_total(s) for s in sessions)
            chat_calls = hist_real_chat_calls
            summary_calls = 0
            total_ai_calls = hist_real_chat_calls
            in_tokens = sum(
                _non_neg_count((s.get("stats") or {}).get("inputTokens"))
                for s in sessions
                if isinstance(s.get("stats"), dict)
            )
            out_tokens = sum(
                _non_neg_count((s.get("stats") or {}).get("outputTokens"))
                for s in sessions
                if isinstance(s.get("stats"), dict)
            )
            cache_read = sum(
                _non_neg_count((s.get("stats") or {}).get("cacheReadTokens"))
                for s in sessions
                if isinstance(s.get("stats"), dict)
            )
            cache_write = sum(
                _non_neg_count((s.get("stats") or {}).get("cacheWriteTokens"))
                for s in sessions
                if isinstance(s.get("stats"), dict)
            )
            io_sum = in_tokens + out_tokens
            total_tokens = max(hist_tokens, io_sum)
            unsplit_tokens = max(0, total_tokens - io_sum)
            hit_denom = in_tokens if in_tokens >= cache_read else in_tokens + cache_read
            cache_hit_rate = round((cache_read / hit_denom) * 100, 1) if hit_denom > 0 and cache_read > 0 else 0.0
            input_ratio = round((in_tokens / total_tokens) * 100, 1) if total_tokens > 0 and io_sum > 0 else 0.0
            output_ratio = (
                round(100.0 - input_ratio, 1)
                if unsplit_tokens == 0 and io_sum > 0
                else (round((out_tokens / total_tokens) * 100, 1) if total_tokens > 0 and io_sum > 0 else 0.0)
            )
            unsplit_ratio = (
                round(max(0.0, 100.0 - input_ratio - output_ratio), 1)
                if unsplit_tokens > 0 and total_tokens > 0
                else 0.0
            )
            avg_tokens_per_call = (
                round(total_tokens / total_ai_calls) if total_ai_calls > 0 and total_tokens > 0 else 0
            )
            model_usage = []
            daily_trend = [
                {
                    "date": str(d.get("date") or ""),
                    "label": str(d.get("label") or ""),
                    "aiCalls": 0,
                    "toolCalls": 0,
                    "tokens": 0,
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                }
                for d in raw_trend
                if isinstance(d, dict)
            ]

        enabled_models = [m for m in models if bool(m.get("enabled", True))]
        default_model_rec = (
            next(
                (
                    m
                    for m in enabled_models
                    if bool(m.get("isDefault", False))
                    and str(m.get("modelType") or "chat") != "embedding"
                ),
                None,
            )
            or next((m for m in enabled_models if bool(m.get("isDefault", False))), None)
            or next(
                (m for m in enabled_models if str(m.get("modelType") or "chat") != "embedding"),
                None,
            )
            or (enabled_models[0] if enabled_models else None)
        )
        default_model_name = str(
            (default_model_rec or {}).get("name")
            or (default_model_rec or {}).get("modelId")
            or ""
        ).strip()

        from wharttest_services.chat.common import session_time_display

        now_dt = datetime.now(UTC)
        recent_sessions: list[dict[str, Any]] = []
        for s in sessions:
            sid = str(s.get("id") or "").strip()
            if not sid:
                continue
            stats = s.get("stats") if isinstance(s.get("stats"), dict) else {}
            raw_updated = s.get("updatedAt")
            session_group = str(s.get("group") or "").strip()
            if raw_updated == "":
                resolved_updated_at = ""
            else:
                # 与侧栏同一回退链（updatedAtTs → updatedAtIso → 最后消息时间戳）：
                # 仅有消息时间戳的旧会话也派生真实日期，不再显示存储原文案「刚刚」（WHTEST-768）。
                updated_dt = session_updated_dt(s)
                display = (
                    session_time_display(updated_dt.isoformat(), now_dt, tz_offset_minutes)
                    if updated_dt is not None
                    else None
                )
                if display is not None:
                    session_group = display[0]
                resolved_updated_at = (
                    display[1] if display is not None else str(raw_updated or "").strip()
                )
            recent_sessions.append(
                {
                    "id": sid,
                    "title": str(s.get("title") or "").strip(),
                    "group": session_group,
                    "updatedAt": resolved_updated_at,
                    "tokens": CoreChatService._session_token_total(s),
                    "toolCalls": _non_neg_count(stats.get("toolCalls")),
                }
            )
            if len(recent_sessions) >= 5:
                break

        organization: dict[str, int] | None = None
        if can_view_org:
            tenant_users = [
                u
                for u in self.core.identity._users.values()
                if isinstance(u, dict) and u.get("tenantId") == tenant_id
            ]
            users_total = len(tenant_users)
            users_active = sum(
                1
                for u in tenant_users
                if u.get("status") not in ("停用", "禁用", "disabled", "inactive")
            )
            orgs_payload = self.core.identity.list_organizations()
            roles_payload = self.core.identity.list_roles()
            organization = {
                "usersTotal": users_total,
                "usersActive": users_active,
                "orgsTotal": int(orgs_payload.get("total", len(orgs_payload.get("items") or [])) or 0),
                "rolesTotal": int(roles_payload.get("total", len(roles_payload.get("items") or [])) or 0),
            }

        date_range_payload = (
            {
                "startDate": str(range_summary["startDate"]),
                "endDate": str(range_summary["endDate"]),
                "days": int(range_summary["days"]),
            }
            if range_summary is not None
            else None
        )
        return {
            "dateRange": date_range_payload,
            "projects": projects,
            "tools": tools,
            "plugins": plugins,
            "toolCalls": tool_calls,
            "nodes": ops["nodes"],
            "notifications": ops["notifications"],
            "oplogs": ops["oplogs"],
            "sops": ops["sops"],
            "ai": {
                "totalCalls": total_ai_calls,
                "chatCalls": chat_calls,
                "summaryCalls": summary_calls,
                "modelsTotal": len(models),
                "modelsEnabled": len(enabled_models),
                "defaultModel": default_model_name,
                "sessions": len(sessions),
                "modelUsage": model_usage,
                # 区间内存在无模型分项的历史日桶：分布只覆盖有明细的调用（WHTEST-782）。
                "modelUsageIncomplete": bool(
                    range_summary is not None and range_summary.get("modelUsageIncomplete")
                ),
            },
            "tokens": {
                "total": total_tokens,
                "input": in_tokens,
                "output": out_tokens,
                "unsplit": unsplit_tokens,
                "cacheRead": cache_read,
                "cacheWrite": cache_write,
                "cacheHitRate": cache_hit_rate,
                "inputRatio": input_ratio,
                "outputRatio": output_ratio,
                "unsplitRatio": unsplit_ratio,
                "avgTokensPerCall": avg_tokens_per_call,
            },
            "organization": organization,
            "dailyTrend": daily_trend,
            "recentProjects": recent_projects,
            "recentSessions": recent_sessions,
        }

    async def get_projects_overview_async(
        self,
        *,
        tz_offset_minutes: int | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> dict[str, Any]:
        """异步聚合仪表盘概览：所有 PG 同步 IO 均在线程池中并发执行，不阻塞事件循环。"""
        from ..dashboard_metrics import collect_operational_overview_async

        tenant_id = self.core.identity.current_tenant_id or "t-1"
        ops = await collect_operational_overview_async(
            self,
            tz_offset_minutes=tz_offset_minutes,
            start_date=start_date,
            end_date=end_date,
        )
        overrides = await self.plugin_nav_store.list_for_tenant_or_fallback_async(tenant_id)
        return self.get_projects_overview(
            operational=ops,
            nav_overrides=overrides,
            tz_offset_minutes=tz_offset_minutes,
            start_date=start_date,
            end_date=end_date,
        )
