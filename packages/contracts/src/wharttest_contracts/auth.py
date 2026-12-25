from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

# Windows 盘符绝对路径（如 D:\WhartTest\workspace）：只在 Windows 上可用。
# 历史版本把它写死成系统配置默认值，跨平台部署（Linux 容器 / macOS）时展示与实际落盘都不成立。
_WINDOWS_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")

# 内置管理员显示名的种子值（新部署基线）：identity 播种、组织 / 项目默认负责人与各处 actor
# 兜底统一引用这里，禁止再写字面量。存量库里的旧种子名不迁移，按用户数据原样保留。
DEFAULT_ADMIN_DISPLAY_NAME = "管理员"


def _resolve_repo_storage_dir() -> Path | None:
    """从当前包位置向上找仓库根（同时具备 pnpm-workspace.yaml 与 pyproject.toml），返回其 data/storage。"""
    for parent in Path(__file__).resolve().parents:
        if (parent / "pnpm-workspace.yaml").is_file() and (parent / "pyproject.toml").is_file():
            return parent / "data" / "storage"
    return None


def resolve_default_data_directory() -> str:
    """按真实运行环境推导数据目录：WHARTTEST_STORAGE_DIR > 仓库 data/storage > 进程当前工作目录。"""
    env_dir = os.environ.get("WHARTTEST_STORAGE_DIR", "").strip()
    if env_dir:
        return str(Path(env_dir).expanduser().resolve())
    repo_dir = _resolve_repo_storage_dir()
    if repo_dir is not None:
        return str(repo_dir)
    return str(Path.cwd())


def normalize_data_directory(value: str | None) -> str:
    """归一化系统配置的数据目录：空值、或非 Windows 平台上遗留的 Windows 盘符路径按当前环境重新推导。"""
    text = (value or "").strip()
    if not text:
        return resolve_default_data_directory()
    if os.name != "nt" and _WINDOWS_DRIVE_PATH.match(text):
        return resolve_default_data_directory()
    return text


class LoginRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    email: str
    password: str
    remember_me: bool = Field(
        default=True,
        validation_alias=AliasChoices("remember_me", "rememberMe"),
        serialization_alias="rememberMe",
    )
    mfa_code: str | None = Field(
        default=None,
        validation_alias=AliasChoices("mfa_code", "mfaCode"),
        serialization_alias="mfaCode",
    )


class SessionInfo(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    session_id: str = Field(validation_alias=AliasChoices("session_id", "sessionId"), serialization_alias="sessionId")
    user_id: str = Field(validation_alias=AliasChoices("user_id", "userId"), serialization_alias="userId")
    email: str
    display_name: str = Field(
        validation_alias=AliasChoices("display_name", "displayName"),
        serialization_alias="displayName",
    )
    tenant_id: str = Field(validation_alias=AliasChoices("tenant_id", "tenantId"), serialization_alias="tenantId")
    role: str
    # 角色展示名：会话里的 role 是角色 id，个人资料等展示位需要人类可读的角色名（WHTEST-985）。
    role_name: str = Field(
        default="",
        validation_alias=AliasChoices("role_name", "roleName"),
        serialization_alias="roleName",
    )
    permissions: list[str] = Field(default_factory=list)
    created_at: str = Field(validation_alias=AliasChoices("created_at", "createdAt"), serialization_alias="createdAt")
    expires_at: str = Field(validation_alias=AliasChoices("expires_at", "expiresAt"), serialization_alias="expiresAt")
    auth_method: Literal["password", "sso", "api_key"] = Field(
        default="password",
        validation_alias=AliasChoices("auth_method", "authMethod"),
        serialization_alias="authMethod",
    )
    avatar_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("avatar_url", "avatarUrl"),
        serialization_alias="avatarUrl",
    )
    avatar_seed: str = Field(
        default="",
        validation_alias=AliasChoices("avatar_seed", "avatarSeed"),
        serialization_alias="avatarSeed",
    )
    # 系统初始化账号（内置初始管理员）标记：引导弹窗等初始化体验只对它开放。
    is_initial_account: bool = Field(
        default=False,
        validation_alias=AliasChoices("is_initial_account", "isInitialAccount"),
        serialization_alias="isInitialAccount",
    )


class LoginResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    ok: bool = True
    mfa_required: bool = Field(
        default=False,
        validation_alias=AliasChoices("mfa_required", "mfaRequired"),
        serialization_alias="mfaRequired",
    )
    session: SessionInfo | None = None
    redirect_to: str = Field(
        default="/pages/index.html",
        validation_alias=AliasChoices("redirect_to", "redirectTo"),
        serialization_alias="redirectTo",
    )


class ForgotPasswordRequest(BaseModel):
    email: str


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    current_password: str = Field(
        validation_alias=AliasChoices("current_password", "currentPassword"),
        serialization_alias="currentPassword",
    )
    new_password: str = Field(
        validation_alias=AliasChoices("new_password", "newPassword"),
        serialization_alias="newPassword",
    )


class AdminResetPasswordRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    new_password: str | None = Field(
        default=None,
        validation_alias=AliasChoices("new_password", "newPassword"),
        serialization_alias="newPassword",
    )


class MfaSetupResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    user_id: str = Field(validation_alias=AliasChoices("user_id", "userId"), serialization_alias="userId")
    secret: str
    otpauth_uri: str = Field(
        validation_alias=AliasChoices("otpauth_uri", "otpauthUri"),
        serialization_alias="otpauthUri",
    )
    recovery_codes: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("recovery_codes", "recoveryCodes"),
        serialization_alias="recoveryCodes",
    )


class MfaVerifyRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    user_id: str = Field(
        default="u-admin",
        validation_alias=AliasChoices("user_id", "userId"),
        serialization_alias="userId",
    )
    code: str


class SsoProviderConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    name: str
    protocol: Literal["OIDC", "SAML 2.0", "OAuth2"] = "OIDC"
    enabled: bool = True
    is_default: bool = Field(
        default=False,
        validation_alias=AliasChoices("is_default", "isDefault"),
        serialization_alias="isDefault",
    )
    issuer_url: str = Field(
        default="",
        validation_alias=AliasChoices("issuer_url", "issuerUrl"),
        serialization_alias="issuerUrl",
    )
    client_id: str = Field(
        default="",
        validation_alias=AliasChoices("client_id", "clientId"),
        serialization_alias="clientId",
    )
    callback_url: str = Field(
        default="",
        validation_alias=AliasChoices("callback_url", "callbackUrl"),
        serialization_alias="callbackUrl",
    )
    auto_create_user: bool = Field(
        default=True,
        validation_alias=AliasChoices("auto_create_user", "autoCreateUser"),
        serialization_alias="autoCreateUser",
    )
    default_role: str = Field(
        default="",
        validation_alias=AliasChoices("default_role", "defaultRole"),
        serialization_alias="defaultRole",
    )
    allowed_domains: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("allowed_domains", "allowedDomains"),
        serialization_alias="allowedDomains",
    )
    attribute_mapping: dict[str, str] = Field(
        default_factory=lambda: {"email": "email", "displayName": "name", "groups": "groups"},
        validation_alias=AliasChoices("attribute_mapping", "attributeMapping"),
        serialization_alias="attributeMapping",
    )


# API Key 可授予的范围（单一事实源）：创建时逐项校验，GET /api/v1/api-keys/scopes 据此下发。
# 每一项都必须是 docs/PERMISSION-REGISTRY.yaml 里未废弃的操作级权限点（tests 锁定）；
# 用户 / 组织 / 角色 / 插件 / 许可 / 通知 / 系统配置这类管理权限不开放给令牌，'*' 也不允许新创建。
# 按钮级权限（docs/PERMISSION-ACTIONS.md §3）：目录只给操作级点，旧的模块级范围名 project.write
# 由它的换算结果取代；旧密钥带着旧范围名照常可用（使用时按换算收窄），提交别名仍受理。
API_KEY_GRANTABLE_SCOPES: tuple[str, ...] = (
    "project.view",
    # project.write 的换算结果（不含成员 / 策略 / 密钥管理点：旧口径如此，密钥管理单独授予）。
    "project.create",
    "project.edit",
    "project.archive",
    "project.delete",
    "project.repo.view",
    "project.repo.manage",
    "project.secret.view",
    "project.secret.manage",
    "project.version.manage",
    "project.environment.view",
    "project.environment.manage",
    # WHTEST-1319: 插件数据写为独立操作级点（内置插件清单写动作统一声明），可授予 API Key。
    "plugin.data.write",
    # WHTEST-1349: 项目管理域按权限矩阵补齐成员与策略操作级点（此前 API Key 范围目录缺这四点）。
    "project.member.view",
    "project.member.manage",
    "project.version.view",
    "project.policy.view",
    "project.policy.manage",
    "chat.prompt.view",
    "chat.prompt.create",
    "chat.prompt.edit",
    "chat.prompt.delete",
    "node.exec",
    "approval.view",
    "audit.view",
    "oplog.read",
    "llmlog.read",
)


class ApiKeyCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str
    scopes: list[str] = Field(default_factory=lambda: ["project.view"])
    expires_days: int = Field(
        default=90,
        validation_alias=AliasChoices("expires_days", "expiresDays"),
        serialization_alias="expiresDays",
    )


class ApiKeyRecord(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    tenant_id: str = Field(validation_alias=AliasChoices("tenant_id", "tenantId"), serialization_alias="tenantId")
    name: str
    prefix: str
    key_hash: str = Field(
        validation_alias=AliasChoices("key_hash", "keyHash"),
        serialization_alias="keyHash",
        exclude=True,
    )
    scopes: list[str] = Field(default_factory=list)
    created_by: str = Field(validation_alias=AliasChoices("created_by", "createdBy"), serialization_alias="createdBy")
    created_at: str = Field(validation_alias=AliasChoices("created_at", "createdAt"), serialization_alias="createdAt")
    expires_at: str = Field(validation_alias=AliasChoices("expires_at", "expiresAt"), serialization_alias="expiresAt")
    last_used_at: str | None = Field(
        default=None,
        validation_alias=AliasChoices("last_used_at", "lastUsedAt"),
        serialization_alias="lastUsedAt",
    )
    status: Literal["active", "revoked", "expired"] = "active"


class ApiKeyCreateResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    record: ApiKeyRecord
    raw_token: str = Field(validation_alias=AliasChoices("raw_token", "rawToken"), serialization_alias="rawToken")


class UserRecord(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    tenant_id: str = Field(validation_alias=AliasChoices("tenant_id", "tenantId"), serialization_alias="tenantId")
    email: str
    display_name: str = Field(
        validation_alias=AliasChoices("display_name", "displayName"),
        serialization_alias="displayName",
    )
    role: str
    role_label: str = Field(
        default="",
        validation_alias=AliasChoices("role_label", "roleLabel"),
        serialization_alias="roleLabel",
    )
    org_id: str = Field(default="", validation_alias=AliasChoices("org_id", "orgId"), serialization_alias="orgId")
    org_name: str = Field(
        default="",
        validation_alias=AliasChoices("org_name", "orgName"),
        serialization_alias="orgName",
    )
    status: Literal["active", "disabled"] = "active"
    presence: Literal["在线", "离线"] = "在线"
    last_active_label: str = Field(
        default="刚刚",
        validation_alias=AliasChoices("last_active_label", "lastActiveLabel"),
        serialization_alias="lastActiveLabel",
    )
    last_login_at: str = Field(
        default="",
        validation_alias=AliasChoices("last_login_at", "lastLoginAt"),
        serialization_alias="lastLoginAt",
    )
    created_at: str = Field(
        default="",
        validation_alias=AliasChoices("created_at", "createdAt"),
        serialization_alias="createdAt",
    )
    avatar_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("avatar_url", "avatarUrl"),
        serialization_alias="avatarUrl",
    )
    avatar_seed: str = Field(
        default="",
        validation_alias=AliasChoices("avatar_seed", "avatarSeed"),
        serialization_alias="avatarSeed",
    )


class UserInviteRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    email: str
    display_name: str = Field(
        default="",
        validation_alias=AliasChoices("display_name", "displayName"),
        serialization_alias="displayName",
    )
    role: str = ""
    org_name: str = Field(
        default="",
        validation_alias=AliasChoices("org_name", "orgName"),
        serialization_alias="orgName",
    )
    initial_password: str | None = Field(
        default=None,
        validation_alias=AliasChoices("initial_password", "initialPassword"),
        serialization_alias="initialPassword",
    )


class UserUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    display_name: str | None = Field(
        default=None,
        validation_alias=AliasChoices("display_name", "displayName"),
        serialization_alias="displayName",
    )
    role: str | None = None
    org_name: str | None = Field(
        default=None,
        validation_alias=AliasChoices("org_name", "orgName"),
        serialization_alias="orgName",
    )
    status: Literal["active", "disabled"] | None = None
    presence: Literal["在线", "离线"] | None = None
    avatar_seed: str | None = Field(
        default=None,
        validation_alias=AliasChoices("avatar_seed", "avatarSeed"),
        serialization_alias="avatarSeed",
    )


class OrganizationRecord(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    tenant_id: str = Field(validation_alias=AliasChoices("tenant_id", "tenantId"), serialization_alias="tenantId")
    code: str
    name: str
    description: str = ""
    leader: str = DEFAULT_ADMIN_DISPLAY_NAME
    member_count: int = Field(
        default=0,
        validation_alias=AliasChoices("member_count", "memberCount"),
        serialization_alias="memberCount",
    )
    parent_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("parent_id", "parentId"),
        serialization_alias="parentId",
    )
    # 旧快照遗留别名（5fc6594a 由名称关联改为 ID）：parentName / parent_name 仅作迁移输入
    # 保留（IdentityService 迁移后清空），序列化不再输出（响应 / 新快照只带 parentId）。
    parent_name: str | None = Field(
        default=None,
        validation_alias=AliasChoices("parent_name", "parentName"),
        serialization_alias="parentName",
        exclude=True,
    )
    is_root: bool = Field(
        default=False,
        validation_alias=AliasChoices("is_root", "isRoot"),
        serialization_alias="isRoot",
    )
    status: Literal["启用", "停用"] = "启用"
    created_at: str = Field(
        default="2025-03-18",
        validation_alias=AliasChoices("created_at", "createdAt"),
        serialization_alias="createdAt",
    )


class OrganizationCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str
    code: str = ""
    parent_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("parent_id", "parentId"),
        serialization_alias="parentId",
    )
    # 旧客户端兼容（5fc6594a 之前的口径）：按上级组织名称挂载，服务端解析成 parent_id，
    # 解析不到直接 400，不再静默忽略；显式 parentId 优先。
    parent_name: str | None = Field(
        default=None,
        validation_alias=AliasChoices("parent_name", "parentName"),
        serialization_alias="parentName",
        exclude=True,
    )
    # 负责人不设默认值：留空即无负责人（WHTEST-741）。
    leader: str = ""
    description: str = ""


class OrganizationUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str | None = None
    code: str | None = None
    parent_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("parent_id", "parentId"),
        serialization_alias="parentId",
    )
    # 旧客户端兼容（5fc6594a 之前的口径）：按上级组织名称改挂，服务端解析成 parent_id，
    # 解析不到直接 400，不再静默忽略；显式 parentId 优先。
    parent_name: str | None = Field(
        default=None,
        validation_alias=AliasChoices("parent_name", "parentName"),
        serialization_alias="parentName",
        exclude=True,
    )
    leader: str | None = None
    description: str | None = None
    status: Literal["启用", "停用"] | None = None


class RoleRecord(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    code: str
    name: str
    role_type: Literal["内置", "自定义"] = Field(
        default="自定义",
        validation_alias=AliasChoices("role_type", "roleType", "type"),
        serialization_alias="roleType",
    )
    data_scope: str = Field(
        default="本项目",
        validation_alias=AliasChoices("data_scope", "dataScope"),
        serialization_alias="dataScope",
    )
    approval_scope: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("approval_scope", "approvalScope"),
        serialization_alias="approvalScope",
    )
    member_count: int = Field(
        default=0,
        validation_alias=AliasChoices("member_count", "memberCount"),
        serialization_alias="memberCount",
    )
    permissions: list[str] = Field(default_factory=list)
    module_tags: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("module_tags", "moduleTags"),
        serialization_alias="moduleTags",
    )
    # 已废弃：角色分配不再受此字段限制（后端恒为 True），仅为契约与老快照兼容保留。
    assignable: bool = True
    description: str = ""


class RoleCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str
    code: str = ""
    data_scope: str = Field(
        default="本项目",
        validation_alias=AliasChoices("data_scope", "dataScope"),
        serialization_alias="dataScope",
    )
    approval_scope: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("approval_scope", "approvalScope"),
        serialization_alias="approvalScope",
    )
    permissions: list[str] = Field(default_factory=list)
    module_tags: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("module_tags", "moduleTags"),
        serialization_alias="moduleTags",
    )
    # 已废弃：请求中的该值会被忽略，新建角色恒为 assignable=True。
    assignable: bool = True
    description: str = ""


class RoleUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str | None = None
    data_scope: str | None = Field(
        default=None,
        validation_alias=AliasChoices("data_scope", "dataScope"),
        serialization_alias="dataScope",
    )
    approval_scope: list[str] | None = Field(
        default=None,
        validation_alias=AliasChoices("approval_scope", "approvalScope"),
        serialization_alias="approvalScope",
    )
    permissions: list[str] | None = None
    module_tags: list[str] | None = Field(
        default=None,
        validation_alias=AliasChoices("module_tags", "moduleTags"),
        serialization_alias="moduleTags",
    )
    # 已废弃：请求中的该值会被忽略，后端不再据此修改角色可分配性。
    assignable: bool | None = None
    description: str | None = None


class SsoProviderSaveRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str | None = None
    name: str
    protocol: Literal["OIDC", "SAML 2.0", "OAuth2"] = "OIDC"
    enabled: bool = True
    is_default: bool = Field(
        default=False,
        validation_alias=AliasChoices("is_default", "isDefault"),
        serialization_alias="isDefault",
    )
    issuer_url: str = Field(
        default="",
        validation_alias=AliasChoices("issuer_url", "issuerUrl"),
        serialization_alias="issuerUrl",
    )
    client_id: str = Field(
        default="",
        validation_alias=AliasChoices("client_id", "clientId"),
        serialization_alias="clientId",
    )
    callback_url: str = Field(
        default="",
        validation_alias=AliasChoices("callback_url", "callbackUrl"),
        serialization_alias="callbackUrl",
    )
    auto_create_user: bool = Field(
        default=True,
        validation_alias=AliasChoices("auto_create_user", "autoCreateUser"),
        serialization_alias="autoCreateUser",
    )
    default_role: str = Field(
        default="",
        validation_alias=AliasChoices("default_role", "defaultRole"),
        serialization_alias="defaultRole",
    )
    allowed_domains: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("allowed_domains", "allowedDomains"),
        serialization_alias="allowedDomains",
    )
    attribute_mapping: dict[str, str] = Field(
        default_factory=lambda: {"email": "email", "displayName": "name", "groups": "groups"},
        validation_alias=AliasChoices("attribute_mapping", "attributeMapping"),
        serialization_alias="attributeMapping",
    )


class SsoTestConnectionRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    protocol: Literal["OIDC", "SAML 2.0", "OAuth2"] = "OIDC"
    issuer_url: str = Field(
        default="",
        validation_alias=AliasChoices("issuer_url", "issuerUrl"),
        serialization_alias="issuerUrl",
    )
    client_id: str = Field(
        default="",
        validation_alias=AliasChoices("client_id", "clientId"),
        serialization_alias="clientId",
    )
    callback_url: str = Field(
        default="",
        validation_alias=AliasChoices("callback_url", "callbackUrl"),
        serialization_alias="callbackUrl",
    )


class SystemConfigModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    theme: Literal["light", "dark", "system"] = "light"
    density: Literal["舒适", "紧凑"] = "舒适"
    language: Literal["简体中文", "English"] = "简体中文"
    date_format: str = Field(
        default="YYYY-MM-DD",
        validation_alias=AliasChoices("date_format", "dateFormat"),
        serialization_alias="dateFormat",
    )
    data_directory: str = Field(
        default_factory=resolve_default_data_directory,
        validation_alias=AliasChoices("data_directory", "dataDirectory"),
        serialization_alias="dataDirectory",
    )

    @field_validator("data_directory", mode="before")
    @classmethod
    def _normalize_data_directory(cls, value: object) -> str:
        return normalize_data_directory(value if isinstance(value, str) else None)
    auto_backup: str = Field(
        default="每日 02:00",
        validation_alias=AliasChoices("auto_backup", "autoBackup"),
        serialization_alias="autoBackup",
    )
    artifact_retention_days: int = Field(
        default=30,
        validation_alias=AliasChoices("artifact_retention_days", "artifactRetentionDays"),
        serialization_alias="artifactRetentionDays",
    )
    audit_retention_days: int = Field(
        default=180,
        validation_alias=AliasChoices("audit_retention_days", "auditRetentionDays"),
        serialization_alias="auditRetentionDays",
    )
    session_ttl_hours: int = Field(
        default=24,
        validation_alias=AliasChoices("session_ttl_hours", "sessionTtlHours"),
        serialization_alias="sessionTtlHours",
    )
    force_sso: bool = Field(
        default=False,
        validation_alias=AliasChoices("force_sso", "forceSso"),
        serialization_alias="forceSso",
    )
    storage_used_gb: float = Field(
        default=1.2,
        validation_alias=AliasChoices("storage_used_gb", "storageUsedGb"),
        serialization_alias="storageUsedGb",
    )
    storage_quota_gb: float = Field(
        default=5.0,
        validation_alias=AliasChoices("storage_quota_gb", "storageQuotaGb"),
        serialization_alias="storageQuotaGb",
    )
    version: str = "3.0.0"
