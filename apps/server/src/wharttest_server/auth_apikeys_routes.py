"""Dedicated FastAPI router for authentication, session, MFA, SSO login, and API keys (`/api/v1/auth/*`, `/api/v1/api-keys*`)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from wharttest_contracts import (
    ApiKeyCreateRequest,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    LoginRequest,
    MfaVerifyRequest,
    ServiceError,
)
from wharttest_services import current_request_context

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

logger = logging.getLogger("wharttest_server.auth")

# SSO 登录里真正表示「这个身份被拒绝登录」的错误码：域不在白名单、未开自动建号，以及账号开了 MFA 之后
# 第二步的动态码错误与它触发的锁定（与密码登录带 mfaCode 的失败同一口径）。其余失败（插件未启用、
# 服务商不存在 / 已停用、没配默认角色）是配置或可用性问题，不产生登录失败事件。
_SSO_SIGNIN_REJECTED = frozenset(
    {"sso_domain_not_allowed", "sso_auto_provision_disabled", "invalid_mfa_code", "account_locked"}
)
# mfa/verify 的失败同样记在登录锁上：订阅了登录失败 / 锁定规则的管理员也要收到这两个事件。
_MFA_SIGNIN_REJECTED = frozenset({"invalid_mfa_code", "account_locked"})


class SsoLoginBody(BaseModel):
    """SSO 登录第二步的请求体：账号开了 MFA 时提交动态码 / 恢复码。

    不带请求体 = 第一步，服务端只回「需要动态码」而不发会话。
    """

    model_config = ConfigDict(populate_by_name=True)

    mfa_code: str | None = Field(
        default=None,
        validation_alias=AliasChoices("mfa_code", "mfaCode"),
        serialization_alias="mfaCode",
    )


class MfaDisableBody(BaseModel):
    """POST /api/v1/auth/mfa/disable 的请求体：目标账号（缺省 = 本人）与本人关闭时的二次验证码。

    字段名与 MfaVerifyRequest 一致；code 可省略——给他人关闭凭 user.edit，不需要也不能提交动态码。
    """

    model_config = ConfigDict(populate_by_name=True)

    user_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("user_id", "userId"),
        serialization_alias="userId",
    )
    code: str | None = None


def build_auth_apikeys_router(
    rt: PlatformRuntime,
    *,
    effective_require_auth: bool,
    require_permission: Callable[[str], None],
    is_plugin_active: Callable[[str], bool],
    log_operation: Callable[..., Any],
    request_client_ip: Callable[[Request], str],
    request_trace_id: Callable[[Request], str],
) -> APIRouter:
    """Create routes for authentication, sessions, MFA, SSO sign-in, and platform API keys."""
    router = APIRouter()

    async def _notify_auth_event(
        key: str,
        *,
        request: Request,
        actor_id: str,
        actor_name: str,
        target_name: str = "",
        tenant_id: str | None = None,
    ) -> None:
        """登录成功 / 失败 / 锁定的通知事件（服务 · 通知管理）。

        公开认证端点没有请求级身份上下文，中间件不会自动触发，由登录路由显式调用。
        ``actor_id="anonymous"`` 的失败事件按匿名事件处理：去重按来源 IP 归并，``target_name``
        只能是通讯录里真实存在的账号（登录标识由调用方随意填写，见 ``known_account_email``）。
        通知是旁路能力：任何失败只告警，不影响登录结果。
        """
        try:
            await rt.core.notifications.emit_async(
                key=key,
                tenant_id=tenant_id or rt.core.identity.current_tenant_id,
                actor_id=actor_id,
                actor_name=actor_name,
                target_name=target_name,
                facts={"ip": request_client_ip(request)},
                trace_id=request_trace_id(request),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("登录事件通知失败，已忽略（%s）", type(exc).__name__)

    @router.post("/api/v1/auth/login")
    async def auth_login(body: LoginRequest, request: Request) -> Response:
        # 公开端点没有请求级身份上下文，中间件记不到真实操作人：
        # 登录成功 / 失败都在路由内显式落操作日志（失败也记录尝试的邮箱，便于审计暴力尝试）。
        try:
            res = rt.core.identity.login(body)
        except ServiceError as exc:
            await log_operation(
                request,
                actor=body.email or "anonymous",
                module="auth",
                action="auth.login",
                path="/api/v1/auth/login",
                status="failure",
                status_code=exc.http_status,
                detail={"error": {"code": exc.code}, "email": body.email},
                anonymous=True,
            )
            if exc.code != "invalid_email":
                # 格式非法的请求（没有 @ / 为空）根本没走到「尝试登录」这一步，不算登录失败。
                # 连续失败触发的锁定比单次失败严重得多，单独成一个事件供规则订阅。
                await _notify_auth_event(
                    "auth.account_locked" if exc.code == "account_locked" else "auth.login_failed",
                    request=request,
                    actor_id="anonymous",
                    actor_name="",
                    target_name=rt.core.identity.known_account_email(body.email),
                )
            raise
        headers: dict[str, str] = {}
        if res.session:
            max_age = 604800 if body.remember_me else 43200
            headers["Set-Cookie"] = (
                f"wharttest_session={res.session.session_id}; HttpOnly; Path=/; SameSite=Lax; Max-Age={max_age}"
            )
            rt.core.audit.record(
                tenant_id=res.session.tenant_id,
                actor=res.session.user_id,
                action="auth.login",
                resource="/api/v1/auth/login",
                decision="allow",
                reason=f"email={res.session.email}",
                trace_id=request_trace_id(request),
            )
            await log_operation(
                request,
                tenant_id=res.session.tenant_id,
                actor=res.session.user_id,
                actor_name=res.session.display_name,
                module="auth",
                action="auth.login",
                path="/api/v1/auth/login",
                status="success",
                status_code=200,
                detail={"email": res.session.email},
                anonymous=False,
            )
            await _notify_auth_event(
                "auth.login",
                request=request,
                actor_id=res.session.user_id,
                actor_name=res.session.display_name,
                # 登录成功的「对象」是本次登录的账号：规则模板里的 {{target}} 与默认标题
                # 都靠它，缺失时会渲染成空串（WHTEST-1099）。
                target_name=res.session.email,
                tenant_id=res.session.tenant_id,
            )
        elif res.mfa_required:
            # MFA 质询分支：密码校验已通过但还没拿到会话。这条同样是有价值的安全信号
            # （连续正确密码但不完成二次验证，可能是凭据泄露后的探测），必须留痕。
            await log_operation(
                request,
                actor=body.email or "anonymous",
                module="auth",
                action="auth.login",
                path="/api/v1/auth/login",
                status="success",
                status_code=200,
                detail={"email": body.email, "mfaRequired": True},
                anonymous=True,
            )
        return JSONResponse(
            content=res.model_dump(by_alias=True, exclude_none=True),
            headers=headers,
        )

    @router.post("/api/v1/auth/logout")
    async def auth_logout(request: Request, session_id: str | None = None) -> Response:
        target_sid = request.cookies.get("wharttest_session") or session_id
        # 公开端点没有请求级身份上下文：未携带任何会话凭据的请求没有可信操作人，
        # 一律记 anonymous（绝不能回落默认管理员，否则匿名请求可向操作日志注入伪造记录）。
        logout_actor, logout_name = "anonymous", ""
        logout_tenant = rt.core.identity.current_tenant_id
        if target_sid:
            try:
                logout_ctx = rt.core.identity.resolve_cookie_session(target_sid)
            except ServiceError:
                logout_actor, logout_name, logout_tenant = "anonymous", "", logout_tenant
            else:
                logout_actor = logout_ctx.user_id
                logout_name = logout_ctx.display_name
                logout_tenant = logout_ctx.tenant_id
            out = rt.core.identity.logout(target_sid)
        else:
            # 没有任何会话凭据：绝不能把 None 传给 identity.logout()——它会回落到
            # 进程级 _active_session_id，把"最近登录的某个用户"静默踢下线。
            out = {"ok": True, "loggedOut": False}
        await log_operation(
            request,
            tenant_id=logout_tenant,
            actor=logout_actor,
            actor_name=logout_name,
            module="auth",
            action="auth.logout",
            path="/api/v1/auth/logout",
            status="success",
            status_code=200,
            anonymous=logout_actor == "anonymous",
        )
        return JSONResponse(
            content=out,
            headers={"Set-Cookie": "wharttest_session=; HttpOnly; Path=/; SameSite=Lax; Max-Age=0"},
        )

    @router.get("/api/v1/auth/me")
    async def auth_me(request: Request, session_id: str | None = None) -> dict[str, Any]:
        cookie_sid = request.cookies.get("wharttest_session")
        sid = cookie_sid or session_id
        if sid:
            sess = rt.core.identity.get_session(sid, allow_default=False)
        elif current_request_context() is not None:
            sess = rt.core.identity.get_session(None, allow_default=False)
        else:
            sess = rt.core.identity.get_session(None, allow_default=not effective_require_auth)
        return sess.model_dump(by_alias=True)

    @router.post("/api/v1/auth/change-password")
    async def auth_change_password(body: ChangePasswordRequest) -> dict[str, Any]:
        return rt.core.identity.change_password(
            rt.core.identity.current_user_id,
            body.current_password,
            body.new_password,
        )

    @router.post("/api/v1/auth/forgot-password")
    async def auth_forgot_password(body: ForgotPasswordRequest, request: Request) -> dict[str, Any]:
        # 公开写端点：中间件跳过（无身份上下文），在路由内显式留痕（只记尝试邮箱，成功与否都记）。
        try:
            out = rt.core.identity.forgot_password(body.email)
        except ServiceError as exc:
            await log_operation(
                request,
                actor=body.email or "anonymous",
                module="auth",
                action="auth.forgot_password",
                path="/api/v1/auth/forgot-password",
                status="failure",
                status_code=exc.http_status,
                detail={"error": {"code": exc.code}, "email": body.email},
                anonymous=True,
            )
            raise
        await log_operation(
            request,
            actor=body.email or "anonymous",
            module="auth",
            action="auth.forgot_password",
            path="/api/v1/auth/forgot-password",
            status="success",
            status_code=200,
            detail={"email": body.email},
            anonymous=True,
        )
        return out

    @router.post("/api/v1/auth/unlock")
    async def auth_unlock_account(body: ForgotPasswordRequest) -> dict[str, Any]:
        # 解锁成员归 user.edit（docs/PERMISSION-ACTIONS.md §2：编辑、启停、解锁、重置密码、头像）。
        require_permission("user.edit")
        return rt.core.identity.unlock_account(body.email)

    @router.post("/api/v1/auth/mfa/setup")
    async def auth_mfa_setup(user_id: str | None = None) -> dict[str, Any]:
        setup = rt.core.identity.setup_mfa(user_id)
        return setup.model_dump(by_alias=True)

    @router.post("/api/v1/auth/mfa/disable")
    async def auth_mfa_disable(body: MfaDisableBody) -> dict[str, Any]:
        """关闭 MFA：本人需二次验证（当前动态码或消耗一个恢复码），持有 user.edit 可为他人关闭。

        非公开端点：未认证由中间件回 401，授权在服务层（缺点 403 先于账号存在性 404）。操作日志沿用
        登录态写接口的口径——中间件按路由模板留痕，请求体里的 code 在 /auth/mfa/ 路径下按键名掩码，
        失败时另记错误码；响应只回状态。
        """
        return rt.core.identity.disable_mfa(body.user_id, body.code)

    @router.post("/api/v1/auth/mfa/verify")
    async def auth_mfa_verify(body: MfaVerifyRequest, request: Request) -> dict[str, Any]:
        try:
            out = rt.core.identity.verify_mfa(body.user_id, body.code)
        except ServiceError as exc:
            await log_operation(
                request,
                actor=body.user_id or "anonymous",
                module="auth",
                action="auth.mfa_verify",
                path="/api/v1/auth/mfa/verify",
                status="failure",
                status_code=exc.http_status,
                detail={"error": {"code": exc.code}, "userId": body.user_id},
                anonymous=True,
            )
            if exc.code in _MFA_SIGNIN_REJECTED:
                # 与登录路由同口径：对象只回显通讯录里真实存在的账号（按 userId 查），
                # 不把调用方填写的任意文本借通知广播出去。
                await _notify_auth_event(
                    "auth.account_locked" if exc.code == "account_locked" else "auth.login_failed",
                    request=request,
                    actor_id="anonymous",
                    actor_name="",
                    target_name=rt.core.identity.account_email(body.user_id),
                )
            raise
        await log_operation(
            request,
            actor=body.user_id or "anonymous",
            module="auth",
            action="auth.mfa_verify",
            path="/api/v1/auth/mfa/verify",
            status="success",
            status_code=200,
            anonymous=False,
        )
        return out

    @router.get("/api/v1/auth/sso/providers")
    async def auth_sso_providers() -> dict[str, Any]:
        sso_active = is_plugin_active("wharttest.integration.sso")
        items = [p.model_dump(by_alias=True) for p in rt.core.identity.list_sso_providers()]
        return {
            "ssoPluginActive": sso_active,
            "items": items,
            "enabledItems": [i for i in items if i["enabled"]] if sso_active else [],
        }

    @router.post("/api/v1/auth/sso/{provider_id}/login")
    async def auth_sso_login(
        provider_id: str,
        request: Request,
        email: str = "admin@admin.com",
        body: SsoLoginBody | None = None,
    ) -> Response:
        sso_active = is_plugin_active("wharttest.integration.sso")
        # 与密码登录同口径：公开端点在路由内显式落操作日志（成功记真实用户，失败记尝试邮箱）。
        # 账号开了 MFA 时不带 mfaCode 只拿「需要动态码」、拿不到会话（判定在服务层，fail-closed）。
        try:
            res = rt.core.identity.sso_login(
                provider_id,
                email=email,
                sso_plugin_active=sso_active,
                mfa_code=body.mfa_code if body else None,
            )
        except ServiceError as exc:
            await log_operation(
                request,
                actor=email or "anonymous",
                module="auth",
                action="auth.sso_login",
                path=f"/api/v1/auth/sso/{provider_id}/login",
                status="failure",
                status_code=exc.http_status,
                detail={"error": {"code": exc.code}, "provider": provider_id, "email": email},
                anonymous=True,
            )
            if exc.code in _SSO_SIGNIN_REJECTED:
                # 只有「这个身份被拒绝登录」才算登录失败；插件未启用、服务商不存在 / 已停用、
                # 没配默认角色是配置或可用性问题，不是一次被拒的登录尝试。
                # 连续失败触发的锁定单独成 auth.account_locked（critical），与密码登录、mfa/verify
                # 同一事件口径——只订阅锁定规则的管理员也能收到 SSO 通道的锁定告警（WHTEST-1299）。
                await _notify_auth_event(
                    "auth.account_locked" if exc.code == "account_locked" else "auth.login_failed",
                    request=request,
                    actor_id="anonymous",
                    actor_name="",
                    target_name=rt.core.identity.known_account_email(email),
                )
            raise
        headers: dict[str, str] = {}
        if res.session:
            headers["Set-Cookie"] = (
                f"wharttest_session={res.session.session_id}; HttpOnly; Path=/; SameSite=Lax; Max-Age=86400"
            )
            rt.core.audit.record(
                tenant_id=res.session.tenant_id,
                actor=res.session.user_id,
                action="auth.sso_login",
                plugin_id="wharttest.integration.sso",
                resource=f"/api/v1/auth/sso/{provider_id}/login",
                decision="allow",
                reason=f"provider={provider_id},email={email}",
                trace_id=request_trace_id(request),
            )
            await log_operation(
                request,
                tenant_id=res.session.tenant_id,
                actor=res.session.user_id,
                actor_name=res.session.display_name,
                module="auth",
                action="auth.sso_login",
                path=f"/api/v1/auth/sso/{provider_id}/login",
                status="success",
                status_code=200,
                detail={"provider": provider_id, "email": res.session.email},
                anonymous=False,
            )
            await _notify_auth_event(
                "auth.login",
                request=request,
                actor_id=res.session.user_id,
                actor_name=res.session.display_name,
                # 与密码登录一致：{{target}} 取本次登录的账号（WHTEST-1099）。
                target_name=res.session.email,
                tenant_id=res.session.tenant_id,
            )
        elif res.mfa_required:
            # 与密码登录的 MFA 质询分支同口径：第一步通过但还没拿到会话，必须留痕。
            await log_operation(
                request,
                actor=email or "anonymous",
                module="auth",
                action="auth.sso_login",
                path=f"/api/v1/auth/sso/{provider_id}/login",
                status="success",
                status_code=200,
                detail={"provider": provider_id, "email": email, "mfaRequired": True},
                anonymous=True,
            )
        return JSONResponse(
            content=res.model_dump(by_alias=True, exclude_none=True),
            headers=headers,
        )

    def _reject_api_key_actor() -> None:
        """令牌不能管令牌：只要这次请求是 Bearer API Key 认证的，管理路由一律 403。

        放在其余校验之前——旧数据里范围含 '*' 的令牌会完整继承创建者角色，
        单靠服务层的范围上限拦不住它再签发新令牌。
        """
        ctx = current_request_context()
        if ctx is not None and ctx.api_key_scopes is not None:
            raise ServiceError(
                "api_key_management_forbidden",
                "API Key 不能用于管理 API Key，请使用登录会话",
                http_status=403,
            )

    # API Key 是个人凭据（见 CoreIdentityService.list_api_keys）：所有人只看 / 只管自己创建的，
    # 登录即可，不设权限点（apikey.* 已在注册表退役）；能签发出去的范围仍由服务层
    # _require_grantable_permissions 按创建者自身权限封顶，这里不重复判权。
    @router.get("/api/v1/api-keys/scopes")
    async def list_api_key_scopes() -> dict[str, Any]:
        _reject_api_key_actor()
        return {"scopes": rt.core.identity.api_key_grantable_scopes()}

    @router.get("/api/v1/api-keys")
    async def list_api_keys() -> dict[str, Any]:
        _reject_api_key_actor()
        items = [k.model_dump(by_alias=True) for k in await rt.core.identity.list_api_keys_async()]
        return {"items": items, "total": len(items)}

    @router.post("/api/v1/api-keys")
    async def create_api_key(body: ApiKeyCreateRequest) -> dict[str, Any]:
        _reject_api_key_actor()
        created = await rt.core.identity.create_api_key_async(body)
        return created.model_dump(by_alias=True)

    @router.delete("/api/v1/api-keys/{key_id}")
    async def revoke_api_key(key_id: str) -> dict[str, Any]:
        """撤销 = 删行：这把密钥从列表里消失、从此按「不存在」认证失败；行已不在（重复撤销）回 404。"""
        _reject_api_key_actor()
        rec = await rt.core.identity.revoke_api_key_async(key_id)
        return rec.model_dump(by_alias=True)

    @router.post("/api/v1/api-keys/verify")
    async def verify_api_key_endpoint(
        request: Request,
        authorization: str | None = Header(default=None, alias="Authorization"),
        required_scope: str | None = None,
    ) -> dict[str, Any]:
        # 公开写端点（API Key 校验）：显式留痕校验结果；绝不记录密钥本体，只记 key 归属。
        try:
            if not authorization or not authorization.startswith("Bearer "):
                raise ServiceError(
                    "invalid_api_key",
                    "Missing Bearer API key in Authorization header",
                    http_status=401,
                )
            raw_token = authorization.removeprefix("Bearer ").strip()
            rec = await rt.core.identity.verify_api_key_async(
                raw_token, required_scope=required_scope
            )
        except ServiceError as exc:
            await log_operation(
                request,
                actor="anonymous",
                module="identity",
                action="apikey.verify",
                path="/api/v1/api-keys/verify",
                status="failure",
                status_code=exc.http_status,
                detail={"error": {"code": exc.code}},
                anonymous=True,
            )
            raise
        await log_operation(
            request,
            actor=getattr(rec, "created_by", "") or "anonymous",
            module="identity",
            action="apikey.verify",
            path="/api/v1/api-keys/verify",
            status="success",
            status_code=200,
            detail={"apiKeyId": getattr(rec, "id", "")},
            anonymous=False,
        )
        return {"ok": True, "apiKey": rec.model_dump(by_alias=True)}

    return router
