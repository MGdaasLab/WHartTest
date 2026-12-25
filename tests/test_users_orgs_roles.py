from __future__ import annotations

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime

from tests.permission_counts import registry_permission_total


def test_users_and_organizations_management() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        # 1. List users & filter by org / role / presence / keyword
        r_users = client.get("/api/v1/users")
        assert r_users.status_code == 200
        u_data = r_users.json()
        assert u_data["total"] >= 7
        assert u_data["summary"]["adminCount"] >= 2

        r_pay = client.get("/api/v1/users", params={"org": "支付组"})
        assert r_pay.status_code == 200
        assert any(u["displayName"] == "张三" for u in r_pay.json()["items"])

        # 2. Invite a new user & verify duplicate email conflict
        r_invite = client.post(
            "/api/v1/users/invite",
            json={
                "email": "member@example.com",
                "displayName": "测试成员",
                "role": "tester",
                "orgName": "支付组",
            },
        )
        assert r_invite.status_code == 200
        invited = r_invite.json()
        assert invited["displayName"] == "测试成员"
        assert invited["orgId"] == "ORG-PAY"

        r_dup = client.post(
            "/api/v1/users/invite",
            json={"email": "member@example.com", "displayName": "测试成员2", "role": "tester"},
        )
        assert r_dup.status_code == 409

        # 3. Update user role & org, export CSV, sync directory
        r_upd = client.put(
            f"/api/v1/users/{invited['id']}",
            json={"role": "lead", "orgName": "用户中心组", "presence": "离线"},
        )
        assert r_upd.status_code == 200
        assert r_upd.json()["role"] == "lead"
        assert r_upd.json()["orgName"] == "用户中心组"

        # Invite user with no org & clear an existing user's org assignment
        r_unassigned = client.post(
            "/api/v1/users/invite",
            json={"email": "no.org@example.com", "displayName": "无组织成员", "role": "tester"},
        )
        assert r_unassigned.status_code == 200
        assert r_unassigned.json()["orgId"] == ""
        assert r_unassigned.json()["orgName"] == ""

        r_clear_org = client.put(f"/api/v1/users/{invited['id']}", json={"orgName": ""})
        assert r_clear_org.status_code == 200
        assert r_clear_org.json()["orgId"] == ""
        assert r_clear_org.json()["orgName"] == ""

        r_csv = client.get("/api/v1/users/export")
        assert r_csv.status_code == 200
        assert "测试成员,member@example.com" in r_csv.text

        # 4. List organizations (基座默认根组织 + 6 个演示组织 + rootSummary + rules)
        r_orgs = client.get("/api/v1/organizations")
        assert r_orgs.status_code == 200
        o_data = r_orgs.json()
        assert o_data["total"] == 7
        assert o_data["rootSummary"]["code"] == "DEFAULT"
        assert o_data["rootSummary"]["name"] == "默认组织"
        assert sum(1 for o in o_data["items"] if o["isRoot"]) == 1
        assert len(o_data["rules"]) == 3

        # 5. Create new organization & enforce unique code
        r_new_org = client.post(
            "/api/v1/organizations",
            json={
                "name": "商城测试组",
                "code": "ORG-MALL",
                "parentId": "DEFAULT",
                "leader": "李四",
                "description": "负责商城前台与购物车质量",
            },
        )
        assert r_new_org.status_code == 200
        assert r_new_org.json()["code"] == "ORG-MALL"
        assert r_new_org.json()["parentId"] == "DEFAULT"

        r_dup_code = client.post(
            "/api/v1/organizations",
            json={"name": "重复编码组", "code": "ORG-MALL"},
        )
        assert r_dup_code.status_code == 409

        # 6. Update organization, clear parent, create standalone org without parent, export CSV
        r_upd_org = client.put(
            "ORG-MALL" if False else "/api/v1/organizations/ORG-MALL",
            json={"leader": "张三", "status": "停用"},
        )
        assert r_upd_org.status_code == 200
        assert r_upd_org.json()["leader"] == "张三"
        assert r_upd_org.json()["status"] == "停用"
        assert r_upd_org.json()["parentId"] == "DEFAULT"

        r_clear_parent = client.put("/api/v1/organizations/ORG-MALL", json={"parentId": ""})
        assert r_clear_parent.status_code == 200
        assert r_clear_parent.json()["parentId"] is None

        r_standalone_org = client.post(
            "/api/v1/organizations",
            json={"name": "独立测试部", "code": "ORG-IND"},
        )
        assert r_standalone_org.status_code == 200
        assert r_standalone_org.json()["parentId"] is None

        r_org_csv = client.get("/api/v1/organizations/export")
        assert r_org_csv.status_code == 200
        assert "ORG-MALL,商城测试组" in r_org_csv.text


def test_invite_user_invalid_email_prompt() -> None:
    """WHTEST-743：新建用户邮箱校验提示为「请输入有效的邮箱地址」，不再限定企业邮箱。"""
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        for bad_email in ("", "   ", "not-an-email"):
            r_bad = client.post(
                "/api/v1/users/invite",
                json={"email": bad_email, "displayName": "无效邮箱", "role": "tester"},
            )
            assert r_bad.status_code == 400, r_bad.text
            body = r_bad.json()
            assert body["code"] == "invalid_email"
            assert body["message"] == "请输入有效的邮箱地址"


def test_create_organization_leader_has_no_default() -> None:
    """WHTEST-741：新建组织不填负责人时不得回填默认值（当前用户 / 段先生）。"""
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        # 不传 leader：负责人为空，不回落到当前登录用户名
        r_omitted = client.post(
            "/api/v1/organizations", json={"name": "无负责人组", "code": "ORG-NOLEAD"}
        )
        assert r_omitted.status_code == 200
        assert r_omitted.json()["leader"] == ""

        # 显式传纯空白：同样保持为空
        r_blank = client.post(
            "/api/v1/organizations",
            json={"name": "空白负责人组", "code": "ORG-BLANK", "leader": "   "},
        )
        assert r_blank.status_code == 200
        assert r_blank.json()["leader"] == ""

        # 显式填写的负责人原样保留
        r_named = client.post(
            "/api/v1/organizations",
            json={"name": "有负责人组", "code": "ORG-NAMED", "leader": "李四"},
        )
        assert r_named.status_code == 200
        assert r_named.json()["leader"] == "李四"

        # 列表口径与创建响应一致：空负责人在列表里也是空串
        r_list = client.get("/api/v1/organizations", params={"keyword": "ORG-NOLEAD"})
        assert r_list.status_code == 200
        items = r_list.json()["items"]
        assert len(items) == 1
        assert items[0]["leader"] == ""


def test_roles_permission_matrix_and_data_scope() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        # 1. List system built-in roles (production only preserves admin; demo seeds provide custom fixture roles)
        r_roles = client.get("/api/v1/roles", params={"role_type": "内置"})
        assert r_roles.status_code == 200
        assert r_roles.json()["total"] == 1
        assert [r["id"] for r in r_roles.json()["items"]] == ["admin"]

        # 2. Create custom role with active platform permissions & data/approval scopes
        r_create = client.post(
            "/api/v1/roles",
            json={
                "name": "商城审批专员",
                "code": "ROLE-MALL-QA",
                "dataScope": "本项目",
                "approvalScope": ["ai.tool.high_risk"],
                "permissions": ["project.view", "approval.view", "case.write"],
                "moduleTags": ["项目管理", "审批中心", "对话采纳"],
                "assignable": True,
                "description": "商城专项对话采纳与审批查看角色",
            },
        )
        assert r_create.status_code == 200
        custom_role = r_create.json()
        role_id = custom_role["id"]
        assert custom_role["roleType"] == "自定义"
        assert custom_role["dataScope"] == "本项目"

        # 3. Check permission matrix exposes exactly the active platform permissions (no deprecated ghosts)
        r_matrix = client.get("/api/v1/permissions/matrix")
        assert r_matrix.status_code == 200
        matrix = r_matrix.json()
        assert matrix["totalPermissions"] == len(matrix["permissions"]) == registry_permission_total()
        matrix_points = {p["point"] for p in matrix["permissions"]}
        assert {"user.manage", "org.manage", "role.manage"}.issubset(matrix_points)
        assert "case.run" not in matrix_points
        assert "requirement.view" not in matrix_points
        approval_row = next(p for p in matrix["permissions"] if p["point"] == "approval.view")
        assert approval_row["grants"][role_id] is True
        plugin_mgr_row = next(p for p in matrix["permissions"] if p["point"] == "plugin.manage")
        assert plugin_mgr_row["grants"][role_id] is False

        # 4. assignable 已废弃：更新请求中的值被忽略，角色仍可分配给用户
        r_upd_role = client.put(f"/api/v1/roles/{role_id}", json={"assignable": False})
        assert r_upd_role.status_code == 200
        assert r_upd_role.json()["assignable"] is True
        r_assign = client.put("/api/v1/users/u-tester", json={"role": role_id})
        assert r_assign.status_code == 200, r_assign.text
        assert r_assign.json()["role"] == role_id
        # 解除绑定后角色才能删除
        r_unbind = client.put("/api/v1/users/u-tester", json={"role": "tester"})
        assert r_unbind.status_code == 200, r_unbind.text

        # 5. Built-in roles cannot be deleted; custom roles can be deleted
        r_del_builtin = client.delete("/api/v1/roles/admin")
        assert r_del_builtin.status_code == 400
        assert r_del_builtin.json()["code"] == "builtin_role_immutable"

        r_del_custom = client.delete(f"/api/v1/roles/{role_id}")
        assert r_del_custom.status_code == 200
        assert r_del_custom.json()["deletedRoleId"] == role_id

        # 6. Check role bindings list
        r_bindings = client.get("/api/v1/role-bindings")
        assert r_bindings.status_code == 200
        assert r_bindings.json()["total"] >= 7
