"""WHTEST-1232 / WHTEST-1243 回归：重置密码只认 user.edit（统一口径）。

WHTEST-1232 当初以「收紧」把高权限账号的密码重置收成仅平台管理员（只持有用户管理权限的成员重置
u-admin 的密码即可接管其账号：临时密码明文回显、原会话全部吊销）。产品裁决（WHTEST-1243，用户原话）
「只要权限树里面勾选了这个权限，他就有这个权限，统一口径」撤回了这道按目标账号角色判定的闸门：
重置任意账号（含平台管理员）的密码只看操作者是否持有 user.edit。

本用例把密码重置这条主链钉住：持有点 → 放行（临时密码可登录、旧密码与旧会话失效）；不持有点 → 403
permission_denied 且响应体绝不出现临时密码明文；未认证 → 401。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app

ADMIN_PWD = "123456"
ADMIN_EMAIL = "admin@admin.com"
OPS_PWD = "OpsPass#2026"


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> dict[str, Any]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_privileged_password_reset_follows_user_edit_point() -> None:
    """原用例名 test_privileged_password_reset_requires_platform_admin，锁定的是 WHTEST-1232 的收紧口径；
    按产品裁决（WHTEST-1243）改写为「重置密码只认 user.edit，与目标账号的角色无关」。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as ops, _new_client(app) as tester:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)

        # 用户管理全权限（无 "*"）的普通成员：可邀人、可编辑，但不是平台管理员。
        ops_role = await admin.post(
            "/api/v1/roles",
            json={
                "name": "User Admin Only",
                "code": "whtest_1232_user_admin",
                "dataScope": "本项目",
                "permissions": [
                    "project.view",
                    "project.write",
                    "approval.view",
                    "case.write",
                    "user.manage",
                    "org.manage",
                    "role.manage",
                ],
                "assignable": True,
            },
        )
        assert ops_role.status_code == 200, ops_role.text
        invited = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "whtest-1232-ops@example.com",
                "displayName": "Ops User Admin",
                "role": "whtest_1232_user_admin",
                "orgName": (await admin.get("/api/v1/organizations")).json()["items"][0]["name"],
                "initialPassword": OPS_PWD,
            },
        )
        assert invited.status_code == 200, invited.text
        tester_resp = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "whtest-1232-tester@example.com",
                "displayName": "Plain Tester",
                "role": "tester",
                "initialPassword": "TesterPass#2026",
            },
        )
        assert tester_resp.status_code == 200, tester_resp.text
        second_admin = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "whtest-1232-admin2@example.com",
                "displayName": "Second Admin",
                "role": "admin",
                "initialPassword": "Admin2Pass#2026",
            },
        )
        assert second_admin.status_code == 200, second_admin.text
        # 另一名普通成员：给「重置普通成员密码」当目标（不占用下面持否定角色的那名成员）。
        plain = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "whtest-1232-plain@example.com",
                "displayName": "Plain Member",
                "role": "tester",
                "initialPassword": "TesterPass#2026",
            },
        )
        assert plain.status_code == 200, plain.text

        await _login(ops, "whtest-1232-ops@example.com", OPS_PWD)
        await _login(tester, "whtest-1232-tester@example.com", "TesterPass#2026")

        # 正例（平台管理员）：重置另一名管理员（admin 角色）的密码，拿到可真实登录的临时密码。
        reset = await admin.post(
            f"/api/v1/users/{second_admin.json()['id']}/reset-password", json={}
        )
        assert reset.status_code == 200, reset.text
        temp_password = reset.json().get("temporaryPassword")
        assert temp_password
        async with _new_client(app) as target_client:
            await _login(target_client, "whtest-1232-admin2@example.com", temp_password)

        # 正例（普通目标）：用户管理全权限成员重置普通成员密码照常放行。
        normal = await ops.post(f"/api/v1/users/{plain.json()['id']}/reset-password", json={})
        assert normal.status_code == 200, normal.text

        # 正例（WHTEST-1232 当初收紧的场景）：同一成员重置平台管理员 u-admin 的密码 → 放行。
        # 临时密码明文回显、旧密码与旧会话立即失效——这是产品裁决「只认 user.edit」的直接结果。
        esc = await ops.post("/api/v1/users/u-admin/reset-password", json={})
        assert esc.status_code == 200, esc.text
        admin_temp = esc.json()["temporaryPassword"]
        assert admin_temp
        evicted = await admin.get("/api/v1/auth/me")
        assert evicted.status_code == 401, evicted.text
        async with _new_client(app) as relogin:
            old_password = await relogin.post(
                "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PWD}
            )
            assert old_password.status_code == 401, old_password.text
            await _login(relogin, ADMIN_EMAIL, admin_temp)

        # 反例：不持有 user.edit 的成员重置他人密码 → 403，响应体绝不出现临时密码明文。
        denied = await tester.post(
            f"/api/v1/users/{invited.json()['id']}/reset-password", json={}
        )
        assert (denied.status_code, denied.json()["code"]) == (403, "permission_denied"), denied.text
        assert "temporaryPassword" not in denied.json()

    # 反例：未认证 → 401（认证先于授权与业务）。
    async with _new_client(app) as anon:
        unauthenticated = await anon.post("/api/v1/users/u-admin/reset-password", json={})
        assert unauthenticated.status_code == 401, unauthenticated.text
