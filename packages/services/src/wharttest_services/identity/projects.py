"""Project governance, visibility scope, policy normalization, node bindings, and memberships."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from wharttest_contracts import (
    Project,
    ProjectCreateRequest,
    ProjectFilter,
    ProjectMcpPolicy,
    ProjectMcpServerRule,
    ProjectMember,
    ProjectMemberAddRequest,
    ProjectModelPolicy,
    ProjectNodePolicy,
    ProjectOutboundPolicy,
    ProjectPluginPolicy,
    ProjectPluginRule,
    ProjectPolicy,
    ProjectSkillPolicy,
    ProjectUpdateRequest,
    RoleRecord,
    ServiceError,
)

from .avatar_store import user_avatar_seed, user_avatar_url
from .common import _REQUEST_IDENTITY_CTX, RESERVED_PROJECT_KEYS


def _project_timestamp() -> str:
    """项目卡片时间的唯一写入口径：带时区的 ISO-8601 UTC 字符串。

    历史版本曾在这里 strftime 成 "MM-DD HH:MM" 展示串（UTC 墙钟、丢年份与时区），
    前端原样渲染后东八区用户看到的时间差 8 小时；时间一律存全量时刻、
    由前端按查看者时区渲染（apps/web/src/lib/format.ts 的 format*Timestamp）。
    """

    return datetime.now(UTC).isoformat(timespec="seconds")


class IdentityProjectsMixin:
    """Project CRUD, RLS visibility, ProjectPolicy normalization, node allowlists, and member management."""

    if TYPE_CHECKING:
        _users: dict[str, dict[str, Any]]
        _roles: dict[str, RoleRecord]
        _projects: dict[str, Project]
        _project_members: dict[str, list[ProjectMember]]
        _project_policies: dict[str, ProjectPolicy]
        _project_creators: dict[str, str]
        _default_current_project_id: str
        current_user_id: str
        current_display_name: str
        current_email: str
        current_tenant_id: str
        current_project_id: str

        def permissions_set(self) -> set[str]: ...
        def allowed(self, permission: str | None) -> bool: ...
        def _require_service_permission(self, permission: str) -> None: ...
        def _is_user_org_disabled(self, user: dict[str, Any]) -> bool: ...
        def _role_permissions_for(self, role_id: str) -> set[str]: ...
        def _current_project_store(self) -> dict[tuple[str, str], str]: ...

    def _policy_store(self) -> dict[str, ProjectPolicy]:
        store = getattr(self, "_project_policies", None)
        if store is None:
            store = {}
            self._project_policies = store
        return store

    @staticmethod
    def _normalize_policy(policy: ProjectPolicy | None) -> ProjectPolicy:
        if policy is None:
            return ProjectPolicy()
        raw_mcp = policy.mcp
        clean_server_rules: dict[str, ProjectMcpServerRule] = {}
        for sid, rule in (raw_mcp.server_rules or {}).items():
            clean_sid = str(sid or "").strip()
            if not clean_sid:
                continue
            allowed_tools = list(
                dict.fromkeys(str(t).strip() for t in (rule.allowed_tools or []) if str(t).strip())
            )
            clean_server_rules[clean_sid] = ProjectMcpServerRule(
                enabled=bool(rule.enabled),
                tool_mode="allowlist" if rule.tool_mode == "allowlist" else "all",
                allowed_tools=allowed_tools,
            )
        clean_platform_tools = list(
            dict.fromkeys(
                str(t).strip() for t in (raw_mcp.allowed_platform_tools or []) if str(t).strip()
            )
        )
        mcp_policy = ProjectMcpPolicy(
            mode="custom" if raw_mcp.mode == "custom" else "all",
            server_rules=clean_server_rules,
            platform_tool_mode=(
                raw_mcp.platform_tool_mode
                if raw_mcp.platform_tool_mode in ("all", "allowlist", "none")
                else "all"
            ),
            allowed_platform_tools=clean_platform_tools,
        )

        raw_skills = policy.skills
        skill_policy = ProjectSkillPolicy(
            mode="custom" if raw_skills.mode == "custom" else "all",
            allowed_skill_ids=list(
                dict.fromkeys(
                    str(sid).strip() for sid in (raw_skills.allowed_skill_ids or []) if str(sid).strip()
                )
            ),
        )

        raw_plugins = policy.plugins
        clean_plugin_rules: dict[str, ProjectPluginRule] = {}
        for pid, rule in (raw_plugins.plugin_rules or {}).items():
            clean_pid = str(pid or "").strip()
            if not clean_pid:
                continue
            clean_plugin_rules[clean_pid] = ProjectPluginRule(
                enabled=bool(rule.enabled),
                access="readonly" if rule.access == "readonly" else "full",
            )
        plugin_policy = ProjectPluginPolicy(
            mode="custom" if raw_plugins.mode == "custom" else "all",
            plugin_rules=clean_plugin_rules,
        )

        raw_models = policy.models
        model_mode = "custom" if raw_models.mode == "custom" else "all"
        allowed_model_ids = list(
            dict.fromkeys(
                str(mid).strip() for mid in (raw_models.allowed_model_ids or []) if str(mid).strip()
            )
        )
        default_model_id = str(raw_models.default_model_id or "").strip()
        if (
            model_mode == "custom"
            and default_model_id
            and not default_model_id.startswith("pmdl-")
            and default_model_id not in allowed_model_ids
        ):
            default_model_id = ""
        model_policy = ProjectModelPolicy(
            mode=model_mode,
            allowed_model_ids=allowed_model_ids,
            default_model_id=default_model_id,
        )
        raw_nodes = getattr(policy, "nodes", None)
        raw_node_ids = getattr(raw_nodes, "allowed_node_ids", []) if raw_nodes is not None else []
        allowed_node_ids = list(
            dict.fromkeys(str(nid).strip() for nid in (raw_node_ids or []) if str(nid).strip())
        )
        node_policy = ProjectNodePolicy(allowed_node_ids=allowed_node_ids)
        # 出网白名单（WHTEST-826）只在存取层做去空白 / 去重：条目格式（IP / CIDR / 主机名）
        # 由路由层校验报错，这里的清洗必须永不抛出（get_project_policy 每次读都会走到这里）。
        # 无法解析的条目留给 worker 的守卫按「永不命中」处理，天然 fail-closed。
        raw_outbound = getattr(policy, "outbound", None)
        raw_targets = getattr(raw_outbound, "allowed_targets", []) if raw_outbound is not None else []
        allowed_targets = list(
            dict.fromkeys(str(t).strip() for t in (raw_targets or []) if str(t).strip())
        )
        outbound_policy = ProjectOutboundPolicy(allowed_targets=allowed_targets)
        return ProjectPolicy(
            mcp=mcp_policy,
            skills=skill_policy,
            plugins=plugin_policy,
            models=model_policy,
            nodes=node_policy,
            outbound=outbound_policy,
        )

    def visible_allowed_node_ids(self, *, tenant_id: str | None = None) -> set[str]:
        """Return union of execution node IDs bound to projects visible to the current user."""
        effective_tenant = tenant_id or self.current_tenant_id
        allowed: set[str] = set()
        for proj in self._projects.values():
            if proj.tenant_id != effective_tenant:
                continue
            if not self._project_visible_to_current_user(proj):
                continue
            allowed.update(self.get_project_policy(proj.id).nodes.allowed_node_ids)
        return allowed

    def projects_bound_to_node(
        self,
        node_id: str,
        *,
        tenant_id: str | None = None,
        visible_only: bool = False,
        active_only: bool = False,
    ) -> list[dict[str, str]]:
        """List projects in tenant whose ProjectPolicy allows `node_id`."""
        clean_id = str(node_id or "").strip()
        if not clean_id:
            return []
        effective_tenant = tenant_id or self.current_tenant_id
        bound: list[dict[str, str]] = []
        for proj in self._projects.values():
            if proj.tenant_id != effective_tenant:
                continue
            if active_only and proj.status != "active":
                continue
            if visible_only and not self._project_visible_to_current_user(proj):
                continue
            if self.get_project_policy(proj.id).nodes.is_node_allowed(clean_id):
                bound.append({"id": proj.id, "name": proj.name})
        bound.sort(key=lambda item: item["name"])
        return bound

    def prune_revoked_node_from_policies(
        self,
        node_id: str,
        *,
        tenant_id: str | None = None,
    ) -> None:
        """Remove a revoked node ID from all project policies within the tenant."""
        clean_id = str(node_id or "").strip()
        if not clean_id:
            return
        effective_tenant = tenant_id or self.current_tenant_id
        policy_store = self._policy_store()
        for proj in self._projects.values():
            if proj.tenant_id != effective_tenant:
                continue
            policy = self.get_project_policy(proj.id)
            if clean_id not in policy.nodes.allowed_node_ids:
                continue
            updated = policy.model_copy(
                deep=True,
                update={
                    "nodes": ProjectNodePolicy(
                        allowed_node_ids=[
                            nid for nid in policy.nodes.allowed_node_ids if nid != clean_id
                        ]
                    )
                },
            )
            policy_store[proj.id] = updated
            proj.policy = updated

    def _resolve_member_identity(self, name: str, explicit_user_id: str = "") -> tuple[str, str]:
        uid = str(explicit_user_id or "").strip()
        clean_name = name.strip()
        if uid:
            u = self._users.get(uid)
            if u is None or u.get("tenantId") != self.current_tenant_id:
                raise ServiceError(
                    "member_user_not_found",
                    f"成员用户 {uid!r} 不存在，请从成员候选列表中选择",
                    http_status=400,
                )
            if str(u.get("status") or "active") != "active" or self._is_user_org_disabled(u):
                raise ServiceError(
                    "member_user_disabled",
                    f"成员用户 {uid!r} 已停用，无法加入项目",
                    http_status=400,
                )
            canon = str(u.get("displayName") or u.get("email") or uid).strip()
            return uid, (clean_name or canon)
        matched_disabled = False
        for user in self._users.values():
            if user.get("tenantId") != self.current_tenant_id:
                continue
            if clean_name and (
                str(user.get("displayName") or "").strip() == clean_name
                or str(user.get("email") or "").strip().lower() == clean_name.lower()
            ):
                if str(user.get("status") or "active") == "active" and not self._is_user_org_disabled(
                    user
                ):
                    canon = str(user.get("displayName") or clean_name).strip()
                    return str(user.get("id") or ""), canon
                matched_disabled = True
        if matched_disabled:
            raise ServiceError(
                "member_user_disabled",
                f"成员用户 {clean_name!r} 已停用，无法加入项目",
                http_status=400,
            )
        # WHTEST-726：姓名 / 邮箱对不上任何在用的平台用户时不再落成「只有名字」的成员——
        # 成员必须是平台里真实存在的用户，否则会进成员数、负责人与通知名单。
        # message 是静态文案：它原样进操作日志，不回显输入。
        raise ServiceError(
            "member_user_not_found",
            "成员不是平台的在用用户，请从成员候选列表中选择",
            http_status=400,
        )

    def _normalize_member_entries(
        self, raw_members: list[ProjectMemberAddRequest]
    ) -> list[ProjectMember]:
        normalized: list[ProjectMember] = []
        seen_names: set[str] = set()
        seen_user_ids: set[str] = set()
        for item in raw_members:
            raw_name = str(item.name or "").strip()
            raw_uid = str(getattr(item, "user_id", "") or "").strip()
            if not raw_name and not raw_uid:
                raise ServiceError("invalid_member_name", "成员姓名不能为空", http_status=400)
            uid, canon_name = self._resolve_member_identity(raw_name, raw_uid)
            if (uid and uid in seen_user_ids) or canon_name in seen_names:
                raise ServiceError("conflict", f"成员 {canon_name!r} 已在该项目中", http_status=409)
            seen_names.add(canon_name)
            if uid:
                seen_user_ids.add(uid)
            sys_role = str(item.system_role or "").strip() or "成员"
            normalized.append(
                ProjectMember(
                    name=canon_name,
                    user_id=uid,
                    system_role=sys_role,
                    owner=bool(item.owner),
                )
            )
        if normalized:
            owner_idx = next((idx for idx, m in enumerate(normalized) if m.owner), 0)
            for idx, m in enumerate(normalized):
                m.owner = idx == owner_idx
        return normalized

    def get_project_policy(self, project_id: str | None) -> ProjectPolicy:
        pid = str(project_id or "").strip()
        if not pid:
            return ProjectPolicy()
        stored = self._policy_store().get(pid)
        return self._normalize_policy(stored)

    def list_project_member_candidates(self) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        for user in self._users.values():
            if user.get("tenantId") != self.current_tenant_id:
                continue
            if str(user.get("status") or "active") != "active" or self._is_user_org_disabled(user):
                continue
            role_id = str(user.get("role") or "")
            role_obj = self._roles.get(role_id)
            candidates.append(
                {
                    "id": str(user.get("id") or ""),
                    "displayName": str(
                        user.get("displayName") or user.get("email") or user.get("id") or ""
                    ),
                    "email": str(user.get("email") or ""),
                    "roleId": role_id,
                    "roleName": role_obj.name if role_obj else role_id,
                    "orgName": str(user.get("orgName") or ""),
                    "status": str(user.get("status") or "active"),
                }
            )
        candidates.sort(key=lambda u: (u["displayName"], u["id"]))
        return candidates

    def _user_in_project(self, project: Project, user_id: str, name_tokens: set[str]) -> bool:
        """成员名单是项目权限的唯一事实源（WHTEST-821）：名单里有「绑定到这个账号」的行才可见；
        项目还没有名单时按创建人的 user_id 认（建项目时没带成员，负责人就是创建人自己）。

        只认 user_id，不按姓名对号入座：只有姓名、没绑账号的成员行是遗留数据（WHTEST-726 之后不再产生），
        显示名又不唯一，按姓名放行会让不相干的人进到项目里。名单非空时创建人身份不带来访问权——被移出名单就不可见。
        """
        members = self._project_members.get(project.id, [])
        if members:
            uid = str(user_id or "").strip()
            if not uid:
                return False
            return any(str(getattr(m, "user_id", "") or "").strip() == uid for m in members)
        # 还没有成员名单的项目只有创建人自己（建项目时没带成员，负责人就是他）：按创建人的 user_id 认，
        # 对改名免疫；按负责人姓名比对只留给没有创建人记录的老数据（显示名不唯一，不能让它单独放行）。
        creator_id = str(getattr(self, "_project_creators", {}).get(project.id) or "")
        if creator_id:
            return bool(str(user_id or "").strip()) and creator_id == str(user_id or "").strip()
        return bool(project.owner) and project.owner in name_tokens

    def _project_visible_to_current_user(self, project: Project) -> bool:
        """项目可见性：管理员全可见；其他用户只看成员名单里有自己的项目（规则见 _user_in_project）。"""
        if "*" in self.permissions_set():
            return True
        me_tokens = {self.current_display_name, self.current_email, self.current_user_id} - {""}
        return self._user_in_project(project, self.current_user_id, me_tokens)

    def project_visible_to_user(self, project_id: str, user_id: str) -> bool:
        """某个成员能不能看到某个项目——不依赖请求上下文（通知按个人订阅路由时在事件循环线程上调用）。

        口径与 ``_project_visible_to_current_user`` 一致：管理员（角色权限含 ``*``）全可见；
        其他成员只看成员名单里有自己的项目（规则见 ``_user_in_project``）。找不到成员 / 项目、成员已停用、跨租户，一律不可见。
        只读：身份服务的内部字典不是线程安全的，本方法只能在没有并发写的线程上调用、不加锁。
        """
        project = self._projects.get(project_id)
        user = self._users.get(user_id)
        if project is None or user is None:
            return False
        if str(user.get("status") or "active") != "active":
            return False
        if str(user.get("tenantId") or "") != str(project.tenant_id or ""):
            return False
        if "*" in self._role_permissions_for(str(user.get("role") or "")):
            return True
        me_tokens = {
            str(user.get("displayName") or ""),
            str(user.get("email") or ""),
            str(user_id),
        } - {""}
        return self._user_in_project(project, user_id, me_tokens)

    def notification_project_members(self, project_id: str) -> dict[str, str]:
        """通知服务用的项目成员名单：``{成员名: user_id}``，只含挂得上用户账号的行。

        默认流转要在请求执行前取名单（删除项目、移出成员之后名单已经不在）。跨租户或找不到的项目返回空字典——
        调用方（通知中间件）只会把它当作「没有当事人」，不会据此放行或拒绝任何请求。
        只读：身份服务的内部字典不是线程安全的，本方法只能在没有并发写的线程（事件循环线程）上调用、不加锁。
        """
        project = self._projects.get(project_id)
        if project is None or project.tenant_id != self.current_tenant_id:
            return {}
        members: dict[str, str] = {}
        for member in self._project_members.get(project_id, []):
            user_id = str(getattr(member, "user_id", "") or "").strip()
            if user_id:
                members[member.name] = user_id
        return members

    def notification_project_member_roles(self, project_id: str) -> dict[str, str]:
        """通知服务用的项目成员角色：``{成员名: 项目角色}``。

        整份替换成员时中间件在请求前后各取一次，角色变了就给该成员补发「项目角色已变更」
        （角色值就是成员行上的 ``system_role``，服务端归一化后的值才作数）。
        跨租户或找不到的项目返回空字典，调用方按「没有角色信息」处理。只在事件循环线程上调用。
        """
        project = self._projects.get(project_id)
        if project is None or project.tenant_id != self.current_tenant_id:
            return {}
        return {
            member.name: str(getattr(member, "system_role", "") or "")
            for member in self._project_members.get(project_id, [])
        }

    def notification_project_owner(self, project_id: str) -> str:
        """通知服务用的项目当前负责人显示名。

        整份替换成员时中间件在请求前后各取一次：负责人变了就补发「成为项目负责人」
        （请求体里的 owner 标记在服务端归一化后不一定等同最终负责人，只认这里的事实）。
        跨租户或找不到的项目返回空串，调用方按「没有负责人」处理。只在事件循环线程上调用。
        """
        project = self._projects.get(project_id)
        if project is None or project.tenant_id != self.current_tenant_id:
            return ""
        return str(project.owner or "")

    def holds_project_overview_manage(self, project_id: str) -> bool:
        """当前用户对某个项目是否持有 ``project.overview.manage``：RBAC 点之外，本项目的负责人或
        系统角色为「管理员」的成员也持有（项目级身份授予，供概览卡片集合的写路由与 composition 判定）。

        - RBAC：平台角色持有该点（含 ``*`` 通配）即放行；
        - 项目内：成员行绑定了当前账号（``user_id`` 对得上，只认 id、不按姓名对号入座——与
          ``_user_in_project`` 同一条纪律）且 ``owner`` 为真、或 ``system_role`` 恰为「管理员」时放行；
        - 项目还没有成员名单时负责人就是创建人：按创建人的 ``user_id`` 认（同 ``_user_in_project`` 的回落）。
          没绑账号的成员行是遗留数据，不带来任何授权。
        - 跨租户或找不到的项目一律 False（fail-closed）。只读：内部字典不是线程安全的，
          本方法只能在没有并发写的线程上调用、不加锁。
        """
        if self.allowed("project.overview.manage"):
            return True
        uid = str(self.current_user_id or "").strip()
        if not uid:
            return False
        project = self._projects.get(str(project_id or "").strip())
        if project is None or project.tenant_id != self.current_tenant_id:
            return False
        members = self._project_members.get(project.id, [])
        for member in members:
            if str(getattr(member, "user_id", "") or "").strip() != uid:
                continue
            if getattr(member, "owner", False) or str(getattr(member, "system_role", "") or "").strip() == "管理员":
                return True
        if not members:
            creator_id = str(self._project_creators.get(project.id) or "")
            return bool(creator_id) and creator_id == uid
        return False

    def notification_member_user_id(
        self, *, user_id: str = "", name: str = "", project_id: str = ""
    ) -> str:
        """通知服务用的「这个人是谁」：按 user_id，或按姓名 / 邮箱，找到本租户在用的成员，返回 user_id；找不到或有歧义返回空串。

        ``project_id`` 非空时还要求这个人此时在该项目里（「被加入项目」的请求成功后才有成员行）。只在事件循环线程上调用。
        """
        uid = str(user_id or "").strip()
        clean_name = str(name or "").strip()
        if uid:
            user = self._users.get(uid)
            if (
                user is None
                or user.get("tenantId") != self.current_tenant_id
                or str(user.get("status") or "active") != "active"
                or self._is_user_org_disabled(user)
            ):
                return ""
        else:
            candidates: list[dict[str, Any]] = []
            for user in self._users.values():
                if user.get("tenantId") != self.current_tenant_id:
                    continue
                if clean_name and (
                    str(user.get("displayName") or "").strip() == clean_name
                    or str(user.get("email") or "").strip().lower() == clean_name.lower()
                ):
                    if (
                        str(user.get("status") or "active") == "active"
                        and not self._is_user_org_disabled(user)
                    ):
                        candidates.append(user)
            if len(candidates) != 1:
                # 0 个是找不到，多于 1 个是显示名重名有歧义：宁可漏发一条默认流转，也不发错人。
                return ""
            uid = str(candidates[0].get("id") or "").strip()
        if not uid:
            return ""
        pid = str(project_id or "").strip()
        if pid and not any(
            str(getattr(member, "user_id", "") or "").strip() == uid
            for member in self._project_members.get(pid, [])
        ):
            return ""
        return uid

    def get_project(
        self, id: str, *, tenant_id: str | None = None, apply_scope: bool = True
    ) -> Project:
        effective_tenant = tenant_id or self.current_tenant_id
        project = self._projects.get(id)
        # RLS enforcement: cross-tenant project access must fail with 404
        if not project or project.tenant_id != effective_tenant:
            raise ServiceError(
                "project_not_found",
                f"Project {id!r} not found in tenant {effective_tenant!r}",
                http_status=404,
            )
        if apply_scope and not self._project_visible_to_current_user(project):
            raise ServiceError(
                "project_not_found",
                f"Project {id!r} not found in current scope",
                http_status=404,
            )
        if "policy" not in getattr(project, "__dict__", {}):
            object.__setattr__(project, "policy", ProjectPolicy())
        members = self._project_members.get(id, [])
        project.members_count = len(members)
        owner = next((m.name for m in members if m.owner), None)
        if owner is None and not members:
            # 没有成员名单的项目，负责人就是创建人：没有成员行承载当前姓名，创建人改了显示名就在这里跟着变。
            creator = self._users.get(str(getattr(self, "_project_creators", {}).get(id) or ""))
            if creator is not None:
                owner = str(creator.get("displayName") or "").strip() or None
        if owner:
            project.owner = owner
        policy = self.get_project_policy(id)
        project.policy = policy
        copied = project.model_copy(deep=True)
        copied.policy = policy
        return copied

    def list_projects(
        self,
        filter: ProjectFilter | None = None,
        *,
        tenant_id: str | None = None,
        apply_scope: bool = True,
    ) -> list[Project]:
        effective_tenant = tenant_id or self.current_tenant_id
        items: list[Project] = []
        for p in self._projects.values():
            if p.tenant_id != effective_tenant:
                continue
            if apply_scope and not self._project_visible_to_current_user(p):
                continue
            items.append(self.get_project(p.id, tenant_id=effective_tenant, apply_scope=apply_scope))
        if filter:
            if filter.status and filter.status != "all":
                items = [p for p in items if p.status == filter.status]
            if filter.keyword:
                kw = filter.keyword.strip().lower()
                items = [
                    p
                    for p in items
                    if kw in p.name.lower()
                    or kw in p.description.lower()
                    or kw in p.owner.lower()
                    or kw in p.id.lower()
                ]
        return items

    def projects_summary(self, projects: list[Project] | None = None) -> dict[str, Any]:
        # ``projects``：调用方已经取过当前用户的可见项目列表时传进来复用（与 ``list_projects()`` 同一口径），
        # 不必为一个汇总数字把整份列表重新装配一遍。
        all_projs = self.list_projects() if projects is None else projects
        visible_ids = {p.id for p in all_projs}
        raw_cur = self.current_project_id
        unique_members: set[str] = set()
        for p in all_projs:
            for m in self._project_members.get(p.id, []):
                unique_members.add(m.name)
        return {
            "totalProjects": len(all_projs),
            "activeProjects": sum(1 for p in all_projs if p.status == "active"),
            "archivedProjects": sum(1 for p in all_projs if p.status == "archived"),
            "totalModules": sum(p.modules_count for p in all_projs),
            "totalCases": sum(p.cases_count for p in all_projs),
            "uniqueMembers": len(unique_members),
            "currentProjectId": raw_cur if raw_cur in visible_ids else "",
        }

    def create_project(self, req: ProjectCreateRequest) -> Project:
        # 按钮级（docs/PERMISSION-ACTIONS.md §2）：新建是 project.create；带成员 / 策略另需各自的管理点。
        self._require_service_permission("project.create")
        if req.members is not None:
            self._require_service_permission("project.member.manage")
        if req.policy is not None:
            self._require_service_permission("project.policy.manage")

        name = req.name.strip()
        if not name:
            raise ServiceError("invalid_project_name", "项目名称不能为空", http_status=400)
        key = req.key.strip().lower() if req.key else f"proj-{uuid4().hex[:6]}"
        if not re.fullmatch(r"[a-z0-9-]+", key):
            raise ServiceError(
                "invalid_project_key", "项目标识只能包含小写字母、数字和连字符", http_status=400
            )
        if key in RESERVED_PROJECT_KEYS:
            # message 是静态文案：它会原样进操作日志。
            raise ServiceError(
                "reserved_project_key", "项目标识与系统保留字重名，请更换", http_status=400
            )
        if key in self._projects:
            raise ServiceError("conflict", f"项目标识 {key!r} 已存在", http_status=409)

        initial_members = (
            self._normalize_member_entries(req.members) if req.members is not None else []
        )
        initial_owner = (
            next((m.name for m in initial_members if m.owner), None) or self.current_display_name
        )
        policy = self._normalize_policy(req.policy)

        # created_at 只在创建时写入一次（t-1319 项目创建时间链路）：更新 / 归档 / 恢复只动 updated_at。
        created_now = _project_timestamp()
        proj = Project(
            id=key,
            tenant_id=self.current_tenant_id,
            name=name,
            description=req.description.strip(),
            testing_notes=str(req.testing_notes or "").strip()[:4000],
            status="active",
            modules_count=0,
            cases_count=0,
            created_at=created_now,
            updated_at=created_now,
            template=req.template or "空白项目",
            owner=initial_owner,
            members_count=len(initial_members),
            policy=policy,
        )
        self._projects[key] = proj
        self._project_members[key] = initial_members
        self._policy_store()[key] = policy
        if not hasattr(self, "_project_creators"):
            self._project_creators = {}
        self._project_creators[key] = self.current_user_id
        if not self.current_project_id or self.current_project_id not in self._projects:
            self.current_project_id = key
        # 创建人刚建完项目，返回体不做可见性过滤：按成员名单口径他此后可能看不到这个项目，但项目已建成——
        # 这里回 404 会让前端停在报错上，重试（key 随机）还会再建出一个同样看不见的孤儿项目。
        return self.get_project(key, apply_scope=False)

    def _sync_project_member_display_name(
        self, user_id: str, old_name: str, new_name: str
    ) -> None:
        """用户改显示名后同步项目侧的姓名快照（WHTEST-756）。

        成员行与 ``Project.owner`` 存的都是姓名快照，不同步会让项目列表、成员列表
        与负责人搜索一直显示旧名字。只改绑定了用户账号的行：没有账号的遗留成员行
        不按姓名对号入座（显示名不唯一，按姓名匹配可能误伤他人）。
        """
        clean_uid = str(user_id or "").strip()
        clean_old = str(old_name or "").strip()
        clean_new = str(new_name or "").strip()
        if not clean_uid or not clean_new or clean_new == clean_old:
            return
        for project_id, members in self._project_members.items():
            proj = self._projects.get(project_id)
            if proj is None or proj.tenant_id != self.current_tenant_id:
                continue
            if members:
                touched = False
                for m in members:
                    if str(getattr(m, "user_id", "") or "").strip() == clean_uid:
                        m.name = clean_new
                        touched = True
                if touched:
                    owner_member = next((m for m in members if m.owner), None)
                    if owner_member is not None:
                        proj.owner = owner_member.name
                continue
            # 没有成员名单的项目负责人是创建人：创建人改名也要同步到存储的 owner，
            # 读取路径虽然已在 get_project 里跟现名，这里同步后通知与搜索口径一致。
            creator_id = str(getattr(self, "_project_creators", {}).get(project_id) or "")
            if creator_id == clean_uid and str(proj.owner or "").strip() == clean_old:
                proj.owner = clean_new

    def _remove_user_project_memberships(self, user_id: str) -> None:
        """删除用户时联动清理其项目成员行（WHTEST-1088）。

        成员名单是项目权限的唯一事实源：账号被删后若成员行还在，项目成员数 / 负责人 / 通知名单
        会一直挂着一个不存在的账号。只移除绑定了该 user_id 的行；被移除者是负责人时把负责人顺延给
        剩余首位成员。项目因此没有任何成员时保留项目本身（可见性回落到创建人 / 管理员），不强制
        「至少 1 名成员」——那是手动移出成员的约束，删用户级联不能反过来阻止删用户。
        """
        clean_uid = str(user_id or "").strip()
        if not clean_uid:
            return
        for project_id, members in list(self._project_members.items()):
            proj = self._projects.get(project_id)
            if proj is None or proj.tenant_id != self.current_tenant_id:
                continue
            remaining = [
                m for m in members if str(getattr(m, "user_id", "") or "").strip() != clean_uid
            ]
            if len(remaining) == len(members):
                continue
            if remaining and not any(m.owner for m in remaining):
                remaining[0].owner = True
            self._project_members[project_id] = remaining
            proj.members_count = len(remaining)
            proj.owner = next((m.name for m in remaining if m.owner), "")

    def _prepare_project_members(self, items: list[ProjectMemberAddRequest]) -> list[ProjectMember]:
        """校验并归一化一次成员替换请求，不写任何状态。

        项目必须保留至少 1 名成员：空列表会把项目成员清空（members_count=0），并让
        proj.owner 残留旧负责人姓名，绕过「项目至少 1 名负责人」的既有约束。
        """
        if not items:
            raise ServiceError("project_members_required", "项目至少需要保留 1 名成员", http_status=400)
        return self._normalize_member_entries(items)

    def _apply_project_members(self, project_id: str, members: list[ProjectMember]) -> None:
        """把已校验的成员列表落到项目上，并同步 members_count 与 owner（无条件覆盖旧值）。"""
        proj = self._projects[project_id]
        self._project_members[project_id] = members
        proj.members_count = len(members)
        proj.owner = next(m.name for m in members if m.owner)

    @staticmethod
    def _normalized_project_status(raw: str) -> str:
        """请求里的 status 归一化成 Project.status 的枚举值（归档含旧中文写法，其余一律进行中）。"""
        return "archived" if raw in ("archived", "已归档") else "active"

    def update_project(self, project_id: str, req: ProjectUpdateRequest) -> Project:
        # 按钮级（docs/PERMISSION-ACTIONS.md §2）：按本次请求实际改什么判——基本信息与成员 / 策略的编辑是
        # project.edit；归档 / 恢复（status 与现值不同）是 project.archive，同时带两类字段就要两个点都有。
        # 表单提交时总是回填当前的 status：值没变不算归档 / 恢复，不能因此向只有编辑点的角色要归档点。
        if req.status is None or any(
            value is not None
            for value in (req.name, req.description, req.testing_notes, req.members, req.policy)
        ):
            self._require_service_permission("project.edit")
        if req.members is not None:
            self._require_service_permission("project.member.manage")
        if req.policy is not None:
            self._require_service_permission("project.policy.manage")
        self.get_project(project_id)
        proj = self._projects[project_id]
        if req.status is not None and self._normalized_project_status(req.status) != proj.status:
            self._require_service_permission("project.archive")
        prepared_members = (
            self._prepare_project_members(req.members) if req.members is not None else None
        )
        if req.name is not None:
            clean_name = req.name.strip()
            if not clean_name:
                raise ServiceError("invalid_project_name", "项目名称不能为空", http_status=400)
            proj.name = clean_name
        if req.description is not None:
            proj.description = req.description.strip()
        if req.testing_notes is not None:
            proj.testing_notes = req.testing_notes.strip()[:4000]
        if req.status is not None:
            proj.status = self._normalized_project_status(req.status)
        if prepared_members is not None:
            self._apply_project_members(project_id, prepared_members)
        if req.policy is not None:
            policy = self._normalize_policy(req.policy)
            self._policy_store()[project_id] = policy
            proj.policy = policy
        proj.updated_at = _project_timestamp()
        return self.get_project(project_id, apply_scope=False)

    def update_project_policy(self, project_id: str, policy: ProjectPolicy) -> Project:
        self._require_service_permission("project.policy.manage")
        self.get_project(project_id)
        proj = self._projects[project_id]
        normalized = self._normalize_policy(policy)
        self._policy_store()[project_id] = normalized
        proj.policy = normalized
        proj.updated_at = _project_timestamp()
        return self.get_project(project_id)

    def update_project_plugin_rule(self, project_id: str, plugin_id: str, *, enabled: bool) -> Project:
        """增量修改单个插件的 opt-in 规则（WHTEST-752）：按此刻库里的策略读-合并-写。

        批量授权弹窗不再 PUT 整份旧快照策略——只改这一条规则的 enabled，access 保留
        服务端现值，模型/节点/MCP/Skills 与其他插件规则一律不动，他人并发修改不被覆盖。
        整个读-合并-写在同一个同步方法内完成（事件循环上无 await 间隙），不会读到半程状态。
        """
        self._require_service_permission("project.policy.manage")
        self.get_project(project_id)
        clean_pid = str(plugin_id or "").strip()
        if not clean_pid:
            raise ServiceError("invalid_plugin_id", "插件标识不能为空", http_status=400)
        proj = self._projects[project_id]
        # get_project_policy 返回重新归一化的新对象，改它不会动到库里现值，写回前都是草稿。
        policy = self.get_project_policy(project_id)
        existing = policy.plugins.plugin_rules.get(clean_pid)
        policy.plugins.plugin_rules[clean_pid] = ProjectPluginRule(
            enabled=bool(enabled),
            access=existing.access if existing is not None else "full",
        )
        self._policy_store()[project_id] = policy
        proj.policy = policy
        proj.updated_at = _project_timestamp()
        return self.get_project(project_id)

    def archive_project(self, project_id: str) -> Project:
        return self.update_project(project_id, ProjectUpdateRequest(status="archived"))

    def restore_project(self, project_id: str) -> Project:
        return self.update_project(project_id, ProjectUpdateRequest(status="active"))

    def select_project(self, project_id: str) -> Project:
        proj = self.get_project(project_id)
        if proj.status == "archived":
            raise ServiceError(
                "project_archived", "已归档项目不可直接设为当前工作区，请先恢复项目", http_status=400
            )
        self.current_project_id = proj.id
        return proj

    def delete_project(self, project_id: str) -> dict[str, Any]:
        """删除项目及其成员关系、创建者映射与治理策略（不可恢复）。

        可见性与租户校验沿用 get_project：不可见或跨租户一律 404 project_not_found。
        若被删的是当前项目，则清空 current_project_id（不自动切换）：项目列表与 composition
        会按"当前有效可见项目"自然回落，避免把用户静默带到无关项目。
        """
        if _REQUEST_IDENTITY_CTX.get() is not None and not (
            self.allowed("project.delete") or self.allowed("project.write")
        ):
            raise ServiceError(
                "permission_denied",
                "permission denied: any of project.delete, project.write",
                http_status=403,
            )
        project = self.get_project(project_id)
        self._projects.pop(project.id, None)
        self._project_members.pop(project.id, None)
        self._policy_store().pop(project.id, None)
        getattr(self, "_project_creators", {}).pop(project.id, None)
        store = self._current_project_store()
        for k, v in list(store.items()):
            if v == project.id:
                store[k] = ""
        if getattr(self, "_default_current_project_id", "") == project.id:
            self._default_current_project_id = ""
        return {"deleted": project.id, "name": project.name}

    def _member_items(self, tenant_id: str, members: list[ProjectMember]) -> list[dict[str, Any]]:
        """成员条目（含头像）：单项目的 ``get_project_members`` 与批量的 ``project_members_by_project`` 共用。"""
        items: list[dict[str, Any]] = []
        for m in members:
            if "user_id" not in getattr(m, "__dict__", {}):
                object.__setattr__(m, "user_id", "")
            dumped = m.model_dump(by_alias=True)
            uid = str(getattr(m, "user_id", "") or "").strip()
            matched_user = self._users.get(uid) if uid else None
            if matched_user is None and m.name:
                # displayName 非唯一键：仅租户内唯一同名用户才可兜底挂头像，
                # 多重匹配（重名）时回落随机头像，避免把他人头像挂到遗留成员行上。
                same_name = [
                    u
                    for u in self._users.values()
                    if u.get("tenantId") == tenant_id
                    and str(u.get("displayName") or "").strip() == m.name
                ]
                if len(same_name) == 1:
                    matched_user = same_name[0]
            if matched_user is not None and matched_user.get("tenantId") == tenant_id:
                dumped["avatarUrl"] = user_avatar_url(matched_user)
                dumped["avatarSeed"] = user_avatar_seed(matched_user)
            else:
                dumped["avatarUrl"] = None
                dumped["avatarSeed"] = uid or m.name
            items.append(dumped)
        return items

    def get_project_members(self, project_id: str, *, apply_scope: bool = True) -> dict[str, Any]:
        proj = self.get_project(project_id, apply_scope=apply_scope)
        members = self._project_members.get(project_id, [])
        return {
            "projectId": proj.id,
            "projectName": proj.name,
            "items": self._member_items(proj.tenant_id, members),
            "total": len(members),
            "ownerCount": sum(1 for m in members if m.owner),
        }

    def project_members_by_project(
        self, projects: Sequence[Project]
    ) -> dict[str, list[dict[str, Any]]]:
        """一批项目的成员名单：``{项目 id: 成员条目}``，条目与 ``get_project_members()["items"]`` 相同。

        给项目列表用：调用方传 ``list_projects()`` 的结果，这里不再把每个项目重新装配一遍（策略归一化 +
        深拷贝），只按 ``get_project`` 同样的两条规则——同租户、对当前用户可见——逐个复核；
        不在范围内或已被删除的项目不出现在结果里（fail-closed）。
        """
        effective_tenant = self.current_tenant_id
        result: dict[str, list[dict[str, Any]]] = {}
        for project in projects:
            stored = self._projects.get(project.id)
            if stored is None or stored.tenant_id != effective_tenant:
                continue
            if not self._project_visible_to_current_user(stored):
                continue
            result[project.id] = self._member_items(
                stored.tenant_id, self._project_members.get(project.id, [])
            )
        return result

    def resolve_project_owner_avatar(self, project: Project) -> dict[str, Any]:
        """解析项目负责人的头像元数据（与 get_project_members / 用户管理同源，保证全站头像一致）。"""
        members = self._project_members.get(project.id, [])
        owner_member = next((m for m in members if m.owner), None) or (
            next((m for m in members if m.name == project.owner), None) if project.owner else None
        )
        matched_user: dict[str, Any] | None = None
        if owner_member is not None:
            uid = str(getattr(owner_member, "user_id", "") or "").strip()
            if uid:
                candidate = self._users.get(uid)
                if candidate is not None and candidate.get("tenantId") == project.tenant_id:
                    matched_user = candidate
        if matched_user is None:
            creator_id = str(getattr(self, "_project_creators", {}).get(project.id) or "").strip()
            if creator_id:
                candidate = self._users.get(creator_id)
                if (
                    candidate is not None
                    and candidate.get("tenantId") == project.tenant_id
                    and (not project.owner or str(candidate.get("displayName") or "").strip() == project.owner)
                ):
                    matched_user = candidate
        if matched_user is None and project.owner:
            matched_user = next(
                (
                    u
                    for u in self._users.values()
                    if u.get("tenantId") == project.tenant_id
                    and str(u.get("displayName") or "").strip() == project.owner
                ),
                None,
            )
        if matched_user is not None:
            return {
                "ownerUserId": str(matched_user.get("id") or ""),
                "ownerAvatarUrl": user_avatar_url(matched_user),
                "ownerAvatarSeed": user_avatar_seed(matched_user),
            }
        return {
            "ownerUserId": "",
            "ownerAvatarUrl": None,
            "ownerAvatarSeed": project.owner or "",
        }

    def replace_project_members(
        self, project_id: str, items: list[ProjectMemberAddRequest]
    ) -> dict[str, Any]:
        self._require_service_permission("project.member.manage")
        self.get_project(project_id)
        self._apply_project_members(project_id, self._prepare_project_members(items))
        self._projects[project_id].updated_at = _project_timestamp()
        return self.get_project_members(project_id, apply_scope=False)

    def add_project_member(self, project_id: str, req: ProjectMemberAddRequest) -> dict[str, Any]:
        self._require_service_permission("project.member.manage")
        self.get_project(project_id)
        members = self._project_members.setdefault(project_id, [])
        raw_name = req.name.strip()
        raw_uid = str(getattr(req, "user_id", "") or "").strip()
        if not raw_name and not raw_uid:
            raise ServiceError("invalid_member_name", "成员姓名不能为空", http_status=400)
        user_id, canon_name = self._resolve_member_identity(raw_name, raw_uid)
        if any(
            m.name == canon_name
            or m.name == raw_name
            or (user_id and getattr(m, "user_id", "") == user_id)
            for m in members
        ):
            raise ServiceError("conflict", f"成员 {canon_name!r} 已在该项目中", http_status=409)
        is_owner = True if len(members) == 0 else bool(req.owner)
        if is_owner:
            for m in members:
                m.owner = False
        members.append(
            ProjectMember(
                name=canon_name,
                user_id=user_id,
                system_role=req.system_role,
                owner=is_owner,
            )
        )
        proj = self._projects[project_id]
        proj.members_count = len(members)
        proj.owner = next((m.name for m in members if m.owner), canon_name)
        proj.updated_at = _project_timestamp()
        return self.get_project_members(project_id)

    def set_project_owner(self, project_id: str, member_name: str) -> dict[str, Any]:
        self._require_service_permission("project.member.manage")
        self.get_project(project_id)
        members = self._project_members.get(project_id, [])
        target = next((m for m in members if m.name == member_name), None)
        if not target:
            raise ServiceError(
                "member_not_found",
                f"Member {member_name!r} not in project {project_id!r}",
                http_status=404,
            )
        for m in members:
            m.owner = m.name == member_name
        return self.get_project_members(project_id)

    def remove_project_member(self, project_id: str, member_name: str) -> dict[str, Any]:
        self._require_service_permission("project.member.manage")
        self.get_project(project_id)
        members = self._project_members.get(project_id, [])
        target = next((m for m in members if m.name == member_name), None)
        if not target:
            raise ServiceError(
                "member_not_found",
                f"Member {member_name!r} not in project {project_id!r}",
                http_status=404,
            )
        if len(members) <= 1:
            raise ServiceError("project_members_required", "项目至少需要保留 1 名成员", http_status=400)
        members.remove(target)
        if members and not any(m.owner for m in members):
            members[0].owner = True
        proj = self._projects[project_id]
        proj.members_count = len(members)
        proj.owner = next(m.name for m in members if m.owner)
        proj.updated_at = _project_timestamp()
        return self.get_project_members(project_id, apply_scope=False)

    # Compatibility methods used by demo plugins
    def list(self) -> list[dict[str, Any]]:
        return [
            {"id": p.id, "name": p.name, "cases": p.cases_count, "status": p.status}
            for p in self.list_projects()
        ]

    def count(self) -> int:
        return len(self.list_projects())
