"""WHTEST-756 回归：用户改显示名后，项目侧姓名同步。

项目成员行（ProjectMember.name）与 Project.owner 存的是姓名快照。
用户在用户管理里改名（PUT /api/v1/users/{id}）后：
1. 该项目成员列表里对应行的姓名同步为新名字；
2. 项目详情 / 项目列表的 owner 同步为新名字（负责人是改名成员时）；
3. 非负责人的普通成员行同样同步；
4. 没有成员名单、负责人是创建人的项目，owner 也同步；
5. 没有绑定账号的遗留成员行（user_id 为空）不受改名影响。
"""

from __future__ import annotations

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime


def _invite_user(client: AsgiTestClient, display_name: str, email: str) -> dict[str, object]:
    resp = client.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": display_name,
            "role": "admin",
            "initialPassword": "RenameSync#2026",
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _create_project(client: AsgiTestClient, key: str, members: list[dict[str, object]]) -> dict[str, object]:
    resp = client.post(
        "/api/v1/projects",
        json={"name": f"改名同步 {key}", "key": key, "members": members},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_rename_owner_syncs_project_owner_and_member_rows() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        owner = _invite_user(client, "旧负责人", "rename-owner@example.com")
        member = _invite_user(client, "旧成员", "rename-member@example.com")
        _create_project(
            client,
            "rename-sync",
            [
                {"name": "旧负责人", "userId": owner["id"], "systemRole": "管理员", "owner": True},
                {"name": "旧成员", "userId": member["id"], "systemRole": "成员", "owner": False},
            ],
        )
        assert client.get("/api/v1/projects/rename-sync").json()["owner"] == "旧负责人"

        resp = client.put(
            f"/api/v1/users/{owner['id']}",
            json={"displayName": "新负责人"},
        )
        assert resp.status_code == 200, resp.text

        detail = client.get("/api/v1/projects/rename-sync").json()
        assert detail["owner"] == "新负责人", detail
        listed = next(
            p
            for p in client.get("/api/v1/projects").json()["items"]
            if p["id"] == "rename-sync"
        )
        assert listed["owner"] == "新负责人", listed

        members = client.get("/api/v1/projects/rename-sync/members").json()
        names = {m["name"] for m in members["items"]}
        assert "新负责人" in names and "旧负责人" not in names, members
        # 普通成员行不受影响
        assert "旧成员" in names, members


def test_rename_plain_member_syncs_member_row_only() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        owner = _invite_user(client, "负责人甲", "rename-pm-owner@example.com")
        member = _invite_user(client, "成员乙", "rename-pm-member@example.com")
        _create_project(
            client,
            "rename-member",
            [
                {"name": "负责人甲", "userId": owner["id"], "systemRole": "管理员", "owner": True},
                {"name": "成员乙", "userId": member["id"], "systemRole": "成员", "owner": False},
            ],
        )

        resp = client.put(f"/api/v1/users/{member['id']}", json={"displayName": "成员丙"})
        assert resp.status_code == 200, resp.text

        detail = client.get("/api/v1/projects/rename-member").json()
        assert detail["owner"] == "负责人甲", detail
        members = client.get("/api/v1/projects/rename-member/members").json()
        names = {m["name"] for m in members["items"]}
        assert names == {"负责人甲", "成员丙"}, members


def test_rename_creator_syncs_memberless_project_owner() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        # 不带成员名单建项目：负责人是创建人（默认管理员）。
        resp = client.post(
            "/api/v1/projects",
            json={"name": "无名单项目", "key": "rename-no-members"},
        )
        assert resp.status_code == 200, resp.text
        creator_id = str(rt.core.identity.current_user_id)
        old_owner = str(client.get("/api/v1/projects/rename-no-members").json()["owner"])

        resp = client.put(
            f"/api/v1/users/{creator_id}",
            json={"displayName": "改名后的创建人"},
        )
        assert resp.status_code == 200, resp.text

        detail = client.get("/api/v1/projects/rename-no-members").json()
        assert detail["owner"] == "改名后的创建人", (detail, old_owner)


def test_rename_does_not_touch_legacy_name_only_member_rows() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        user = _invite_user(client, "遗留旧名", "rename-legacy@example.com")
        project = _create_project(
            client,
            "rename-legacy",
            [{"name": "遗留旧名", "userId": user["id"], "systemRole": "成员", "owner": True}],
        )
        # 模拟 WHTEST-726 之前的遗留成员行：没有绑定账号、只有姓名。
        rt.core.identity._project_members["rename-legacy"].append(
            rt.core.identity._project_members["rename-legacy"][0].__class__(
                name="遗留旧名2", user_id="", system_role="成员", owner=False
            )
        )

        resp = client.put(f"/api/v1/users/{user['id']}", json={"displayName": "遗留新名"})
        assert resp.status_code == 200, resp.text

        members = client.get("/api/v1/projects/rename-legacy/members").json()
        names = {m["name"] for m in members["items"]}
        # 绑定账号的行同步；无账号的遗留行不按姓名对号入座，保持原样。
        assert "遗留新名" in names and "遗留旧名2" in names, members
        assert project["id"] == "rename-legacy"