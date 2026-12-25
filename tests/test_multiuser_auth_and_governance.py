from __future__ import annotations

import pickle
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import PlatformRuntime, create_app
from wharttest_services.identity import ROLES_CATALOG
from wharttest_services.identity.roles_permissions import LEGACY_EXPANSION
from wharttest_services.pg_driver import PostgresWireConnection


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> dict[str, Any]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    assert "wharttest_session" in client.cookies
    return resp.json()


async def _root_org_name(client: AsyncClient) -> str:
    orgs = (await client.get("/api/v1/organizations")).json()["items"]
    root = next(o for o in orgs if o.get("isRoot"))
    return str(root["name"])


async def _root_org_id(client: AsyncClient) -> str:
    orgs = (await client.get("/api/v1/organizations")).json()["items"]
    root = next(o for o in orgs if o.get("isRoot"))
    return str(root["id"])


@pytest.mark.asyncio
async def test_strict_auth_rejects_unauthenticated_and_allows_public_routes() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as anon, _new_client(app) as admin, _new_client(app) as tester:
        health = await anon.get("/api/health")
        assert health.status_code == 200

        for path in (
            "/api/v1/users",
            "/api/v1/projects",
            "/api/v1/chat/sessions",
            "/api/ui/composition",
            "/api/v1/auth/me",
        ):
            r = await anon.get(path)
            assert r.status_code == 401, f"{path}: {r.status_code} {r.text}"
            assert r.json()["code"] == "unauthenticated"

        bad_cookie = await anon.get(
            "/api/v1/auth/me",
            headers={"Cookie": "wharttest_session=invalid-sid"},
        )
        assert bad_cookie.status_code == 401
        set_cookie = bad_cookie.headers.get("set-cookie", "")
        assert "wharttest_session=" in set_cookie and "Max-Age=0" in set_cookie

        await _login(admin, "admin@admin.com", "123456")
        root_name = await _root_org_name(admin)
        admin_me = (await admin.get("/api/v1/auth/me")).json()
        created = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "strict-tester@example.com",
                "displayName": "Strict Tester",
                "role": "tester",
                "orgName": root_name,
                "initialPassword": "TesterPass#2026",
            },
        )
        assert created.status_code == 200, created.text

        await _login(tester, "strict-tester@example.com", "TesterPass#2026")

        role_switch = await tester.post("/api/role", json={"role": "admin"})
        assert role_switch.status_code == 403
        assert role_switch.json()["code"] == "permission_denied"

        other_qc = await tester.put(
            "/api/v1/ai/quickchat-config",
            json={"userId": admin_me["userId"], "mode": "floating"},
        )
        assert other_qc.status_code == 403
        assert other_qc.json()["code"] == "permission_denied"

        own_qc = await tester.put("/api/v1/ai/quickchat-config", json={"mode": "floating"})
        assert own_qc.status_code == 200


@pytest.mark.asyncio
async def test_role_and_profile_routes_require_plugin_manage_not_edit() -> None:
    """WHTEST-1201 回归：/api/role 与 /api/profile 是表外路由，沿用原点 plugin.manage。

    只授 plugin.view + plugin.edit 的角色不得切换全局运行时回退身份或方案包（会触发整仓重载）；
    管理员不受影响。
    """
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as editor:
        await _login(admin, "admin@admin.com", "123456")
        root_name = await _root_org_name(admin)

        custom_role_res = await admin.post(
            "/api/v1/roles",
            json={
                "name": "Plugin Editor",
                "code": "plugin_editor_only",
                "dataScope": "本项目",
                "permissions": ["plugin.view", "plugin.edit"],
                "assignable": True,
            },
        )
        assert custom_role_res.status_code == 200, custom_role_res.text
        # 只授按钮级两点，不得借旧别名换算出 plugin.manage。
        assert set(custom_role_res.json()["permissions"]) == {"plugin.view", "plugin.edit"}

        invited = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "plugin-editor@example.com",
                "displayName": "Plugin Editor",
                "role": "plugin_editor_only",
                "orgName": root_name,
                "initialPassword": "EditorPass#2026",
            },
        )
        assert invited.status_code == 200, invited.text
        await _login(editor, "plugin-editor@example.com", "EditorPass#2026")

        # 反例：按钮编辑级不得切换运行时角色 / 方案包。
        role_switch = await editor.post("/api/role", json={"role": "admin"})
        assert role_switch.status_code == 403
        assert role_switch.json()["code"] == "permission_denied"

        profile_switch = await editor.post("/api/profile", json={"name": "pack-default"})
        assert profile_switch.status_code == 403
        assert profile_switch.json()["code"] == "permission_denied"

        # 正例：管理员仍可切换（正例放在反例之后，确保被拒请求未污染运行时状态）。
        admin_role_switch = await admin.post("/api/role", json={"role": "admin"})
        assert admin_role_switch.status_code == 200
        admin_profile_switch = await admin.post("/api/profile", json={"name": "pack-default"})
        assert admin_profile_switch.status_code == 200


@pytest.mark.asyncio
async def test_concurrent_cookie_isolation_and_live_status_updates() -> None:
    app = create_app(require_auth=True)
    await app.state.runtime.start()
    try:
        async with _new_client(app) as admin, _new_client(app) as user_client:
            await _login(admin, "admin@admin.com", "123456")
            root_name = await _root_org_name(admin)
            root_id = await _root_org_id(admin)

            sub_org_res = await admin.post(
                "/api/v1/organizations",
                json={"name": "Live Status SubOrg", "parentId": root_id, "leader": "Admin"},
            )
            assert sub_org_res.status_code == 200, sub_org_res.text
            sub_org = sub_org_res.json()

            invite = await admin.post(
                "/api/v1/users/invite",
                json={
                    "email": "concurrent-alice@example.com",
                    "displayName": "Alice Concurrent",
                    "role": "tester",
                    "orgName": root_name,
                    "initialPassword": "AlicePass#2026",
                },
            )
            assert invite.status_code == 200, invite.text
            alice_id = invite.json()["id"]

            await _login(user_client, "concurrent-alice@example.com", "AlicePass#2026")

            # Interleaved /auth/me and /ui/composition calls must stay strictly isolated per cookie.
            a_me = (await admin.get("/api/v1/auth/me")).json()
            u_me = (await user_client.get("/api/v1/auth/me")).json()
            assert a_me["email"] == "admin@admin.com" and a_me["role"] == "admin"
            assert u_me["email"] == "concurrent-alice@example.com" and u_me["role"] == "tester"

            a_comp_res = await admin.get("/api/ui/composition")
            assert a_comp_res.status_code == 200, a_comp_res.text
            assert "no-cache" in a_comp_res.headers.get("cache-control", "")
            a_comp = a_comp_res.json()
            u_comp_res = await user_client.get("/api/ui/composition")
            assert u_comp_res.status_code == 200, u_comp_res.text
            u_etag_before = u_comp_res.headers["etag"]
            u_comp = u_comp_res.json()
            assert {"user.manage", "org.manage", "role.manage", "plugin.manage"}.issubset(
                a_comp["uiCapabilities"]
            )
            for forbidden_cap in ("user.manage", "org.manage", "role.manage", "plugin.manage", "project.write"):
                assert forbidden_cap not in u_comp["uiCapabilities"]

            # Verify audit log captures the actual caller identity as actor.
            qc = await user_client.put("/api/v1/ai/quickchat-config", json={"mode": "topbar"})
            assert qc.status_code == 200, qc.text
            audit_items = (await admin.get("/api/v1/audit?pageSize=50")).json()["items"]
            assert any(
                item["actor"] == alice_id and item["action"] == "PUT /api/v1/ai/quickchat-config"
                for item in audit_items
            )

            # Live role update changes ETag (including uiCapabilities) so If-None-Match does not return stale 304.
            promoted = await admin.put(f"/api/v1/users/{alice_id}", json={"role": "lead"})
            assert promoted.status_code == 200, promoted.text
            u_me_after = (await user_client.get("/api/v1/auth/me")).json()
            u_comp_after_res = await user_client.get(
                "/api/ui/composition",
                headers={"If-None-Match": u_etag_before},
            )
            assert u_comp_after_res.status_code == 200, u_comp_after_res.text
            assert u_comp_after_res.headers["etag"] != u_etag_before
            u_comp_after = u_comp_after_res.json()
            assert u_me_after["role"] == "lead"
            assert {"project.write", "project.member.manage"}.issubset(u_comp_after["uiCapabilities"])
            for gov_cap in ("user.manage", "org.manage", "role.manage"):
                assert gov_cap not in u_comp_after["uiCapabilities"]

            # Disabling the user invalidates existing cookie and blocks fresh login.
            disabled = await admin.put(f"/api/v1/users/{alice_id}", json={"status": "disabled"})
            assert disabled.status_code == 200, disabled.text
            assert (await user_client.get("/api/v1/auth/me")).status_code == 401
            relogin_disabled = await user_client.post(
                "/api/v1/auth/login",
                json={"email": "concurrent-alice@example.com", "password": "AlicePass#2026"},
            )
            assert relogin_disabled.status_code == 403

            # Re-enable, move to sub-org, re-login, then disable sub-org -> both existing session & login fail.
            reenabled = await admin.put(
                f"/api/v1/users/{alice_id}",
                json={"status": "active", "orgName": "Live Status SubOrg"},
            )
            assert reenabled.status_code == 200, reenabled.text
            await _login(user_client, "concurrent-alice@example.com", "AlicePass#2026")

            org_disable = await admin.put(
                f"/api/v1/organizations/{sub_org['id']}",
                json={"status": "停用"},
            )
            assert org_disable.status_code == 200, org_disable.text
            existing_after_org_disable = await user_client.get("/api/v1/projects")
            assert existing_after_org_disable.status_code == 401
            assert existing_after_org_disable.json()["code"] == "session_invalid"

            login_after_org_disable = await user_client.post(
                "/api/v1/auth/login",
                json={"email": "concurrent-alice@example.com", "password": "AlicePass#2026"},
            )
            assert login_after_org_disable.status_code == 403
            assert login_after_org_disable.json()["code"] == "org_disabled"
    finally:
        await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_bearer_api_key_auth_and_scope_enforcement() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as bearer_client:
        await _login(admin, "admin@admin.com", "123456")
        key_res = await admin.post(
            "/api/v1/api-keys",
            json={"name": "ci-readonly", "scopes": ["project.view"]},
        )
        assert key_res.status_code == 200, key_res.text
        key_data = key_res.json()
        raw_token = key_data["rawToken"]
        key_id = key_data["record"]["id"]
        headers = {"Authorization": f"Bearer {raw_token}"}

        list_res = await bearer_client.get("/api/v1/projects", headers=headers)
        assert list_res.status_code == 200

        write_res = await bearer_client.post(
            "/api/v1/projects",
            headers=headers,
            json={"name": "Blocked Project", "key": "blocked-proj"},
        )
        assert write_res.status_code == 403
        assert write_res.json()["code"] == "permission_denied"

        revoke_res = await admin.delete(f"/api/v1/api-keys/{key_id}")
        assert revoke_res.status_code == 200

        after_revoke = await bearer_client.get("/api/v1/projects", headers=headers)
        assert after_revoke.status_code == 401


@pytest.mark.asyncio
async def test_role_code_resolution_persistence_and_delete_guard() -> None:
    app = create_app(require_auth=True)
    catalog_before = set(ROLES_CATALOG.keys())
    async with _new_client(app) as admin:
        await _login(admin, "admin@admin.com", "123456")
        root_name = await _root_org_name(admin)

        # Inviting with role.code ("qa_engineer") resolves cleanly to role id ("tester").
        bob_res = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "bob-role@example.com",
                "displayName": "Bob Role",
                "role": "qa_engineer",
                "orgName": root_name,
                "initialPassword": "BobPass#2026",
            },
        )
        assert bob_res.status_code == 200, bob_res.text
        bob_id = bob_res.json()["id"]
        assert bob_res.json()["role"] == "tester"

        # Custom role creation does not pollute global ROLES_CATALOG.
        custom_role_res = await admin.post(
            "/api/v1/roles",
            json={
                "name": "Custom Reviewer",
                "code": "custom_reviewer",
                "dataScope": "本项目",
                "permissions": ["project.view", "project.write"],
                "assignable": True,
            },
        )
        assert custom_role_res.status_code == 200, custom_role_res.text
        assert set(ROLES_CATALOG.keys()) == catalog_before

        bind_res = await admin.put(f"/api/v1/users/{bob_id}", json={"role": "custom_reviewer"})
        assert bind_res.status_code == 200, bind_res.text
        assert bind_res.json()["role"] == "custom_reviewer"

        # Deleting a role currently bound to a user fails with 409 role_in_use.
        delete_in_use = await admin.delete("/api/v1/roles/custom_reviewer")
        assert delete_in_use.status_code == 409
        assert delete_in_use.json()["code"] == "role_in_use"

        # Snapshot serialization round-trip preserves custom role & its permissions.
        rt = app.state.runtime
        snapshot_bytes = pickle.dumps(
            {k: v for k, v in vars(rt.core.identity).items() if k != "_container"}
        )
        rt2 = PlatformRuntime()
        for k, v in pickle.loads(snapshot_bytes).items():
            setattr(rt2.core.identity, k, v)
        # 保存即回写：提交的 project.write 已换算成它的全部操作级点（CONTRACTS-v1 C4.3），快照往返不丢。
        assert rt2.core.identity._role_permissions_for("custom_reviewer") == {
            "project.view",
            "project.version.view",
            *LEGACY_EXPANSION["project.write"],
        }
        assert set(ROLES_CATALOG.keys()) == catalog_before

        # Unassign and delete succeeds.
        unbind_res = await admin.put(f"/api/v1/users/{bob_id}", json={"role": "tester"})
        assert unbind_res.status_code == 200
        del_role_res = await admin.delete("/api/v1/roles/custom_reviewer")
        assert del_role_res.status_code == 200
        assert del_role_res.json()["deletedRoleId"] == "custom_reviewer"


@pytest.mark.asyncio
async def test_password_lifecycle_and_delete_guards() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as lead_client, _new_client(app) as carol_client:
        await _login(admin, "admin@admin.com", "123456")
        admin_me = (await admin.get("/api/v1/auth/me")).json()
        admin_id = admin_me["userId"]
        orgs_payload = (await admin.get("/api/v1/organizations")).json()
        root_org = next(o for o in orgs_payload["items"] if o.get("isRoot"))
        root_name = root_org["name"]
        root_id = root_org["id"]

        # Invite without initialPassword generates one-time temporaryPassword usable for login.
        carol_invite = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "carol-pwd@example.com",
                "displayName": "Carol Password",
                "role": "tester",
                "orgName": root_name,
            },
        )
        assert carol_invite.status_code == 200, carol_invite.text
        carol_data = carol_invite.json()
        carol_id = carol_data["id"]
        temp_pwd = carol_data.get("temporaryPassword") or ""
        assert len(temp_pwd) >= 8

        await _login(carol_client, "carol-pwd@example.com", temp_pwd)

        # Self-change password checks wrong old password & weak new password before updating.
        wrong_old = await carol_client.post(
            "/api/v1/auth/change-password",
            json={"currentPassword": "wrong-password", "newPassword": "ValidNew#2026"},
        )
        assert wrong_old.status_code == 401
        assert wrong_old.json()["code"] == "invalid_credentials"

        weak_new = await carol_client.post(
            "/api/v1/auth/change-password",
            json={"currentPassword": temp_pwd, "newPassword": "short"},
        )
        assert weak_new.status_code == 400
        assert weak_new.json()["code"] == "weak_password"

        changed = await carol_client.post(
            "/api/v1/auth/change-password",
            json={"currentPassword": temp_pwd, "newPassword": "CarolStrong#2026"},
        )
        assert changed.status_code == 200

        async with _new_client(app) as check_login:
            old_fail = await check_login.post(
                "/api/v1/auth/login",
                json={"email": "carol-pwd@example.com", "password": temp_pwd},
            )
            assert old_fail.status_code == 401
            await _login(check_login, "carol-pwd@example.com", "CarolStrong#2026")

        # Admin password reset returns new temporary password and invalidates old password.
        reset_res = await admin.post(f"/api/v1/users/{carol_id}/reset-password", json={})
        assert reset_res.status_code == 200, reset_res.text
        reset_temp = reset_res.json().get("temporaryPassword") or ""
        assert len(reset_temp) >= 8 and reset_temp != "CarolStrong#2026"

        async with _new_client(app) as check_reset:
            prev_fail = await check_reset.post(
                "/api/v1/auth/login",
                json={"email": "carol-pwd@example.com", "password": "CarolStrong#2026"},
            )
            assert prev_fail.status_code == 401
            await _login(check_reset, "carol-pwd@example.com", reset_temp)

        # Remove any extra seeded admin so admin_id is genuinely the sole active admin.
        existing_users = (await admin.get("/api/v1/users?pageSize=200")).json()["items"]
        for u in existing_users:
            if u["id"] != admin_id and u["role"] == "admin":
                del_extra = await admin.delete(f"/api/v1/users/{u['id']}")
                assert del_extra.status_code == 200, del_extra.text

        # Self delete, self disable, and sole-admin demotion protections.
        del_self = await admin.delete(f"/api/v1/users/{admin_id}")
        assert del_self.status_code == 400
        assert del_self.json()["code"] == "cannot_delete_self"

        disable_self = await admin.put(f"/api/v1/users/{admin_id}", json={"status": "disabled"})
        assert disable_self.status_code == 400
        assert disable_self.json()["code"] == "cannot_disable_self"

        demote_last_admin = await admin.put(f"/api/v1/users/{admin_id}", json={"role": "lead"})
        assert demote_last_admin.status_code == 400
        assert demote_last_admin.json()["code"] == "last_admin_protected"

        # Project-level lead (project.member.manage only) is blocked from global user/org/role governance.
        lead_res = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "lead-guard@example.com",
                "displayName": "Lead Guard",
                "role": "lead",
                "orgName": root_name,
                "initialPassword": "LeadPass#2026",
            },
        )
        assert lead_res.status_code == 200
        await _login(lead_client, "lead-guard@example.com", "LeadPass#2026")

        for method, url, payload in (
            (
                "POST",
                "/api/v1/users/invite",
                {"email": "blocked@example.com", "role": "tester", "orgName": root_name},
            ),
            ("GET", "/api/v1/users/export", None),
            (
                "POST",
                "/api/v1/organizations",
                {"name": "Blocked Org", "parentId": root_id, "leader": "Lead"},
            ),
            ("GET", "/api/v1/organizations/export", None),
            ("POST", "/api/v1/roles", {"name": "Blocked Role", "code": "blocked_role"}),
        ):
            r = await lead_client.request(method, url, json=payload)
            assert r.status_code == 403, f"{method} {url}: {r.status_code} {r.text}"
            assert r.json()["code"] == "permission_denied"

        # Delegated governance role (user.manage/org.manage/role.manage without "*"): 统一口径（WHTEST-1243，
        # 产品裁决「只要权限树里面勾选了这个权限，他就有这个权限」）——对成员账号的维护只认对应的 user.*
        # 点，与目标是不是管理员无关；与权限无关的安全不变量（最后一名管理员 / 防自我提权）照常，
        # 含 "*" 的角色定义仍只认 role.create 自身的闸门。
        # 权限子集校验下，委派者只能转授自身已持有的权限，因此"委派上限"里显式带上测试工程师角色的
        # 业务权限点（project.write/approval.view/case.write），onboarding 能力保持不变。
        ops_role_res = await admin.post(
            "/api/v1/roles",
            json={
                "name": "Delegated Governance",
                "code": "ops_user_admin",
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
        assert ops_role_res.status_code == 200, ops_role_res.text
        ops_user_res = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "ops-admin@example.com",
                "displayName": "Ops Governance",
                "role": "ops_user_admin",
                "orgName": root_name,
                "initialPassword": "OpsPass#2026",
            },
        )
        assert ops_user_res.status_code == 200, ops_user_res.text
        ops_id = ops_user_res.json()["id"]

        async with _new_client(app) as ops_client:
            await _login(ops_client, "ops-admin@example.com", "OpsPass#2026")

            delegated_invite = await ops_client.post(
                "/api/v1/users/invite",
                json={
                    "email": "delegated-tester@example.com",
                    "displayName": "Delegated Tester",
                    "role": "tester",
                    "orgName": root_name,
                    "initialPassword": "TesterPass#2026",
                },
            )
            assert delegated_invite.status_code == 200, delegated_invite.text

            # 持 user.edit / user.delete 即可重置、删除管理员账号。原断言是 403 permission_denied
            # （锁定 WHTEST-1232 的收紧口径），按产品裁决（WHTEST-1243）改为放行。
            second_admin_res = await admin.post(
                "/api/v1/users/invite",
                json={
                    "email": "ops-admin-target@example.com",
                    "displayName": "Second Admin",
                    "role": "admin",
                    "initialPassword": "Admin2Pass#2026",
                },
            )
            assert second_admin_res.status_code == 200, second_admin_res.text
            second_admin_id = second_admin_res.json()["id"]

            reset_admin = await ops_client.post(
                f"/api/v1/users/{second_admin_id}/reset-password", json={}
            )
            assert reset_admin.status_code == 200, reset_admin.text

            delete_admin = await ops_client.delete(f"/api/v1/users/{second_admin_id}")
            assert delete_admin.status_code == 200, delete_admin.text

            # 最后一名可用的启用管理员受保护：删掉上面的账号后 admin_id 又是唯一的管理员，
            # 删除被拒——这条不变量与操作者是谁无关。
            delete_last_admin = await ops_client.delete(f"/api/v1/users/{admin_id}")
            assert (delete_last_admin.status_code, delete_last_admin.json()["code"]) == (
                400,
                "last_admin_protected",
            )

            # 给「自己」改绑到管理员 → 仍拦（防自我提权，与目标账号无关的安全不变量）。
            promote_self = await ops_client.put(f"/api/v1/users/{ops_id}", json={"role": "admin"})
            assert (promote_self.status_code, promote_self.json()["code"]) == (
                403,
                "insufficient_privilege",
            )

            esc_wildcard_role = await ops_client.post(
                "/api/v1/roles",
                json={"name": "Fake Admin", "code": "fake_admin", "permissions": ["*"]},
            )
            assert esc_wildcard_role.status_code == 403
            assert esc_wildcard_role.json()["code"] == "permission_denied"

        # Root org immutability & non-empty sub-org delete guard.
        disable_root = await admin.put(
            f"/api/v1/organizations/{root_org['id']}",
            json={"status": "停用"},
        )
        assert disable_root.status_code == 400
        assert disable_root.json()["code"] == "root_org_immutable"

        del_root = await admin.delete(f"/api/v1/organizations/{root_org['id']}")
        assert del_root.status_code == 400
        assert del_root.json()["code"] == "root_org_immutable"

        parent_org = (
            await admin.post(
                "/api/v1/organizations",
                json={"name": "Guard Parent Org", "parentId": root_id, "leader": "Admin"},
            )
        ).json()
        child_org = (
            await admin.post(
                "/api/v1/organizations",
                json={
                    "name": "Guard Child Org",
                    "parentId": parent_org["id"],
                    "leader": "Admin",
                },
            )
        ).json()
        move_carol = await admin.put(
            f"/api/v1/users/{carol_id}",
            json={"orgName": "Guard Child Org"},
        )
        assert move_carol.status_code == 200

        # Cannot delete org with child org or with members.
        assert (await admin.delete(f"/api/v1/organizations/{parent_org['id']}")).status_code == 409
        del_with_member = await admin.delete(f"/api/v1/organizations/{child_org['id']}")
        assert del_with_member.status_code == 409
        assert del_with_member.json()["code"] == "org_not_empty"

        # Deleting carol empties Guard Child Org -> delete child_org then parent_org succeeds.
        del_carol = await admin.delete(f"/api/v1/users/{carol_id}")
        assert del_carol.status_code == 200
        assert del_carol.json()["deletedUserId"] == carol_id

        del_child = await admin.delete(f"/api/v1/organizations/{child_org['id']}")
        assert del_child.status_code == 200
        del_parent = await admin.delete(f"/api/v1/organizations/{parent_org['id']}")
        assert del_parent.status_code == 200

        # Verify rootSummary.memberCount stays synced with real user summary count.
        users_summary = (await admin.get("/api/v1/users")).json()["summary"]
        orgs_after = (await admin.get("/api/v1/organizations")).json()
        assert orgs_after["rootSummary"]["memberCount"] == users_summary["totalMembers"]


@pytest.mark.asyncio
async def test_project_visibility_and_chat_session_isolation() -> None:
    app = create_app(require_auth=True)
    async with (
        _new_client(app) as admin,
        _new_client(app) as maker_a,
        _new_client(app) as maker_child_a,
        _new_client(app) as maker_b,
        _new_client(app) as lead_a,
    ):
        await _login(admin, "admin@admin.com", "123456")
        root_id = await _root_org_id(admin)
        scope_orgs: dict[str, str] = {}
        for name, parent_key in (
            ("Scope Org A", "@root"),
            ("Scope Child A", "Scope Org A"),
            ("Scope Org B", "@root"),
        ):
            parent_id = root_id if parent_key == "@root" else scope_orgs[parent_key]
            r = await admin.post(
                "/api/v1/organizations",
                json={"name": name, "parentId": parent_id, "leader": "Admin"},
            )
            assert r.status_code == 200, r.text
            scope_orgs[name] = r.json()["id"]

        role_res = await admin.post(
            "/api/v1/roles",
            json={
                "name": "Project Maker",
                "code": "project_maker",
                "dataScope": "本项目",
                "permissions": ["project.view", "project.write"],
                "assignable": True,
            },
        )
        assert role_res.status_code == 200, role_res.text

        for email, name, role, org in (
            ("maker-a@example.com", "Maker A", "project_maker", "Scope Org A"),
            ("maker-child-a@example.com", "Maker Child A", "project_maker", "Scope Child A"),
            ("maker-b@example.com", "Maker B", "project_maker", "Scope Org B"),
            ("lead-a@example.com", "Lead A", "lead", "Scope Org A"),
        ):
            r = await admin.post(
                "/api/v1/users/invite",
                json={
                    "email": email,
                    "displayName": name,
                    "role": role,
                    "orgName": org,
                    "initialPassword": "ScopePass#2026",
                },
            )
            assert r.status_code == 200, r.text

        await _login(maker_a, "maker-a@example.com", "ScopePass#2026")
        await _login(maker_child_a, "maker-child-a@example.com", "ScopePass#2026")
        await _login(maker_b, "maker-b@example.com", "ScopePass#2026")
        await _login(lead_a, "lead-a@example.com", "ScopePass#2026")

        assert (await maker_a.post("/api/v1/projects", json={"name": "Scope Proj A", "key": "scope-proj-a"})).status_code == 200
        assert (
            await maker_child_a.post(
                "/api/v1/projects",
                json={"name": "Scope Proj Child A", "key": "scope-proj-child-a"},
            )
        ).status_code == 200
        assert (await maker_b.post("/api/v1/projects", json={"name": "Scope Proj B", "key": "scope-proj-b"})).status_code == 200

        # 统一可见性规则：只看得见自己创建或作为成员/所有者参与的项目（dataScope 不再生效）。
        a_ids = {p["id"] for p in (await maker_a.get("/api/v1/projects")).json()["items"]}
        assert a_ids == {"scope-proj-a"}
        assert (await maker_a.get("/api/v1/projects/scope-proj-b")).status_code == 404
        child_ids = {p["id"] for p in (await maker_child_a.get("/api/v1/projects")).json()["items"]}
        assert child_ids == {"scope-proj-child-a"}

        # lead 角色的旧 dataScope「本组织及下属项目」不再放大可见范围：未参与即不可见。
        lead_ids = {p["id"] for p in (await lead_a.get("/api/v1/projects")).json()["items"]}
        assert lead_ids == set()
        assert (await lead_a.get("/api/v1/projects/scope-proj-a")).status_code == 404

        # 把 Maker B 加为 scope-proj-a 成员后，B 即可见（沿用 owner/member 名字比对口径）。
        add_member = await admin.post(
            "/api/v1/projects/scope-proj-a/members",
            json={"name": "Maker B", "systemRole": "测试工程师"},
        )
        assert add_member.status_code == 200, add_member.text
        b_ids_after = {p["id"] for p in (await maker_b.get("/api/v1/projects")).json()["items"]}
        assert b_ids_after == {"scope-proj-a", "scope-proj-b"}
        assert (await maker_b.get("/api/v1/projects/scope-proj-a")).status_code == 200

        # 管理员（权限集含 *）仍可见全部项目，用于平台治理。
        admin_ids = {p["id"] for p in (await admin.get("/api/v1/projects")).json()["items"]}
        assert {"scope-proj-a", "scope-proj-child-a", "scope-proj-b"}.issubset(admin_ids)

        # 角色 dataScope 设为「全部项目」的非管理员用户，依然只看到自建/参与的项目。
        legacy_scope_role = await admin.post(
            "/api/v1/roles",
            json={
                "name": "Legacy All Projects",
                "code": "legacy_all_projects",
                "dataScope": "全部项目",
                "permissions": ["project.view", "project.write"],
                "assignable": True,
            },
        )
        assert legacy_scope_role.status_code == 200, legacy_scope_role.text
        invite = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "all-scope@example.com",
                "displayName": "All Scope",
                "role": "legacy_all_projects",
                "orgName": "Scope Org A",
                "initialPassword": "ScopePass#2026",
            },
        )
        assert invite.status_code == 200, invite.text
        async with _new_client(app) as all_scope:
            await _login(all_scope, "all-scope@example.com", "ScopePass#2026")
            scoped_ids = {p["id"] for p in (await all_scope.get("/api/v1/projects")).json()["items"]}
            assert scoped_ids == set()
            created = await all_scope.post(
                "/api/v1/projects",
                json={"name": "All Scope Own", "key": "all-scope-own"},
            )
            assert created.status_code == 200, created.text
            own_ids = {p["id"] for p in (await all_scope.get("/api/v1/projects")).json()["items"]}
            assert own_ids == {"all-scope-own"}

        # Chat session isolation: owned sessions are strictly private to owner (even from admin),
        # while legacy unowned sessions fall back to admin only.
        sess = await maker_a.post("/api/v1/chat/sessions", json={"title": "Maker A Private Session"})
        assert sess.status_code == 200, sess.text
        sid = sess.json()["id"]

        maker_a_view = await maker_a.get(f"/api/v1/chat/sessions/{sid}")
        assert maker_a_view.status_code == 200
        assert maker_a_view.json()["id"] == sid

        b_sessions = (await maker_b.get("/api/v1/chat/sessions")).json()["items"]
        assert all(item["id"] != sid for item in b_sessions)
        assert (await maker_b.get(f"/api/v1/chat/sessions/{sid}")).status_code == 404
        assert (await maker_b.delete(f"/api/v1/chat/sessions/{sid}")).status_code == 404
        stream_denied = await maker_b.post(
            f"/api/v1/chat/sessions/{sid}/messages/stream",
            json={"content": "hello"},
        )
        assert stream_denied.status_code == 404

        admin_view_private = await admin.get(f"/api/v1/chat/sessions/{sid}")
        assert admin_view_private.status_code == 404

        unowned_sid = "sess-legacy-unowned"
        app.state.runtime.core.chat._sessions.append(
            {
                "id": unowned_sid,
                "title": "Legacy Unowned Session",
                "group": "今天",
                "messages": [],
                "stats": {"tokenTotal": 0, "tokens": "0.0K"},
            }
        )
        assert (await maker_a.get(f"/api/v1/chat/sessions/{unowned_sid}")).status_code == 404
        admin_view_legacy = await admin.get(f"/api/v1/chat/sessions/{unowned_sid}")
        assert admin_view_legacy.status_code == 200
        assert admin_view_legacy.json()["id"] == unowned_sid


@pytest.mark.asyncio
async def test_postgresql_non_admin_persist_preserves_other_projects(postgres_test_dsn: str) -> None:
    app1 = create_app(database_url=postgres_test_dsn, require_auth=True)
    async with _new_client(app1) as admin, _new_client(app1) as lead_client:
        await _login(admin, "admin@admin.com", "123456")
        root_id = await _root_org_id(admin)

        org_res = await admin.post(
            "/api/v1/organizations",
            json={"name": "PG Isolated Org", "parentId": root_id, "leader": "Admin"},
        )
        assert org_res.status_code == 200, org_res.text

        lead_res = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "pg-lead@example.com",
                "displayName": "PG Lead",
                "role": "lead",
                "orgName": "PG Isolated Org",
                "initialPassword": "PgLeadPass#2026",
            },
        )
        assert lead_res.status_code == 200, lead_res.text

        p1 = await admin.post("/api/v1/projects", json={"name": "PG Admin Project", "key": "pg-admin-proj"})
        assert p1.status_code == 200, p1.text

        # Non-admin creates a project: ForcedAuditMiddleware persist must not wipe admin's project.
        await _login(lead_client, "pg-lead@example.com", "PgLeadPass#2026")
        p2 = await lead_client.post(
            "/api/v1/projects",
            json={"name": "PG NonAdmin Project", "key": "pg-nonadmin-proj"},
        )
        assert p2.status_code == 200, p2.text

    app2 = create_app(database_url=postgres_test_dsn, require_auth=True)
    async with _new_client(app2) as admin2:
        await _login(admin2, "admin@admin.com", "123456")
        restored_ids = {p["id"] for p in (await admin2.get("/api/v1/projects")).json()["items"]}
        assert {"pg-admin-proj", "pg-nonadmin-proj"}.issubset(restored_ids)

    with PostgresWireConnection(postgres_test_dsn) as conn:
        rows = conn.execute("SELECT id FROM core_projects")
    sql_ids = {str(r["id"]) for r in rows}
    assert {"pg-admin-proj", "pg-nonadmin-proj"}.issubset(sql_ids)
