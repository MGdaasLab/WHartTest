"""RBAC roles, permission registry matrix, privilege escalation guards, and UI capabilities."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import yaml
from wharttest_contracts import (
    Principal,
    Project,
    ProjectFilter,
    RoleCreateRequest,
    RoleRecord,
    RoleUpdateRequest,
    RootPathError,
    ServiceError,
    load_permission_registry,
)
from wharttest_contracts import registries as _registries

from .common import (
    _REQUEST_IDENTITY_CTX,
    PERMISSION_MENU_ORDER,
    PROJECT_VISIBILITY_SCOPE,
    RETAINED_LEGACY_PERMISSIONS,
    ROLES_CATALOG,
    permission_menu,
)

logger = logging.getLogger("wharttest.identity.permissions")

_LEGACY_BUILTIN_ROLE_IDS: frozenset[str] = frozenset({"lead", "tester", "security", "viewer"})


# ---------------------------------------------------------------------------------------------
# 操作级权限点与旧模块级点的兼容映射。单一事实源是 docs/PERMISSION-REGISTRY.yaml 的 replacedBy
# （契约见 docs/CONTRACTS-v1.md C4.3，冻结清单见 docs/PERMISSION-ACTIONS.md）。
# ---------------------------------------------------------------------------------------------

# 不蕴含同资源 view 的动作：view / read 本身是查看；exec / decide 是执行类，沿用既有口径
# （node.exec 持有者列节点靠路由的 any 口径，approval.decide 不含 approval.view）。
_ACTIONS_WITHOUT_IMPLIED_VIEW: frozenset[str] = frozenset({"view", "read", "exec", "decide"})
_REGISTRY_FILENAME = "PERMISSION-REGISTRY.yaml"
# 不对应权限点的历史展示能力位：仅平台管理员（'*'）与既有的派生关系发布。
_LEGACY_DISPLAY_CAPABILITIES: tuple[str, ...] = ("export", "ai.chat", "dashboard.audit", "dashboard.token")


@dataclass(frozen=True)
class _PermissionIndex:
    """注册表的操作级视图。

    resource / action / replacedBy 是注册表的新增字段，contracts 的条目模型尚未登记，这里从同一份
    注册表原样读取，不另写第二份映射。
    """

    resources: Mapping[str, str]
    actions: Mapping[str, str]
    replaced_by: Mapping[str, tuple[str, ...]]
    # 旧点 → 换算后的操作级点（传递闭包，如 plugin.manage → ai.model.manage → ai.model.*）。
    expansion: Mapping[str, frozenset[str]]
    # 管理类动作 → 同资源 view 点（如 project.repo.manage → project.repo.view）。
    implied_view: Mapping[str, str]
    # 未废弃的点，注册表顺序。
    live: tuple[str, ...]
    # 带 replacedBy 的旧模块级点，注册表顺序。
    aliases: tuple[str, ...]


_EMPTY_PERMISSION_INDEX = _PermissionIndex({}, {}, {}, {}, {}, (), ())


@lru_cache(maxsize=8)
def _registry_path(root_env: str, docs_env: str) -> Path | None:
    """注册表路径走 contracts 的同一解析入口；按两个环境变量记忆，避免每次鉴权都重新探测仓库根。"""
    try:
        return _registries.default_docs_dir() / _REGISTRY_FILENAME
    except RootPathError:
        return None


def _registry_stamp() -> tuple[str, int, int]:
    """注册表文件标识（路径 + mtime + 大小）：文件变了就重建索引，与 load_permission_registry 同样新鲜。"""
    path = _registry_path(os.environ.get("WHARTTEST_ROOT", ""), os.environ.get("WHARTTEST_DOCS_DIR", ""))
    if path is None:
        return ("", -1, -1)
    try:
        stat = path.stat()
    except OSError:
        return (str(path), -1, -1)
    return (str(path), stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=8)
def _build_permission_index(stamp: tuple[str, int, int]) -> _PermissionIndex:
    if stamp[1] < 0:
        return _EMPTY_PERMISSION_INDEX
    try:
        raw = yaml.safe_load(Path(stamp[0]).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        # 读不到注册表时不放行任何旧点别名（fail-closed）；需要完整注册表的路由仍由
        # load_permission_registry 抛出真实错误。
        logger.warning("权限注册表不可读，旧权限点别名暂不放行：%s", stamp[0])
        return _EMPTY_PERMISSION_INDEX
    resources: dict[str, str] = {}
    actions: dict[str, str] = {}
    replaced_by: dict[str, tuple[str, ...]] = {}
    live: list[str] = []
    for entry in raw.get("permissions") or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("point"), str):
            continue
        point = entry["point"]
        resource, _, action = point.rpartition(".")
        resources[point] = entry["resource"] if isinstance(entry.get("resource"), str) else resource
        actions[point] = entry["action"] if isinstance(entry.get("action"), str) else action
        if not entry.get("deprecated"):
            live.append(point)
        targets = entry.get("replacedBy")
        if isinstance(targets, list) and targets:
            replaced_by[point] = tuple(str(target) for target in targets)
    canonical = {point for point in live if point not in replaced_by}
    expansion: dict[str, frozenset[str]] = {}
    for alias, targets in replaced_by.items():
        resolved: set[str] = set()
        pending = list(targets)
        while pending:
            target = pending.pop()
            if target in resolved:
                continue
            resolved.add(target)
            pending.extend(replaced_by.get(target, ()))
        expansion[alias] = frozenset(point for point in resolved if point in canonical)
    implied_view: dict[str, str] = {}
    for point in canonical:
        if actions[point] in _ACTIONS_WITHOUT_IMPLIED_VIEW:
            continue
        view_point = f"{resources[point]}.view"
        if view_point in canonical:
            implied_view[point] = view_point
    return _PermissionIndex(
        resources=resources,
        actions=actions,
        replaced_by=replaced_by,
        expansion=expansion,
        implied_view=implied_view,
        live=tuple(live),
        aliases=tuple(point for point in live if point in replaced_by),
    )


def _permission_index() -> _PermissionIndex:
    return _build_permission_index(_registry_stamp())


class _LegacyExpansion(Mapping[str, frozenset[str]]):
    """旧模块级权限点 → 换算后的全部操作级点（传递闭包）。"""

    __slots__ = ()

    def __getitem__(self, point: str) -> frozenset[str]:
        return _permission_index().expansion[point]

    def __iter__(self) -> Iterator[str]:
        return iter(_permission_index().expansion)

    def __len__(self) -> int:
        return len(_permission_index().expansion)

    def __contains__(self, point: object) -> bool:
        return isinstance(point, str) and point in _permission_index().expansion


LEGACY_EXPANSION: Mapping[str, frozenset[str]] = _LegacyExpansion()


def _expand_alias_points(points: Iterable[str]) -> set[str]:
    """只做别名展开（API Key 范围用）：范围是收窄层，精确等于旧范围名原有的能力，不补蕴含的 view。"""
    expansion = _permission_index().expansion
    resolved: set[str] = set()
    for point in points:
        resolved |= expansion.get(point, {point})
    return resolved


def _normalize_permission_points(points: Iterable[str]) -> set[str]:
    """角色的生效权限集（幂等）：别名展开 + 管理类动作蕴含同资源 view；'*' 原样保留。"""
    resolved = _expand_alias_points(points)
    implied_view = _permission_index().implied_view
    return resolved | {implied_view[point] for point in resolved if point in implied_view}


def _is_granted(point: str, perms: set[str]) -> bool:
    """权限判定的唯一口径：直接持有 / '*' / 完整持有旧模块级点换算出的全部操作级点（过渡期放行一版）。

    旧点只认「完整持有」：只拿模块里单个按钮的新角色不得借此通过尚未迁移的模块级校验。
    """
    if "*" in perms or point in perms:
        return True
    return point in LEGACY_EXPANSION and LEGACY_EXPANSION[point] <= perms


class IdentityRolesPermissionsMixin:
    """Role CRUD, grantable-permission validation, permission matrix, principals, and UI capabilities.

    权限点的生效口径（操作级点 + 旧模块级别名换算）见模块级的 ``LEGACY_EXPANSION`` 与 ``_is_granted``。
    """

    if TYPE_CHECKING:
        _users: dict[str, dict[str, Any]]
        _roles: dict[str, RoleRecord]
        current_role: str
        current_user_id: str
        current_display_name: str
        current_email: str
        current_tenant_id: str
        current_org_id: str

        def list_projects(
            self,
            filter: ProjectFilter | None = None,
            *,
            tenant_id: str | None = None,
            apply_scope: bool = True,
        ) -> list[Project]: ...

    def role_label(self, role_id: str) -> str:
        role_obj = self._roles.get(role_id)
        if role_obj is not None:
            return role_obj.name
        return str(ROLES_CATALOG.get(role_id, {}).get("label", role_id))

    def _resolve_role_id(self, role_ref: str) -> str:
        ref = (role_ref or "").strip()
        if ref in self._roles:
            return ref
        low = ref.lower()
        for rid, role in self._roles.items():
            if rid.lower() == low or role.code.lower() == low:
                return rid
        if ref in ROLES_CATALOG:
            return ref
        for rid in ROLES_CATALOG:
            if rid.lower() == low:
                return rid
        raise ServiceError("role_not_found", f"Unknown role: {role_ref!r}", http_status=404)

    def _role_permissions_for(self, role_id: str) -> set[str]:
        role_obj = self._roles.get(role_id)
        if role_obj is not None:
            return set(role_obj.permissions)
        return set(ROLES_CATALOG.get(role_id, {}).get("permissions", set()))

    def _is_platform_admin(self) -> bool:
        return "*" in self.permissions_set()

    def _role_has_wildcard(self, role_id: str) -> bool:
        """角色是否拥有全平台权限（'*'），用于"最后一名管理员"类保护。"""
        return "*" in self._role_permissions_for(role_id)

    def current_role_exists(self) -> bool:
        """当前会话绑定的角色是否仍存在；不存在时权限判定给出可排查的 role_missing 错误。"""
        role_id = self.current_role
        return role_id in self._roles or role_id in ROLES_CATALOG

    @staticmethod
    def _active_permission_points() -> set[str]:
        """允许授予与保留的权限点：注册表未废弃的点（操作级点与带 replacedBy 的旧模块级别名）+ 保留的已下线点（case.write）。

        其它 deprecated 点仅用于兼容历史角色数据，不再允许新授予，并会在快照恢复时被清理。
        """
        registry = load_permission_registry()
        points = {entry.point for entry in registry.permissions if not entry.deprecated}
        return points | set(RETAINED_LEGACY_PERMISSIONS)

    def _validate_permission_points(self, points: Iterable[str]) -> list[str]:
        """校验权限点合法并换算为操作级点：非法点返回 invalid_permission_point；'*' 由调用方按平台管理员单独判定。

        旧模块级点（注册表带 replacedBy）与保留的已下线点仍可提交：别名在返回值里展开为全部操作级点，
        并补齐管理类动作蕴含的同资源 view；调用方以返回值落库，保存即回写新点。
        """
        normalized = list(dict.fromkeys(str(point) for point in (points or []) if str(point)))
        active = self._active_permission_points()
        invalid = sorted({point for point in normalized if point != "*" and point not in active})
        if invalid:
            raise ServiceError(
                "invalid_permission_point",
                f"无效的权限点：{', '.join(invalid)}",
                data={"invalidPermissions": invalid},
                http_status=400,
            )
        return sorted(_normalize_permission_points(normalized))

    def _require_grantable_permissions(self, requested: Iterable[str], *, message: str) -> None:
        """授予/回收权限时，请求的权限点必须全部落在操作者自身权限集内（操作者含 '*' 时不受限）。

        请求里的旧模块级点按换算结果比对：持有拆分后全部操作级点的操作者，等价于仍持有该旧点。
        """
        own = self.permissions_set()
        if "*" in own:
            return
        # 按请求里写的点名报缺失（可读性），判定按换算结果：逐点看它的全部操作级点是否都在自身权限集内。
        missing = sorted(
            str(point)
            for point in requested
            if point and not _expand_alias_points([str(point)]) <= own
        )
        if missing:
            raise ServiceError(
                "insufficient_privilege",
                f"{message}：{', '.join(missing)}",
                data={"missingPermissions": missing},
                http_status=403,
            )

    def _user_counts_by_role(self) -> dict[str, int]:
        """按真实用户归属统计各角色成员数（与 /api/v1/users 的 summary.totalMembers 同口径）。"""
        counts: dict[str, int] = {}
        for user in self._users.values():
            if user.get("tenantId") != self.current_tenant_id:
                continue
            role_id = str(user.get("role") or "")
            if role_id:
                counts[role_id] = counts.get(role_id, 0) + 1
        return counts

    def _sync_role_member_counts(self) -> dict[str, int]:
        """把角色记录里的 member_count 回填为真实用户归属统计，保证角色页与用户页口径一致。"""
        counts = self._user_counts_by_role()
        for role_id, role in self._roles.items():
            role.member_count = counts.get(role_id, 0)
        return counts

    def sanitize_legacy_roles(self) -> bool:
        """清理历史库快照里残留的旧预置内置角色与已下线业务域权限点/审批标签，并把旧模块级权限点换算为操作级点。"""
        reg = load_permission_registry()
        retained_entries = [
            entry
            for entry in reg.permissions
            if not entry.deprecated or entry.point in RETAINED_LEGACY_PERMISSIONS
        ]
        deprecated_points = {
            entry.point
            for entry in reg.permissions
            if entry.deprecated and entry.point not in RETAINED_LEGACY_PERMISSIONS
        }
        active_points = {entry.point for entry in retained_entries}
        point_domains = {entry.point: entry.domain for entry in retained_entries}
        domain_labels = {
            "project": "项目管理",
            "identity": "平台治理",
            "approval": "审批中心",
            "platform": "平台治理",
            "case": "平台治理",
        }
        active_approvals = {"plugin.install", "ai.tool.high_risk", "data.export"}
        bound_roles = {str(u.get("role") or "") for u in self._users.values()}
        changed = False

        for rid in list(_LEGACY_BUILTIN_ROLE_IDS):
            role = self._roles.get(rid)
            if role is not None and role.role_type == "内置":
                if rid not in bound_roles:
                    self._roles.pop(rid, None)
                    changed = True
                else:
                    role.role_type = "自定义"
                    changed = True

        for rid, role in self._roles.items():
            cleaned_approvals = [a for a in role.approval_scope if a in active_approvals]
            if cleaned_approvals != role.approval_scope:
                role.approval_scope = cleaned_approvals
                changed = True
            if rid == "admin" or "*" in role.permissions:
                continue
            had_deprecated = any(p in deprecated_points for p in role.permissions)
            cleaned_perms = [p for p in role.permissions if p in active_points]
            if not cleaned_perms and had_deprecated and rid in _LEGACY_BUILTIN_ROLE_IDS:
                cleaned_perms = ["project.view"]
            stored = sorted(set(role.permissions))
            cleaned_changed = sorted(set(cleaned_perms)) != stored
            # 旧模块级点在内存态换算为操作级点（加载即展开）；清洗结果由持久化层立刻回写，
            # 下次恢复拿到的已是新点，幂等。只是换算时不动 module_tags（它是展示标签，不是授权）。
            expanded_perms = sorted(_normalize_permission_points(cleaned_perms))
            # WHTEST-1319 升级兼容：plugin.data.write 有意不在 project.write 的 replacedBy 里
            # （新授予一律单独勾选），但升级前的存量角色按旧口径本来就能写插件数据——旧内置插件
            # 清单的写动作声明的是 project.write。加载即补授，避免升级后非管理员角色在四个内置
            # 插件里全部写操作 403。仍持有别名（尚未换算的存量库）或已换算出完整项目写换算集的
            # 角色都视为存量项目写角色；只持部分项目点的新式角色不在其列。要收回插件数据写，
            # 收窄任一项目写点即可退出本兼容判定。
            legacy_project_write = LEGACY_EXPANSION.get("project.write", frozenset())
            if (
                legacy_project_write
                and "plugin.data.write" not in expanded_perms
                and (
                    "project.write" in cleaned_perms
                    or legacy_project_write <= set(expanded_perms)
                )
            ):
                expanded_perms = sorted({*expanded_perms, "plugin.data.write"})
            if cleaned_changed or expanded_perms != stored:
                role.permissions = expanded_perms
                if cleaned_changed:
                    tags: list[str] = []
                    for point in role.permissions:
                        label = domain_labels.get(point_domains.get(point, ""), "")
                        if label and label not in tags:
                            tags.append(label)
                    role.module_tags = tags or (["项目管理"] if role.permissions else [])
                changed = True
        return changed

    def list_roles(
        self,
        *,
        keyword: str | None = None,
        role_type: str | None = None,
    ) -> dict[str, Any]:
        counts = self._sync_role_member_counts()
        items = [r.model_copy(deep=True) for r in self._roles.values()]
        if keyword:
            kw = keyword.strip().lower()
            items = [
                r
                for r in items
                if kw in r.name.lower() or kw in r.code.lower() or kw in r.id.lower()
            ]
        if role_type:
            norm = (
                "内置"
                if role_type in ("内置", "builtin")
                else ("自定义" if role_type in ("自定义", "custom") else role_type)
            )
            items = [r for r in items if r.role_type == norm]
        return {
            "items": [r.model_dump(by_alias=True) for r in items],
            "total": len(items),
            "totalMembers": sum(counts.values()),
        }

    def create_role(self, req: RoleCreateRequest) -> RoleRecord:
        name = req.name.strip()
        if not name:
            raise ServiceError("invalid_role_name", "角色名称不能为空", http_status=400)
        code = req.code.strip().lower() if req.code else f"role_{uuid4().hex[:6]}"
        role_id = code.replace("-", "_")
        if role_id in self._roles or any(r.code.lower() == code for r in self._roles.values()):
            raise ServiceError("conflict", f"角色编码 {code!r} 已存在", http_status=409)

        requested = list(req.permissions) if req.permissions else ["project.view"]
        if "*" in requested and not self._is_platform_admin():
            raise ServiceError(
                "permission_denied", "仅平台管理员可创建全权限角色 (*)", http_status=403
            )
        perms = self._validate_permission_points(requested)
        # 越权校验拿请求里写的点名（报缺时可读），判定在内部按换算结果做。
        self._require_grantable_permissions(requested, message="不能授予超出自身权限范围的权限")
        tags = list(req.module_tags) if req.module_tags else ["项目管理"]
        role = RoleRecord(
            id=role_id,
            code=code,
            name=name,
            role_type="自定义",
            # data_scope 已废弃语义：项目可见性统一按"自建或参与"判定；字段保留仅为契约/老快照兼容。
            data_scope=req.data_scope,
            approval_scope=list(req.approval_scope),
            member_count=0,
            permissions=sorted(set(perms)),
            module_tags=tags,
            # assignable 已废弃：任何角色都可分配给成员；字段恒为 True，仅为契约/老快照兼容。
            assignable=True,
            description=req.description or f"{name}自定义角色",
        )
        self._roles[role_id] = role
        self._sync_role_member_counts()
        return role.model_copy(deep=True)

    def update_role(self, role_id: str, req: RoleUpdateRequest) -> RoleRecord:
        role = self._roles.get(role_id)
        if not role:
            role = next(
                (r for r in self._roles.values() if r.name == role_id or r.code == role_id),
                None,
            )
        if not role:
            raise ServiceError("role_not_found", f"Role {role_id!r} not found", http_status=404)

        if (
            role.id == "admin"
            or "*" in role.permissions
            or (req.permissions is not None and "*" in req.permissions)
        ) and not self._is_platform_admin():
            raise ServiceError(
                "permission_denied", "仅平台管理员可修改管理员或全权限角色", http_status=403
            )

        if req.name is not None:
            role.name = req.name.strip()
        if req.data_scope is not None:
            # 兼容保留（前端仍可回显/保存），但不再影响项目可见性。
            role.data_scope = req.data_scope
        if req.approval_scope is not None:
            role.approval_scope = list(req.approval_scope)
        if req.permissions is not None:
            if role.id == "admin" and "*" not in req.permissions:
                raise ServiceError(
                    "builtin_admin_immutable", "内置管理员必须保留全部权限 (*)", http_status=400
                )
            granted = self._validate_permission_points(req.permissions)
            # WHTEST-1045：编辑「自己绑定的角色」时不做权限子集校验。操作者自身权限集就是这个角色的
            # 权限集，删除模块权限会立刻缩小自身权限集，导致紧接着的「恢复」被判为越权而永远无法还原
            # （删得掉、加不回的死锁）。持有 role.manage 即可配置自身角色的模块权限；'*' 与内置管理员
            # 仍由上面的平台管理员闸门单独拦截，编辑他人角色的子集校验保持不变（防越权铸造）。
            if role.id != self.current_role:
                self._require_grantable_permissions(req.permissions, message="不能授予超出自身权限范围的权限")
            role.permissions = sorted(set(granted))
        if req.module_tags is not None:
            role.module_tags = list(req.module_tags)
        # assignable 已废弃：不再据此限制角色分配，也不接受修改（字段仅为契约/老快照兼容）。
        if req.description is not None:
            role.description = req.description
        self._sync_role_member_counts()
        return role.model_copy(deep=True)

    def delete_role(self, role_id: str) -> dict[str, Any]:
        role = self._roles.get(role_id)
        if not role:
            raise ServiceError("role_not_found", f"Role {role_id!r} not found", http_status=404)
        if role.id == "admin" or role.role_type == "内置":
            raise ServiceError(
                "builtin_role_immutable", f"系统角色 {role.name!r} 不可删除", http_status=400
            )
        self._require_grantable_permissions(
            self._role_permissions_for(role.id),
            message=f"不能删除权限范围超出自身的角色 {role.name!r}",
        )
        if any(
            u.get("tenantId") == self.current_tenant_id and u.get("role") == role_id
            for u in self._users.values()
        ):
            raise ServiceError(
                "role_in_use", "仍有成员绑定该角色，请先调整成员角色后再删除", http_status=409
            )
        self._roles.pop(role_id, None)
        return {"ok": True, "deletedRoleId": role_id}

    def permission_matrix(self, *, include_deprecated: bool = False) -> dict[str, Any]:
        """权限矩阵：permissions 平铺列表（兼容）+ tree 三级树（menu → resource → actions）。

        平铺列表每行在原有字段上追加 resource / action / deprecated / legacyAlias / replacedBy，
        并带上注册表的 descriptionEn（英文界面的角色权限树用它；未登记为空串）；旧模块级
        别名（带 replacedBy 的条目）留在平铺列表里供兼容方识别，但不进三级树（树只提供操作级点）。
        角色是否持有按生效权限集判定（含别名换算），与 allowed() 同口径。
        """
        reg = load_permission_registry()
        index = _permission_index()
        roles_list = [r.model_dump(by_alias=True) for r in self._roles.values()]
        effective = {
            rid: _normalize_permission_points(role.permissions) for rid, role in self._roles.items()
        }
        matrix_rows: list[dict[str, Any]] = []
        for entry in reg.permissions:
            if (
                entry.deprecated
                and not include_deprecated
                and entry.point not in RETAINED_LEGACY_PERMISSIONS
            ):
                continue
            fallback_resource, _, fallback_action = entry.point.rpartition(".")
            matrix_rows.append(
                {
                    "point": entry.point,
                    "domain": entry.domain,
                    "menu": permission_menu(entry),
                    "description": entry.description,
                    "descriptionEn": entry.description_en,
                    "owner": entry.owner,
                    "grants": {
                        rid: "*" in role.permissions or _is_granted(entry.point, effective[rid])
                        for rid, role in self._roles.items()
                    },
                    "resource": index.resources.get(entry.point, fallback_resource),
                    "action": index.actions.get(entry.point, fallback_action),
                    "deprecated": entry.deprecated,
                    "legacyAlias": entry.point in index.expansion,
                    "replacedBy": list(index.replaced_by.get(entry.point, ())),
                }
            )
        # 按侧栏主菜单顺序聚组（稳定排序，组内保持注册表顺序），menu 为 null 的排最后。
        menu_rank = {menu: index_ for index_, menu in enumerate(PERMISSION_MENU_ORDER)}
        matrix_rows.sort(key=lambda row: menu_rank.get(row["menu"], len(PERMISSION_MENU_ORDER)))

        # 三级树只收操作级点：menu → resource → actions，资源按首次出现的注册表顺序，动作保持注册表顺序。
        tree: list[dict[str, Any]] = []
        by_menu: dict[str, dict[str, Any]] = {}
        by_resource: dict[tuple[str, str], dict[str, Any]] = {}
        for row in matrix_rows:
            if row["menu"] is None or row["legacyAlias"]:
                continue
            menu_node = by_menu.get(row["menu"])
            if menu_node is None:
                menu_node = {"menu": row["menu"], "resources": []}
                by_menu[row["menu"]] = menu_node
                tree.append(menu_node)
            resource_key = (row["menu"], row["resource"])
            resource_node = by_resource.get(resource_key)
            if resource_node is None:
                resource_node = {
                    "resource": row["resource"],
                    "domain": row["domain"],
                    "actions": [],
                }
                by_resource[resource_key] = resource_node
                menu_node["resources"].append(resource_node)
            resource_node["actions"].append(
                {
                    "point": row["point"],
                    "action": row["action"],
                    "description": row["description"],
                    "descriptionEn": row["descriptionEn"],
                    "owner": row["owner"],
                    "grants": row["grants"],
                }
            )
        return {
            "roles": roles_list,
            "permissions": matrix_rows,
            "totalPermissions": len(matrix_rows),
            "tree": tree,
        }

    def list_role_bindings(self, *, include_contact: bool = True) -> list[dict[str, Any]]:
        """成员→角色绑定列表。

        ``include_contact=False`` 面向仅持 role.view 的只读调用方：只保留成员姓名→角色映射，
        不含邮箱与组织归属——成员通讯录与组织架构属敏感信息，仅管理态保留（WHTEST-735）。
        """
        bindings: list[dict[str, Any]] = []
        for u in self._users.values():
            if u.get("tenantId") == self.current_tenant_id:
                role_obj = self._roles.get(u["role"])
                binding = {
                    "userId": u["id"],
                    "displayName": u["displayName"],
                    "email": u["email"],
                    "roleId": u["role"],
                    "roleName": role_obj.name if role_obj else u["role"],
                    "orgId": u.get("orgId", ""),
                    "orgName": u.get("orgName", ""),
                    "dataScope": role_obj.data_scope if role_obj else "本项目",
                }
                if not include_contact:
                    for field in ("email", "orgId", "orgName"):
                        binding.pop(field)
                bindings.append(binding)
        return bindings

    def set_role(self, role: str) -> Principal:
        role_id = self._resolve_role_id(role)
        self.current_role = role_id
        self.current_user_id = f"u-{role_id}"
        user = self._users.get(self.current_user_id)
        role_label = (
            self._roles[role_id].name
            if role_id in self._roles
            else ROLES_CATALOG[role_id]["label"]
        )
        self.current_display_name = user["displayName"] if user else role_label
        self.current_email = user["email"] if user else f"{role_id}@example.com"
        self.current_org_id = user.get("orgId", "") if user else ""
        return self.current_principal()

    def permissions_set(self) -> set[str]:
        perms = _normalize_permission_points(self._role_permissions_for(self.current_role))
        ctx = _REQUEST_IDENTITY_CTX.get()
        if ctx is not None and ctx.api_key_scopes is not None:
            if "*" in ctx.api_key_scopes:
                return perms
            # API Key 范围是收窄层：旧范围名只做别名展开（精确等于旧范围原有的能力），不补蕴含的 view。
            scopes = _expand_alias_points(ctx.api_key_scopes)
            if "*" in perms:
                return scopes
            return perms & scopes
        return perms

    def allowed(self, permission: str | None) -> bool:
        if not permission:
            return True
        return _is_granted(permission, self.permissions_set())

    def ui_capabilities(self) -> list[str]:
        """前端展示能力位（C1）：持有的操作级点原样发布；过渡期同时发布「完整持有」的旧模块级别名。"""
        perms = self.permissions_set()
        index = _permission_index()
        if "*" in perms:
            return [*_LEGACY_DISPLAY_CAPABILITIES, *index.live]
        caps: list[str] = []
        if "project.view" in perms:
            caps.extend(["project.view", "export", "ai.chat"])
        caps.extend(point for point in index.live if point in perms)
        caps.extend(alias for alias in index.aliases if _is_granted(alias, perms))
        if "audit.view" in perms or "dashboard.audit" in perms:
            caps.append("dashboard.audit")
        return list(dict.fromkeys(caps))

    def current_principal(self) -> Principal:
        tenant_projects = [p.id for p in self.list_projects()]
        return Principal(
            user_id=self.current_user_id,
            tenant_id=self.current_tenant_id,
            display_name=self.current_display_name,
            roles=[self.current_role],
            permissions=sorted(self.permissions_set()),
            data_scope={
                "projects": tenant_projects,
                "scope": PROJECT_VISIBILITY_SCOPE,
            },
        )
