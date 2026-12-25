"""Users, organizations, CSV exports, and notification address-book snapshots."""

from __future__ import annotations

import secrets
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from wharttest_contracts import (
    OrganizationCreateRequest,
    OrganizationRecord,
    OrganizationUpdateRequest,
    Project,
    RoleRecord,
    ServiceError,
    SystemConfigModel,
    UserInviteRequest,
    UserRecord,
    UserUpdateRequest,
)

from .avatar_store import (
    delete_user_avatar as delete_user_avatar_blob,
)
from .avatar_store import (
    detect_avatar_media_type,
    user_avatar_seed,
    user_avatar_url,
)
from .avatar_store import (
    read_user_avatar as read_user_avatar_blob,
)
from .avatar_store import (
    write_user_avatar as write_user_avatar_blob,
)
from .common import LEGACY_USER_CREATED_AT, ROLES_CATALOG, hash_password

_USER_SORT_KEYS: frozenset[str] = frozenset(
    {"displayName", "email", "role", "orgName", "status", "createdAt", "lastLoginAt"}
)
_USER_DEFAULT_SORT = "createdAt"
_USER_DEFAULT_SORT_DIR = "desc"


def _user_sort_timestamp(value: object) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None


class IdentityUsersOrgsMixin:
    """User directory, invitations, organization hierarchy, and notification recipient snapshots."""

    if TYPE_CHECKING:
        _users: dict[str, dict[str, Any]]
        _user_seq: int
        _organizations: dict[str, OrganizationRecord]
        _org_seq: int
        _roles: dict[str, RoleRecord]
        _projects: dict[str, Project]
        current_user_id: str
        current_display_name: str
        current_tenant_id: str

        def _find_user_by_email(self, email: str) -> dict[str, Any] | None: ...
        def _validate_password_strength(self, password: str) -> str: ...
        def _generate_temp_password(self, length: int = 12) -> str: ...
        def _resolve_role_id(self, role_ref: str) -> str: ...
        def _role_has_wildcard(self, role_id: str) -> bool: ...
        def _require_user_action(self, action: str) -> None: ...
        def _has_other_usable_admin(self, user_id: str) -> bool: ...
        def _usable_admin_ids(self, *, exclude_user_id: str | None = None) -> list[str]: ...
        def _ensure_org_move_keeps_admin(self, user_id: str, org: OrganizationRecord) -> None: ...
        def ensure_default_organization(self) -> bool: ...
        def _role_permissions_for(self, role_id: str) -> set[str]: ...
        def _require_grantable_permissions(
            self, requested: Iterable[str], *, message: str
        ) -> None: ...
        def _sync_role_member_counts(self) -> dict[str, int]: ...
        def _sync_project_member_display_name(
            self, user_id: str, old_name: str, new_name: str
        ) -> None: ...
        def _remove_user_project_memberships(self, user_id: str) -> None: ...
        def _delete_user_api_keys(self, user_id: str) -> int: ...
        def _revoke_user_sessions(
            self, user_id: str, *, keep_session_id: str | None = None
        ) -> None: ...
        def _ensure_org_disable_keeps_admin(self, org: OrganizationRecord) -> None: ...
        def _descendant_org_ids(self, root_org_id: str) -> set[str]: ...
        def get_system_config(self) -> SystemConfigModel: ...

    def _ensure_user_created_at(self, raw: dict[str, Any]) -> str:
        """存量兼容（旧快照恢复的用户没有 createdAt）：首次读取时回填可读的部署基线时间。

        回填直接写回 raw，下一次 L1 快照落盘就会带上该字段（幂等：已有值绝不覆盖）。
        新邀请用户在创建时就写真实时间戳，不会走到这条回填路径。
        """
        value = str(raw.get("createdAt") or "").strip()
        if value:
            return value
        raw["createdAt"] = LEGACY_USER_CREATED_AT
        return LEGACY_USER_CREATED_AT

    def _to_user_record(self, raw: dict[str, Any]) -> UserRecord:
        role_code = raw["role"]
        role_obj = self._roles.get(role_code)
        role_label = (
            role_obj.name if role_obj else ROLES_CATALOG.get(role_code, {}).get("label", role_code)
        )
        return UserRecord(
            id=raw["id"],
            tenant_id=raw["tenantId"],
            email=raw["email"],
            display_name=raw["displayName"],
            role=role_code,
            role_label=role_label,
            org_id=raw.get("orgId", ""),
            org_name=raw.get("orgName", ""),
            status=raw.get("status", "active"),
            presence=raw.get("presence", "在线"),
            last_active_label=raw.get("lastActiveLabel", "刚刚"),
            last_login_at=raw.get("lastLoginAt", ""),
            created_at=self._ensure_user_created_at(raw),
            avatar_url=user_avatar_url(raw),
            avatar_seed=user_avatar_seed(raw),
        )

    def list_users(
        self,
        *,
        tenant_id: str | None = None,
        keyword: str | None = None,
        org: str | None = None,
        role: str | None = None,
        presence: str | None = None,
        status: str | None = None,
        sort_by: str = "createdAt",
        sort_dir: str = "desc",
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        effective_tenant = tenant_id or self.current_tenant_id
        records = [
            self._to_user_record(u)
            for u in self._users.values()
            if u.get("tenantId") == effective_tenant
        ]
        admin_count = sum(1 for r in records if r.role == "admin")
        online_count = sum(1 for r in records if r.presence == "在线")

        filtered = records
        if keyword:
            kw = keyword.strip().lower()
            filtered = [
                r for r in filtered if kw in r.display_name.lower() or kw in r.email.lower()
            ]
        if org:
            filtered = [r for r in filtered if r.org_name == org or r.org_id == org]
        if role:
            role_q = role.strip().lower()
            resolved_filter_id: str | None = None
            try:
                resolved_filter_id = self._resolve_role_id(role)
            except ServiceError:
                resolved_filter_id = None
            filtered = [
                r
                for r in filtered
                if r.role == role
                or (resolved_filter_id is not None and r.role == resolved_filter_id)
                or r.role_label == role
                or role in r.role_label
                or (self._roles.get(r.role) is not None and self._roles[r.role].code.lower() == role_q)
            ]
        if presence:
            filtered = [r for r in filtered if r.presence == presence]
        if status:
            filtered = [r for r in filtered if r.status == status]

        # 白名单外的 sort_by / sort_dir 一律回落默认排序（创建时间倒序），绝不拼进 SQL / 比较器。
        sort_key = sort_by if sort_by in _USER_SORT_KEYS else _USER_DEFAULT_SORT
        if sort_key != sort_by:
            direction = _USER_DEFAULT_SORT_DIR
        else:
            raw_dir = str(sort_dir or "").strip().lower()
            direction = raw_dir if raw_dir in ("asc", "desc") else _USER_DEFAULT_SORT_DIR
        reverse = direction == "desc"

        # 默认按创建时间倒序（最新创建在前）；缺时间 / 无法解析的存量成员排最后（升序也排最后），
        # 同值保持原顺序（dict 插入序 = 创建序）。排序在分页切片之前做，跨页口径一致。
        if sort_key in ("createdAt", "lastLoginAt"):
            attr = "created_at" if sort_key == "createdAt" else "last_login_at"
            valid: list[tuple[float, UserRecord]] = []
            missing: list[UserRecord] = []
            for rec in filtered:
                stamp = _user_sort_timestamp(getattr(rec, attr))
                if stamp is None:
                    missing.append(rec)
                else:
                    valid.append((stamp, rec))
            valid.sort(key=lambda pair: pair[0], reverse=reverse)
            filtered = [rec for _, rec in valid] + missing
        else:
            text_getters = {
                "displayName": lambda rec: rec.display_name,
                "email": lambda rec: rec.email,
                "role": lambda rec: rec.role_label or rec.role,
                "orgName": lambda rec: rec.org_name,
                "status": lambda rec: rec.status,
            }
            getter = text_getters[sort_key]
            filtered = sorted(
                filtered,
                key=lambda rec: str(getter(rec) or "").casefold(),
                reverse=reverse,
            )

        total = len(filtered)
        start = max(0, (page - 1) * page_size)
        sliced = filtered[start : start + page_size]
        return {
            "items": [r.model_dump(by_alias=True) for r in sliced],
            "total": total,
            "page": page,
            "pageSize": page_size,
            "summary": {
                "totalMembers": len(records),
                "adminCount": admin_count,
                "onlineCount": online_count,
            },
        }

    def _invite_user_internal(self, req: UserInviteRequest) -> tuple[UserRecord, str | None]:
        self._require_user_action("invite")
        email = req.email.strip().lower()
        if not email or "@" not in email:
            raise ServiceError("invalid_email", "请输入有效的邮箱地址", http_status=400)
        if self._find_user_by_email(email):
            raise ServiceError(
                "conflict", f"User with email {email!r} already exists", http_status=409
            )

        role_ref = (req.role or "").strip()
        if not role_ref:
            raise ServiceError("role_required", "请为新用户选择角色", http_status=400)
        role_id = self._resolve_role_id(role_ref)
        # 统一口径（WHTEST-1243，产品裁决「权限树里勾选了这个权限，他就有这个权限」）：邀请时授予
        # 哪个角色只看 user.create——含管理员 / 含 '*' 的角色不再追加「仅平台管理员可分配」与「不得
        # 超出自身权限范围」两道按目标角色判定的闸门。邀请建的是新账号，不改变操作者自身的权限；
        # 防自我提权只收口在「给自己改绑角色」（update_user）。

        temp_password: str | None = None
        if req.initial_password is not None and req.initial_password.strip():
            raw_pwd = self._validate_password_strength(req.initial_password)
        else:
            raw_pwd = self._generate_temp_password()
            temp_password = raw_pwd

        org_ref = (req.org_name or "").strip()
        if org_ref:
            org_obj = next(
                (
                    o
                    for o in self._organizations.values()
                    if o.tenant_id == self.current_tenant_id
                    and (o.name == org_ref or o.code == org_ref or o.id == org_ref)
                ),
                None,
            )
            if org_obj is None:
                raise ServiceError(
                    "org_not_found", f"Organization {req.org_name!r} not found", http_status=404
                )
            org_id = org_obj.id
            org_name = org_obj.name
        else:
            org_id = ""
            org_name = ""

        self._user_seq += 1
        uid = f"u-inv-{self._user_seq:03d}"
        display_name = req.display_name.strip() or email.split("@")[0]
        raw = {
            "id": uid,
            "tenantId": self.current_tenant_id,
            "email": email,
            "displayName": display_name,
            "role": role_id,
            "orgId": org_id,
            "orgName": org_name,
            "status": "active",
            "presence": "离线",
            "lastActiveLabel": "刚刚受邀",
            "passwordHash": hash_password(raw_pwd),
            "mfaEnabled": False,
            "mfaSecret": None,
            "recoveryCodes": [],
            "lastLoginAt": "",
            "createdAt": datetime.now(UTC).isoformat(),
            "avatarSeed": secrets.token_hex(6),
            "avatarRev": "",
        }
        self._users[uid] = raw
        self._sync_role_member_counts()
        self._sync_org_member_counts()
        return self._to_user_record(raw), temp_password

    def invite_user(self, req: UserInviteRequest) -> UserRecord:
        record, _ = self._invite_user_internal(req)
        return record

    def invite_user_payload(self, req: UserInviteRequest) -> dict[str, Any]:
        record, temp_password = self._invite_user_internal(req)
        payload = record.model_dump(by_alias=True)
        if temp_password is not None:
            payload["temporaryPassword"] = temp_password
        return payload

    def update_user(self, user_id: str, req: UserUpdateRequest) -> UserRecord:
        # 统一口径（WHTEST-1243，产品裁决「权限树里勾选了这个权限，他就有这个权限」）：改名 / 启停 /
        # 换组织 / 改绑角色 / 头像种子只认 user.edit，持有即可维护任意目标账号（含管理员与含 '*' 的
        # 角色）。下面的其余校验都是与权限无关的安全不变量，对任何操作者都在。
        self._require_user_action("update")
        raw = self._users.get(user_id)
        if not raw or raw.get("tenantId") != self.current_tenant_id:
            raise ServiceError("user_not_found", f"User {user_id!r} not found", http_status=404)

        next_role_id: str | None = None
        if req.role is not None:
            next_role_id = self._resolve_role_id(req.role)
        # 目标组织先解析：任何校验通过之前不动账号数据（组织不存在不能留下半截改动）。
        next_org: OrganizationRecord | None = None
        if req.org_name is not None:
            org_ref = req.org_name.strip()
            if org_ref:
                next_org = next(
                    (
                        o
                        for o in self._organizations.values()
                        if o.tenant_id == self.current_tenant_id
                        and (o.name == org_ref or o.code == org_ref or o.id == org_ref)
                    ),
                    None,
                )
                if next_org is None:
                    raise ServiceError(
                        "org_not_found", f"Organization {req.org_name!r} not found", http_status=404
                    )

        if next_role_id is not None and user_id == self.current_user_id:
            # WHTEST-1046：持有 user.edit 即可为「其他成员」改绑任意角色（改绑是成员管理动作，不是给
            # 操作者自己授权）；权限子集校验只保留在「给自己改角色」上，防止自我提权。
            self._require_grantable_permissions(
                self._role_permissions_for(next_role_id),
                message="不能变更到超出自身权限范围的角色",
            )

        if req.status == "disabled" and user_id == self.current_user_id:
            raise ServiceError("cannot_disable_self", "不能停用当前登录账号", http_status=400)

        if self._role_has_wildcard(str(raw.get("role") or "")) and raw.get("status") == "active":
            demoting = next_role_id is not None and not self._role_has_wildcard(next_role_id)
            disabling = req.status == "disabled"
            if (demoting or disabling) and not self._has_other_usable_admin(user_id):
                raise ServiceError(
                    "last_admin_protected", "至少保留一名启用状态的平台管理员", http_status=400
                )

        moving_org = next_org is not None and next_org.id != str(raw.get("orgId") or "")
        if moving_org:
            # 换组织与降级 / 停用同属最后一名管理员保护（WHTEST-1233）：移入已停用组织等同被停用。
            # 组织没变（回填原值）不改变账号可用性，不触发保护。
            self._ensure_org_move_keeps_admin(user_id, next_org)

        next_avatar_seed: str | None = None
        if req.avatar_seed is not None:
            cleaned_seed = req.avatar_seed.strip()
            if len(cleaned_seed) > 64 or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned_seed):
                raise ServiceError("invalid_avatar_seed", "随机头像标识不合法", http_status=400)
            next_avatar_seed = cleaned_seed or secrets.token_hex(6)

        # 以上校验全部通过后才落改动。
        if req.display_name is not None:
            old_name = str(raw.get("displayName") or "")
            new_name = req.display_name.strip()
            raw["displayName"] = new_name
            if new_name and new_name != old_name:
                # WHTEST-756：项目成员行与 Project.owner 存的是姓名快照，改名后必须
                # 按 user_id 同步，否则项目里一直显示旧名字。
                self._sync_project_member_display_name(user_id, old_name, new_name)
        if next_role_id is not None:
            raw["role"] = next_role_id
        if req.org_name is not None:
            if next_org is None:
                raw["orgId"] = ""
                raw["orgName"] = ""
            else:
                raw["orgId"] = next_org.id
                raw["orgName"] = next_org.name
        if req.status is not None:
            raw["status"] = req.status
            if req.status == "disabled":
                raw["presence"] = "离线"
                self._revoke_user_sessions(user_id)
        if req.presence is not None:
            raw["presence"] = req.presence
        if next_avatar_seed is not None:
            raw["avatarSeed"] = next_avatar_seed
        self._sync_role_member_counts()
        self._sync_org_member_counts()
        return self._to_user_record(raw)

    def upload_user_avatar(
        self,
        user_id: str,
        raw_bytes: bytes,
        *,
        content_type: str | None = None,
    ) -> UserRecord:
        # 头像上传 / 删除只认 user.edit，对任意目标账号（含管理员）一致（WHTEST-1243 统一口径）。
        self._require_user_action("avatar")
        raw = self._users.get(user_id)
        if not raw or raw.get("tenantId") != self.current_tenant_id:
            raise ServiceError("user_not_found", f"User {user_id!r} not found", http_status=404)
        media_type = detect_avatar_media_type(raw_bytes, content_type)
        write_user_avatar_blob(
            self,
            tenant_id=str(raw["tenantId"]),
            user_id=user_id,
            media_type=media_type,
            raw_bytes=raw_bytes,
        )
        raw["avatarRev"] = secrets.token_hex(6)
        return self._to_user_record(raw)

    def delete_user_avatar(self, user_id: str) -> UserRecord:
        self._require_user_action("avatar")
        raw = self._users.get(user_id)
        if not raw or raw.get("tenantId") != self.current_tenant_id:
            raise ServiceError("user_not_found", f"User {user_id!r} not found", http_status=404)
        delete_user_avatar_blob(
            self,
            tenant_id=str(raw["tenantId"]),
            user_id=user_id,
        )
        raw["avatarRev"] = ""
        return self._to_user_record(raw)

    def get_user_avatar(self, user_id: str) -> tuple[str, bytes]:
        raw = self._users.get(user_id)
        if not raw or raw.get("tenantId") != self.current_tenant_id:
            raise ServiceError("user_not_found", f"User {user_id!r} not found", http_status=404)
        if not str(raw.get("avatarRev") or "").strip():
            raise ServiceError("avatar_not_found", "用户尚未上传自定义头像", http_status=404)
        loaded = read_user_avatar_blob(
            self,
            tenant_id=str(raw["tenantId"]),
            user_id=user_id,
        )
        if loaded is None:
            raise ServiceError("avatar_not_found", "用户头像文件不存在", http_status=404)
        return loaded

    def delete_user(self, user_id: str) -> dict[str, Any]:
        # 统一口径（WHTEST-1243）：删除只认 user.delete，持有即可删除任意目标账号（含管理员与权限
        # 范围超出自身的角色）；下面两条是与权限无关的安全不变量。
        self._require_user_action("delete")
        raw = self._users.get(user_id)
        if not raw or raw.get("tenantId") != self.current_tenant_id:
            raise ServiceError("user_not_found", f"User {user_id!r} not found", http_status=404)
        if user_id == self.current_user_id:
            raise ServiceError("cannot_delete_self", "不能删除当前登录账号", http_status=400)
        if (
            self._role_has_wildcard(str(raw.get("role") or ""))
            and raw.get("status") == "active"
            and not self._has_other_usable_admin(user_id)
        ):
            raise ServiceError(
                "last_admin_protected", "至少保留一名启用状态的平台管理员", http_status=400
            )
        self._revoke_user_sessions(user_id)
        # WHTEST-1088 / WHTEST-1090：删用户联动清理项目成员行与其签发的 API Key，避免留下
        # 挂着不存在账号的成员名单与无主令牌。
        self._remove_user_project_memberships(user_id)
        self._delete_user_api_keys(user_id)
        delete_user_avatar_blob(self, tenant_id=str(raw["tenantId"]), user_id=user_id)
        self._users.pop(user_id, None)
        self._sync_role_member_counts()
        self._sync_org_member_counts()
        return {"ok": True, "deletedUserId": user_id}

    def export_users_csv(self) -> str:
        self._require_user_action("export")
        lines = ["ID,姓名,邮箱,角色,所属组织,在线状态,账号状态"]
        for u in self._users.values():
            if u.get("tenantId") == self.current_tenant_id:
                rec = self._to_user_record(u)
                lines.append(
                    f"{rec.id},{rec.display_name},{rec.email},{rec.role_label},{rec.org_name},{rec.presence},{rec.status}"
                )
        return "\n".join(lines)

    def list_organizations(
        self,
        *,
        keyword: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        self._sync_org_member_counts()
        items = [
            o.model_copy(deep=True)
            for o in self._organizations.values()
            if o.tenant_id == self.current_tenant_id
        ]
        if keyword:
            kw = keyword.strip().lower()
            items = [
                o
                for o in items
                if kw in o.name.lower() or kw in o.code.lower() or kw in o.leader.lower()
            ]
        if status:
            norm = (
                "启用"
                if status in ("启用", "active")
                else ("停用" if status in ("停用", "disabled") else status)
            )
            items = [o for o in items if o.status == norm]

        root_org = next(
            (
                o
                for o in self._organizations.values()
                if o.tenant_id == self.current_tenant_id and o.is_root
            ),
            None,
        )
        sub_orgs = [
            o
            for o in self._organizations.values()
            if not o.is_root and o.tenant_id == self.current_tenant_id
        ]
        tenant_total_users = sum(
            1 for u in self._users.values() if u.get("tenantId") == self.current_tenant_id
        )
        cfg = self.get_system_config()
        storage_used = float(cfg.storage_used_gb)
        storage_quota = float(cfg.storage_quota_gb)
        storage_pct = (
            min(100, round((storage_used / storage_quota) * 100)) if storage_quota > 0 else 0
        )
        root_summary: dict[str, Any] | None = None
        if root_org is not None:
            root_summary = {
                "code": root_org.code,
                "name": root_org.name,
                "memberCount": tenant_total_users,
                "memberQuota": max(50, tenant_total_users),
                "createdAt": root_org.created_at,
                "storageUsed": f"{storage_used:g} GB",
                "storageQuota": f"{storage_quota:g} GB",
                "storagePercent": storage_pct,
                "subOrganizationsCount": len(sub_orgs),
                "subOrganizations": [
                    {"name": o.name, "memberCount": o.member_count} for o in sub_orgs
                ],
            }
        return {
            "items": [o.model_dump(by_alias=True) for o in items],
            "total": len(items),
            "rootSummary": root_summary,
            "rules": [
                "一个主组织：成员只能归属一个主组织，跨组织协作通过项目成员关系授权，不重复计入人数。",
                "子组织继承可见范围：新建组织默认继承上级组织的项目与资产可见范围。",
                "编码全局唯一：组织编码用于 API、通讯录同步与权限策略。",
            ],
        }

    def _resolve_parent_name_to_id(self, parent_name: str | None) -> str | None:
        """旧客户端兼容（parentName / parent_name）：按租户内组织名称解析上级 ID。

        空名称解析为顶层（None）；名称带「（根）」后缀时剥掉（与快照迁移同语义）；
        解析不到直接 400 invalid_parent_org，绝不静默忽略（与 parent_id 不存在的口径一致）。
        """
        cleaned = str(parent_name or "").replace("（根）", "").strip()
        if not cleaned:
            return None
        resolved = next(
            (
                candidate.id
                for candidate in self._organizations.values()
                if candidate.tenant_id == self.current_tenant_id and candidate.name == cleaned
            ),
            None,
        )
        if resolved is None:
            raise ServiceError("invalid_parent_org", "上级组织不存在", http_status=400)
        return resolved

    def create_organization(self, req: OrganizationCreateRequest) -> OrganizationRecord:
        name = req.name.strip()
        if not name:
            raise ServiceError("invalid_org_name", "组织名称不能为空", http_status=400)
        self._org_seq += 1
        if req.code.strip():
            code = req.code.strip().upper()
        else:
            code = f"ORG-{self._org_seq + 2040}"
            while code in self._organizations or any(
                o.code.upper() == code for o in self._organizations.values()
            ):
                self._org_seq += 1
                code = f"ORG-{self._org_seq + 2040}"
        if any(o.code.upper() == code for o in self._organizations.values()):
            raise ServiceError(
                "conflict", f"组织编码 {code!r} 已存在，编码必须全局唯一", http_status=409
            )
        if any(
            o.name == name and o.tenant_id == self.current_tenant_id
            for o in self._organizations.values()
        ):
            raise ServiceError("conflict", f"组织名称 {name!r} 已存在", http_status=409)

        parent_id = (req.parent_id or "").strip() or None
        if parent_id is None and (req.parent_name or "").strip():
            # 旧客户端按名称挂上级（parentName / parent_name）：解析成 ID 再走同一条校验。
            parent_id = self._resolve_parent_name_to_id(req.parent_name)

        # 不变量兜底：库里没有任何根组织时，第一个被创建的组织自动成为根组织（根组织无上级）。
        has_root = any(
            org.is_root and org.tenant_id == self.current_tenant_id
            for org in self._organizations.values()
        )
        is_root = not has_root
        if is_root:
            parent_id = None
        elif parent_id is not None and self._find_tenant_org(parent_id) is None:
            raise ServiceError("invalid_parent_org", "上级组织不存在", http_status=400)

        org = OrganizationRecord(
            id=code,
            tenant_id=self.current_tenant_id,
            code=code,
            name=name,
            description=req.description.strip() or f"{name}团队",
            # 负责人不回填当前用户等默认值：留空即无负责人（WHTEST-741）。
            leader=req.leader.strip(),
            member_count=0,
            parent_id=parent_id,
            is_root=is_root,
            status="启用",
            created_at=datetime.now(UTC).strftime("%Y-%m-%d"),
        )
        self._organizations[org.id] = org
        self._sync_org_member_counts()
        return self._organizations[org.id].model_copy(deep=True)

    def update_organization(self, org_id: str, req: OrganizationUpdateRequest) -> OrganizationRecord:
        org = self._organizations.get(org_id)
        if not org:
            org = next(
                (o for o in self._organizations.values() if o.name == org_id or o.code == org_id),
                None,
            )
        if not org or org.tenant_id != self.current_tenant_id:
            raise ServiceError("org_not_found", f"Organization {org_id!r} not found", http_status=404)

        if org.is_root and req.status == "停用":
            raise ServiceError("root_org_immutable", "根组织不允许停用", http_status=400)

        # 同一请求里的全部字段先校验、全部通过后才统一落库（WHTEST-1297）：改挂上级的赋值
        # 一旦先于编码 / 名称冲突校验发生，409 拒绝的请求就会留下「上级已被改写」的半截改动。
        # 改挂上级与「停用组织」「移动成员」是同一个不变量的三条路径（WHTEST-1233）：挂在已停用
        # 组织之下后，整棵子树里的管理员登录即 403 org_disabled，等同于被停用——会锁死最后一名
        # 可用的启用管理员时同样在任何落改动之前拒绝。
        parent_id_provided = "parent_id" in req.model_fields_set
        parent_name_provided = "parent_name" in req.model_fields_set
        parent_provided = parent_id_provided or parent_name_provided
        new_parent: str | None = None
        if parent_id_provided:
            new_parent = (req.parent_id or "").strip() or None
        elif parent_name_provided:
            # 旧客户端按名称改挂上级（parentName / parent_name）：解析成 ID 后走同一条
            # root_immutable / 环路校验；显式 parent_id 优先，空名称解析为顶层。
            new_parent = self._resolve_parent_name_to_id(req.parent_name)
        if parent_provided:
            if org.is_root and new_parent is not None:
                raise ServiceError("root_org_immutable", "根组织不允许设置上级", http_status=400)
            if new_parent is not None:
                if self._find_tenant_org(new_parent) is None:
                    raise ServiceError("invalid_parent_org", "上级组织不存在", http_status=400)
                if new_parent in self._descendant_org_ids(org.id):
                    raise ServiceError(
                        "org_cycle", "不能把组织挂到自身或其下级组织之下", http_status=400
                    )

        new_code = org.code
        if req.code is not None:
            new_code = req.code.strip().upper()
            if new_code != org.code and any(
                o.code.upper() == new_code for o in self._organizations.values()
            ):
                raise ServiceError("conflict", f"组织编码 {new_code!r} 已存在", http_status=409)
        new_name = org.name
        if req.name is not None:
            new_name = req.name.strip()
            if not new_name:
                raise ServiceError("invalid_org_name", "组织名称不能为空", http_status=400)
            if new_name != org.name and any(
                o.id != org.id and o.tenant_id == self.current_tenant_id and o.name == new_name
                for o in self._organizations.values()
            ):
                raise ServiceError("conflict", f"组织名称 {new_name!r} 已存在", http_status=409)
        if req.status == "停用" and org.status != "停用":
            self._ensure_org_disable_keeps_admin(org)

        parent_changed = parent_provided and new_parent != (org.parent_id or None)
        if parent_changed:
            # 锁死判定用「临时挂上新上级再验一次」模拟，无论成败都立即还原：真正的落库统一放在
            # 下面全部校验通过之后，验证期的临时改动绝不残留（WHTEST-1297）。
            had_usable_admin = bool(self._usable_admin_ids())
            previous_parent = org.parent_id
            org.parent_id = new_parent
            try:
                if had_usable_admin and not self._usable_admin_ids():
                    raise ServiceError(
                        "last_admin_protected",
                        "该组织包含最后一名可用的平台管理员，不能改挂到已停用的组织之下；请先在其他可用组织保留一名启用管理员",
                        http_status=409,
                    )
            finally:
                org.parent_id = previous_parent

        # ---- 全部校验通过，统一落库 ----
        if req.code is not None:
            org.code = new_code
        if req.name is not None and new_name != org.name:
            org.name = new_name
            for u in self._users.values():
                if u.get("tenantId") == self.current_tenant_id and u.get("orgId") == org.id:
                    u["orgName"] = new_name
        if parent_provided:
            org.parent_id = new_parent
        if req.leader is not None:
            org.leader = req.leader
        if req.description is not None:
            org.description = req.description
        if req.status is not None:
            # 「停用需保留可用管理员」的判定已在上面校验阶段完成，这里只落状态。
            org.status = req.status
            if req.status == "停用":
                subtree_ids = self._descendant_org_ids(org.id)
                for uid, u in self._users.items():
                    if u.get("tenantId") == self.current_tenant_id and u.get("orgId") in subtree_ids:
                        self._revoke_user_sessions(uid)
        self._sync_org_member_counts()
        return org.model_copy(deep=True)

    def delete_organization(self, org_id: str) -> dict[str, Any]:
        org = self._organizations.get(org_id)
        if not org:
            org = next(
                (o for o in self._organizations.values() if o.name == org_id or o.code == org_id),
                None,
            )
        if not org or org.tenant_id != self.current_tenant_id:
            raise ServiceError("org_not_found", f"Organization {org_id!r} not found", http_status=404)
        if org.is_root:
            raise ServiceError("root_org_immutable", "根组织不允许删除", http_status=400)
        has_members = any(
            u.get("tenantId") == self.current_tenant_id and u.get("orgId") == org.id
            for u in self._users.values()
        )
        has_children = any(
            o.id != org.id
            and o.tenant_id == self.current_tenant_id
            and not o.is_root
            and o.parent_id == org.id
            for o in self._organizations.values()
        )
        if has_members or has_children:
            raise ServiceError(
                "org_not_empty", "该组织下仍有成员或子组织，请先转移后再删除", http_status=409
            )
        self._organizations.pop(org.id, None)
        return {"ok": True, "deletedOrgId": org.id}

    def export_organizations_csv(self) -> str:
        lines = ["编码,组织名称,负责人,成员数,上级组织,状态,说明"]
        for o in self._organizations.values():
            if o.tenant_id == self.current_tenant_id:
                parent = self._find_tenant_org(o.parent_id) if o.parent_id else None
                parent_label = parent.name if parent else "-"
                lines.append(
                    f"{o.code},{o.name},{o.leader},{o.member_count},"
                    f"{parent_label},{o.status},{o.description}"
                )
        return "\n".join(lines)

    def _sync_org_member_counts(self) -> dict[str, int]:
        """按当前租户真实用户归属统计各组织成员数。"""
        counts: dict[str, int] = {}
        for user in self._users.values():
            if user.get("tenantId") != self.current_tenant_id:
                continue
            org_id = str(user.get("orgId") or "")
            if org_id:
                counts[org_id] = counts.get(org_id, 0) + 1
        for org in self._organizations.values():
            if org.tenant_id == self.current_tenant_id:
                org.member_count = counts.get(org.id, 0)
        return counts

    def sanitize_legacy_organizations(self) -> bool:
        """清理历史库快照里预置的默认根组织（ORG-2041），若存在下属组织或额外成员则解除根组织锁定以允许删除。"""
        changed = False
        if self._migrate_legacy_org_parent_links():
            changed = True
        if self._migrate_legacy_org_parent_codes():
            changed = True
        legacy = self._organizations.get("ORG-2041")
        if legacy is not None and legacy.is_root:
            bound_users = [u for u in self._users.values() if u.get("orgId") == "ORG-2041"]
            has_children = any(
                o.id != "ORG-2041" and o.parent_id == "ORG-2041"
                for o in self._organizations.values()
            )
            only_default_admin = (
                len(bound_users) == 1
                and bound_users[0].get("id") == "u-admin"
                and legacy.name == "质量工程部"
            )
            if not has_children and (not bound_users or only_default_admin):
                self._organizations.pop("ORG-2041", None)
                for u in bound_users:
                    u["orgId"] = ""
                    u["orgName"] = ""
                changed = True
            else:
                legacy.is_root = False
                changed = True

        if getattr(self, "_default_org_id", "") == "ORG-2041" and "ORG-2041" not in self._organizations:
            self._default_org_id = ""
            changed = True

        for u in self._users.values():
            uid_org = str(u.get("orgId") or "")
            if uid_org and uid_org not in self._organizations:
                u["orgId"] = ""
                u["orgName"] = ""
                changed = True
        if self.ensure_default_organization():
            changed = True
        return changed

    def _find_tenant_org(self, org_id: str | None) -> OrganizationRecord | None:
        if not org_id:
            return None
        org = self._organizations.get(org_id)
        if org is None or org.tenant_id != self.current_tenant_id:
            return None
        return org

    def _migrate_legacy_org_parent_codes(self) -> bool:
        """把旧快照里按组织编码关联的上级迁移为按组织 ID 关联。

        现行契约里 ``parent_id`` 存父组织 ID。部分历史快照会写父组织编码；当编码能
        在同一租户内唯一解析且不成环时，这里统一归一化，避免前端把子组织当顶层渲染。
        """
        by_tenant_id: dict[str, dict[str, OrganizationRecord]] = {}
        by_tenant_code: dict[str, dict[str, OrganizationRecord | None]] = {}
        for org in self._organizations.values():
            tenant = by_tenant_id.setdefault(org.tenant_id, {})
            tenant.setdefault(org.id, org)
            codes = by_tenant_code.setdefault(org.tenant_id, {})
            code_key = org.code.upper()
            if code_key in codes and codes[code_key] is not org:
                codes[code_key] = None
            else:
                codes.setdefault(code_key, org)

        changed = False
        for org in self._organizations.values():
            parent_code = (getattr(org, "parent_id", None) or "").strip()
            if org.is_root or not parent_code:
                continue
            tenant_ids = by_tenant_id.get(org.tenant_id, {})
            if tenant_ids.get(parent_code) is not None:
                continue

            tenant_codes = by_tenant_code.get(org.tenant_id, {})
            target = tenant_codes.get(parent_code.upper())
            if target is None or target.id == org.id:
                continue

            # 链路上的编码引用可以一次归一化；编码相互指向的环不具备唯一父层级，
            # 保持原样并由树渲染兜底提升为顶层。
            chain = {org.id}
            resolved_target: OrganizationRecord | None = None
            current = target
            while True:
                if current.id in chain:
                    break
                chain.add(current.id)
                next_code = (getattr(current, "parent_id", None) or "").strip()
                if not next_code:
                    resolved_target = target
                    break
                current_parent = tenant_ids.get(next_code)
                if current_parent is not None:
                    resolved_target = target
                    break
                next_target = tenant_codes.get(next_code.upper())
                if next_target is None or next_target.id == current.id:
                    break
                current = next_target

            if resolved_target is None:
                continue
            org.parent_id = resolved_target.id
            fields_set = getattr(org, "__pydantic_fields_set__", None)
            if isinstance(fields_set, set):
                fields_set.add("parent_id")
            changed = True
        return changed

    def _migrate_legacy_org_parent_links(self) -> bool:
        """把旧快照里按组织名称关联的上级（parent_name / parentName）迁移为按组织 ID 关联（parent_id）。

        旧版本会把 parent_name 写进 OrganizationRecord 的 __dict__；新版字段已改为 parent_id，
        反序列化后的对象仍会带着旧键（pickle 遗留 __dict__ 键，或补回别名后 JSON 反序列化的
        声明字段值）。这里按租户内的组织名称解析出 ID，解析不到则视为顶层组织。新模型的占位
        字段（默认 None）不算遗留数据：清值即可，不产生「已迁移」的伪变更（避免每次启动都触发落盘）。
        """
        changed = False
        for org in self._organizations.values():
            state = getattr(org, "__dict__", None)
            if not isinstance(state, dict):
                continue
            fields_set = getattr(org, "__pydantic_fields_set__", None)
            # 旧版快照的 OrganizationRecord 在新增 parent_id 之前落盘，根组织的 __dict__ 里
            # 可能既没有 parent_id 也没有 parent_name，登录时按组织链判断停用会直接 AttributeError。
            # 这里先统一补齐声明字段（默认顶层 None），再由下面的 parent_name 迁移补上真实上级。
            if "parent_id" not in state:
                state["parent_id"] = None
                if isinstance(fields_set, set):
                    fields_set.add("parent_id")
                changed = True
            if "parent_name" not in state:
                continue
            legacy_parent_name = str(state.get("parent_name") or "").replace("（根）", "").strip()
            if isinstance(fields_set, set):
                fields_set.discard("parent_name")
            if not legacy_parent_name:
                # 新模型的占位字段（默认 None）不是遗留数据：归零即可，不算迁移改动。
                state["parent_name"] = None
                continue
            changed = True
            # 迁移完成后归零（不再 pop 声明字段，保持 model_dump / 后续访问的完整性）。
            state["parent_name"] = None
            current_parent = getattr(org, "parent_id", None)
            if not (current_parent or "").strip():
                target_id = next(
                    (
                        candidate.id
                        for candidate in self._organizations.values()
                        if candidate.tenant_id == org.tenant_id
                        and candidate.name == legacy_parent_name
                    ),
                    "",
                )
                org.parent_id = target_id or None
            if isinstance(fields_set, set) and getattr(org, "parent_id", None) is not None:
                fields_set.add("parent_id")
        return changed

    # ------------------------------------------------------------------
    # 通知服务通讯录（服务 · 通知管理）
    # ------------------------------------------------------------------
    def notification_snapshot(self, *, tenant_id: str | None = None) -> dict[str, Any]:
        """通知服务用的通讯录快照：成员、组织（含上级组织 ID）、角色名称。

        必须在事件循环线程上调用：身份服务的内部字典不是线程安全的，通知分发在工作线程里
        只能读这份已拷贝的快照，不能边遍历边被写。
        """
        effective_tenant = tenant_id or self.current_tenant_id
        users = [
            {
                "id": str(user.get("id") or ""),
                "displayName": str(user.get("displayName") or ""),
                "email": str(user.get("email") or ""),
                "role": str(user.get("role") or ""),
                "orgId": str(user.get("orgId") or ""),
                "status": str(user.get("status") or "active"),
            }
            for user in list(self._users.values())
            if user.get("tenantId") == effective_tenant
        ]
        orgs = {
            org.id: {"name": org.name, "parent": org.parent_id or "", "root": bool(org.is_root)}
            for org in list(self._organizations.values())
            if org.tenant_id == effective_tenant
        }
        roles = {role_id: role.name for role_id, role in list(self._roles.items())}
        return {"users": users, "orgs": orgs, "roles": roles}

    def known_account_email(self, email: Any) -> str:
        """登录失败通知用：尝试登录的标识如果是某位在册成员的邮箱，返回该成员登记的邮箱，否则返回空串。

        登录接口是公开的，尝试的账号由调用方随意填写；通知（站内信、平台发出的邮件）只能回显通讯录里
        真实存在的账号，绝不能把攻击者填写的任意文本原样广播出去。完整的尝试记录在操作日志里。
        必须在事件循环线程上调用。
        """
        try:
            user = self._find_user_by_email(str(email or ""))
        except Exception:  # noqa: BLE001 - 查不到通讯录时宁可不在通知里回显账号
            return ""
        return str(user["email"]) if user else ""

    def display_name_of(self, kind: str, object_id: str) -> str:
        """把成员 / 角色 / 组织 / 项目的 ID 解析成显示名称（通知正文用）；找不到返回空串。"""
        if not object_id:
            return ""
        if kind == "user":
            return str((self._users.get(object_id) or {}).get("displayName") or "")
        if kind == "role":
            role = self._roles.get(object_id)
            return role.name if role else ""
        if kind == "org":
            org = self._organizations.get(object_id)
            return org.name if org else ""
        if kind == "project":
            project = self._projects.get(object_id)
            return project.name if project else ""
        return ""
