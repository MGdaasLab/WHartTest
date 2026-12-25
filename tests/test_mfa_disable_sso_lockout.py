#!/usr/bin/env python3
"""MFA 回归（t-817 加固 + 用户裁决取消登录强制校验）。

覆盖三块：
1. 可关闭——POST /api/v1/auth/mfa/disable：本人关闭必须先过一次二次验证（当前有效的动态码，
   或消耗一个恢复码），防止会话被冒用后顺手把二次验证关掉；给他人关闭只认 user.edit
   （与开启 / 重置同一判定）。
2. 登录不再强制 MFA（用户裁决 2026-12-19）——密码登录与 SSO 登录都不再要求动态码：mfaEnabled 用户
   凭正确密码 / SSO 断言直接签发会话，请求里带的动态码（哪怕错的）被忽略；mfa/verify 与
   setup / disable 端点保持原样。
3. 限速——mfa/verify 与密码错误共用同一把按账号（登录邮箱）的锁：连续 MAX_FAILED 次锁
   LOCK_MINUTES 分钟，成功清零，锁定期内正确的码也拒绝；SSO 登录不验码，不在这把锁的拦截范围。
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response
from wharttest_contracts import (
    RoleCreateRequest,
    ServiceError,
    SsoProviderSaveRequest,
    UserInviteRequest,
)
from wharttest_server import create_app
from wharttest_services import compute_totp
from wharttest_services.identity import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

# 与 identity.base.IdentityBaseMixin 的登录锁定口径同值：连续失败 5 次锁 15 分钟。
MAX_FAILED = 5
LOCK_MINUTES = 15
PWD = "MfaHardening#2026"
ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
ADMIN_ID = "u-admin"
SSO_PLUGIN = "wharttest.integration.sso"
SSO_PATH = "/api/v1/auth/sso/oidc-corp/login"
LOGIN_PATH = "/api/v1/auth/login"
SETUP_PATH = "/api/v1/auth/mfa/setup"
VERIFY_PATH = "/api/v1/auth/mfa/verify"
DISABLE_PATH = "/api/v1/auth/mfa/disable"
USER_POINTS = ["user.view", "user.create", "user.edit", "user.export", "user.delete"]


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str = PWD) -> None:
    resp = await client.post(LOGIN_PATH, json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    assert resp.json().get("mfaRequired") is not True, resp.text


@asynccontextmanager
async def _admin(app: Any) -> AsyncIterator[AsyncClient]:
    """已登录的平台管理员客户端（u-admin）。「给本人开 MFA」的用例不要用它，另起客户端。"""
    async with _new_client(app) as client:
        await _login(client, ADMIN_EMAIL, ADMIN_PWD)
        yield client

async def _mkrole(admin: AsyncClient, code: str, perms: list[str]) -> str:
    resp = await admin.post(
        "/api/v1/roles", json={"name": code, "code": code, "permissions": perms, "assignable": True}
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


async def _invite(admin: AsyncClient, email: str, role: str) -> dict[str, Any]:
    resp = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": role,
            "initialPassword": PWD,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _setup_mfa(client: AsyncClient, params: dict[str, str] | None = None) -> dict[str, Any]:
    resp = await client.post(SETUP_PATH, params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _identity(app: Any) -> Any:
    return app.state.runtime.core.identity


async def _enable_sso(app: Any, **provider: Any) -> None:
    """把 SSO 插件标成已启用并登记一个提供方（未显式指定时默认不限制邮箱域名）。"""

    async def _stop() -> None:
        return None

    # 运行时停机时会调 host.stop()：替身补一个空实现，用例结束照常收尾。
    app.state.runtime.host = SimpleNamespace(
        entries=[SimpleNamespace(id=SSO_PLUGIN, state="active")], stop=_stop
    )
    fields: dict[str, Any] = {"id": "oidc-corp", "name": "Corp OIDC"}
    fields.update(provider)
    _identity(app).save_sso_provider(SsoProviderSaveRequest(**fields))


def _wrong_code(secret: str) -> str:
    """一个此刻（含前后各两步）一定不对的 6 位码。"""
    now = int(time.time())
    valid = {compute_totp(secret, timestamp=now + delta) for delta in (-60, -30, 0, 30, 60)}
    return next(f"{number:06d}" for number in range(6) if f"{number:06d}" not in valid)


async def _verify(client: AsyncClient, user_id: str, code: str) -> Response:
    return await client.post(VERIFY_PATH, json={"userId": user_id, "code": code})


async def _lock_by_wrong_codes(client: AsyncClient, user_id: str, secret: str) -> list[Response]:
    """连着提交 MAX_FAILED 个错的动态码，返回全部响应（最后一条应触发锁定）。"""
    return [await _verify(client, user_id, _wrong_code(secret)) for _ in range(MAX_FAILED)]


async def _oplog_rows(client: AsyncClient, path: str) -> list[dict[str, Any]]:
    data = (await client.get("/api/v1/security/oplogs", params={"page_size": 100})).json()
    return [row for row in data["items"] if row["path"] == path]


def _detail(row: dict[str, Any]) -> Any:
    return json.loads(row["detail"])


@contextmanager
def _as(user: dict[str, Any], role_id: str) -> Iterator[None]:
    """把服务层调用绑定到某个成员的请求级身份上（等价于路由已完成认证）。"""
    token = bind_request_context(
        RequestIdentityContext(
            user_id=user["id"],
            tenant_id="t-1",
            role=role_id,
            display_name=user["displayName"],
            email=user["email"],
        )
    )
    try:
        yield
    finally:
        reset_request_context(token)


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    await app.state.runtime.start()
    yield app
    await app.state.runtime.stop()


# ---- 1. 可关闭：本人带正确动态码 / 错误动态码、消耗恢复码、缺码 ----


async def test_self_disables_mfa_with_current_code_and_old_codes_stop_working(rig: Any) -> None:
    app = rig
    async with _admin(app) as admin:
        plain = await _mkrole(admin, "t817_plain", ["project.view"])
        member = await _invite(admin, "t817-self@example.com", plain)

    async with _new_client(app) as client:
        await _login(client, member["email"])
        setup = await _setup_mfa(client)
        secret, recovery_codes = setup["secret"], setup["recoveryCodes"]

        # 不带码：关闭本人的 MFA 必须先过二次验证。
        missing = await client.post(DISABLE_PATH, json={})
        assert (missing.status_code, missing.json()["code"]) == (400, "mfa_code_required"), missing.text
        # 错误的码：拒绝，MFA 原样保留。
        wrong = await client.post(DISABLE_PATH, json={"code": _wrong_code(secret)})
        assert (wrong.status_code, wrong.json()["code"]) == (401, "invalid_mfa_code"), wrong.text
        user = _identity(app)._users[member["id"]]
        assert user["mfaEnabled"] is True and user["mfaSecret"] == secret

        done = await client.post(DISABLE_PATH, json={"code": compute_totp(secret)})
        assert done.status_code == 200, done.text
        # 关闭成功只回状态：不回密钥 / 恢复码。
        assert done.json() == {"ok": True, "userId": member["id"], "mfaEnabled": False}
        assert user["mfaEnabled"] is False and user["mfaSecret"] is None
        assert user["recoveryCodes"] == []

    # 关闭后：登录不再要求二次验证；旧动态码与旧恢复码都不能再当凭据用。
    async with _new_client(app) as client:
        signed_in = await client.post(LOGIN_PATH, json={"email": member["email"], "password": PWD})
        assert (signed_in.status_code, signed_in.json()["mfaRequired"]) == (200, False), signed_in.text
        assert signed_in.json()["session"]["userId"] == member["id"]
        for stale in (compute_totp(secret), recovery_codes[0]):
            resp = await _verify(client, member["id"], stale)
            assert (resp.status_code, resp.json()["code"]) == (400, "mfa_not_configured"), resp.text


async def test_self_disables_mfa_by_spending_a_recovery_code(rig: Any) -> None:
    app = rig
    async with _admin(app) as admin:
        member = await _invite(admin, "t817-recovery@example.com", "admin")

    async with _new_client(app) as client:
        await _login(client, member["email"])
        recovery_codes = (await _setup_mfa(client))["recoveryCodes"]
        done = await client.post(DISABLE_PATH, json={"code": recovery_codes[0]})
        assert (done.status_code, done.json()["mfaEnabled"]) == (200, False), done.text
        # 剩下的恢复码随关闭一并作废。
        assert _identity(app)._users[member["id"]]["recoveryCodes"] == []

    async with _new_client(app) as anon:
        for stale in recovery_codes:
            resp = await _verify(anon, member["id"], stale)
            assert (resp.status_code, resp.json()["code"]) == (400, "mfa_not_configured"), resp.text


async def test_self_disable_gives_a_hijacked_session_only_five_guesses(rig: Any) -> None:
    """会话被冒用的人手里没有验证器：连续 5 次错的码就锁上，第 6 次哪怕蒙对也进不来。"""
    app = rig
    async with _admin(app) as admin:
        member = await _invite(admin, "t817-hijack@example.com", "admin")

    async with _new_client(app) as client:
        await _login(client, member["email"])
        secret = (await _setup_mfa(client))["secret"]
        for _ in range(MAX_FAILED - 1):
            resp = await client.post(DISABLE_PATH, json={"code": _wrong_code(secret)})
            assert (resp.status_code, resp.json()["code"]) == (401, "invalid_mfa_code"), resp.text
        locked = await client.post(DISABLE_PATH, json={"code": _wrong_code(secret)})
        assert (locked.status_code, locked.json()["code"]) == (429, "account_locked"), locked.text
        # 锁定期内正确的码也被拒，MFA 保持开启。
        still = await client.post(DISABLE_PATH, json={"code": compute_totp(secret)})
        assert (still.status_code, still.json()["code"]) == (429, "account_locked"), still.text
        assert _identity(app)._users[member["id"]]["mfaEnabled"] is True


# ---- 1. 可关闭：鉴权——无 user.edit 对他人 403、持 user.edit 可关、未认证 401、跨租户 404 ----


async def test_member_without_user_edit_cannot_disable_mfa_for_others(rig: Any) -> None:
    app = rig
    async with _admin(app) as admin:
        plain = await _mkrole(admin, "t817_plain2", ["project.view"])
        admin_target = await _invite(admin, "t817-admin-target@example.com", "admin")
        member = await _invite(admin, "t817-target@example.com", plain)
        outsider = await _invite(admin, "t817-outsider@example.com", plain)
        for user_id in (member["id"], admin_target["id"], ADMIN_ID):
            await _setup_mfa(admin, {"user_id": user_id})

    async with _new_client(app) as client:
        await _login(client, outsider["email"])
        for user_id in (member["id"], admin_target["id"], ADMIN_ID, "u-missing"):
            denied = await client.post(DISABLE_PATH, json={"userId": user_id})
            # 鉴权先于业务：缺点的成员连「账号不存在」都问不到（不是 404）。
            assert (denied.status_code, denied.json()["code"]) == (403, "permission_denied"), denied.text
            assert "secret" not in denied.json() and "recoveryCodes" not in denied.json()
    for user_id in (member["id"], admin_target["id"], ADMIN_ID):
        assert _identity(app)._users[user_id]["mfaEnabled"] is True


async def test_user_edit_holder_disables_mfa_for_others_without_a_code(rig: Any) -> None:
    app = rig
    async with _admin(app) as admin:
        editor_role = await _mkrole(admin, "t817_editor", ["user.view", "user.edit"])
        admin_target = await _invite(admin, "t817-editor-target@example.com", "admin")
        member = await _invite(admin, "t817-plain@example.com", "admin")
        editor = await _invite(admin, "t817-editor@example.com", editor_role)
        for user_id in (member["id"], admin_target["id"]):
            await _setup_mfa(admin, {"user_id": user_id})

    async with _new_client(app) as client:
        await _login(client, editor["email"])
        # 给他人关闭凭 user.edit 即可；对方的动态码操作者无从得知，也不允许提交。
        rejected = await client.post(DISABLE_PATH, json={"userId": member["id"], "code": "123456"})
        assert (rejected.status_code, rejected.json()["code"]) == (400, "mfa_code_not_applicable"), (
            rejected.text
        )
        assert _identity(app)._users[member["id"]]["mfaEnabled"] is True
        for user_id in (member["id"], admin_target["id"]):
            done = await client.post(DISABLE_PATH, json={"userId": user_id})
            assert done.json() == {"ok": True, "userId": user_id, "mfaEnabled": False}, done.text
            assert _identity(app)._users[user_id]["mfaSecret"] is None
            assert _identity(app)._users[user_id]["recoveryCodes"] == []

    # 被关闭的账号此后登录不再要求二次验证（含管理员账号）。
    async with _new_client(app) as client:
        signed_in = await client.post(LOGIN_PATH, json={"email": member["email"], "password": PWD})
        assert (signed_in.status_code, signed_in.json()["mfaRequired"]) == (200, False), signed_in.text
    async with _new_client(app) as client:
        await _login(client, ADMIN_EMAIL, ADMIN_PWD)
        assert (await client.get("/api/v1/auth/me")).json()["userId"] == ADMIN_ID


async def test_unauthenticated_disable_is_rejected(rig: Any) -> None:
    app = rig
    async with _admin(app) as admin:
        admin_target = await _invite(admin, "t817-anon-target@example.com", "admin")
        await _setup_mfa(admin, {"user_id": admin_target["id"]})

    async with _new_client(app) as anon:
        for body in (
            {"code": "123456"},
            {"userId": admin_target["id"]},
            {"userId": admin_target["id"], "code": "123456"},
        ):
            resp = await anon.post(DISABLE_PATH, json=body)
            assert (resp.status_code, resp.json()["code"]) == (401, "unauthenticated"), resp.text
    assert _identity(app)._users[admin_target["id"]]["mfaEnabled"] is True


async def test_cross_tenant_target_is_not_found_even_for_user_edit_holder(rig: Any) -> None:
    app = rig
    identity = _identity(app)
    async with _admin(app) as admin:
        editor_role = await _mkrole(admin, "t817_editor2", ["user.view", "user.edit"])
        editor = await _invite(admin, "t817-cross-editor@example.com", editor_role)
        seed = dict(identity._users[editor["id"]])
    identity._users["u-t817-cross"] = {
        **seed,
        "id": "u-t817-cross",
        "tenantId": "t-other",
        "email": "cross@other.com",
        "displayName": "Cross",
        "mfaEnabled": True,
        "mfaSecret": "JBSWY3DPEHPK3PXP",
        "recoveryCodes": ["WH-CROSS1"],
    }

    async with _new_client(app) as client:
        await _login(client, editor["email"])
        resp = await client.post(DISABLE_PATH, json={"userId": "u-t817-cross"})
        assert (resp.status_code, resp.json()["code"]) == (404, "user_not_found"), resp.text
    assert identity._users["u-t817-cross"]["mfaEnabled"] is True


async def test_disable_mfa_is_logged_with_the_code_masked(rig: Any) -> None:
    app = rig
    async with _new_client(app) as client:
        await _login(client, ADMIN_EMAIL, ADMIN_PWD)
        setup = await _setup_mfa(client)
        secret = setup["secret"]
        wrong_code, good_code = _wrong_code(secret), compute_totp(secret)

        failed = await client.post(DISABLE_PATH, json={"code": wrong_code})
        assert failed.status_code == 401, failed.text
        done = await client.post(DISABLE_PATH, json={"code": good_code})
        assert done.status_code == 200, done.text

        rows = await _oplog_rows(client, DISABLE_PATH)
        by_status = {row["status"]: row for row in rows}
        assert set(by_status) == {"failure", "success"}, rows
        for row in rows:
            assert row["actor"] == ADMIN_ID
            detail = _detail(row)
            # 请求体里的验证码按 /auth/mfa/ 路径的键名掩码；明文验证码与密钥都不进操作日志。
            assert detail["request"] == {"code": "***"}, row["detail"]
            assert secret not in row["detail"]
        assert _detail(by_status["failure"])["error"]["code"] == "invalid_mfa_code"
        assert "error" not in _detail(by_status["success"])


def test_disable_mfa_service_layer_gates_on_user_edit_and_self_verification(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """绕过路由直接调服务：判定与路由一致（授权先于账号存在性，本人关闭先过二次验证）。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    identity = create_app().state.runtime.core.identity

    def role(code: str, perms: list[str]) -> str:
        return identity.create_role(RoleCreateRequest(name=code, code=code, permissions=perms)).id

    def member(code: str, role_id: str) -> dict[str, Any]:
        record = identity.invite_user(
            UserInviteRequest(
                email=f"{code}-{uuid4().hex[:8]}@example.com",
                display_name=code,
                role=role_id,
                initial_password=PWD,
            )
        )
        return identity._users[record.id]

    lacking = role("t817_lack", [point for point in USER_POINTS if point != "user.edit"])
    holder_role = role("t817_hold", USER_POINTS)
    target = member("t817_target", "admin")
    operator = member("t817_operator", lacking)
    holder = member("t817_holder", holder_role)

    with _as(operator, lacking):
        with pytest.raises(ServiceError) as denied:
            identity.disable_mfa(target["id"])
        assert (denied.value.code, denied.value.http_status) == ("permission_denied", 403)
        with pytest.raises(ServiceError) as missing_id:
            identity.disable_mfa("u-missing")
        assert missing_id.value.code == "permission_denied"
    assert identity._users[target["id"]]["mfaEnabled"] is False

    with _as(holder, holder_role):
        identity.setup_mfa(target["id"])
        assert identity.disable_mfa(target["id"]) == {"ok": True, "userId": target["id"], "mfaEnabled": False}
    assert identity._users[target["id"]]["recoveryCodes"] == []

    # 本人：不带码 / 错码都关不掉，正确的动态码才能关。
    with _as(operator, lacking):
        secret = identity.setup_mfa().secret
        with pytest.raises(ServiceError) as missing:
            identity.disable_mfa()
        assert missing.value.code == "mfa_code_required"
        with pytest.raises(ServiceError) as wrong:
            identity.disable_mfa(code=_wrong_code(secret))
        assert wrong.value.code == "invalid_mfa_code"
        assert identity._users[operator["id"]]["mfaEnabled"] is True
        assert identity.disable_mfa(code=compute_totp(secret))["mfaEnabled"] is False
        assert identity._users[operator["id"]]["mfaSecret"] is None


# ---- 2. SSO 登录不再强制 MFA（用户裁决）：不带码直接建会话，带码被忽略 ----


async def test_sso_login_of_an_mfa_account_signs_in_without_a_code(rig: Any) -> None:
    app = rig
    async with _admin(app) as admin:
        member = await _invite(admin, "t817-sso@example.com", "admin")
    async with _new_client(app) as client:
        await _login(client, member["email"])
        secret = (await _setup_mfa(client))["secret"]
    await _enable_sso(app)
    sessions_before = set(_identity(app)._sessions)

    async with _new_client(app) as client:
        # 用户裁决：开了 MFA 也不再拦第二步——不带码直接凭 SSO 断言建会话、下发 Cookie。
        done = await client.post(SSO_PATH, params={"email": member["email"]})
        assert (done.status_code, done.json()["mfaRequired"]) == (200, False), done.text
        assert done.json()["session"]["userId"] == member["id"]
        assert done.json()["session"]["authMethod"] == "sso"
        assert "wharttest_session=" in done.headers["set-cookie"]
        assert len(_identity(app)._sessions) == len(sessions_before) + 1

        # 兼容旧客户端：请求体里带着动态码（哪怕错的）也被忽略，不再拦截登录。
        stale = await client.post(
            SSO_PATH, params={"email": member["email"]}, json={"mfaCode": _wrong_code(secret)}
        )
        assert (stale.status_code, stale.json()["mfaRequired"]) == (200, False), stale.text
        assert stale.json()["session"]["userId"] == member["id"]


async def test_sso_login_without_mfa_is_unchanged(rig: Any) -> None:
    app = rig
    async with _admin(app) as admin:
        member = await _invite(admin, "t817-sso-plain@example.com", "admin")
        default_role = await _mkrole(admin, "t817_sso_default", ["project.view"])
    await _enable_sso(app, default_role=default_role)

    async with _new_client(app) as client:
        resp = await client.post(SSO_PATH, params={"email": member["email"]})
        assert (resp.status_code, resp.json()["mfaRequired"]) == (200, False), resp.text
        assert resp.json()["session"]["authMethod"] == "sso"
        assert (await client.get("/api/v1/auth/me")).json()["userId"] == member["id"]
        # 自动建号的新账号没有 MFA：照旧直接建会话。
        provisioned = await client.post(SSO_PATH, params={"email": "t817-newcomer@example.com"})
        assert (provisioned.status_code, provisioned.json()["mfaRequired"]) == (200, False), (
            provisioned.text
        )
        assert provisioned.json()["session"]["email"] == "t817-newcomer@example.com"


def test_sso_login_service_layer_signs_in_an_mfa_account_directly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """服务层回归：开了 MFA 的账号不经第二步也直接建会话（用户裁决），带码也被忽略。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    identity = create_app().state.runtime.core.identity
    identity.save_sso_provider(SsoProviderSaveRequest(id="oidc-corp", name="Corp OIDC"))

    # 账号没开 MFA：照旧直接建会话。
    plain = identity.sso_login("oidc-corp", email=ADMIN_EMAIL)
    assert (plain.mfa_required, plain.session.auth_method) == (False, "sso")

    secret = identity.setup_mfa(ADMIN_ID).secret
    before = set(identity._sessions)
    done = identity.sso_login("oidc-corp", email=ADMIN_EMAIL)
    assert (done.mfa_required, done.session.auth_method) == (False, "sso")
    assert len(identity._sessions) == len(before) + 1

    # 兼容旧调用方：带着动态码（哪怕错的）也不再拦截，码被忽略。
    stale = identity.sso_login("oidc-corp", email=ADMIN_EMAIL, mfa_code=_wrong_code(secret))
    assert (stale.mfa_required, stale.session.auth_method) == (False, "sso")


# ---- 3. 动态码失败限速：与密码错误共用一把按账号的锁 ----


async def test_mfa_verify_failures_lock_the_account_even_against_a_correct_code(rig: Any) -> None:
    app = rig
    # 这名管理员给自己开了 MFA 又被锁定：登录不进去，但已有会话不受影响，解锁用同一个会话。
    async with _admin(app) as admin:
        setup = await _setup_mfa(admin)
        secret, recovery_codes = setup["secret"], setup["recoveryCodes"]

        async with _new_client(app) as anon:
            for remaining in (4, 3, 2, 1):
                resp = await _verify(anon, ADMIN_ID, _wrong_code(secret))
                assert (resp.status_code, resp.json()["code"]) == (401, "invalid_mfa_code"), resp.text
                assert resp.json()["data"]["remainingAttempts"] == remaining

            locked = await _verify(anon, ADMIN_ID, _wrong_code(secret))
            assert (locked.status_code, locked.json()["code"]) == (429, "account_locked"), locked.text
            # 公开端点只拿到 userId：锁定响应不回显账号邮箱。
            assert locked.json()["data"] == {"failedAttempts": MAX_FAILED}

            correct = await _verify(anon, ADMIN_ID, compute_totp(secret))
            assert (correct.status_code, correct.json()["code"]) == (429, "account_locked"), correct.text
            assert 0 < correct.json()["data"]["retryAfterSeconds"] <= LOCK_MINUTES * 60
            # 锁定期内连恢复码也验不了，更不会被试探着消耗掉。
            spent = await _verify(anon, ADMIN_ID, recovery_codes[0])
            assert spent.status_code == 429
            assert _identity(app)._users[ADMIN_ID]["recoveryCodes"] == recovery_codes

            still_locked = await anon.post(LOGIN_PATH, json={"email": ADMIN_EMAIL, "password": ADMIN_PWD})
            assert (still_locked.status_code, still_locked.json()["code"]) == (429, "account_locked")

        # 解锁（user.edit）之后，正确的码重新可用。
        assert (await admin.post("/api/v1/auth/unlock", json={"email": ADMIN_EMAIL})).status_code == 200
        async with _new_client(app) as anon:
            ok = await _verify(anon, ADMIN_ID, compute_totp(secret))
            assert (ok.status_code, ok.json()) == (
                200,
                {"ok": True, "userId": ADMIN_ID, "method": "totp"},
            )


async def test_login_of_an_mfa_account_needs_no_code_and_ignores_a_stale_one(rig: Any) -> None:
    """回归：mfaEnabled 用户 + 正确密码 → 不带动态码直接登录成功、签发会话（用户裁决）。"""
    app = rig
    async with _admin(app) as admin:
        member = await _invite(admin, "t817-login@example.com", "admin")
        await _setup_mfa(admin, {"user_id": member["id"]})
    secret = _identity(app)._users[member["id"]]["mfaSecret"]
    credentials = {"email": member["email"], "password": PWD}

    async with _new_client(app) as client:
        signed_in = await client.post(LOGIN_PATH, json=credentials)
        assert (signed_in.status_code, signed_in.json()["mfaRequired"]) == (200, False), (
            signed_in.text
        )
        assert signed_in.json()["session"]["userId"] == member["id"]
        # 兼容旧客户端：请求里带着动态码（哪怕错的）也被忽略，不再拦截登录。
        stale = await client.post(LOGIN_PATH, json={**credentials, "mfaCode": _wrong_code(secret)})
        assert (stale.status_code, stale.json()["mfaRequired"]) == (200, False), stale.text
        assert stale.json()["session"]["userId"] == member["id"]


async def test_a_successful_verification_resets_the_failure_counter(rig: Any) -> None:
    app = rig
    async with _admin(app) as admin:
        secret = (await _setup_mfa(admin))["secret"]

    async with _new_client(app) as anon:
        for remaining in (4, 3):
            resp = await _verify(anon, ADMIN_ID, _wrong_code(secret))
            assert resp.json()["data"]["remainingAttempts"] == remaining, resp.text
        ok = await _verify(anon, ADMIN_ID, compute_totp(secret))
        assert ok.status_code == 200, ok.text
        # 成功即清零：下一次输错又从满额剩余次数数起，偶发输错不会越攒越多。
        again = await _verify(anon, ADMIN_ID, _wrong_code(secret))
        assert (again.status_code, again.json()["data"]["remainingAttempts"]) == (401, MAX_FAILED - 1)


async def test_wrong_password_failures_still_lock_an_mfa_account(rig: Any) -> None:
    """密码路径的锁定口径不变：开了 MFA 的账号连续错密码照样计数并在第 5 次锁定。"""
    app = rig
    async with _admin(app) as admin:
        member = await _invite(admin, "t817-budget@example.com", "admin")
        await _setup_mfa(admin, {"user_id": member["id"]})

    async with _new_client(app) as anon:
        for remaining in (4, 3, 2, 1):
            resp = await anon.post(
                LOGIN_PATH, json={"email": member["email"], "password": "wrong-pass-123"}
            )
            assert (resp.status_code, resp.json()["code"]) == (401, "invalid_credentials"), resp.text
            assert resp.json()["data"]["remainingAttempts"] == remaining
        locked = await anon.post(
            LOGIN_PATH, json={"email": member["email"], "password": "wrong-pass-123"}
        )
        assert (locked.status_code, locked.json()["code"]) == (429, "account_locked"), locked.text


async def test_lock_expiry_lets_a_correct_code_back_in_and_clears_the_counter(rig: Any) -> None:
    app = rig
    identity = _identity(app)
    async with _admin(app) as admin:
        secret = (await _setup_mfa(admin))["secret"]

    async with _new_client(app) as anon:
        responses = await _lock_by_wrong_codes(anon, ADMIN_ID, secret)
        assert (responses[-1].status_code, responses[-1].json()["code"]) == (429, "account_locked")
        # 模拟锁定期已过：正确的码重新放行，并把失败计数清零。
        identity._locked_until[ADMIN_EMAIL] = datetime.now(UTC) - timedelta(seconds=1)
        ok = await _verify(anon, ADMIN_ID, compute_totp(secret))
        assert ok.status_code == 200, ok.text
        assert ADMIN_EMAIL not in identity._failed_logins
        assert ADMIN_EMAIL not in identity._locked_until
        again = await _verify(anon, ADMIN_ID, _wrong_code(secret))
        assert again.json()["data"]["remainingAttempts"] == MAX_FAILED - 1


async def test_sso_login_still_signs_in_while_mfa_verify_has_locked_the_account(rig: Any) -> None:
    """锁定只拦「猜密码 / 猜动态码」的通道：SSO 登录不验码，锁定期内照样凭断言建会话。"""
    app = rig
    async with _admin(app) as admin:
        member = await _invite(admin, "t817-sso-lock@example.com", "admin")
        await _setup_mfa(admin, {"user_id": member["id"]})
    secret = _identity(app)._users[member["id"]]["mfaSecret"]
    await _enable_sso(app)

    async with _new_client(app) as anon:
        await _lock_by_wrong_codes(anon, member["id"], secret)
        # 密码登录仍在锁定期内被拒（这把锁对猜密码的通道依然生效）。
        denied = await anon.post(LOGIN_PATH, json={"email": member["email"], "password": PWD})
        assert (denied.status_code, denied.json()["code"]) == (429, "account_locked"), denied.text
        # SSO 登录不看锁、不验码：直接建会话。
        done = await anon.post(SSO_PATH, params={"email": member["email"]})
        assert (done.status_code, done.json()["mfaRequired"]) == (200, False), done.text
        assert done.json()["session"]["userId"] == member["id"]


async def test_recovery_codes_stay_one_time(rig: Any) -> None:
    app = rig
    async with _admin(app) as admin:
        recovery_codes = (await _setup_mfa(admin))["recoveryCodes"]

    async with _new_client(app) as anon:
        first = await _verify(anon, ADMIN_ID, recovery_codes[0])
        assert first.json() == {"ok": True, "userId": ADMIN_ID, "method": "recovery_code"}
        again = await _verify(anon, ADMIN_ID, recovery_codes[0])
        assert (again.status_code, again.json()["code"]) == (401, "invalid_mfa_code"), again.text
        assert _identity(app)._users[ADMIN_ID]["recoveryCodes"] == recovery_codes[1:]


async def test_mfa_lockout_notifies_admins_without_echoing_arbitrary_ids(rig: Any) -> None:
    """mfa/verify 的失败与它触发的锁定同样产生登录安全事件；对象只回显通讯录里的真实账号。"""
    app = rig
    async with _admin(app) as admin:
        member = await _invite(admin, "t817-victim@example.com", "admin")
        rule = await admin.post(
            "/api/v1/notifications/rules",
            json={
                "name": "登录安全",
                "events": ["auth.login_failed", "auth.account_locked"],
                "channels": ["inapp"],
                "recipients": {"mode": "users", "users": [ADMIN_ID]},
                "dedupeMinutes": 0,
            },
        )
        assert rule.status_code == 200, rule.text
        await _setup_mfa(admin, {"user_id": member["id"]})
    secret = _identity(app)._users[member["id"]]["mfaSecret"]

    async with _new_client(app) as anon:
        # 通讯录里没有的 userId 不是一次登录尝试：不产生事件（缺失 / 跨租户一律 404，WHTEST-1298，
        # 与 setup_mfa / disable_mfa 的「跨租户一律 404」同口径；绝不计失败次数）。
        ghost = await _verify(anon, "u-t817-ghost", "000000")
        assert (ghost.status_code, ghost.json()["code"]) == (404, "user_not_found"), ghost.text
        assert "uid:u-t817-ghost" not in _identity(app)._failed_logins
        responses = await _lock_by_wrong_codes(anon, member["id"], secret)
        assert responses[-1].status_code == 429

    async with _admin(app) as admin:
        items = (await admin.get("/api/v1/notifications/me")).json()["items"]
    by_event: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        by_event.setdefault(item["event"], []).append(item)
    failed_bodies = [item["body"] for item in by_event["auth.login_failed"]]
    assert failed_bodies == [f"{member['email']} 登录失败 · 来源 IP：127.0.0.1"] * (MAX_FAILED - 1)
    locked = by_event["auth.account_locked"]
    assert len(locked) == 1
    assert locked[0]["title"] == f"账号被锁定：{member['email']}"
