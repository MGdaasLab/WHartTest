"""项目成员替换守卫回归（切片 D）。

覆盖 replace_project_members（PUT /api/v1/projects/{id}/members）的三个约束：
1. 空成员列表被拒绝（400 project_members_required），且不落库、不改 members_count / owner；
2. 非空但无人 owner 的列表自动把第一位成员提升为唯一 owner，并同步项目详情 owner；
3. 正常带 owner 的替换保持现状（owner 取该成员姓名，其余 owner 标记被清掉）。
"""

from __future__ import annotations

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime


def _create_project(client: AsgiTestClient, key: str, members: list[dict[str, object]]) -> dict[str, object]:
    resp = client.post(
        "/api/v1/projects",
        json={"name": f"成员守卫 {key}", "key": key, "members": members},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _invite_user(client: AsgiTestClient, display_name: str, email: str) -> dict[str, object]:
    """邀请一个在用平台用户（WHTEST-726：项目成员必须对得上真实用户，先造人再造项目）。"""
    resp = client.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": display_name,
            "role": "admin",
            "initialPassword": "RbacGuard#2026",
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_replace_members_with_empty_list_is_rejected_and_keeps_state() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        _invite_user(client, "旧负责人", "owner-empty@example.com")
        _invite_user(client, "张成员", "member-empty@example.com")
        project = _create_project(
            client,
            "guard-empty",
            [
                {"name": "旧负责人", "systemRole": "管理员", "owner": True},
                {"name": "张成员", "systemRole": "成员", "owner": False},
            ],
        )
        assert project["owner"] == "旧负责人"
        assert project["membersCount"] == 2
        before_members = client.get("/api/v1/projects/guard-empty/members").json()
        assert before_members["total"] == 2
        assert before_members["ownerCount"] == 1

        rejected = client.put("/api/v1/projects/guard-empty/members", json={"items": []})
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["code"] == "project_members_required"

        # 拒绝请求不得落库：成员、membersCount 与 owner 全部保持原值。
        after_members = client.get("/api/v1/projects/guard-empty/members").json()
        assert after_members == before_members
        detail = client.get("/api/v1/projects/guard-empty").json()
        assert detail["membersCount"] == 2
        assert detail["owner"] == "旧负责人"


def test_replace_members_without_owner_promotes_first_member() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        _invite_user(client, "原负责人", "owner-no-promote@example.com")
        _invite_user(client, "李晓", "lixiao@example.com")
        _invite_user(client, "王强", "wangqiang@example.com")
        project = _create_project(
            client,
            "guard-no-owner",
            [{"name": "原负责人", "systemRole": "管理员", "owner": True}],
        )
        assert project["owner"] == "原负责人"

        replaced = client.put(
            "/api/v1/projects/guard-no-owner/members",
            json={
                "items": [
                    {"name": "李晓", "systemRole": "测试工程师", "owner": False},
                    {"name": "王强", "systemRole": "测试工程师", "owner": False},
                ]
            },
        )
        assert replaced.status_code == 200, replaced.text
        body = replaced.json()
        assert body["total"] == 2
        assert body["ownerCount"] == 1
        owners = [m["name"] for m in body["items"] if m["owner"]]
        assert owners == ["李晓"]

        # 项目详情不再残留旧负责人姓名。
        detail = client.get("/api/v1/projects/guard-no-owner").json()
        assert detail["owner"] == "李晓"
        assert detail["membersCount"] == 2


def test_update_project_with_empty_members_is_rejected_without_partial_update() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        _invite_user(client, "旧负责人", "owner-upd-empty@example.com")
        _invite_user(client, "张成员", "member-upd-empty@example.com")
        _create_project(
            client,
            "guard-update-empty",
            [
                {"name": "旧负责人", "systemRole": "管理员", "owner": True},
                {"name": "张成员", "systemRole": "成员", "owner": False},
            ],
        )
        before_members = client.get("/api/v1/projects/guard-update-empty/members").json()
        before_detail = client.get("/api/v1/projects/guard-update-empty").json()

        # 同一请求里还改了 name：空成员被拒时必须整单不落库，不能留下部分更新。
        rejected = client.put(
            "/api/v1/projects/guard-update-empty",
            json={"name": "被拒绝的新名字", "members": []},
        )
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["code"] == "project_members_required"

        assert client.get("/api/v1/projects/guard-update-empty/members").json() == before_members
        after_detail = client.get("/api/v1/projects/guard-update-empty").json()
        assert after_detail["membersCount"] == before_detail["membersCount"] == 2
        assert after_detail["owner"] == before_detail["owner"] == "旧负责人"
        assert after_detail["name"] == before_detail["name"]


def test_update_project_without_owner_promotes_first_member() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        _invite_user(client, "原负责人", "owner-upd-no-owner@example.com")
        _invite_user(client, "周宁", "zhouning@example.com")
        _invite_user(client, "吴迪", "wudi@example.com")
        _create_project(
            client,
            "guard-update-no-owner",
            [{"name": "原负责人", "systemRole": "管理员", "owner": True}],
        )

        replaced = client.put(
            "/api/v1/projects/guard-update-no-owner",
            json={
                "members": [
                    {"name": "周宁", "systemRole": "测试工程师", "owner": False},
                    {"name": "吴迪", "systemRole": "测试工程师", "owner": False},
                ]
            },
        )
        assert replaced.status_code == 200, replaced.text
        detail = replaced.json()
        assert detail["membersCount"] == 2
        assert detail["owner"] == "周宁"

        members = client.get("/api/v1/projects/guard-update-no-owner/members").json()
        assert members["total"] == 2
        assert members["ownerCount"] == 1
        assert [m["name"] for m in members["items"] if m["owner"]] == ["周宁"]


def test_replace_members_with_owner_keeps_that_owner() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        _invite_user(client, "旧负责人", "owner-with-owner@example.com")
        _invite_user(client, "刘洋", "liuyang@example.com")
        _invite_user(client, "陈晨", "chenchen@example.com")
        _create_project(
            client,
            "guard-with-owner",
            [{"name": "旧负责人", "systemRole": "管理员", "owner": True}],
        )

        replaced = client.put(
            "/api/v1/projects/guard-with-owner/members",
            json={
                "items": [
                    {"name": "刘洋", "systemRole": "管理员", "owner": False},
                    {"name": "陈晨", "systemRole": "测试工程师", "owner": True},
                ]
            },
        )
        assert replaced.status_code == 200, replaced.text
        body = replaced.json()
        assert body["total"] == 2
        assert body["ownerCount"] == 1
        assert [m["name"] for m in body["items"] if m["owner"]] == ["陈晨"]
        assert next(m for m in body["items"] if m["name"] == "刘洋")["owner"] is False

        detail = client.get("/api/v1/projects/guard-with-owner").json()
        assert detail["owner"] == "陈晨"
        assert detail["membersCount"] == 2


def test_remove_last_member_is_rejected_and_preserves_owner() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        _invite_user(client, "原负责人", "owner-remove@example.com")
        _invite_user(client, "张成员", "member-remove@example.com")
        _create_project(
            client,
            "guard-remove-last",
            [
                {"name": "原负责人", "systemRole": "管理员", "owner": True},
                {"name": "张成员", "systemRole": "成员", "owner": False},
            ],
        )

        # Removing owner when 2 members exist succeeds and promotes remaining member
        r_first = client.delete("/api/v1/projects/guard-remove-last/members/原负责人")
        assert r_first.status_code == 200, r_first.text
        first_body = r_first.json()
        assert first_body["total"] == 1
        assert first_body["items"][0]["name"] == "张成员"
        assert first_body["items"][0]["owner"] is True
        detail_mid = client.get("/api/v1/projects/guard-remove-last").json()
        assert detail_mid["membersCount"] == 1
        assert detail_mid["owner"] == "张成员"

        # Deleting a nonexistent member on a 1-member project still returns 404 member_not_found
        r_missing = client.delete("/api/v1/projects/guard-remove-last/members/不存在")
        assert r_missing.status_code == 404
        assert r_missing.json()["code"] == "member_not_found"

        # Deleting the last remaining member is rejected with 400 project_members_required
        r_last = client.delete("/api/v1/projects/guard-remove-last/members/张成员")
        assert r_last.status_code == 400, r_last.text
        assert r_last.json()["code"] == "project_members_required"

        # Project state remains unchanged
        members_after = client.get("/api/v1/projects/guard-remove-last/members").json()
        assert members_after["total"] == 1
        assert members_after["items"][0]["name"] == "张成员"
        assert members_after["items"][0]["owner"] is True
        detail_after = client.get("/api/v1/projects/guard-remove-last").json()
        assert detail_after["membersCount"] == 1
        assert detail_after["owner"] == "张成员"


def test_member_with_unknown_explicit_user_id_is_rejected() -> None:
    """显式传入不存在的 user_id 必须 400：静默采纳会写入悬空成员 id（无提权但审计失真）。"""
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        # 创建项目：members 里带不存在的 userId 直接拒绝，项目不落库。
        rejected_create = client.post(
            "/api/v1/projects",
            json={
                "name": "悬空守卫",
                "key": "guard-dangling",
                "members": [
                    {"name": "负责人", "systemRole": "管理员", "owner": True, "userId": "u-ghost"},
                ],
            },
        )
        assert rejected_create.status_code == 400, rejected_create.text
        assert rejected_create.json()["code"] == "member_user_not_found"
        assert client.get("/api/v1/projects/guard-dangling").status_code == 404

        _invite_user(client, "负责人", "owner-dangling@example.com")
        project = _create_project(
            client,
            "guard-dangling",
            [{"name": "负责人", "systemRole": "管理员", "owner": True}],
        )
        assert project["membersCount"] == 1

        # 单加成员 / 整体替换成员带悬空 userId 均拒绝，且不落任何部分状态。
        rejected_add = client.post(
            "/api/v1/projects/guard-dangling/members",
            json={"name": "张成员", "systemRole": "成员", "userId": "u-ghost"},
        )
        assert rejected_add.status_code == 400, rejected_add.text
        assert rejected_add.json()["code"] == "member_user_not_found"

        rejected_replace = client.put(
            "/api/v1/projects/guard-dangling/members",
            json={
                "items": [
                    {"name": "负责人", "systemRole": "管理员", "owner": True, "userId": "u-ghost"},
                ]
            },
        )
        assert rejected_replace.status_code == 400, rejected_replace.text
        assert rejected_replace.json()["code"] == "member_user_not_found"

        members = client.get("/api/v1/projects/guard-dangling/members").json()
        assert members["total"] == 1
        assert members["items"][0]["name"] == "负责人"

        # 真实存在的 user_id 正常落库（u-admin 为默认管理员）。
        ok_add = client.post(
            "/api/v1/projects/guard-dangling/members",
            json={"name": "管理员本人", "systemRole": "成员", "userId": "u-admin"},
        )
        assert ok_add.status_code == 200, ok_add.text
        members_after = ok_add.json()
        assert members_after["total"] == 2
        assert next(m for m in members_after["items"] if m["name"] == "管理员本人")["userId"] == "u-admin"


def test_member_with_unknown_name_is_rejected_on_all_write_paths() -> None:
    """WHTEST-726：姓名对不上任何在用平台用户时，建 / 改 / 整份替换 / 单加四条写路径一律 400 且不落库。"""
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        _invite_user(client, "吴一", "wuyi@example.com")
        project = _create_project(
            client,
            "whtest726",
            [{"name": "吴一", "systemRole": "管理员", "owner": True}],
        )
        assert project["membersCount"] == 1
        before_members = client.get("/api/v1/projects/whtest726/members").json()

        ghost = "查无此人"

        rejected_create = client.post(
            "/api/v1/projects",
            json={
                "name": "捏造守卫",
                "key": "whtest726-b",
                "members": [{"name": ghost, "systemRole": "管理员", "owner": True}],
            },
        )
        assert rejected_create.status_code == 400, rejected_create.text
        assert rejected_create.json()["code"] == "member_user_not_found"
        assert client.get("/api/v1/projects/whtest726-b").status_code == 404

        rejected_update = client.put(
            "/api/v1/projects/whtest726",
            json={"members": [{"name": ghost, "systemRole": "管理员", "owner": True}]},
        )
        assert rejected_update.status_code == 400, rejected_update.text
        assert rejected_update.json()["code"] == "member_user_not_found"

        rejected_replace = client.put(
            "/api/v1/projects/whtest726/members",
            json={"items": [{"name": ghost, "systemRole": "管理员", "owner": True}]},
        )
        assert rejected_replace.status_code == 400, rejected_replace.text
        assert rejected_replace.json()["code"] == "member_user_not_found"

        rejected_add = client.post(
            "/api/v1/projects/whtest726/members",
            json={"name": ghost, "systemRole": "成员"},
        )
        assert rejected_add.status_code == 400, rejected_add.text
        assert rejected_add.json()["code"] == "member_user_not_found"

        # 四条写路径全部拒绝后，项目成员保持原值。
        assert client.get("/api/v1/projects/whtest726/members").json() == before_members


def test_member_by_active_user_name_or_email_still_resolves() -> None:
    """回归（WHTEST-726）：姓名 / 邮箱正好是在用用户时按姓名写法继续可用，并回填真实 userId。"""
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        zhao = _invite_user(client, "赵二", "zhao2@example.com")
        project = _create_project(
            client,
            "whtest726-ok",
            [{"name": "赵二", "systemRole": "管理员", "owner": True}],
        )
        assert project["membersCount"] == 1
        members = client.get("/api/v1/projects/whtest726-ok/members").json()
        assert members["items"][0]["userId"] == zhao["id"]

        # 按邮箱写法同样能加，成员姓名回填为用户的 displayName。
        sun = _invite_user(client, "孙三", "sun3@example.com")
        added = client.post(
            "/api/v1/projects/whtest726-ok/members",
            json={"name": "sun3@example.com", "systemRole": "成员"},
        )
        assert added.status_code == 200, added.text
        assert added.json()["total"] == 2
        assert next(m for m in added.json()["items"] if m["name"] == "孙三")["userId"] == sun["id"]
