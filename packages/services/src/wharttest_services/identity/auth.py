"""Authentication, session lifecycle, TOTP MFA, SSO providers, system config, and API keys."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import secrets
import string
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from wharttest_contracts import (
    API_KEY_GRANTABLE_SCOPES,
    DEFAULT_ADMIN_DISPLAY_NAME,
    ApiKeyCreateRequest,
    ApiKeyCreateResponse,
    ApiKeyRecord,
    LoginRequest,
    LoginResponse,
    MfaSetupResponse,
    ServiceError,
    SessionInfo,
    SsoProviderConfig,
    SsoProviderSaveRequest,
    SsoTestConnectionRequest,
    SystemConfigModel,
    load_permission_registry,
)

from ..apikey_store import ApiKeyStore
from .avatar_store import user_avatar_seed, user_avatar_url
from .common import (
    _REQUEST_IDENTITY_CTX,
    DEFAULT_ADMIN_USER_ID,
    RequestIdentityContext,
    compute_totp,
    hash_password,
    needs_password_rehash,
    verify_password,
)
from .roles_permissions import LEGACY_EXPANSION

T = TypeVar("T")


def _api_key_time(value: str | None) -> datetime | None:
    """解析 API Key 记录里的 ISO 时间；缺失 / 不可解析回 None，无时区的按 UTC。"""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _has_control_chars(value: str) -> bool:
    """C0 / DEL 控制字符：名称与 id 都不该有——既不能进 PostgreSQL 文本（NUL 会截断语句），也不该上界面。"""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _is_grantable_api_key_scope(scope: str, grantable: frozenset[str]) -> bool:
    """操作级点在可授予目录内；或旧模块级范围名的换算结果全部落在目录内（空集不算：未登记的点一律拒绝）。"""
    if scope in grantable:
        return True
    expansion = LEGACY_EXPANSION.get(scope)
    return bool(expansion) and expansion <= grantable


class IdentityAuthMixin:
    """Password/SSO login, cookie & bearer sessions, lockout, MFA, system config, and machine API keys."""

    API_KEY_NAME_MAX_LENGTH = 64
    API_KEY_MAX_ACTIVE_PER_USER = 20
    API_KEY_EXPIRES_DAYS_MIN = 1
    API_KEY_EXPIRES_DAYS_MAX = 365
    API_KEY_LAST_USED_WRITE_INTERVAL = timedelta(minutes=5)

    if TYPE_CHECKING:
        MAX_FAILED_LOGINS: int
        LOCKOUT_MINUTES: int
        _users: dict[str, dict[str, Any]]
        _failed_logins: dict[str, int]
        _locked_until: dict[str, datetime]
        _sessions: dict[str, SessionInfo]
        _active_session_id: str | None
        _system_config: SystemConfigModel
        _sso_providers: dict[str, SsoProviderConfig]
        _api_keys: dict[str, ApiKeyRecord]
        _api_key_seq: int
        _api_keys_loaded: bool
        _api_key_store: ApiKeyStore
        current_user_id: str
        current_email: str
        current_display_name: str
        current_tenant_id: str
        current_role: str
        current_session_id: str | None

        def _find_user_by_email(self, email: str) -> dict[str, Any] | None: ...
        def _is_user_org_disabled(self, user: dict[str, Any]) -> bool: ...
        def _revoke_user_sessions(
            self, user_id: str, *, keep_session_id: str | None = None
        ) -> None: ...
        def _role_permissions_for(self, role_id: str) -> set[str]: ...
        def _require_user_action(self, action: str) -> None: ...
        def _is_platform_admin(self) -> bool: ...
        def _require_grantable_permissions(
            self, requested: Iterable[str], *, message: str
        ) -> None: ...
        def _resolve_role_id(self, role_ref: str) -> str: ...
        def role_label(self, role_id: str) -> str: ...
        def permissions_set(self) -> set[str]: ...

    @staticmethod
    def _validate_password_strength(password: str) -> str:
        cleaned = (password or "").strip()
        if len(cleaned) < 8:
            raise ServiceError("weak_password", "密码长度至少需要 8 位", http_status=400)
        return cleaned

    @staticmethod
    def _generate_temp_password(length: int = 12) -> str:
        alphabet = string.ascii_letters + string.digits
        chars = [
            secrets.choice(string.ascii_uppercase),
            secrets.choice(string.ascii_lowercase),
            secrets.choice(string.digits),
            *(secrets.choice(alphabet) for _ in range(max(5, length - 3))),
        ]
        secrets.SystemRandom().shuffle(chars)
        return "".join(chars)

    # ------------------------------------------------------------------
    # 登录失败锁定：密码登录、SSO 登录与 MFA 校验共用的一把按账号的锁
    # ------------------------------------------------------------------

    @staticmethod
    def _account_lock_key(user: dict[str, Any]) -> str:
        """锁定与计数的维度：账号的登录邮箱（与密码登录的 _failed_logins / _locked_until 同一键）。

        邮箱缺失的账号退回到按 id 计——绝不让两个账号共用一个空键、互相把对方锁掉。
        """
        email_key = str(user.get("email") or "").strip().lower()
        return email_key or f"uid:{user.get('id', '')}"

    def _reject_if_locked(
        self, email_key: str, *, current: datetime, subject: str, include_email: bool = False
    ) -> None:
        """账号还在锁定期内 → account_locked（429）：这一次提交的密码 / 动态码对不对都不看。

        include_email 只给「调用方自己填过这个邮箱」的入口用（密码登录、SSO 登录）；公开的
        mfa/verify 只拿到 userId，它的响应不回显账号邮箱。
        """
        locked_until = self._locked_until.get(email_key)
        if not locked_until or current >= locked_until:
            return
        remaining_sec = int((locked_until - current).total_seconds())
        data: dict[str, Any] = {"retryAfterSeconds": remaining_sec}
        if include_email:
            data["email"] = email_key
        raise ServiceError(
            "account_locked",
            f"{subject}次数过多，账号已锁定（剩余 {remaining_sec} 秒）",
            data=data,
            http_status=429,
        )

    def _count_failed_login(
        self,
        email_key: str,
        *,
        current: datetime,
        rejected: ServiceError,
        include_email: bool = False,
    ) -> ServiceError:
        """记一次登录失败，返回应当抛给调用方的错误。

        连续失败未到 MAX_FAILED_LOGINS：原样返回 rejected，把剩余次数写进它的 data；
        达到阈值则锁 LOCKOUT_MINUTES 分钟并改回 account_locked（429）。密码错误与动态码错误
        记在同一份计数上：一个账号的失败预算只有一份，换着因子试也一样耗尽。
        """
        fails = self._failed_logins.get(email_key, 0) + 1
        self._failed_logins[email_key] = fails
        if fails >= self.MAX_FAILED_LOGINS:
            self._locked_until[email_key] = current + timedelta(minutes=self.LOCKOUT_MINUTES)
            data: dict[str, Any] = {"failedAttempts": fails}
            if include_email:
                data["email"] = email_key
            return ServiceError(
                "account_locked",
                f"连续 {fails} 次登录失败，账号已锁定 {self.LOCKOUT_MINUTES} 分钟",
                data=data,
                http_status=429,
            )
        rejected.data = {"remainingAttempts": self.MAX_FAILED_LOGINS - fails}
        return rejected

    def _clear_failed_logins(self, email_key: str) -> None:
        """一次成功的登录 / 校验即清零：偶发输错不会越攒越多。"""
        self._failed_logins.pop(email_key, None)
        self._locked_until.pop(email_key, None)

    def login(self, req: LoginRequest, *, now: datetime | None = None) -> LoginResponse:
        current = now or datetime.now(UTC)
        email_key = req.email.strip().lower()
        if not email_key or "@" not in email_key:
            raise ServiceError("invalid_email", "请输入有效的企业邮箱地址", http_status=400)

        self._reject_if_locked(email_key, current=current, subject="密码连续错误", include_email=True)

        user = self._find_user_by_email(email_key)
        if not user or not verify_password(req.password, user["passwordHash"]):
            raise self._count_failed_login(
                email_key,
                current=current,
                rejected=ServiceError("invalid_credentials", "邮箱或密码错误", http_status=401),
                include_email=True,
            )

        if user.get("status") != "active":
            raise ServiceError("user_disabled", "该账号已被停用，请联系管理员", http_status=403)
        if self._is_user_org_disabled(user):
            raise ServiceError("org_disabled", "所属组织已被停用，暂无法登录，请联系管理员", http_status=403)

        if needs_password_rehash(str(user.get("passwordHash") or "")):
            user["passwordHash"] = hash_password(req.password)

        # 用户裁决：登录不再强制 MFA 第二步——mfaEnabled 只是数据字段，setup/verify/disable
        # 流程保持原样，登录路径不再调用 verify_mfa；密码错误锁定仍在函数开头生效。

        # Reset failed login counter
        self._clear_failed_logins(email_key)

        ttl_hours = 24 * 7 if req.remember_me else 12
        session = self._create_session_for_user(
            user, ttl_hours=ttl_hours, auth_method="password", now=current
        )
        return LoginResponse(ok=True, mfa_required=False, session=session)

    def _create_session_for_user(
        self,
        user: dict[str, Any],
        *,
        ttl_hours: int = 24,
        auth_method: str = "password",
        now: datetime | None = None,
    ) -> SessionInfo:
        current = now or datetime.now(UTC)
        expires = current + timedelta(hours=ttl_hours)
        session_id = f"sess-{secrets.token_urlsafe(18)}"
        role = user["role"]
        user["lastLoginAt"] = current.isoformat()
        user["presence"] = "在线"
        perms = sorted(self._role_permissions_for(role))

        sess = SessionInfo(
            session_id=session_id,
            user_id=user["id"],
            email=user["email"],
            display_name=user["displayName"],
            tenant_id=user["tenantId"],
            role=role,
            role_name=self.role_label(role),
            permissions=perms,
            created_at=current.isoformat(),
            expires_at=expires.isoformat(),
            auth_method=auth_method,  # type: ignore[arg-type]
            avatar_url=user_avatar_url(user),
            avatar_seed=user_avatar_seed(user),
            is_initial_account=user["id"] == DEFAULT_ADMIN_USER_ID,
        )
        self._sessions[session_id] = sess
        self._active_session_id = session_id
        return sess

    def resolve_cookie_session(self, session_id: str) -> RequestIdentityContext:
        sess = self._sessions.get(session_id)
        if not sess:
            raise ServiceError("session_invalid", "会话不存在或已失效，请重新登录", http_status=401)
        now = datetime.now(UTC)
        try:
            expires_at = datetime.fromisoformat(sess.expires_at)
        except ValueError:
            expires_at = now - timedelta(seconds=1)
        if expires_at <= now:
            self._sessions.pop(session_id, None)
            if self._active_session_id == session_id:
                self._active_session_id = None
            raise ServiceError("session_expired", "登录会话已过期，请重新登录", http_status=401)

        user = self._users.get(sess.user_id)
        if not user or user.get("status") != "active":
            self._sessions.pop(session_id, None)
            if self._active_session_id == session_id:
                self._active_session_id = None
            raise ServiceError("user_disabled", "该账号已被停用或不存在，请重新登录", http_status=401)
        if self._is_user_org_disabled(user):
            raise ServiceError("org_disabled", "所属组织已被停用，请重新登录", http_status=401)

        return RequestIdentityContext(
            user_id=user["id"],
            tenant_id=user.get("tenantId", sess.tenant_id),
            role=user["role"],
            display_name=user.get("displayName", sess.display_name),
            email=user.get("email", sess.email),
            org_id=user.get("orgId", ""),
            session_id=session_id,
        )

    def resolve_bearer_token(self, raw_token: str) -> RequestIdentityContext:
        rec = self.verify_api_key(raw_token)
        # 创建者状态校验已收口在 verify_api_key（_require_api_key_owner_active），这里取回创建者
        # 用于装配身份上下文；绝不回落成管理员——否则账号被删后它的令牌反而拿到全部权限（历史缺陷）。
        user = self._require_api_key_owner_active(rec)
        return RequestIdentityContext(
            user_id=user["id"],
            tenant_id=rec.tenant_id,
            role=user["role"],
            display_name=user.get("displayName", rec.created_by),
            email=user.get("email", ""),
            org_id=user.get("orgId", ""),
            api_key_scopes=frozenset(rec.scopes),
        )

    def resolve_user_context(
        self, user_id: str, *, tenant_id: str | None = None
    ) -> RequestIdentityContext:
        """按已验证外部凭据（如 MCP OAuth Grant）解析真实用户身份上下文（fail-closed）。"""
        uid = str(user_id or "").strip()
        user = self._users.get(uid) if uid else None
        if user is None:
            raise ServiceError("mcp_auth_failed", "OAuth 授权所属账号不存在", http_status=401)
        if user.get("status") != "active":
            raise ServiceError("user_disabled", "OAuth 授权所属账号已被停用", http_status=401)
        if self._is_user_org_disabled(user):
            raise ServiceError("org_disabled", "OAuth 授权所属组织已被停用", http_status=401)
        user_tenant = str(user.get("tenantId") or "t-1")
        if tenant_id and user_tenant != tenant_id:
            raise ServiceError("mcp_auth_failed", "OAuth 授权租户不匹配", http_status=401)
        return RequestIdentityContext(
            user_id=user["id"],
            tenant_id=user_tenant,
            role=user["role"],
            display_name=user.get("displayName", uid),
            email=user.get("email", ""),
            org_id=user.get("orgId", ""),
        )

    def unlock_account(self, email: str) -> dict[str, Any]:
        # 解锁成员归 user.edit（docs/PERMISSION-ACTIONS.md §2），统一口径见 USER_ACTION_PERMISSIONS。
        self._require_user_action("unlock")
        key = email.strip().lower()
        self._failed_logins.pop(key, None)
        self._locked_until.pop(key, None)
        return {"ok": True, "email": key, "unlocked": True}

    def change_password(self, user_id: str, current_password: str, new_password: str) -> dict[str, Any]:
        user = self._users.get(user_id)
        if not user or user.get("tenantId") != self.current_tenant_id:
            raise ServiceError("user_not_found", f"User {user_id!r} not found", http_status=404)
        if not verify_password(current_password, user["passwordHash"]):
            raise ServiceError("invalid_credentials", "当前密码不正确", http_status=401)
        cleaned = self._validate_password_strength(new_password)
        if verify_password(cleaned, user["passwordHash"]):
            raise ServiceError("password_unchanged", "新密码不能与当前密码相同", http_status=400)
        user["passwordHash"] = hash_password(cleaned)
        self._revoke_user_sessions(user_id, keep_session_id=self.current_session_id)
        return {"ok": True, "userId": user_id}

    def admin_reset_password(self, user_id: str, new_password: str | None = None) -> dict[str, Any]:
        # 统一口径（WHTEST-1243，产品裁决「权限树里勾选了这个权限，他就有这个权限」）：重置密码只认
        # user.edit，持有即可重置任意目标账号（含平台管理员与含 '*' 的角色）的密码——不再要求操作者是
        # 平台管理员，也不按目标角色追加闸门。
        self._require_user_action("reset_password")
        user = self._users.get(user_id)
        if not user or user.get("tenantId") != self.current_tenant_id:
            raise ServiceError("user_not_found", f"User {user_id!r} not found", http_status=404)
        temp_password: str | None = None
        if new_password is not None and new_password.strip():
            cleaned = self._validate_password_strength(new_password)
        else:
            cleaned = self._generate_temp_password()
            temp_password = cleaned
        user["passwordHash"] = hash_password(cleaned)
        email_key = str(user.get("email") or "").strip().lower()
        self._failed_logins.pop(email_key, None)
        self._locked_until.pop(email_key, None)
        self._revoke_user_sessions(user_id)
        return {
            "ok": True,
            "userId": user_id,
            "email": user["email"],
            "temporaryPassword": temp_password,
        }

    def logout(self, session_id: str | None = None) -> dict[str, Any]:
        target = session_id or self.current_session_id
        if target:
            self._sessions.pop(target, None)
        if self._active_session_id == target:
            self._active_session_id = None
        return {"ok": True, "loggedOut": True}

    def get_session(self, session_id: str | None = None, *, allow_default: bool = True) -> SessionInfo:
        if session_id:
            ctx = self.resolve_cookie_session(session_id)
            stored = self._sessions[session_id]
            user = self._users.get(ctx.user_id)
            return SessionInfo(
                session_id=session_id,
                user_id=ctx.user_id,
                email=ctx.email,
                display_name=ctx.display_name,
                tenant_id=ctx.tenant_id,
                role=ctx.role,
                role_name=self.role_label(ctx.role),
                permissions=sorted(self._role_permissions_for(ctx.role)),
                created_at=stored.created_at,
                expires_at=stored.expires_at,
                auth_method=stored.auth_method,
                avatar_url=user_avatar_url(user),
                avatar_seed=user_avatar_seed(user) or ctx.user_id,
                is_initial_account=ctx.user_id == DEFAULT_ADMIN_USER_ID,
            )
        ctx = _REQUEST_IDENTITY_CTX.get()
        if ctx is not None:
            stored = self._sessions.get(ctx.session_id) if ctx.session_id else None
            user = self._users.get(ctx.user_id)
            now = datetime.now(UTC)
            return SessionInfo(
                session_id=ctx.session_id or "sess-token",
                user_id=ctx.user_id,
                email=ctx.email,
                display_name=ctx.display_name,
                tenant_id=ctx.tenant_id,
                role=ctx.role,
                role_name=self.role_label(ctx.role),
                permissions=sorted(self.permissions_set()),
                created_at=stored.created_at if stored else now.isoformat(),
                expires_at=stored.expires_at if stored else (now + timedelta(hours=24)).isoformat(),
                auth_method=(
                    stored.auth_method
                    if stored
                    else ("api_key" if ctx.api_key_scopes is not None else "password")
                ),
                avatar_url=user_avatar_url(user),
                avatar_seed=user_avatar_seed(user) or ctx.user_id,
                is_initial_account=ctx.user_id == DEFAULT_ADMIN_USER_ID,
            )
        if not allow_default:
            raise ServiceError("unauthenticated", "未登录或会话已失效，请重新登录", http_status=401)
        now = datetime.now(UTC)
        user = self._users.get(self.current_user_id)
        return SessionInfo(
            session_id="sess-default",
            user_id=self.current_user_id,
            email=self.current_email,
            display_name=self.current_display_name,
            tenant_id=self.current_tenant_id,
            role=self.current_role,
            role_name=self.role_label(self.current_role),
            permissions=sorted(self.permissions_set()),
            created_at=now.isoformat(),
            expires_at=(now + timedelta(hours=24)).isoformat(),
            auth_method="password",
            avatar_url=user_avatar_url(user),
            avatar_seed=user_avatar_seed(user) or self.current_user_id,
            is_initial_account=self.current_user_id == DEFAULT_ADMIN_USER_ID,
        )

    def forgot_password(self, email: str) -> dict[str, Any]:
        normalized = email.strip().lower()
        if not normalized or "@" not in normalized:
            raise ServiceError("invalid_email", "请输入有效的企业邮箱地址", http_status=400)
        return {
            "ok": True,
            "email": normalized,
            "message": f"重置链接已发送至 {normalized}",
            "resetTokenHint": f"rst-{uuid4().hex[:8]}",
        }

    # ------------------------------------------------------------------
    # TOTP MFA & Recovery Codes
    # ------------------------------------------------------------------
    def setup_mfa(self, user_id: str | None = None) -> MfaSetupResponse:
        uid = user_id or self.current_user_id
        # 统一口径（WHTEST-1243）：开启 / 重置 MFA 会换掉密钥与恢复码，并让该账号此后登录都必须二次验证。
        # 本人操作自己的 MFA 是自助能力，不设任何门槛；给「他人」开启或重置是成员账号的维护动作，
        # 只认 user.edit。判定收口在服务层：路由只要求登录，缺点的成员连「账号不存在」都问不到。
        if uid != self.current_user_id:
            self._require_user_action("mfa")
        user = self._users.get(uid)
        if not user or user.get("tenantId") != self.current_tenant_id:
            raise ServiceError("user_not_found", f"User {uid!r} not found", http_status=404)
        secret_b32 = base64.b32encode(secrets.token_bytes(10)).decode("ascii").rstrip("=")
        recovery_codes = [f"WH-{secrets.token_hex(3).upper()}" for _ in range(6)]
        user["mfaSecret"] = secret_b32
        user["recoveryCodes"] = list(recovery_codes)
        user["mfaEnabled"] = True
        uri = f"otpauth://totp/WHartTest:{user['email']}?secret={secret_b32}&issuer=WHartTest"
        return MfaSetupResponse(
            user_id=uid,
            secret=secret_b32,
            otpauth_uri=uri,
            recovery_codes=recovery_codes,
        )

    @staticmethod
    def _consume_mfa_code(user: dict[str, Any], code: str, *, timestamp: int | None) -> str | None:
        """命中的验证方式（recovery_code / totp）；没命中回 None。恢复码命中即消耗（一次性）。"""
        # 一律按字节做常数时间比较：str 形式的 compare_digest 遇到非 ASCII 输入会抛 TypeError。
        presented = code.encode("utf-8")
        if code:
            for recovery in user.get("recoveryCodes") or []:
                if hmac.compare_digest(str(recovery).encode("utf-8"), presented):
                    user["recoveryCodes"].remove(recovery)
                    return "recovery_code"
        secret_b32 = str(user["mfaSecret"])
        base_ts = timestamp if timestamp is not None else int(time.time())
        for delta in (-30, 0, 30):
            expected = compute_totp(secret_b32, timestamp=base_ts + delta)
            if hmac.compare_digest(expected.encode("ascii"), presented):
                return "totp"
        return None

    def verify_mfa(self, user_id: str, code: str, *, timestamp: int | None = None) -> dict[str, Any]:
        """校验一次性动态码或恢复码：失败计入登录锁定，成功清零。

        这是公开端点 POST /api/v1/auth/mfa/verify、密码 / SSO 两步登录的第二步与「本人关闭 MFA」的
        二次验证共用的唯一校验口。它此前不计失败次数，等于给任何人一个可以无限试的动态码 / 恢复码
        探测口；现在与密码错误共用同一把按账号的锁（MAX_FAILED_LOGINS 次 / LOCKOUT_MINUTES 分钟）：
        锁定期内连正确的码也拒绝，直到锁定期满或被解锁（POST /auth/unlock）。
        跨租户的 userId 与不存在的 userId 同样按 404 处理（WHTEST-1298，与 setup_mfa / disable_mfa
        的「跨租户一律 404」同口径）：公开端点的失败绝不计到其他租户账号的登录锁上，更不能把它们锁掉。
        """
        user = self._users.get(user_id)
        if not user or user.get("tenantId") != self.current_tenant_id:
            raise ServiceError("user_not_found", f"User {user_id!r} not found", http_status=404)
        if not user.get("mfaSecret"):
            raise ServiceError("mfa_not_configured", "该用户未配置 MFA", http_status=400)
        current = datetime.now(UTC)
        email_key = self._account_lock_key(user)
        self._reject_if_locked(email_key, current=current, subject="MFA 验证失败")
        method = self._consume_mfa_code(user, code.strip(), timestamp=timestamp)
        if method is None:
            raise self._count_failed_login(
                email_key,
                current=current,
                rejected=ServiceError("invalid_mfa_code", "MFA 验证码无效或已过期", http_status=401),
            )
        self._clear_failed_logins(email_key)
        return {"ok": True, "userId": user_id, "method": method}

    def disable_mfa(self, user_id: str | None = None, code: str | None = None) -> dict[str, Any]:
        """关闭 MFA：密钥与剩余恢复码一并作废，此后登录不再要求二次验证。只回状态，不回任何凭据。

        - 本人关闭自己：必须先过一次二次验证（当前有效的动态码，或消耗一个恢复码）。会话被冒用时，
          只拿到 Cookie 的人不能顺手把二次验证关掉；接受恢复码是为了让丢了验证器的人还有自救的出口。
          二次验证的失败同样计入登录锁定，冒用者至多试 MAX_FAILED_LOGINS 次。
        - 给他人关闭：只认 user.edit（与开启 / 重置同一判定），不要求二次验证——持有者本来就能重置
          对方的 MFA（拿到新密钥）与密码，关 MFA 并不超出这份权限；对方的动态码操作者无从得知，
          平台也没有「操作者自身再验证一次」的步骤。动作进操作日志可追责。

        鉴权顺序：授权（403）先于账号存在性（404），缺点的成员问不到账号是否存在；跨租户一律 404。
        """
        uid = user_id or self.current_user_id
        is_self = uid == self.current_user_id
        if not is_self:
            self._require_user_action("mfa")
            if (code or "").strip():
                raise ServiceError(
                    "mfa_code_not_applicable",
                    "为他人关闭 MFA 凭 user.edit 即可，不需要也不能提交动态码",
                    http_status=400,
                )
        user = self._users.get(uid)
        if not user or user.get("tenantId") != self.current_tenant_id:
            raise ServiceError("user_not_found", f"User {uid!r} not found", http_status=404)
        if is_self:
            provided = (code or "").strip()
            if not provided:
                raise ServiceError(
                    "mfa_code_required",
                    "关闭 MFA 需要先完成二次验证，请输入当前有效的动态码或一个恢复码",
                    http_status=400,
                )
            self.verify_mfa(uid, provided)
        user["mfaEnabled"] = False
        user["mfaSecret"] = None
        user["recoveryCodes"] = []
        return {"ok": True, "userId": uid, "mfaEnabled": False}

    def account_email(self, user_id: str) -> str:
        """登录失败通知用：账号 id → 通讯录里登记的邮箱（查不到 / 跨租户回空串）。

        与 known_account_email 同一条纪律：通知只回显通讯录里真实存在的账号，绝不把调用方填写的
        任意文本（这里是 userId）借平台之手广播出去；且只认当前租户的账号——跨租户账号的邮箱
        绝不回显进本租户的通知（WHTEST-1298）。
        """
        user = self._users.get(str(user_id or ""))
        if not user or user.get("tenantId") != self.current_tenant_id:
            return ""
        return str(user.get("email") or "")

    # ------------------------------------------------------------------
    # SSO Login & Providers
    # ------------------------------------------------------------------
    def list_sso_providers(self, *, only_enabled: bool = False) -> list[SsoProviderConfig]:
        items = list(self._sso_providers.values())
        if only_enabled:
            items = [p for p in items if p.enabled]
        return [p.model_copy(deep=True) for p in items]

    def get_sso_provider(self, provider_id: str) -> SsoProviderConfig:
        p = self._sso_providers.get(provider_id)
        if not p:
            p = next(
                (item for item in self._sso_providers.values() if item.name.lower() == provider_id.lower()),
                None,
            )
        if not p:
            raise ServiceError(
                "sso_provider_not_found", f"SSO provider {provider_id!r} not found", http_status=404
            )
        return p.model_copy(deep=True)

    def test_sso_connection(self, req: SsoTestConnectionRequest) -> dict[str, Any]:
        """Test SSO draft connection WITHOUT mutating saved provider list (README.md §143)."""
        if not req.issuer_url.startswith(("http://", "https://", "urn:")):
            raise ServiceError(
                "sso_test_failed",
                "Issuer / Metadata URL 格式无效，需以 https:// 或 urn: 开头",
                http_status=400,
            )
        if not req.client_id.strip():
            raise ServiceError("sso_test_failed", "Client ID / Entity ID 不能为空", http_status=400)
        return {
            "ok": True,
            "protocol": req.protocol,
            "issuerUrl": req.issuer_url,
            "latencyMs": 42,
            "saved": False,
            "message": f"{req.protocol} 端点连通性校验通过（草稿测试，未保存）",
        }

    def save_sso_provider(
        self, req: SsoProviderSaveRequest, *, provider_id: str | None = None
    ) -> SsoProviderConfig:
        # SSO 自动建号会按 defaultRole 赋予权限，因此该角色必须落在操作者自身权限范围内。
        default_role_ref = (req.default_role or "").strip()
        if default_role_ref:
            try:
                default_role_id = self._resolve_role_id(default_role_ref)
            except ServiceError:
                default_role_id = ""
            if default_role_id:
                self._require_grantable_permissions(
                    self._role_permissions_for(default_role_id),
                    message="不能把 SSO 默认角色设置为超出自身权限范围的角色",
                )
        pid = provider_id or req.id or f"sso-{uuid4().hex[:6]}"
        if req.is_default:
            for existing in self._sso_providers.values():
                existing.is_default = False
        cfg = SsoProviderConfig(
            id=pid,
            name=req.name.strip() or pid,
            protocol=req.protocol,
            enabled=req.enabled,
            is_default=req.is_default,
            issuer_url=req.issuer_url.strip(),
            client_id=req.client_id.strip(),
            callback_url=req.callback_url.strip()
            or f"https://wharttest.example.com/api/v1/auth/sso/{pid}/callback",
            auto_create_user=req.auto_create_user,
            default_role=req.default_role,
            allowed_domains=list(req.allowed_domains),
            attribute_mapping=dict(req.attribute_mapping),
        )
        self._sso_providers[pid] = cfg
        return cfg.model_copy(deep=True)

    def toggle_sso_provider(self, provider_id: str, enabled: bool) -> SsoProviderConfig:
        p = self._sso_providers.get(provider_id)
        if not p:
            raise ServiceError(
                "sso_provider_not_found", f"SSO provider {provider_id!r} not found", http_status=404
            )
        p.enabled = enabled
        return p.model_copy(deep=True)

    def set_default_sso_provider(self, provider_id: str) -> SsoProviderConfig:
        p = self._sso_providers.get(provider_id)
        if not p:
            raise ServiceError(
                "sso_provider_not_found", f"SSO provider {provider_id!r} not found", http_status=404
            )
        for item in self._sso_providers.values():
            item.is_default = item.id == provider_id
        p.enabled = True
        return p.model_copy(deep=True)

    def delete_sso_provider(self, provider_id: str) -> dict[str, Any]:
        p = self._sso_providers.get(provider_id)
        if not p:
            raise ServiceError(
                "sso_provider_not_found", f"SSO provider {provider_id!r} not found", http_status=404
            )
        was_default = p.is_default
        self._sso_providers.pop(provider_id, None)
        if was_default and self._sso_providers:
            first = next(iter(self._sso_providers.values()))
            first.is_default = True
        return {"ok": True, "deletedProviderId": provider_id}

    # ------------------------------------------------------------------
    # System Configuration (Base 1.4)
    # ------------------------------------------------------------------
    def get_system_config(self) -> SystemConfigModel:
        # 旧版本把数据目录写死成 Windows 路径并随快照持久化：读取时按当前运行环境归一化，
        # 避免 Linux / 容器部署仍展示 D:\WhartTest\workspace 这类不可用路径。
        normalized = SystemConfigModel.model_validate(
            self._system_config.model_dump(by_alias=True)
        )
        self._system_config = normalized
        return normalized.model_copy(deep=True)

    def update_system_config(self, patch: dict[str, Any]) -> SystemConfigModel:
        merged = {**self._system_config.model_dump(by_alias=True), **patch}
        self._system_config = SystemConfigModel.model_validate(merged)
        return self._system_config.model_copy(deep=True)

    def reset_system_config(self) -> SystemConfigModel:
        self._system_config = SystemConfigModel()
        return self._system_config.model_copy(deep=True)

    def check_system_update(self) -> dict[str, Any]:
        return {
            "ok": True,
            "currentVersion": self._system_config.version,
            "latestVersion": "3.0.0",
            "upToDate": True,
            "checkedAt": datetime.now(UTC).isoformat(),
            "message": "当前已是最新版本 v3.0.0",
        }

    def sso_login(
        self,
        provider_id: str,
        *,
        email: str = "admin@admin.com",
        display_name: str = DEFAULT_ADMIN_DISPLAY_NAME,
        sso_plugin_active: bool = True,
        mfa_code: str | None = None,
    ) -> LoginResponse:
        """SSO 登录建会话：与密码登录同口径，MFA 不再是登录的强制第二步（用户裁决）。

        开了 MFA 的账号也凭断言直接建会话；mfa_code 形参仅为兼容旧调用方保留，不再校验。
        """
        if not sso_plugin_active:
            raise ServiceError(
                "plugin_not_active",
                "单点登录（SSO）插件未启用，请先在插件市场安装并启用 wharttest.integration.sso",
                http_status=404,
            )
        provider = self._sso_providers.get(provider_id)
        if not provider:
            provider = next(
                (p for p in self._sso_providers.values() if p.name.lower() == provider_id.lower()),
                None,
            )
        if not provider:
            raise ServiceError(
                "sso_provider_not_found", f"SSO provider {provider_id!r} not found", http_status=404
            )
        if not provider.enabled:
            raise ServiceError(
                "sso_provider_disabled", f"SSO provider {provider.name!r} is disabled", http_status=403
            )

        domain = email.split("@")[-1].lower() if "@" in email else ""
        if provider.allowed_domains and domain not in [d.lower() for d in provider.allowed_domains]:
            raise ServiceError(
                "sso_domain_not_allowed",
                f"Email domain {domain!r} is not in allowed domains {provider.allowed_domains}",
                http_status=403,
            )

        user = self._find_user_by_email(email)
        if not user:
            if not provider.auto_create_user:
                raise ServiceError(
                    "sso_auto_provision_disabled", "该 SSO 提供商未开启自动建号", http_status=403
                )
            default_role_ref = (provider.default_role or "").strip()
            if not default_role_ref:
                raise ServiceError("role_required", "该 SSO 提供商未配置有效的默认角色", http_status=400)
            resolved_role = self._resolve_role_id(default_role_ref)
            new_uid = f"u-sso-{uuid4().hex[:6]}"
            user = {
                "id": new_uid,
                "tenantId": self.current_tenant_id,
                "email": email,
                "displayName": display_name or email.split("@")[0],
                "role": resolved_role,
                "orgId": "",
                "orgName": "",
                "status": "active",
                "passwordHash": hash_password(secrets.token_hex(16)),
                "mfaEnabled": False,
                "mfaSecret": None,
                "recoveryCodes": [],
                "lastLoginAt": datetime.now(UTC).isoformat(),
                "avatarSeed": secrets.token_hex(6),
                "avatarRev": "",
            }
            self._users[new_uid] = user

        # 用户裁决：SSO 登录同样不再强制 MFA 第二步，凭断言直接按既有成功路径签发会话；
        # mfa_code 入参保留以兼容旧客户端（带码也不校验、被忽略）。

        session = self._create_session_for_user(user, ttl_hours=24, auth_method="sso")
        return LoginResponse(ok=True, mfa_required=False, session=session)

    # ------------------------------------------------------------------
    # API Keys (Machine Identity)
    # ------------------------------------------------------------------
    def api_key_grantable_scopes(self) -> list[dict[str, str | None]]:
        """可授予 API Key 的范围目录：从注册表取 domain / menu，供前端按侧栏菜单分组勾选。"""
        by_point = {entry.point: entry for entry in load_permission_registry().permissions}
        return [
            {"point": point, "domain": by_point[point].domain, "menu": by_point[point].menu}
            for point in API_KEY_GRANTABLE_SCOPES
        ]

    def _ensure_api_keys_loaded(self) -> None:
        """PG 模式首次使用：把旧快照经 setattr 交进来的密钥一次性导入新表，并把 id 的序号对齐到表里已有的编号。

        导入保留原 id 与哈希，按 id / 哈希幂等，PG 里已有的行（状态可能更新）不被覆盖；被存储按数据拒收
        的那一行只跳过并告警（见 ``ApiKeyStore.import_legacy``）。此后所有读写都直接走表，进程内不再
        保留第二份索引：表是唯一事实源，撤销落库即刻生效。库不可用抛 503 且不标记已加载，下次重试。
        内存模式下字典本身就是存储，无需准备。
        """
        if self._api_keys_loaded:
            return
        if self._api_key_store.needs_io:
            self._api_key_store.import_legacy(list(self._api_keys.values()))
            self._api_key_store.align_id_sequence(
                self._max_key_number(self._api_key_store.list_ids())
            )
        self._api_keys_loaded = True

    @staticmethod
    def _max_key_number(key_ids: Iterable[str]) -> int:
        """已有的 ak-NNN 里最大的编号（没有就是 0）。"""
        best = 0
        for key_id in key_ids:
            tail = key_id[3:]
            if key_id.startswith("ak-") and tail.isdigit():
                best = max(best, int(tail))
        return best

    def _next_api_key_id(self) -> str:
        """下一把密钥的 id（ak-NNN）。

        PG 模式取库里的 SEQUENCE：撤销即删行，编号不能按表里现存的最大 id 回退——重启后会把已撤销密钥的
        id 发给新密钥，按 id 留痕的操作日志就分不清新旧两把，拿着旧 id 的自动化还可能撤销错对象。内存模式的
        字典不会丢行，进程内自增就够。
        """
        if self._api_key_store.needs_io:
            return f"ak-{self._api_key_store.next_id_number():03d}"
        self._api_key_seq += 1
        return f"ak-{self._api_key_seq:03d}"

    def _find_api_key(self, key_id: str) -> ApiKeyRecord | None:
        # 控制字符不可能是生成出来的 id：按不存在处理，不让畸形输入碰到存储（PG 模式下它还会触发退避）。
        if _has_control_chars(key_id):
            return None
        if self._api_key_store.needs_io:
            return self._api_key_store.get(key_id)
        return self._api_keys.get(key_id)

    def _validate_api_key_scopes(self, scopes: list[str]) -> list[str]:
        """创建校验：非空、无重复、每一项都在可授予范围内（'*' 与已废弃点一律拒绝）。

        目录只给操作级点；旧的模块级范围名（注册表带 replacedBy 的过渡别名）不再出现在目录里，
        但提交仍受理——只要它换算出的操作级点全部落在可授予范围内，就照提交的原样保存，
        使用时按换算收窄（与 permissions_set 同口径）。换算不全在目录内的别名一律拒绝。
        """
        normalized = [str(scope).strip() for scope in (scopes or []) if str(scope).strip()]
        if not normalized:
            raise ServiceError(
                "invalid_api_key_scopes", "API Key 至少需要勾选一个范围", http_status=400
            )
        if len(set(normalized)) != len(normalized):
            raise ServiceError("invalid_api_key_scopes", "API Key 范围不能重复", http_status=400)
        grantable = frozenset(API_KEY_GRANTABLE_SCOPES)
        if any(not _is_grantable_api_key_scope(scope, grantable) for scope in normalized):
            raise ServiceError(
                "invalid_api_key_scopes", "API Key 范围必须是可授予的权限点", http_status=400
            )
        return normalized

    @staticmethod
    def _api_key_is_active(key: ApiKeyRecord, now: datetime) -> bool:
        """有效 = 未撤销且尚未过期（过期后状态要等到下次使用才会被改写，这里按时间判）。"""
        expires_at = _api_key_time(key.expires_at)
        return key.status == "active" and expires_at is not None and expires_at > now

    def _active_api_key_count(self, tenant_id: str, user_id: str, now: datetime) -> int:
        if self._api_key_store.needs_io:
            candidates = self._api_key_store.list_for(tenant_id, created_by=user_id, status="active")
        else:
            candidates = [
                k
                for k in self._api_keys.values()
                if k.tenant_id == tenant_id and k.created_by == user_id
            ]
        return sum(1 for key in candidates if self._api_key_is_active(key, now))

    def create_api_key(self, req: ApiKeyCreateRequest) -> ApiKeyCreateResponse:
        self._ensure_api_keys_loaded()
        name = (req.name or "").strip()
        if not 1 <= len(name) <= self.API_KEY_NAME_MAX_LENGTH:
            raise ServiceError(
                "invalid_api_key_name", "API Key 名称长度需为 1-64 个字符", http_status=400
            )
        if _has_control_chars(name):
            raise ServiceError(
                "invalid_api_key_name", "API Key 名称不能包含控制字符", http_status=400
            )
        scopes = self._validate_api_key_scopes(req.scopes)
        days = int(req.expires_days)
        if not self.API_KEY_EXPIRES_DAYS_MIN <= days <= self.API_KEY_EXPIRES_DAYS_MAX:
            raise ServiceError(
                "invalid_api_key_expiry", "API Key 有效期需为 1-365 天", http_status=400
            )
        # 非管理员不能授予自己没有的权限；管理员（含 '*'）不受限，但也只能从可授予范围里选。
        self._require_grantable_permissions(scopes, message="不能授予超出自身权限范围的范围")
        now = datetime.now(UTC)
        tenant_id, user_id = self.current_tenant_id, self.current_user_id
        raw_token = f"wtk_live_{secrets.token_hex(16)}"
        bound_to_pg = self._api_key_store.needs_io
        # 有效计数与插入必须在同一个互斥区里：PG 模式下各请求由 to_thread 并发执行，计数与插入各自持锁、
        # 中间松开，并发创建会各自读到「还差一把」再各自插入、一起越过每用户限额。内存模式下创建在
        # 事件循环上同步执行、不交错，这个互斥区只是空操作。
        with self._api_key_store.quota_zone():
            if self._active_api_key_count(tenant_id, user_id, now) >= self.API_KEY_MAX_ACTIVE_PER_USER:
                raise ServiceError(
                    "api_key_limit_reached", "每个用户最多保留 20 个有效 API Key", http_status=400
                )
            while True:
                # id 的唯一性最终由表的主键保证：有写入绕过了 SEQUENCE（升级前的进程还按老办法发号、手工导入的行）
                # 占了这个编号时插入会撞上，换下一个即可；内存模式单线程执行，字典查重即可。
                key_id = self._next_api_key_id()
                record = ApiKeyRecord(
                    id=key_id,
                    tenant_id=tenant_id,
                    name=name,
                    prefix=raw_token[:14] + "...",
                    key_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
                    scopes=scopes,
                    created_by=user_id,
                    created_at=now.isoformat(),
                    expires_at=(now + timedelta(days=days)).isoformat(),
                    status="active",
                )
                if bound_to_pg:
                    if self._api_key_store.insert(record):
                        break
                    # 没插进去分两种：id 被占 → 换下一个；同一令牌的行已经在表里 → 这把就是它。后者发生在
                    # 落库成功但响应丢失、存储层重连重试的时候——不区分的话会一直换 id 重插同一个哈希，
                    # 每次都撞哈希唯一索引，循环永不结束。
                    existing = self._api_key_store.find_by_hash(record.key_hash)
                    if existing is not None:
                        return ApiKeyCreateResponse(
                            record=existing.model_copy(deep=True), raw_token=raw_token
                        )
                elif key_id not in self._api_keys:
                    self._api_keys[key_id] = record
                    break
        return ApiKeyCreateResponse(record=record.model_copy(deep=True), raw_token=raw_token)

    def list_api_keys(self, tenant_id: str | None = None) -> list[ApiKeyRecord]:
        """API Key 是个人凭据：所有人（含平台管理员）都只看自己创建的。

        管理员不再看全租户——个人凭据的可见面不随管理权限放大（与 Skill / 外部 MCP / 节点
        「私有一律仅本人可见、管理权限不放大可见面」同一口径）；核查他人凭据走操作日志与审计。
        撤销即删行，表里不再新产生 revoked 行；旧版本留下的 revoked 墓碑仍在表里（认不了证），这里
        一并不列——列表里只有还能用的和已过期的。
        """
        self._ensure_api_keys_loaded()
        effective_tenant = tenant_id or self.current_tenant_id
        owner = self.current_user_id
        if self._api_key_store.needs_io:
            items = self._api_key_store.list_for(effective_tenant, created_by=owner)
        else:
            items = [
                k
                for k in self._api_keys.values()
                if k.tenant_id == effective_tenant and k.created_by == owner
            ]
        return [k.model_copy(deep=True) for k in items if k.status != "revoked"]

    def revoke_api_key(self, key_id: str) -> ApiKeyRecord:
        """撤销 = 删行（同 GitLab 令牌）：不属于自己的一律按 404（不泄露存在性）。

        个人凭据只有创建人能撤销，管理员也不例外（越权尝试由写路由的 deny 审计留痕）；
        行已不在——重复撤销、并发撤销先删了——同样按 404：撤销没有「已撤销」这个可重复命中的状态。
        """
        self._ensure_api_keys_loaded()
        record = self._find_api_key(key_id)
        if (
            record is None
            or record.tenant_id != self.current_tenant_id
            or record.created_by != self.current_user_id
        ):
            raise ServiceError("api_key_not_found", "API Key 不存在", http_status=404)
        if self._api_key_store.needs_io:
            if not self._api_key_store.delete(key_id):
                raise ServiceError("api_key_not_found", "API Key 不存在", http_status=404)
        else:
            self._api_keys.pop(key_id, None)
        # 响应交回这把密钥撤销前的样子、状态记为 revoked（行已经删了，这个状态只出现在这一次响应里）。
        return record.model_copy(deep=True, update={"status": "revoked"})

    def _require_api_key_owner_active(self, rec: ApiKeyRecord) -> dict[str, Any]:
        """API Key 的创建者必须仍在册且启用（WHTEST-1090）。

        校验接口与真实请求认证必须对同一把令牌给出一致结论：创建者被停用 / 删除 / 所属组织停用后
        令牌即失效。绝不回落成管理员——否则账号被删后它的令牌反而拿到全部权限（历史缺陷）。
        """
        user = self._users.get(rec.created_by)
        if user is None:
            raise ServiceError("invalid_api_key", "API Key 所属账号不存在", http_status=401)
        if user.get("status") != "active":
            raise ServiceError("user_disabled", "API Key 所属账号已被停用", http_status=401)
        if self._is_user_org_disabled(user):
            raise ServiceError("org_disabled", "API Key 所属组织已被停用", http_status=401)
        return user

    def _delete_user_api_keys(self, user_id: str) -> int:
        """删除某用户签发的全部 API Key（删用户时联动清理，WHTEST-1090 附带孤儿行）。返回删除数量。

        撤销即删行、不留墓碑：账号都没了，它签发的令牌不能再认证，也不该在列表里留下无主记录。
        """
        self._ensure_api_keys_loaded()
        removed = 0
        if self._api_key_store.needs_io:
            for rec in self._api_key_store.list_for(self.current_tenant_id, created_by=user_id):
                if self._api_key_store.delete(rec.id):
                    removed += 1
        else:
            orphan_ids = [
                kid
                for kid, key in self._api_keys.items()
                if key.created_by == user_id and key.tenant_id == self.current_tenant_id
            ]
            for kid in orphan_ids:
                self._api_keys.pop(kid, None)
                removed += 1
        return removed

    def verify_api_key(self, raw_token: str, *, required_scope: str | None = None) -> ApiKeyRecord:
        self._ensure_api_keys_loaded()
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        if self._api_key_store.needs_io:
            # 按哈希走唯一索引查表：撤销 / 过期落库后下一次认证就失败，不依赖任何进程内缓存。
            record = self._api_key_store.find_by_hash(token_hash)
        else:
            record = next(
                (k for k in self._api_keys.values() if hmac.compare_digest(k.key_hash, token_hash)),
                None,
            )
        if record is None:
            raise ServiceError("invalid_api_key", "Invalid API Key", http_status=401)
        if record.status != "active":
            raise ServiceError("api_key_revoked", "API Key 已失效", http_status=401)
        now = datetime.now(UTC)
        expires_at = _api_key_time(record.expires_at)
        if expires_at is None or expires_at < now:
            # 把 active 改成 expired 只是记账：认证结论（已过期 → 401）由读到的行决定，回写失败也不改结论；
            # 这行若已被并发撤销删掉，回写改不到任何行。
            try:
                self._api_key_store.update_status(record.id, "expired", only_if="active")
            except ServiceError:  # 存储层已告警；记账写失败只影响列表里的状态展示，不改变 401 的结论
                pass
            record.status = "expired"
            raise ServiceError("api_key_expired", "API Key 已过期", http_status=401)
        # WHTEST-1090：密钥本身有效还不够，创建者账号被停用 / 删除后校验接口同样必须判失效，
        # 与 resolve_bearer_token 的真实请求认证保持同一结论（此前 verify 只查密钥、误报 200）。
        self._require_api_key_owner_active(record)
        if required_scope and required_scope not in record.scopes and "*" not in record.scopes:
            raise ServiceError("permission_denied", "API Key 缺少所需的范围", http_status=403)
        self._touch_api_key_used(record, now)
        return record.model_copy(deep=True)

    def _touch_api_key_used(self, record: ApiKeyRecord, now: datetime) -> None:
        """last_used_at 回写节流：同一把密钥在间隔窗口内最多写一次，请求热路径不做无谓 IO。"""
        last = _api_key_time(record.last_used_at)
        if last is not None and now - last < self.API_KEY_LAST_USED_WRITE_INTERVAL:
            return
        stamp = now.isoformat()
        self._api_key_store.touch_last_used(record.id, stamp)
        record.last_used_at = stamp

    async def _api_key_io(self, operation: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
        """API Key 操作在 PG 模式下有同步 IO：异步路径统一挪到工作线程，不占事件循环。"""
        if self._api_key_store.needs_io:
            return await asyncio.to_thread(operation, *args, **kwargs)
        return operation(*args, **kwargs)

    async def resolve_bearer_token_async(self, raw_token: str) -> RequestIdentityContext:
        return await self._api_key_io(self.resolve_bearer_token, raw_token)

    async def list_api_keys_async(self, tenant_id: str | None = None) -> list[ApiKeyRecord]:
        return await self._api_key_io(self.list_api_keys, tenant_id)

    async def create_api_key_async(self, req: ApiKeyCreateRequest) -> ApiKeyCreateResponse:
        return await self._api_key_io(self.create_api_key, req)

    async def revoke_api_key_async(self, key_id: str) -> ApiKeyRecord:
        return await self._api_key_io(self.revoke_api_key, key_id)

    async def verify_api_key_async(
        self, raw_token: str, *, required_scope: str | None = None
    ) -> ApiKeyRecord:
        return await self._api_key_io(self.verify_api_key, raw_token, required_scope=required_scope)
