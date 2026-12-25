"""Base state initialization, request-scoped identity properties, and shared cross-domain helpers."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from functools import lru_cache
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from wharttest_contracts import (
    DEFAULT_ADMIN_DISPLAY_NAME,
    ApiKeyRecord,
    OrganizationRecord,
    Project,
    ProjectMember,
    ProjectPolicy,
    RoleRecord,
    ServiceError,
    SessionInfo,
    SsoProviderConfig,
    SystemConfigModel,
)

from ..apikey_store import ApiKeyStore
from .common import (
    _REQUEST_IDENTITY_CTX,
    DEFAULT_ADMIN_USER_ID,
    DEFAULT_ORGANIZATION_CODE,
    DEFAULT_ORGANIZATION_ID,
    DEFAULT_ORGANIZATION_NAME,
    LEGACY_USER_CREATED_AT,
    ROLES_CATALOG,
    hash_password,
)

# 用户管理各写动作 → 操作级权限点（docs/PERMISSION-ACTIONS.md §2「用户管理」，与路由鉴权同一口径）。
#
# 统一口径（WHTEST-1243，产品裁决：权限树里勾选了这个权限，他就有这个权限）：动作能否执行只看
# 操作者是否持有对应的权限点——持有即可对「任意目标账号」执行，不持有即 403；不再按目标账号的角色
# （平台管理员 / 含 '*' 的高权限角色 / 权限范围超出操作者）追加任何闸门。会带来提权效果的三条通道
# 同样只认各自的权限点：邀请时授予角色 → user.create，给他人改绑角色、重置任意账号的密码 → user.edit。
# 与权限无关的安全不变量（不能停用 / 删除自己、最后一名可用的启用管理员保护、不能给自己改绑到超出
# 自身权限的角色）不是权限判定，由各动作在授权之后自行校验，对任何操作者都在。
# mfa 约束「给他人开启 / 重置 / 关闭 MFA」；本人操作自己的 MFA 是自助能力，不设门槛（调用方先判本人；
# 本人关闭另需一次二次验证，见 auth.disable_mfa）。
# 读接口不在本表：成员列表沿用路由层的「本模块 view 或任一治理写点」共享读口径（WHTEST-730），头像读取登录即可。
# 改这张表必须同步 docs/PERMISSION-ACTIONS.md 的动作对照表
# （tests/test_ones_whtest_1233_1243_user_permission_unified.py 核对）。
USER_ACTION_PERMISSIONS: Mapping[str, str] = MappingProxyType(
    {
        "invite": "user.create",
        "update": "user.edit",
        "reset_password": "user.edit",
        "unlock": "user.edit",
        "mfa": "user.edit",
        "avatar": "user.edit",
        "export": "user.export",
        "delete": "user.delete",
    }
)


@lru_cache(maxsize=1)
def _default_admin_password_hash() -> str:
    """内置默认管理员初始密码与盐为固定常量，进程内只计算一次 scrypt，避免重复耗时。"""
    return hash_password("123456", salt="whart2026salt01")


class IdentityBaseMixin:
    """State bootstrap, ContextVar-backed current_* properties, and shared organization/session invariants."""

    MAX_FAILED_LOGINS = 5
    LOCKOUT_MINUTES = 15

    # PG 存储句柄带线程锁与连接，不可 pickle。放在 slot 而不是 __dict__：L1 快照是对 vars() 做
    # pickle，slot 属性结构上就不会出现在里面（AGENTS.md §3.6「L1 快照服务禁挂不可序列化对象」）。
    __slots__ = ("_api_key_store",)

    if TYPE_CHECKING:
        def allowed(self, permission: str | None) -> bool: ...
        def _role_has_wildcard(self, role_id: str) -> bool: ...
        def _sync_role_member_counts(self) -> dict[str, int]: ...
        def _sync_org_member_counts(self) -> dict[str, int]: ...

    def __init__(self) -> None:
        self._default_role: str = "admin"
        self._default_user_id: str = "u-admin"
        self._default_display_name: str = DEFAULT_ADMIN_DISPLAY_NAME
        self._default_email: str = "admin@admin.com"
        self._default_tenant_id: str = "t-1"
        self._default_tenant_name: str = "WHartTest 默认租户"
        self._default_org_id: str = ""
        self._default_current_project_id: str = ""
        self._user_current_projects: dict[tuple[str, str], str] = {}
        self._project_creators: dict[str, str] = {}
        self._project_policies: dict[str, ProjectPolicy] = {}

        # Built-in administrator account (production baseline)
        default_pwd_hash = _default_admin_password_hash()
        self._users: dict[str, dict[str, Any]] = {
            "u-admin": {
                "id": "u-admin",
                "tenantId": "t-1",
                "email": "admin@admin.com",
                "displayName": DEFAULT_ADMIN_DISPLAY_NAME,
                "role": "admin",
                "orgId": "",
                "orgName": "",
                "status": "active",
                "presence": "在线",
                "lastActiveLabel": "刚刚",
                "passwordHash": default_pwd_hash,
                "mfaEnabled": False,
                "mfaSecret": None,
                "recoveryCodes": [],
                "lastLoginAt": "2026-11-17T10:20:00+08:00",
                # 种子管理员没有真实创建时间：回填部署基线，保证「创建时间」列可读（LEGACY_USER_CREATED_AT）。
                "createdAt": LEGACY_USER_CREATED_AT,
                "avatarSeed": "u-admin",
                "avatarRev": "",
            },
        }
        self._user_seq = len(self._users)

        # 新部署基线：默认根组织（见 ensure_default_organization，老库恢复后同样幂等兜底）。
        self._organizations: dict[str, OrganizationRecord] = {}
        self._org_seq = 0

        # Production baseline retains only the system administrator role so admin can bootstrap custom roles.
        self._roles: dict[str, RoleRecord] = {
            "admin": RoleRecord(
                id="admin",
                code="admin",
                name="平台管理员",
                role_type="内置",
                data_scope="全部项目",
                approval_scope=["plugin.install", "ai.tool.high_risk", "data.export"],
                member_count=1,
                permissions=sorted(ROLES_CATALOG["admin"]["permissions"]),
                module_tags=["全部权限"],
                assignable=True,
                description="拥有平台全部用户、组织、角色、项目与系统配置权限",
            ),
        }
        # 新部署即可用的默认根组织：内置管理员归属其中，rootSummary 与根组织校验因此成立。
        self.ensure_default_organization()
        # 角色与组织成员数一律由真实用户归属推导，保证与用户页口径一致。
        self._sync_role_member_counts()
        self._sync_org_member_counts()

        self._failed_logins: dict[str, int] = {}
        self._locked_until: dict[str, datetime] = {}
        self._sessions: dict[str, SessionInfo] = {}
        self._active_session_id: str | None = None
        self._system_config: SystemConfigModel = SystemConfigModel()

        self._sso_providers: dict[str, SsoProviderConfig] = {}
        # API Key 的权威数据在 core_api_keys（直写 PG，ApiKeyStore），不进 pickle 快照。PG 模式下
        # 读写都直接走表，这个字典只承载旧快照交进来、等首次使用一次性导入的密钥；内存模式下它自己
        # 就是存储。
        self._api_keys: dict[str, ApiKeyRecord] = {}
        self._api_key_seq = 0
        self._api_keys_loaded = False
        self._api_key_store = ApiKeyStore()
        self._project_members: dict[str, list[ProjectMember]] = {}
        self._projects: dict[str, Project] = {}

    def bind_api_key_persistence(self, manager: Any) -> None:
        """绑定直写 PG 的 API Key 存储（或显式内存模式兜底）。

        换了存储，PG 模式的首次使用准备（旧密钥导入 + 序号对齐）要针对新存储重做：之前在内存模式下
        创建的密钥此时就是「旧快照交进来的」，不重置标记它们永远进不了表。
        """
        self._api_keys_loaded = False
        self._api_key_store.bind_persistence(manager)

    def close_api_key_store(self) -> None:
        self._api_key_store.close()

    @property
    def api_keys_need_io(self) -> bool:
        """API Key 操作是否会碰到 PostgreSQL IO：异步路径据此决定是否挪到工作线程。"""
        return self._api_key_store.needs_io

    @property
    def current_role(self) -> str:
        ctx = _REQUEST_IDENTITY_CTX.get()
        return ctx.role if ctx is not None else getattr(self, "_default_role", "admin")

    @current_role.setter
    def current_role(self, value: str) -> None:
        self._default_role = value

    @property
    def current_user_id(self) -> str:
        ctx = _REQUEST_IDENTITY_CTX.get()
        return ctx.user_id if ctx is not None else getattr(self, "_default_user_id", "u-admin")

    @current_user_id.setter
    def current_user_id(self, value: str) -> None:
        self._default_user_id = value

    @property
    def current_display_name(self) -> str:
        ctx = _REQUEST_IDENTITY_CTX.get()
        return ctx.display_name if ctx is not None else getattr(self, "_default_display_name", DEFAULT_ADMIN_DISPLAY_NAME)

    @current_display_name.setter
    def current_display_name(self, value: str) -> None:
        self._default_display_name = value

    @property
    def current_email(self) -> str:
        ctx = _REQUEST_IDENTITY_CTX.get()
        return ctx.email if ctx is not None else getattr(self, "_default_email", "admin@admin.com")

    @current_email.setter
    def current_email(self, value: str) -> None:
        self._default_email = value

    @property
    def current_tenant_id(self) -> str:
        ctx = _REQUEST_IDENTITY_CTX.get()
        return ctx.tenant_id if ctx is not None else getattr(self, "_default_tenant_id", "t-1")

    @current_tenant_id.setter
    def current_tenant_id(self, value: str) -> None:
        self._default_tenant_id = value

    @property
    def current_tenant_name(self) -> str:
        return getattr(self, "_default_tenant_name", "WHartTest 默认租户")

    @current_tenant_name.setter
    def current_tenant_name(self, value: str) -> None:
        self._default_tenant_name = value

    @property
    def current_org_id(self) -> str:
        ctx = _REQUEST_IDENTITY_CTX.get()
        return ctx.org_id if ctx is not None else getattr(self, "_default_org_id", "")

    @current_org_id.setter
    def current_org_id(self, value: str) -> None:
        self._default_org_id = value

    @property
    def current_session_id(self) -> str | None:
        ctx = _REQUEST_IDENTITY_CTX.get()
        if ctx is not None:
            return ctx.session_id
        return getattr(self, "_active_session_id", None)

    def _current_project_store(self) -> dict[tuple[str, str], str]:
        store = getattr(self, "_user_current_projects", None)
        if not isinstance(store, dict):
            store = {}
            self._user_current_projects = store
        return store

    @property
    def current_project_id(self) -> str:
        store = self._current_project_store()
        key = (self.current_tenant_id, self.current_user_id)
        if key in store:
            return store[key]
        if _REQUEST_IDENTITY_CTX.get() is None:
            return getattr(self, "_default_current_project_id", "")
        return ""

    @current_project_id.setter
    def current_project_id(self, value: str) -> None:
        clean = str(value or "").strip()
        store = self._current_project_store()
        store[(self.current_tenant_id, self.current_user_id)] = clean
        if _REQUEST_IDENTITY_CTX.get() is None:
            self._default_current_project_id = clean

    def _require_service_permission(self, permission: str) -> None:
        if _REQUEST_IDENTITY_CTX.get() is not None and not self.allowed(permission):
            raise ServiceError(
                "permission_denied",
                f"permission denied: {permission}",
                http_status=403,
            )

    def _require_user_action(self, action: str) -> None:
        """用户管理写动作的唯一权限判定（服务层收口）：持有该动作的权限点即放行，不持有即 403。

        调用方不得再按目标账号的角色追加判定（WHTEST-1243）；只与权限无关的安全不变量在它之后另行校验。
        """
        self._require_service_permission(USER_ACTION_PERMISSIONS[action])

    def _descendant_org_ids(self, root_org_id: str) -> set[str]:
        if not root_org_id:
            return set()
        root_org = self._organizations.get(root_org_id)
        if not root_org:
            return {root_org_id}
        result_ids = {root_org.id}
        queue = [root_org.id]
        while queue:
            parent_id = queue.pop(0)
            for org in self._organizations.values():
                if (
                    org.tenant_id == self.current_tenant_id
                    and not org.is_root
                    and org.parent_id == parent_id
                    and org.id not in result_ids
                ):
                    result_ids.add(org.id)
                    queue.append(org.id)
        return result_ids

    def _is_org_chain_disabled(self, org_id: str) -> bool:
        """组织自身或任一上级组织被停用即不可用（停用组织会级联影响子组织）。"""
        seen: set[str] = set()
        while org_id and org_id not in seen:
            seen.add(org_id)
            org = self._organizations.get(org_id)
            if org is None or org.tenant_id != self.current_tenant_id:
                return False
            if org.status == "停用":
                return True
            org_id = (org.parent_id or "").strip()
        return False

    def _is_user_org_disabled(self, user: dict[str, Any]) -> bool:
        """账号所属组织或任一上级组织被停用即不可用。"""
        return self._is_org_chain_disabled(str(user.get("orgId") or ""))

    def _usable_admin_ids(self, *, exclude_user_id: str | None = None) -> list[str]:
        """「可用的启用管理员」：启用、角色含 '*'、且所属组织链未被停用——此刻还能登录并管理平台的账号。

        最后一名管理员类保护（停用 / 降级 / 删除 / 换组织 / 组织改挂上级 / 停用组织）共用这一个定义，
        只认事实不认操作者：困在已停用组织里的管理员登录即 403 org_disabled，不能算作仍可管理平台。
        """
        return [
            uid
            for uid, u in self._users.items()
            if uid != exclude_user_id
            and u.get("tenantId") == self.current_tenant_id
            and u.get("status") == "active"
            and self._role_has_wildcard(str(u.get("role") or ""))
            and not self._is_user_org_disabled(u)
        ]

    def _has_other_usable_admin(self, user_id: str) -> bool:
        """除 user_id 外是否还有可用的启用管理员。"""
        return bool(self._usable_admin_ids(exclude_user_id=user_id))

    def _ensure_org_move_keeps_admin(self, user_id: str, org: OrganizationRecord) -> None:
        """把账号移入「自身或上级链已停用」的组织后，平台上必须仍有可用的启用管理员（WHTEST-1233）。

        与停用组织的保护（_ensure_org_disable_keeps_admin）是同一个不变量、同一个「可用管理员」定义：
        移入已停用组织的账号此后登录即 403 org_disabled，等同于被停用，所以最后一名可用的启用管理员
        不能被移进去。只认事实不认操作者，持有 user.edit 的成员与平台管理员受同一约束。
        """
        raw = self._users[user_id]
        if not (
            raw.get("status") == "active" and self._role_has_wildcard(str(raw.get("role") or ""))
        ):
            return
        if not self._is_org_chain_disabled(org.id) or self._has_other_usable_admin(user_id):
            return
        raise ServiceError(
            "last_admin_protected",
            "该账号是最后一名可用的平台管理员，不能移入已停用的组织；请先在其他可用组织保留一名启用管理员",
            http_status=400,
        )

    def _org_disable_admin_lockout(self, org: OrganizationRecord) -> list[str]:
        """停用 org（含子组织）后会被一并锁定的启用管理员账号列表。"""
        subtree_ids = self._descendant_org_ids(org.id)
        return [
            uid
            for uid, u in self._users.items()
            if u.get("tenantId") == self.current_tenant_id
            and u.get("status") == "active"
            and self._role_has_wildcard(str(u.get("role") or ""))
            and str(u.get("orgId") or "") in subtree_ids
        ]

    def _ensure_org_disable_keeps_admin(self, org: OrganizationRecord) -> None:
        """停用组织后平台上必须仍有可用的启用管理员，否则拒绝（避免管理员被自身组织锁死）。"""
        blocked_ids = set(self._org_disable_admin_lockout(org))
        if not blocked_ids:
            return
        # 与「移动成员 / 组织改挂上级」两条路径共用「可用的启用管理员」定义（WHTEST-1233）。
        if any(uid not in blocked_ids for uid in self._usable_admin_ids()):
            return
        raise ServiceError(
            "last_admin_protected",
            "该组织包含最后一名平台管理员，停用后平台将无人可管理；请先在组织外保留一名启用管理员",
            http_status=409,
        )

    def _revoke_user_sessions(self, user_id: str, *, keep_session_id: str | None = None) -> None:
        for sid in [
            key
            for key, sess in self._sessions.items()
            if sess.user_id == user_id and key != keep_session_id
        ]:
            self._sessions.pop(sid, None)
            if self._active_session_id == sid:
                self._active_session_id = None

    def _default_organization_record(self) -> OrganizationRecord:
        return OrganizationRecord(
            id=DEFAULT_ORGANIZATION_ID,
            tenant_id=self._default_tenant_id,
            code=DEFAULT_ORGANIZATION_CODE,
            name=DEFAULT_ORGANIZATION_NAME,
            description="平台默认组织，内置管理员归属于此",
            leader=self._default_display_name,
            member_count=0,
            parent_id=None,
            is_root=True,
            status="启用",
            created_at=datetime.now(UTC).strftime("%Y-%m-%d"),
        )

    def ensure_default_organization(self) -> bool:
        """幂等兜底：当前租户没有任何根组织时补建默认根组织。

        - 零组织：直接补建默认根组织（新库基线）；
        - 有组织但没有根组织：补建默认根组织，并把原有顶层组织（无上级）挂到它下面，
          仅调整 parent_id，成员、状态与相对顺序保持不变；已有层级的子组织不动；
        - 已有根组织：完全不动（幂等）。
        """
        tenant_orgs = [
            org for org in self._organizations.values() if org.tenant_id == self._default_tenant_id
        ]
        if any(org.is_root for org in tenant_orgs):
            return False
        org = self._default_organization_record()
        self._organizations[org.id] = org
        # 原有顶层组织（无上级）挂到默认组织下，保留其成员、状态与相对顺序；子组织不动。
        for existing in tenant_orgs:
            if not (existing.parent_id or "").strip():
                existing.parent_id = org.id
        admin = self._users.get(DEFAULT_ADMIN_USER_ID)
        if admin is not None and str(admin.get("orgId") or "") not in self._organizations:
            admin["orgId"] = org.id
            admin["orgName"] = org.name
        if getattr(self, "_default_org_id", "") not in self._organizations:
            self._default_org_id = org.id
        self._sync_org_member_counts()
        return True

    def _find_user_by_email(self, email: str) -> dict[str, Any] | None:
        normalized = email.strip().lower()
        for u in self._users.values():
            if u["email"].lower() == normalized and u["tenantId"] == self.current_tenant_id:
                return u
        return None
