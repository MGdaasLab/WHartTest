"""ONES v3.0.0 用户/角色/项目成员/API Key 缺陷回归（切片 C）。

覆盖 WHTEST-1045 / 1046 / 1088 / 1090 的后端根因修复，并锁定既有越权防护不降级：
- 1045：编辑「自己绑定的角色」删除后可恢复模块权限（不再死锁）；编辑他人角色 / '*' 仍拦截。
- 1046：user.manage 可为其他成员改绑角色；自我提权仍拦截。给他人改绑到管理员等高权限角色按统一口径
  放行（WHTEST-1243，产品裁决「权限树里勾选了这个权限，他就有这个权限」）。
- 1088：删除用户联动清理项目成员行（负责人顺延、成员数同步）。
- 1090：创建者停用 / 删除 / 组织停用后，校验接口与真实认证一致判失效；删用户清理其密钥。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app
from wharttest_services.identity.roles_permissions import LEGACY_EXPANSION

PWD = "RoleFix#2026"
ADMIN_PWD = "123456"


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
    admin: AsyncClient, email: str, role: str, *, org_name: str | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "email": email,
        "displayName": email.split("@")[0],
        "role": role,
        "initialPassword": PWD,
    }
    if org_name:
        payload["orgName"] = org_name
    resp = await admin.post("/api/v1/users/invite", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _mkrole(admin: AsyncClient, code: str, perms: list[str]) -> str:
    resp = await admin.post(
        "/api/v1/roles", json={"name": code, "code": code, "permissions": perms}
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


@pytest.mark.asyncio
async def test_self_role_remove_then_restore_module_permissions() -> None:
    """WHTEST-1045：自己绑定的角色删得掉也加得回；他人角色与 '*' 的越权闸门不降级。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as gov:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        root = await _root_org_name(admin)
        role_id = await _mkrole(admin, "self_gov", ["role.manage", "project.view", "user.view"])
        await _invite(admin, "self-gov@example.com", role_id, org_name=root)
        await _login(gov, "self-gov@example.com")

        # 删除模块权限 → 保存成功（自身权限集随之缩小）。
        removed = await gov.put(
            f"/api/v1/roles/{role_id}", json={"permissions": ["role.manage", "project.view"]}
        )
        assert removed.status_code == 200, removed.text
        # 恢复模块权限 → 同样放行（修复前此处 403 insufficient_privilege，死锁）。
        restored = await gov.put(
            f"/api/v1/roles/{role_id}",
            json={"permissions": ["role.manage", "project.view", "user.view"]},
        )
        assert restored.status_code == 200, restored.text
        # 保存即回写：提交的 role.manage 已换算成它的全部操作级点（CONTRACTS-v1 C4.3）。
        assert set(restored.json()["permissions"]) == {
            "project.view",
            "user.view",
            *LEGACY_EXPANSION["role.manage"],
        }

        # 自己绑定的角色也不能自封 '*'（平台管理员闸门仍在）。
        wildcard = await gov.put(f"/api/v1/roles/{role_id}", json={"permissions": ["*"]})
        assert (wildcard.status_code, wildcard.json()["code"]) == (403, "permission_denied")

        # 编辑「他人角色」铸造超出自身权限的点仍被拦（防越权不降级）。
        other = await _mkrole(admin, "self_gov_other", ["project.view"])
        widen = await gov.put(
            f"/api/v1/roles/{other}", json={"permissions": ["project.view", "plugin.manage"]}
        )
        assert (widen.status_code, widen.json()["code"]) == (403, "insufficient_privilege")


@pytest.mark.asyncio
async def test_user_manage_can_reassign_other_member_role() -> None:
    """WHTEST-1046：user.manage 可为其他成员改绑角色；自我提权仍拦截。

    给他人改绑到管理员等高权限角色原断言为 403 permission_denied（WHTEST-1232 的收紧口径），按产品裁决
    （WHTEST-1243 统一口径）改为放行：改绑只认 user.edit，与目标角色无关。
    """
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as ops:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        root = await _root_org_name(admin)
        ops_role = await _mkrole(admin, "ops_mgr", ["user.manage", "project.view"])
        target_role = await _mkrole(admin, "ops_target", ["project.view", "project.write"])
        member_role = await _mkrole(admin, "ops_member_role", ["project.view"])
        ops_user = await _invite(admin, "ops-mgr@example.com", ops_role, org_name=root)
        member = await _invite(admin, "ops-member@example.com", member_role, org_name=root)
        await _login(ops, "ops-mgr@example.com")

        # 为「其他成员」改绑到自身权限集之外的角色 → 放行（修复前 403）。
        reassigned = await ops.put(
            f"/api/v1/users/{member['id']}", json={"role": target_role}
        )
        assert reassigned.status_code == 200, reassigned.text
        assert reassigned.json()["role"] == target_role

        # 给「自己」改绑到超出自身权限的角色 → 仍拦（防自我提权不降级）。
        self_promote = await ops.put(
            f"/api/v1/users/{ops_user['id']}", json={"role": target_role}
        )
        assert (self_promote.status_code, self_promote.json()["code"]) == (
            403,
            "insufficient_privilege",
        )

        # 给其他成员改绑高权限（admin）角色 → 放行（只认 user.edit，不按目标角色加闸门）。
        elevate = await ops.put(f"/api/v1/users/{member['id']}", json={"role": "admin"})
        assert elevate.status_code == 200, elevate.text
        assert elevate.json()["role"] == "admin"


@pytest.mark.asyncio
async def test_delete_user_cleans_project_memberships_and_api_keys() -> None:
    """WHTEST-1088 / 1090：删用户联动清项目成员行与密钥；负责人顺延、成员数同步。"""
    app = create_app(require_auth=True)
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        root = await _root_org_name(admin)
        role_id = await _mkrole(admin, "mem_role", ["project.view", "project.write"])
        gone = await _invite(admin, "gone-member@example.com", role_id, org_name=root)
        keeper = await _invite(admin, "keeper@example.com", role_id, org_name=root)

        proj = await admin.post(
            "/api/v1/projects",
            json={
                "name": "级联清理项目",
                "key": "cascade-clean",
                "members": [
                    {"name": gone["displayName"], "userId": gone["id"], "owner": True},
                    {"name": keeper["displayName"], "userId": keeper["id"], "owner": False},
                ],
            },
        )
        assert proj.status_code == 200, proj.text
        # 给将被删除的用户签发一把密钥。
        async with _new_client(app) as gone_client:
            await _login(gone_client, "gone-member@example.com")
            key = await gone_client.post("/api/v1/api-keys", json={"name": "gone-ci"})
            assert key.status_code == 200, key.text
            key_id = key.json()["record"]["id"]

        assert identity._project_members["cascade-clean"][0].user_id == gone["id"]
        deleted = await admin.delete(f"/api/v1/users/{gone['id']}")
        assert deleted.status_code == 200, deleted.text

        members = identity._project_members["cascade-clean"]
        assert [m.user_id for m in members] == [keeper["id"]]
        assert members[0].owner is True  # 负责人顺延给剩余成员
        project = identity.get_project("cascade-clean", apply_scope=False)
        assert project.members_count == 1
        assert project.owner == keeper["displayName"]
        assert key_id not in identity._api_keys  # 孤儿密钥一并清理

        # 唯一成员被删 → 项目保留但成员清空（可见性回落管理员），不阻止删用户。
        solo = await admin.post(
            "/api/v1/projects",
            json={
                "name": " sole",
                "key": "cascade-solo",
                "members": [{"name": keeper["displayName"], "userId": keeper["id"], "owner": True}],
            },
        )
        assert solo.status_code == 200, solo.text
        assert (await admin.delete(f"/api/v1/users/{keeper['id']}")).status_code == 200
        assert identity._project_members["cascade-solo"] == []
        assert identity.get_project("cascade-solo", apply_scope=False).members_count == 0


@pytest.mark.asyncio
async def test_verify_api_key_fails_when_creator_org_disabled() -> None:
    """WHTEST-1090：创建者所属组织停用后，校验接口与真实认证一致返回 401。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as bearer:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        role_id = await _mkrole(admin, "org_key_role", ["project.view"])
        org = (
            await admin.post("/api/v1/organizations", json={"name": "Key Org", "leader": "Admin"})
        ).json()
        user = await _invite(admin, "org-key@example.com", role_id, org_name=org["name"])
        async with _new_client(app) as owner:
            await _login(owner, "org-key@example.com")
            token = (await owner.post("/api/v1/api-keys", json={"name": "org-ci"})).json()[
                "rawToken"
            ]
        headers = {"Authorization": f"Bearer {token}"}
        assert (await bearer.post("/api/v1/api-keys/verify", headers=headers)).status_code == 200

        assert (
            await admin.put(f"/api/v1/organizations/{org['id']}", json={"status": "停用"})
        ).status_code == 200
        denied = await bearer.get("/api/v1/projects", headers=headers)
        assert (denied.status_code, denied.json()["code"]) == (401, "org_disabled")
        verify = await bearer.post("/api/v1/api-keys/verify", headers=headers)
        assert (verify.status_code, verify.json()["code"]) == (401, "org_disabled")
        assert user["id"]
