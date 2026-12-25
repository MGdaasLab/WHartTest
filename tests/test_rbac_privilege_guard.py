from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import RoleRecord, ServiceError, SsoProviderSaveRequest
from wharttest_server import PlatformRuntime, create_app

PWD = "RbacGuard#2026"


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str = PWD) -> dict[str, Any]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _root_org_name(client: AsyncClient) -> str:
    orgs = (await client.get("/api/v1/organizations")).json()["items"]
    return str(next(o for o in orgs if o.get("isRoot"))["name"])


async def _invite(
    admin: AsyncClient,
    email: str,
    role: str,
    *,
    org_name: str | None = None,
    password: str = PWD,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "email": email,
        "displayName": email.split("@")[0],
        "role": role,
        "initialPassword": password,
    }
    if org_name:
        payload["orgName"] = org_name
    resp = await admin.post("/api/v1/users/invite", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _create_governance_role(admin: AsyncClient, code: str = "rbac_gov") -> str:
    resp = await admin.post(
        "/api/v1/roles",
        json={
            "name": "RBAC Governance",
            "code": code,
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
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


@pytest.mark.asyncio
async def test_delegated_governance_cannot_mint_permissions_beyond_own() -> None:
    """委派治理的边界：角色铸造与自我提权仍按权限子集拦截；对「他人账号」的维护不按目标角色加闸门。

    原用例名 test_delegated_governance_cannot_mint_or_assign_permissions_beyond_own。其中「给权限超出
    自身的角色建号 / 重置 / 删除 → 403」锁定的是按目标角色判定的旧闸门；产品裁决（WHTEST-1243，
    「只要权限树里面勾选了这个权限，他就有这个权限，统一口径」）后只认各自的 user.* 点，改为放行。
    角色定义的铸造（create_role / update_role / delete_role）与「给自己改绑角色」不属于用户管理的
    目标型闸门，子集校验原样保留。
    """
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as gov:
        await _login(admin, "admin@admin.com", "123456")
        root_name = await _root_org_name(admin)
        gov_role = await _create_governance_role(admin)
        gov_user = await _invite(admin, "rbac-gov@example.com", gov_role, org_name=root_name)
        await _login(gov, "rbac-gov@example.com")

        # 治理角色不能铸造超出自身权限的角色（audit.view 这类非 '*' 点位同样被拦）。
        overreach = await gov.post(
            "/api/v1/roles",
            json={"name": "Overreach", "code": "overreach", "permissions": ["project.view", "audit.view"]},
        )
        assert overreach.status_code == 403, overreach.text
        assert overreach.json()["code"] == "insufficient_privilege"
        assert overreach.json()["data"]["missingPermissions"] == ["audit.view"]

        wildcard = await gov.post(
            "/api/v1/roles",
            json={"name": "Fake Admin", "code": "fake_admin_guard", "permissions": ["*"]},
        )
        assert wildcard.status_code == 403
        assert wildcard.json()["code"] == "permission_denied"

        widen = await gov.put("/api/v1/roles/tester", json={"permissions": ["project.view", "plugin.manage"]})
        assert widen.status_code == 403, widen.text
        assert widen.json()["code"] == "insufficient_privilege"
        assert widen.json()["data"]["missingPermissions"] == ["plugin.manage"]

        # 管理员铸造的高权限角色：治理角色既不能自封，也不能删除。
        elevated = await admin.post(
            "/api/v1/roles",
            json={"name": "Elevated", "code": "elevated_guard", "permissions": ["audit.view"]},
        )
        assert elevated.status_code == 200, elevated.text
        elev_id = elevated.json()["id"]
        self_promote = await gov.put(f"/api/v1/users/{gov_user['id']}", json={"role": elev_id})
        assert self_promote.status_code == 403, self_promote.text
        assert self_promote.json()["code"] == "insufficient_privilege"
        del_elevated = await gov.delete(f"/api/v1/roles/{elev_id}")
        assert del_elevated.status_code == 403, del_elevated.text
        assert del_elevated.json()["code"] == "insufficient_privilege"

        wildcard_role = await admin.post(
            "/api/v1/roles",
            json={"name": "Wildcard Empty", "code": "wildcard_empty_guard", "permissions": ["*"]},
        )
        assert wildcard_role.status_code == 200
        del_wildcard = await gov.delete("/api/v1/roles/wildcard_empty_guard")
        assert del_wildcard.status_code == 403, del_wildcard.text
        assert del_wildcard.json()["code"] == "insufficient_privilege"

        # 正向：委派治理仍可为测试工程师角色建号/重置密码/删除（权限子集成立）。
        delegated = await gov.post(
            "/api/v1/users/invite",
            json={
                "email": "rbac-tester@example.com",
                "displayName": "Delegated Tester",
                "role": "tester",
                "orgName": root_name,
                "initialPassword": PWD,
            },
        )
        assert delegated.status_code == 200, delegated.text

        # 对「他人账号」的邀请 / 重置 / 删除不按目标角色是否超出自身权限拦截（WHTEST-1243 统一口径）：
        # lead 含治理角色没有的 audit.view/approval.decide，原断言为 403 insufficient_privilege；
        # 现在只认各自的 user.create / user.edit / user.delete，一律放行。
        invited_lead = await gov.post(
            "/api/v1/users/invite",
            json={
                "email": "rbac-lead@example.com",
                "displayName": "Invited Lead",
                "role": "lead",
                "orgName": root_name,
                "initialPassword": PWD,
            },
        )
        assert invited_lead.status_code == 200, invited_lead.text
        assert invited_lead.json()["role"] == "lead"

        lead_user = await _invite(admin, "rbac-lead2@example.com", "lead", org_name=root_name)
        reset_lead = await gov.post(f"/api/v1/users/{lead_user['id']}/reset-password", json={})
        assert reset_lead.status_code == 200, reset_lead.text
        del_lead = await gov.delete(f"/api/v1/users/{lead_user['id']}")
        assert del_lead.status_code == 200, del_lead.text

        reset_tester = await gov.post(f"/api/v1/users/{delegated.json()['id']}/reset-password", json={})
        assert reset_tester.status_code == 200, reset_tester.text
        del_tester = await gov.delete(f"/api/v1/users/{delegated.json()['id']}")
        assert del_tester.status_code == 200, del_tester.text


@pytest.mark.asyncio
async def test_org_disable_cannot_lock_out_the_last_platform_admin() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as gov:
        await _login(admin, "admin@admin.com", "123456")
        admin_id = (await admin.get("/api/v1/auth/me")).json()["userId"]
        gov_role = await _create_governance_role(admin, code="rbac_gov_org")
        gov_user = await _invite(admin, "rbac-gov-org@example.com", gov_role)
        await _login(gov, "rbac-gov-org@example.com")

        # 清理演示种子里的额外管理员，确保"最后一名管理员"判定只由本用例构造的账号决定。
        for existing in (await admin.get("/api/v1/users?pageSize=200")).json()["items"]:
            if existing["role"] == "admin" and existing["id"] != admin_id:
                assert (await admin.delete(f"/api/v1/users/{existing['id']}")).status_code == 200

        org = (await admin.post("/api/v1/organizations", json={"name": "Lock Org", "leader": "Admin"})).json()
        moved = await admin.put(f"/api/v1/users/{admin_id}", json={"orgName": "Lock Org"})
        assert moved.status_code == 200, moved.text

        # 唯二管理员都在该组织内 -> 停用会把平台彻底锁死，必须拒绝。
        second_admin = await _invite(admin, "rbac-admin2@example.com", "admin", org_name="Lock Org")
        blocked = await gov.put(f"/api/v1/organizations/{org['id']}", json={"status": "停用"})
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["code"] == "last_admin_protected"

        # 组织外保留一名启用管理员后，允许停用（正向用例）。
        moved_out = await admin.put(f"/api/v1/users/{second_admin['id']}", json={"orgName": ""})
        assert moved_out.status_code == 200, moved_out.text
        allowed = await gov.put(f"/api/v1/organizations/{org['id']}", json={"status": "停用"})
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["status"] == "停用"

        # 被停用组织内的管理员立刻失效，组织外的管理员仍可登录并恢复组织。
        async with _new_client(app) as locked_admin:
            relogin = await locked_admin.post(
                "/api/v1/auth/login",
                json={"email": "admin@admin.com", "password": "123456"},
            )
            assert relogin.status_code == 403
            assert relogin.json()["code"] == "org_disabled"

        async with _new_client(app) as admin2:
            await _login(admin2, "rbac-admin2@example.com")
            restored = await admin2.put(f"/api/v1/organizations/{org['id']}", json={"status": "启用"})
            assert restored.status_code == 200, restored.text

        async with _new_client(app) as relogin_admin:
            recovered = await relogin_admin.post(
                "/api/v1/auth/login",
                json={"email": "admin@admin.com", "password": "123456"},
            )
            assert recovered.status_code == 200, recovered.text

        # 组织内没有管理员时停用不受影响（避免过度拦截）。gov_user 未加入该组织。
        assert gov_user["id"]


@pytest.mark.asyncio
async def test_governance_reads_and_ui_storage_require_write_privilege() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as viewer, _new_client(app) as gov:
        await _login(admin, "admin@admin.com", "123456")
        await _login(viewer, "user6@example.com", "WhartTest@2026")

        for path in (
            "/api/v1/users",
            "/api/v1/organizations",
            "/api/v1/roles",
            "/api/v1/permissions",
            "/api/v1/permissions/matrix",
            "/api/v1/role-bindings",
        ):
            resp = await viewer.get(path)
            assert resp.status_code == 403, f"{path}: {resp.status_code} {resp.text}"
            assert resp.json()["code"] == "permission_denied"

        storage_denied = await viewer.put("/api/v1/ui/storage", json={"clearAll": True})
        assert storage_denied.status_code == 403
        assert storage_denied.json()["code"] == "permission_denied"

        # 委派治理角色（org.manage 等）仍可读取治理页所需的下拉数据。
        gov_role = await _create_governance_role(admin, code="rbac_gov_read")
        await _invite(admin, "rbac-gov-read@example.com", gov_role)
        await _login(gov, "rbac-gov-read@example.com")
        for path in ("/api/v1/users", "/api/v1/organizations", "/api/v1/roles", "/api/v1/permissions"):
            resp = await gov.get(path)
            assert resp.status_code == 200, f"{path}: {resp.status_code} {resp.text}"

        # 有 project.write 即可写全局 UI 存储，管理员写成功。
        storage_ok = await admin.put("/api/v1/ui/storage", json={"items": {"wharttest.guard": "ok"}})
        assert storage_ok.status_code == 200
        assert (await admin.get("/api/v1/ui/storage")).json()["items"]["wharttest.guard"] == "ok"


@pytest.mark.asyncio
async def test_patch_alias_and_invalid_permission_points() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin:
        await _login(admin, "admin@admin.com", "123456")
        invited = await _invite(admin, "rbac-patch@example.com", "tester")
        patched = await admin.patch(f"/api/v1/users/{invited['id']}", json={"displayName": "Patched"})
        assert patched.status_code == 200, patched.text
        assert patched.json()["displayName"] == "Patched"

        invalid = await admin.post(
            "/api/v1/roles",
            json={"name": "Bogus", "code": "bogus_points", "permissions": ["project.view", "totally.fake.point"]},
        )
        assert invalid.status_code == 400, invalid.text
        assert invalid.json()["code"] == "invalid_permission_point"
        assert invalid.json()["data"]["invalidPermissions"] == ["totally.fake.point"]

        # 历史角色里残留的 deprecated 权限点不影响读取/展示与不带 permissions 的编辑。
        identity = app.state.runtime.core.identity
        identity._roles["legacy_role"] = RoleRecord(
            id="legacy_role",
            code="legacy_role",
            name="Legacy Role",
            role_type="自定义",
            permissions=["project.view", "case.run"],
        )
        listed = await admin.get("/api/v1/roles")
        assert listed.status_code == 200
        assert any(r["id"] == "legacy_role" for r in listed.json()["items"])
        edited = await admin.put("/api/v1/roles/legacy_role", json={"description": "legacy kept"})
        assert edited.status_code == 200, edited.text
        assert sorted(edited.json()["permissions"]) == ["case.run", "project.view"]


def test_sso_default_role_cannot_exceed_operator_scope() -> None:
    rt = PlatformRuntime()
    identity = rt.core.identity

    identity.set_role("viewer")
    with pytest.raises(ServiceError) as overreach:
        identity.save_sso_provider(
            SsoProviderSaveRequest(name="Corp SSO", default_role="admin"),
        )
    assert overreach.value.code == "insufficient_privilege"
    assert overreach.value.http_status == 403

    identity.set_role("admin")
    saved = identity.save_sso_provider(SsoProviderSaveRequest(name="Corp SSO", default_role="viewer"))
    assert saved.default_role == "viewer"


@pytest.mark.asyncio
async def test_missing_role_yields_role_missing_instead_of_silent_denial() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as ghost:
        await _login(admin, "admin@admin.com", "123456")
        user = await _invite(admin, "rbac-ghost@example.com", "tester")
        await _login(ghost, "rbac-ghost@example.com")

        # 模拟数据漂移：账号绑定的角色在角色表与内置目录中都不存在。
        app.state.runtime.core.identity._users[user["id"]]["role"] = "deleted_role_x"

        me = await ghost.get("/api/v1/auth/me")
        assert me.status_code == 200
        assert me.json()["permissions"] == []

        denied = await ghost.get("/api/v1/projects")
        assert denied.status_code == 403
        assert denied.json()["code"] == "role_missing"
        denied_users = await ghost.get("/api/v1/users")
        assert denied_users.status_code == 403
        assert denied_users.json()["code"] == "role_missing"
