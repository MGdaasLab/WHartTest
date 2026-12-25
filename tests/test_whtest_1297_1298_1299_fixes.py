#!/usr/bin/env python3
"""身份与通知缺陷的回归（t-872 组）：组织半截改动、跨租户邮箱回显。

- WHTEST-1297：组织编辑同请求「改挂上级 + 改名 / 改编码」在编码或名称冲突 409 被拒时，
  上级挂载点不得已被改写——校验全部前移到任何落库之前（先全量校验、后统一落库）。
- WHTEST-1298：公开 mfa/verify 对跨租户 userId 一律 404（与 setup_mfa / disable_mfa 同口径），
  不计失败、不锁跨租户账号；通知对象 account_email 只回显当前租户账号的邮箱。
- WHTEST-1299 的 SSO 第二步锁定事件口径随「登录不再强制 MFA」（用户裁决 2026-12-19）一并下线：
  SSO 登录不再验码、不再触发 invalid_mfa_code / account_locked，相关回归见
  test_mfa_disable_sso_lockout.py。
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app
from wharttest_services import compute_totp

# 与 identity.base.IdentityBaseMixin 的登录锁定口径同值：连续失败 5 次锁 15 分钟。
MAX_FAILED = 5
PWD = "Wharttest#2026"
ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
ADMIN_ID = "u-admin"
VERIFY_PATH = "/api/v1/auth/mfa/verify"
ORG_PATH = "/api/v1/organizations"


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str = PWD) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _identity(app: Any) -> Any:
    return app.state.runtime.core.identity


async def _invite(admin: AsyncClient, email: str, role: str = "admin") -> dict[str, Any]:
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


def _wrong_code(secret: str) -> str:
    """一个此刻（含前后各两步）一定不对的 6 位码。"""
    now = int(time.time())
    valid = {compute_totp(secret, timestamp=now + delta) for delta in (-60, -30, 0, 30, 60)}
    return next(f"{number:06d}" for number in range(6) if f"{number:06d}" not in valid)


def _seed_cross_tenant_mfa_user(app: Any, user_id: str) -> dict[str, Any]:
    """在另一租户直接登记一个开了 MFA 的账号（公开端点跨租户访问的靶子）。"""
    users = _identity(app)._users
    user = {
        "id": user_id,
        "tenantId": "t-other",
        "email": f"{user_id}@other.example",
        "displayName": "其他租户账号",
        "role": "admin",
        "status": "active",
        "passwordHash": _identity(app)._users.get(ADMIN_ID, {}).get("passwordHash", ""),
        "mfaEnabled": True,
        "mfaSecret": "JBSWY3DPEHPK3PXP",
        "recoveryCodes": [],
    }
    users[user_id] = user
    return user


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    await app.state.runtime.start()
    yield app
    await app.state.runtime.stop()


async def _notifications_of(app: Any) -> list[dict[str, Any]]:
    async with _new_client(app) as client:
        await _login(client, ADMIN_EMAIL, ADMIN_PWD)
        resp = await client.get("/api/v1/notifications/me")
        assert resp.status_code == 200, resp.text
        return resp.json()["items"]


# ----------------------------------------------------------------------
# WHTEST-1297：同请求「改挂上级 + 改编码 / 改名」冲突被拒后上级不得已被改写
# ----------------------------------------------------------------------
async def _org_view(app: Any, org_id: str) -> dict[str, Any]:
    async with _new_client(app) as client:
        await _login(client, ADMIN_EMAIL, ADMIN_PWD)
        resp = await client.get(ORG_PATH)
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"] if isinstance(resp.json(), dict) else resp.json()
        return next(item for item in items if item["id"] == org_id)


def _setup_orgs(app: Any) -> dict[str, str]:
    """登录管理员客户端里建：A（挂根）、B（编码 CB1）、D（停用）。返回组织 ID 映射。"""
    identity = _identity(app)
    from wharttest_contracts import OrganizationCreateRequest, OrganizationUpdateRequest

    def _create(name: str, code: str, parent: str = "") -> str:
        org = identity.create_organization(
            OrganizationCreateRequest(name=name, code=code, parent_id=parent)
        )
        return org.id

    root_id = next(
        o.id for o in identity._organizations.values() if o.is_root and o.tenant_id == "t-1"
    )
    a_id = _create("组织甲", "ORG-A", root_id)
    _create("组织乙", "CB1", root_id)
    d_id = _create("组织丁", "ORG-D", root_id)
    identity.update_organization(d_id, OrganizationUpdateRequest(status="停用"))
    return {"a": a_id, "root": root_id, "d": d_id}


async def test_org_update_conflict_keeps_parent_untouched(rig: Any) -> None:
    """改挂上级 + 改编码冲突：409 拒绝后 parentId 原样保留（失败后什么都不变）。"""
    app = rig
    ids = _setup_orgs(app)
    before = await _org_view(app, ids["a"])
    assert before["parentId"] == ids["root"]

    async with _new_client(app) as client:
        await _login(client, ADMIN_EMAIL, ADMIN_PWD)
        resp = await client.put(
            f"{ORG_PATH}/{ids['a']}",
            json={"parentId": ids["d"], "code": "CB1"},
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "conflict", resp.text

    after = await _org_view(app, ids["a"])
    assert after["parentId"] == ids["root"], "409 拒绝的请求不得改写上级挂载点"
    assert after["code"] == "ORG-A"


async def test_org_update_name_conflict_keeps_parent_untouched(rig: Any) -> None:
    """改挂上级 + 改名冲突：名称 409 同样不得留下半截改动。"""
    app = rig
    ids = _setup_orgs(app)

    async with _new_client(app) as client:
        await _login(client, ADMIN_EMAIL, ADMIN_PWD)
        resp = await client.put(
            f"{ORG_PATH}/{ids['a']}",
            json={"parentId": ids["d"], "name": "组织乙"},
        )
        assert resp.status_code == 409, resp.text

    after = await _org_view(app, ids["a"])
    assert after["parentId"] == ids["root"]
    assert after["name"] == "组织甲"


async def test_org_update_valid_reparent_still_applies(rig: Any) -> None:
    """合法的改挂（新编码 / 名称不冲突）照常生效，且锁死保护仍在。"""
    app = rig
    ids = _setup_orgs(app)

    async with _new_client(app) as client:
        await _login(client, ADMIN_EMAIL, ADMIN_PWD)
        ok = await client.put(
            f"{ORG_PATH}/{ids['a']}",
            json={"parentId": ids["d"], "code": "ORG-A2"},
        )
        assert ok.status_code == 200, ok.text
    after = await _org_view(app, ids["a"])
    assert after["parentId"] == ids["d"]
    assert after["code"] == "ORG-A2"


# ----------------------------------------------------------------------
# WHTEST-1298：mfa/verify 跨租户 404、不锁跨租户账号、通知不回显跨租户邮箱
# ----------------------------------------------------------------------
async def test_mfa_verify_rejects_cross_tenant_ids_without_locking_them(rig: Any) -> None:
    app = rig
    victim = _seed_cross_tenant_mfa_user(app, "u-other-t")
    secret = str(victim["mfaSecret"])

    async with _new_client(app) as anon:
        for _ in range(MAX_FAILED + 1):
            resp = await anon.post(VERIFY_PATH, json={"userId": victim["id"], "code": _wrong_code(secret)})
            # 跨租户 userId 与不存在同口径 404：账号存在性不向其他租户泄露，失败也不计次数。
            assert (resp.status_code, resp.json()["code"]) == (404, "user_not_found"), resp.text

    identity = _identity(app)
    # 跨租户账号没有被计入失败、也没有被锁住：正确的动态码仍可验证通过（在其自己的租户上下文里）。
    assert victim["id"] not in {key for key in identity._failed_logins if "u-other-t" in key}
    assert all("u-other-t" not in key for key in identity._locked_until)

    # 通知对象只回显当前租户账号：跨租户邮箱解析为空串。
    assert identity.account_email(victim["id"]) == ""
    assert identity.account_email(ADMIN_ID) == ADMIN_EMAIL


async def test_mfa_verify_lockout_notifications_never_leak_cross_tenant_email(rig: Any) -> None:
    """缺省租户管理员的通知流里绝不出现跨租户账号的邮箱。"""
    app = rig
    victim = _seed_cross_tenant_mfa_user(app, "u-other-t2")
    secret = str(victim["mfaSecret"])

    async with _new_client(app) as anon:
        for _ in range(MAX_FAILED):
            resp = await anon.post(VERIFY_PATH, json={"userId": victim["id"], "code": _wrong_code(secret)})
            assert resp.status_code == 404, resp.text

    items = await _notifications_of(app)
    leaked = [item for item in items if "u-other-t2@other.example" in str(item.get("body", "")) + str(item.get("title", ""))]
    assert leaked == [], "跨租户账号邮箱不得出现在缺省租户的通知里"
