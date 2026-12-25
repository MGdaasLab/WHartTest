"""通知默认驱动的接口级闭环（docs/NOTIFICATIONS.md §12：零配置即发当事人）。

与服务级用例（tests/test_notifications_personal.py）互补：这里用 ``create_app()`` 起内存模式的
app、不建任何管理员规则（「静音压过规则」一条除外），经真实的 HTTP 中间件
（ForcedAuditMiddleware 的请求前名单捕获 + 写请求成功后的 observe_operation）走完整闭环。
每个用例独立起 app、互不依赖执行顺序；断言只看个人收件箱 ``GET /api/v1/notifications/me``。

覆盖：
0. 新建项目内联成员：被邀请的成员各收到一条「被加入项目：<项目名>」（请求体没有项目 id 时
   项目 id 从成功响应里取；操作人不收）；
1. 移出成员：被移出的人收到「被移出项目：<项目名>」（origin=personal、ruleName 空、
   link=/app/projects），操作人不收；建项目时的邀请通知照常留在收件箱里；
2. 整份替换：按前后名单差集——被移出的收「被移出项目」、新加入的收「被加入项目」、没变化的
   只保留建项目时的邀请通知；负责人换了再给新负责人补一条「成为项目负责人」；
3. 归档：请求前的全体成员收到「项目已归档：<项目名>」，执行归档的人不收；
4. 角色变更：本人收到「角色已变更」；
5. 其余项目事件闭环：加成员（userId 与只带姓名两条解析路径）/ 换负责人（只有新负责人收）/
   删除（当事人是请求前名单、项目名用请求前取到的那一个）/ 归档再恢复（两次事件都到）；
6. 请求结束后才解析当事人的账号事件：解锁（请求体只有邮箱，按邮箱解析）→「账号已解锁」；
   重置密码（重置吊销会话，本人用新密码重登后读收件箱）→「密码已被重置」；操作人都零投递；
7. 个人静音：当事人在该项目把 ``project.member_removed`` 关掉后收不到；
8. 静音压过规则：管理员的「全体成员」规则也不给静音的人发；没静音的成员经规则收到一条
   （ruleName / ruleId 非空）；
9. 越权反例：没有 ``project.member.manage`` 的项目成员移出别人 → 403，没有任何人收到通知
   （名单预读在权限校验之前，失败请求不产生事件）；
10. 平台级事件拒绝项目覆盖（``not_project_scoped``）；模式值 ``all`` 拒绝（``invalid``）；
11. 安全事件不通知：登录失败（subject=none、零规则）不产生任何站内信；
12. 失败请求不产生事件：移到只剩最后一个成员再移回 400，没有任何新增通知；
13. ``/meta``：事件项带 ``subject`` 与 ``self``、没有 ``audience``；带默认受众的静态事件集合恰好是
    10 个当事人文案事件 + actor 类 ``tool_approval.requested``（无当事人文案，见 ndf-core 报告口径）；
14. ``/me/preferences``：``tool_approval.requested`` 是 platform 栏且 ``projects == {}``；
    ``project.member_removed`` 是 project 栏。
"""

from __future__ import annotations

from typing import Any

from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app

PWD = "Notify#2026"
ADMIN_EMAIL = "admin@admin.com"
ROLE_CODE = "ndfapi_member"
ROLE_CODE_2 = "ndfapi_member2"

# 目录里带当事人视角文案（self）的 10 个静态事件（subject = target_user / project_members）。
SELF_EVENTS = frozenset(
    {
        "user.password_reset",
        "user.updated",
        "user.role_changed",
        "project.member_added",
        "project.member_removed",
        "project.member_role_changed",
        "project.owner_changed",
        "project.archived",
        "project.restored",
        "project.deleted",
    }
)
# 加上 actor 类的 tool_approval.requested（subject=actor、没有当事人文案）与主动唤醒回合收尾两个
# 事件（target_user、没有当事人文案，标题带唤醒名，NOTIFICATIONS.md §12.5）= 全部带默认受众的静态事件。
DEFAULT_AUDIENCE_EVENTS = SELF_EVENTS | {
    "tool_approval.requested",
    "wakeup.turn_completed",
    "wakeup.turn_failed",
}


# ----------------------------------------------------------------------
# 辅助（与 tests/test_notification_subject_host.py 同口径）
# ----------------------------------------------------------------------
def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _invite_member(admin: AsyncClient, email: str, display: str) -> str:
    """建只读角色并邀请成员，返回成员 id（成员登录密码为 PWD）。角色已存在时复用。"""
    created = await admin.post(
        "/api/v1/roles",
        json={"name": ROLE_CODE, "code": ROLE_CODE, "permissions": ["project.view"], "assignable": True},
    )
    assert created.status_code in (200, 409), created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={"email": email, "displayName": display, "role": ROLE_CODE, "initialPassword": PWD},
    )
    assert invited.status_code == 200, invited.text
    return str(invited.json()["id"])


async def _create_project(admin: AsyncClient, name: str, members: list[dict[str, Any]]) -> str:
    """随项目一次性建成员：被邀请的成员各收一条「被加入项目」（操作人除外）。"""
    created = await admin.post("/api/v1/projects", json={"name": name, "members": members})
    assert created.status_code == 200, created.text
    return str(created.json()["id"])


async def _inbox(client: AsyncClient, **params: Any) -> dict[str, Any]:
    resp = await client.get("/api/v1/notifications/me", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _titles(inbox: dict[str, Any]) -> list[str]:
    return [str(item["title"]) for item in inbox["items"]]


# ----------------------------------------------------------------------
# 1–4. 零配置闭环：当事人收到、操作人不收
# ----------------------------------------------------------------------
async def test_member_removed_notifies_only_the_removed() -> None:
    app = create_app()
    async with _new_client(app) as admin, _new_client(app) as member:
        uid_removed = await _invite_member(admin, "ndf-rm-a@example.com", "移出对象甲")
        uid_stay = await _invite_member(admin, "ndf-rm-b@example.com", "留任成员甲")
        pid = await _create_project(
            admin,
            "零配置移出项目",
            [
                {"name": "移出对象甲", "userId": uid_removed},
                {"name": "留任成员甲", "userId": uid_stay},
            ],
        )
        removed = await admin.delete(f"/api/v1/projects/{pid}/members/移出对象甲")
        assert removed.status_code == 200, removed.text
        await _login(member, "ndf-rm-a@example.com", PWD)
        inbox = await _inbox(member)
        admin_inbox = await _inbox(admin)
    # 建项目时的邀请通知 + 这次移出；操作人不收自己刚做的事。
    assert sorted(_titles(inbox)) == ["被加入项目：零配置移出项目", "被移出项目：零配置移出项目"]
    item = next(row for row in inbox["items"] if row["event"] == "project.member_removed")
    assert item["title"] == "被移出项目：零配置移出项目"
    assert item["link"] == "/app/projects"
    assert item["ruleName"] == ""
    assert item["payload"]["origin"] == "personal"
    assert item["payload"]["projectId"] == pid
    # 操作人不收自己刚做的事：管理员收件箱保持为空。
    assert admin_inbox["total"] == 0


async def test_full_member_replacement_diff_notifies_removed_and_added() -> None:
    app = create_app()
    async with (
        _new_client(app) as admin,
        _new_client(app) as member_a,
        _new_client(app) as member_b,
        _new_client(app) as member_c,
    ):
        uid_a = await _invite_member(admin, "ndf-rep-a@example.com", "替换移出乙")
        uid_b = await _invite_member(admin, "ndf-rep-b@example.com", "留任成员乙")
        uid_c = await _invite_member(admin, "ndf-rep-c@example.com", "新进成员乙")
        pid = await _create_project(
            admin,
            "零配置替换项目",
            [
                {"name": "替换移出乙", "userId": uid_a},
                {"name": "留任成员乙", "userId": uid_b},
            ],
        )
        replaced = await admin.put(
            f"/api/v1/projects/{pid}/members",
            json={
                "items": [
                    {"name": "留任成员乙", "userId": uid_b},
                    {"name": "新进成员乙", "userId": uid_c},
                ]
            },
        )
        assert replaced.status_code == 200, replaced.text
        await _login(member_a, "ndf-rep-a@example.com", PWD)
        await _login(member_b, "ndf-rep-b@example.com", PWD)
        await _login(member_c, "ndf-rep-c@example.com", PWD)
        inbox_a, inbox_b, inbox_c = (
            await _inbox(member_a),
            await _inbox(member_b),
            await _inbox(member_c),
        )
    assert sorted(_titles(inbox_a)) == ["被加入项目：零配置替换项目", "被移出项目：零配置替换项目"]
    assert _titles(inbox_c) == ["被加入项目：零配置替换项目"]
    # 王五前后都在名单里，但整份替换没带 owner 标记：服务端按第一名成员定负责人，
    # 负责人从被移出的成员换成了王五——除建项目时的邀请通知外再补一条「成为项目负责人」。
    assert sorted(_titles(inbox_b)) == ["成为项目负责人：零配置替换项目", "被加入项目：零配置替换项目"]


async def test_project_created_with_members_notifies_invited_members() -> None:
    """WHTEST-1095：新建项目时在「成员」页签里邀请的用户要收到「被加入项目」。"""
    app = create_app()
    async with (
        _new_client(app) as admin,
        _new_client(app) as member_a,
        _new_client(app) as member_b,
    ):
        uid_a = await _invite_member(admin, "ndf-new-a@example.com", "新建邀请甲")
        uid_b = await _invite_member(admin, "ndf-new-b@example.com", "新建邀请乙")
        pid = await _create_project(
            admin,
            "零配置新建项目",
            [
                {"name": "新建邀请甲", "userId": uid_a},
                {"name": "新建邀请乙", "userId": uid_b},
            ],
        )
        await _login(member_a, "ndf-new-a@example.com", PWD)
        await _login(member_b, "ndf-new-b@example.com", PWD)
        inbox_a, inbox_b, admin_inbox = (
            await _inbox(member_a),
            await _inbox(member_b),
            await _inbox(admin),
        )
    for inbox in (inbox_a, inbox_b):
        assert _titles(inbox) == ["被加入项目：零配置新建项目"]
        item = inbox["items"][0]
        assert item["event"] == "project.member_added"
        assert item["payload"]["origin"] == "personal"
        assert item["payload"]["projectId"] == pid
    assert admin_inbox["total"] == 0, "操作人不收自己刚做的事"


async def test_archive_notifies_members_not_the_actor() -> None:
    app = create_app()
    async with _new_client(app) as admin, _new_client(app) as member_a, _new_client(app) as member_b:
        uid_a = await _invite_member(admin, "ndf-arc-a@example.com", "归档成员甲")
        uid_b = await _invite_member(admin, "ndf-arc-b@example.com", "归档成员乙")
        pid = await _create_project(
            admin,
            "零配置归档项目",
            [
                {"name": "归档成员甲", "userId": uid_a},
                {"name": "归档成员乙", "userId": uid_b},
            ],
        )
        archived = await admin.post(f"/api/v1/projects/{pid}/archive")
        assert archived.status_code == 200, archived.text
        await _login(member_a, "ndf-arc-a@example.com", PWD)
        await _login(member_b, "ndf-arc-b@example.com", PWD)
        inbox_a, inbox_b, admin_inbox = (
            await _inbox(member_a),
            await _inbox(member_b),
            await _inbox(admin),
        )
    expected = ["被加入项目：零配置归档项目", "项目已归档：零配置归档项目"]
    assert sorted(_titles(inbox_a)) == expected
    assert sorted(_titles(inbox_b)) == expected
    assert admin_inbox["total"] == 0, "执行归档的人不收这条通知"


async def test_role_change_notifies_the_user() -> None:
    app = create_app()
    async with _new_client(app) as admin, _new_client(app) as member:
        uid = await _invite_member(admin, "ndf-role-a@example.com", "换角色成员")
        created = await admin.post(
            "/api/v1/roles",
            json={
                "name": ROLE_CODE_2,
                "code": ROLE_CODE_2,
                "permissions": ["project.view"],
                "assignable": True,
            },
        )
        assert created.status_code in (200, 409), created.text
        patched = await admin.patch(f"/api/v1/users/{uid}", json={"role": ROLE_CODE_2})
        assert patched.status_code == 200, patched.text
        await _login(member, "ndf-role-a@example.com", PWD)
        inbox, admin_inbox = await _inbox(member), await _inbox(admin)
    assert inbox["total"] == 1, _titles(inbox)
    item = inbox["items"][0]
    assert item["title"] == "角色已变更"
    assert item["event"] == "user.role_changed"
    assert item["payload"]["origin"] == "personal"
    assert admin_inbox["total"] == 0


# ----------------------------------------------------------------------
# 5. 其余项目事件的零配置闭环（加成员 / 换负责人 / 删除 / 恢复）
# ----------------------------------------------------------------------
async def test_project_member_added_notifies_by_user_id_and_by_name() -> None:
    """加成员的两条当事人解析路径：请求体带 userId 直取；只带姓名由身份服务在请求结束后按显示名解析。"""
    app = create_app()
    async with (
        _new_client(app) as admin,
        _new_client(app) as member_a,
        _new_client(app) as member_b,
    ):
        uid_a = await _invite_member(admin, "ndf-add-a@example.com", "加入成员甲")
        await _invite_member(admin, "ndf-add-b@example.com", "加入成员乙")
        pid = await _create_project(admin, "零配置加人项目", [])
        added_a = await admin.post(
            f"/api/v1/projects/{pid}/members", json={"name": "加入成员甲", "userId": uid_a}
        )
        assert added_a.status_code == 200, added_a.text
        added_b = await admin.post(f"/api/v1/projects/{pid}/members", json={"name": "加入成员乙"})
        assert added_b.status_code == 200, added_b.text
        await _login(member_a, "ndf-add-a@example.com", PWD)
        await _login(member_b, "ndf-add-b@example.com", PWD)
        inbox_a, inbox_b, admin_inbox = (
            await _inbox(member_a),
            await _inbox(member_b),
            await _inbox(admin),
        )
    assert _titles(inbox_a) == ["被加入项目：零配置加人项目"]
    assert _titles(inbox_b) == ["被加入项目：零配置加人项目"]
    assert admin_inbox["total"] == 0


async def test_owner_change_notifies_the_new_owner() -> None:
    app = create_app()
    async with (
        _new_client(app) as admin,
        _new_client(app) as member_a,
        _new_client(app) as member_b,
    ):
        uid_a = await _invite_member(admin, "ndf-own-a@example.com", "原负责人甲")
        uid_b = await _invite_member(admin, "ndf-own-b@example.com", "新负责人乙")
        pid = await _create_project(
            admin,
            "零配置换 owner 项目",
            [
                {"name": "原负责人甲", "userId": uid_a},
                {"name": "新负责人乙", "userId": uid_b},
            ],
        )
        changed = await admin.put(f"/api/v1/projects/{pid}/members/新负责人乙/owner")
        assert changed.status_code == 200, changed.text
        await _login(member_a, "ndf-own-a@example.com", PWD)
        await _login(member_b, "ndf-own-b@example.com", PWD)
        inbox_a, inbox_b, admin_inbox = (
            await _inbox(member_a),
            await _inbox(member_b),
            await _inbox(admin),
        )
    # 两人都有建项目时的邀请通知；只有新负责人额外收到「成为项目负责人」。
    assert _titles(inbox_a) == ["被加入项目：零配置换 owner 项目"]
    assert sorted(_titles(inbox_b)) == ["成为项目负责人：零配置换 owner 项目", "被加入项目：零配置换 owner 项目"]
    assert admin_inbox["total"] == 0


async def test_members_replace_owner_change_notifies_the_new_owner() -> None:
    """WHTEST-1098：编辑项目时把成员设为负责人后保存（整份 PUT members），新负责人要收到通知。"""
    app = create_app()
    async with (
        _new_client(app) as admin,
        _new_client(app) as member_a,
        _new_client(app) as member_b,
    ):
        uid_a = await _invite_member(admin, "ndf-repown-a@example.com", "原负责人丙")
        uid_b = await _invite_member(admin, "ndf-repown-b@example.com", "新负责人丙")
        pid = await _create_project(
            admin,
            "零配置编辑换负责人项目",
            [
                {"name": "原负责人丙", "userId": uid_a, "owner": True},
                {"name": "新负责人丙", "userId": uid_b},
            ],
        )
        replaced = await admin.put(
            f"/api/v1/projects/{pid}/members",
            json={
                "items": [
                    {"name": "原负责人丙", "userId": uid_a},
                    {"name": "新负责人丙", "userId": uid_b, "owner": True},
                ]
            },
        )
        assert replaced.status_code == 200, replaced.text
        await _login(member_a, "ndf-repown-a@example.com", PWD)
        await _login(member_b, "ndf-repown-b@example.com", PWD)
        inbox_a, inbox_b, admin_inbox = (
            await _inbox(member_a),
            await _inbox(member_b),
            await _inbox(admin),
        )
    assert "成为项目负责人：零配置编辑换负责人项目" in _titles(inbox_b)
    assert "成为项目负责人：零配置编辑换负责人项目" not in _titles(inbox_a), "只有新负责人是当事人"
    assert admin_inbox["total"] == 0


async def test_members_replace_role_change_notifies_the_member() -> None:
    """WHTEST-1107：编辑项目时改了成员的系统角色后保存（整份 PUT members），该成员要收到通知。"""
    app = create_app()
    async with (
        _new_client(app) as admin,
        _new_client(app) as member_a,
        _new_client(app) as member_b,
    ):
        uid_a = await _invite_member(admin, "ndf-roleproj-a@example.com", "改角色成员甲")
        uid_b = await _invite_member(admin, "ndf-roleproj-b@example.com", "不改角色成员乙")
        pid = await _create_project(
            admin,
            "零配置改角色项目",
            [
                {"name": "改角色成员甲", "userId": uid_a, "systemRole": "成员"},
                {"name": "不改角色成员乙", "userId": uid_b, "systemRole": "成员"},
            ],
        )
        replaced = await admin.put(
            f"/api/v1/projects/{pid}/members",
            json={
                "items": [
                    {"name": "改角色成员甲", "userId": uid_a, "systemRole": "管理员"},
                    {"name": "不改角色成员乙", "userId": uid_b, "systemRole": "成员"},
                ]
            },
        )
        assert replaced.status_code == 200, replaced.text
        await _login(member_a, "ndf-roleproj-a@example.com", PWD)
        await _login(member_b, "ndf-roleproj-b@example.com", PWD)
        inbox_a, inbox_b, admin_inbox = (
            await _inbox(member_a),
            await _inbox(member_b),
            await _inbox(admin),
        )
    assert sorted(_titles(inbox_a)) == [
        "被加入项目：零配置改角色项目",
        "项目角色已变更：零配置改角色项目",
    ]
    item = next(row for row in inbox_a["items"] if row["event"] == "project.member_role_changed")
    assert item["payload"]["origin"] == "personal"
    assert item["payload"]["projectId"] == pid
    assert item["payload"]["facts"]["role"] == "管理员"
    assert "管理员" in item["body"], "正文要带出新角色"
    # 角色没变的成员不收；操作人不收自己刚做的事。
    assert _titles(inbox_b) == ["被加入项目：零配置改角色项目"]
    assert admin_inbox["total"] == 0


async def test_project_delete_notifies_members_not_the_actor() -> None:
    """删除项目：当事人是请求前的全体成员；项目已删、名字只剩请求前取到的那一个。"""
    app = create_app()
    async with (
        _new_client(app) as admin,
        _new_client(app) as member_a,
        _new_client(app) as member_b,
    ):
        uid_a = await _invite_member(admin, "ndf-del-a@example.com", "删除成员甲")
        uid_b = await _invite_member(admin, "ndf-del-b@example.com", "删除成员乙")
        pid = await _create_project(
            admin,
            "零配置删除项目",
            [
                {"name": "删除成员甲", "userId": uid_a},
                {"name": "删除成员乙", "userId": uid_b},
            ],
        )
        deleted = await admin.delete(f"/api/v1/projects/{pid}")
        assert deleted.status_code == 200, deleted.text
        await _login(member_a, "ndf-del-a@example.com", PWD)
        await _login(member_b, "ndf-del-b@example.com", PWD)
        inbox_a, inbox_b, admin_inbox = (
            await _inbox(member_a),
            await _inbox(member_b),
            await _inbox(admin),
        )
    expected = ["被加入项目：零配置删除项目", "项目已删除：零配置删除项目"]
    assert sorted(_titles(inbox_a)) == expected
    assert sorted(_titles(inbox_b)) == expected
    assert admin_inbox["total"] == 0


async def test_project_restore_notifies_members() -> None:
    """归档再恢复：两次写操作各自产生事件，成员先后收到「项目已归档」「项目已恢复」。"""
    app = create_app()
    async with (
        _new_client(app) as admin,
        _new_client(app) as member_a,
        _new_client(app) as member_b,
    ):
        uid_a = await _invite_member(admin, "ndf-res-a@example.com", "恢复成员甲")
        uid_b = await _invite_member(admin, "ndf-res-b@example.com", "恢复成员乙")
        pid = await _create_project(
            admin,
            "零配置恢复项目",
            [
                {"name": "恢复成员甲", "userId": uid_a},
                {"name": "恢复成员乙", "userId": uid_b},
            ],
        )
        archived = await admin.post(f"/api/v1/projects/{pid}/archive")
        assert archived.status_code == 200, archived.text
        restored = await admin.post(f"/api/v1/projects/{pid}/restore")
        assert restored.status_code == 200, restored.text
        await _login(member_a, "ndf-res-a@example.com", PWD)
        await _login(member_b, "ndf-res-b@example.com", PWD)
        inbox_a, inbox_b, admin_inbox = (
            await _inbox(member_a),
            await _inbox(member_b),
            await _inbox(admin),
        )
    expected = [
        "被加入项目：零配置恢复项目",
        "项目已归档：零配置恢复项目",
        "项目已恢复：零配置恢复项目",
    ]
    assert sorted(_titles(inbox_a)) == sorted(expected)
    assert sorted(_titles(inbox_b)) == sorted(expected)
    assert admin_inbox["total"] == 0


# ----------------------------------------------------------------------
# 6. 请求结束后才解析当事人的账号事件（user.password_reset）
# ----------------------------------------------------------------------
async def test_password_reset_notifies_the_user_after_relogin() -> None:
    """user.password_reset：当事人是路径里的账号；重置会吊销会话，本人要用新密码重登后再读收件箱。"""
    app = create_app()
    async with _new_client(app) as admin, _new_client(app) as member:
        uid = await _invite_member(admin, "ndf-reset@example.com", "重置对象")
        reset = await admin.post(
            f"/api/v1/users/{uid}/reset-password", json={"newPassword": "NdfReset#2026"}
        )
        assert reset.status_code == 200, reset.text
        await _login(member, "ndf-reset@example.com", "NdfReset#2026")
        inbox, admin_inbox = await _inbox(member), await _inbox(admin)
    assert inbox["total"] == 1, _titles(inbox)
    item = inbox["items"][0]
    assert item["title"] == "密码已被重置"
    assert item["event"] == "user.password_reset"
    assert admin_inbox["total"] == 0, "操作人零投递"


# ----------------------------------------------------------------------
# 7–8. 个人静音
# ----------------------------------------------------------------------
async def _mute_member_removed(member: AsyncClient, pid: str) -> None:
    """成员把 ``project.member_removed`` 在该项目设为 off（此时他还是成员，known_project 放行）。"""
    put = await member.put(
        "/api/v1/notifications/me/preferences",
        json={"events": {"project.member_removed": {"default": "own", "projects": {pid: "off"}}}},
    )
    assert put.status_code == 200, put.text
    entry = {item["key"]: item for item in put.json()["events"]}["project.member_removed"]
    assert entry["projects"] == {pid: "off"}


async def test_mute_silences_default_flow_for_removed_member() -> None:
    app = create_app()
    async with _new_client(app) as admin, _new_client(app) as member_a:
        uid_a = await _invite_member(admin, "ndf-mute-a@example.com", "静音成员甲")
        uid_b = await _invite_member(admin, "ndf-mute-b@example.com", "陪跑成员甲")
        pid = await _create_project(
            admin,
            "零配置静音项目",
            [
                {"name": "静音成员甲", "userId": uid_a},
                {"name": "陪跑成员甲", "userId": uid_b},
            ],
        )
        await _login(member_a, "ndf-mute-a@example.com", PWD)
        await _mute_member_removed(member_a, pid)
        removed = await admin.delete(f"/api/v1/projects/{pid}/members/静音成员甲")
        assert removed.status_code == 200, removed.text
        inbox_a = await _inbox(member_a)
    assert _titles(inbox_a) == ["被加入项目：零配置静音项目"], "静音了该项目的移出事件不再收默认流转"


async def test_mute_beats_admin_rule() -> None:
    """静音也拦住管理员规则：规则不给静音的人发，没静音的成员照常经规则收到。"""
    app = create_app()
    async with _new_client(app) as admin, _new_client(app) as member_a, _new_client(app) as member_b:
        uid_a = await _invite_member(admin, "ndf-beat-a@example.com", "静音成员乙")
        uid_b = await _invite_member(admin, "ndf-beat-b@example.com", "旁听成员乙")
        pid = await _create_project(
            admin,
            "静音压规则项目",
            [
                {"name": "静音成员乙", "userId": uid_a},
                {"name": "旁听成员乙", "userId": uid_b},
            ],
        )
        await _login(member_a, "ndf-beat-a@example.com", PWD)
        await _mute_member_removed(member_a, pid)
        rule = await admin.post(
            "/api/v1/notifications/rules",
            json={
                "name": "移除项目成员广播",
                "events": ["project.member_removed"],
                "channels": ["inapp"],
                "recipients": {"mode": "all"},
                "dedupeMinutes": 0,
            },
        )
        assert rule.status_code == 200, rule.text
        removed = await admin.delete(f"/api/v1/projects/{pid}/members/静音成员乙")
        assert removed.status_code == 200, removed.text
        inbox_a, inbox_b = await _inbox(member_a), await _inbox(member_b)
    assert _titles(inbox_a) == ["被加入项目：静音压规则项目"], "静音的人：默认流转与管理员规则都不发"
    # inbox_b 没有登录会话（读的是默认管理员的收件箱）：操作人不收默认流转，但「全体成员」规则照发。
    assert _titles(inbox_b) == ["移除项目成员"]
    item = inbox_b["items"][0]
    assert item["event"] == "project.member_removed"
    assert item["ruleName"] == "移除项目成员广播"
    assert item["ruleId"] != ""
    assert item["payload"]["origin"] == "rule"


# ----------------------------------------------------------------------
# 9–11. 校验拒绝与「不发」的边界
# ----------------------------------------------------------------------
async def test_forbidden_member_removal_notifies_nobody() -> None:
    """越权反例：没有 project.member.manage 的项目成员移出别人 → 403，没有任何人收到通知。

    中间件的成员名单预读发生在权限校验之前，但失败请求不产生事件：这条把 fail-closed 钉住。
    """
    app = create_app()
    async with (
        _new_client(app) as admin,
        _new_client(app) as member_x,
        _new_client(app) as member_a,
        _new_client(app) as member_b,
    ):
        uid_x = await _invite_member(admin, "ndf-403-x@example.com", "越权成员")
        uid_a = await _invite_member(admin, "ndf-403-a@example.com", "被移对象丁")
        uid_b = await _invite_member(admin, "ndf-403-b@example.com", "旁听成员丁")
        pid = await _create_project(
            admin,
            "越权移除项目",
            [
                {"name": "越权成员", "userId": uid_x},
                {"name": "被移对象丁", "userId": uid_a},
                {"name": "旁听成员丁", "userId": uid_b},
            ],
        )
        await _login(member_x, "ndf-403-x@example.com", PWD)
        denied = await member_x.delete(f"/api/v1/projects/{pid}/members/被移对象丁")
        assert denied.status_code == 403, denied.text
        await _login(member_a, "ndf-403-a@example.com", PWD)
        await _login(member_b, "ndf-403-b@example.com", PWD)
        inboxes = [
            await _inbox(member_x),
            await _inbox(member_a),
            await _inbox(member_b),
            await _inbox(admin),
        ]
    for inbox in inboxes:
        # 建项目时的邀请通知照常存在；越权失败的移除请求不产生任何事件。
        assert [row for row in inbox["items"] if row["event"] != "project.member_added"] == [], _titles(
            inbox
        )


async def test_platform_event_rejects_project_override() -> None:
    app = create_app()
    async with _new_client(app) as client:
        denied = await client.put(
            "/api/v1/notifications/me/preferences",
            json={"events": {"tool_approval.requested": {"projects": {"ghost-project": "off"}}}},
        )
        assert (denied.status_code, denied.json()["code"]) == (400, "notification_preference_invalid")
        assert denied.json()["data"]["reason"] == "not_project_scoped"
        # 「收项目内全部」已下线：作为模式值提交按非法拒绝。
        rejected_all = await client.put(
            "/api/v1/notifications/me/preferences",
            json={"events": {"tool_approval.requested": {"default": "all"}}},
        )
        assert rejected_all.status_code == 400
        assert rejected_all.json()["data"]["reason"] == "invalid"


async def test_login_failure_notifies_nobody() -> None:
    """安全事件（登录失败）subject=none：零规则下没有默认受众的事件不发。"""
    app = create_app()
    async with _new_client(app) as anon, _new_client(app) as admin:
        failed = await anon.post(
            "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": "Wrong#2026"}
        )
        assert failed.status_code >= 400, failed.text
        assert (await _inbox(admin))["total"] == 0


async def test_failed_member_removal_notifies_nobody() -> None:
    """失败请求不产生事件：项目只剩最后一个成员时再移回 400，没有任何新增通知。"""
    app = create_app()
    async with _new_client(app) as admin, _new_client(app) as member_a, _new_client(app) as member_b:
        uid_a = await _invite_member(admin, "ndf-fail-a@example.com", "先走成员")
        uid_b = await _invite_member(admin, "ndf-fail-b@example.com", "末任成员")
        pid = await _create_project(
            admin,
            "失败移除项目",
            [
                {"name": "先走成员", "userId": uid_a},
                {"name": "末任成员", "userId": uid_b},
            ],
        )
        removed = await admin.delete(f"/api/v1/projects/{pid}/members/先走成员")
        assert removed.status_code == 200, removed.text
        denied = await admin.delete(f"/api/v1/projects/{pid}/members/末任成员")
        assert denied.status_code == 400, denied.text
        await _login(member_a, "ndf-fail-a@example.com", PWD)
        await _login(member_b, "ndf-fail-b@example.com", PWD)
        inbox_a, inbox_b = await _inbox(member_a), await _inbox(member_b)
    assert sorted(_titles(inbox_a)) == ["被加入项目：失败移除项目", "被移出项目：失败移除项目"], (
        "成功的那次移除照常通知"
    )
    assert _titles(inbox_b) == ["被加入项目：失败移除项目"], "失败的移除不产生任何通知"


# ----------------------------------------------------------------------
# 12–13. 目录与个人设置的接口形状
# ----------------------------------------------------------------------
async def test_meta_events_carry_subject_and_self_without_audience() -> None:
    app = create_app()
    async with _new_client(app) as admin:
        meta = (await admin.get("/api/v1/notifications/meta")).json()
    # meta["events"] 是整个目录下发（groups / events / levels），事件列表在其 events 键下。
    events = meta["events"]["events"]
    assert events, "事件目录非空"
    for item in events:
        assert "subject" in item, item["key"]
        assert set(item["self"]) == {"zh", "en"}, item["key"]
        assert "audience" not in item, item["key"]
    by_key = {item["key"]: item for item in events}
    # 带默认受众的静态事件恰好是：10 个当事人文案事件 + actor 类 tool_approval.requested
    #（它没有当事人文案但 subject=actor，同样走默认流转；见 ndf-core 报告的口径拆分）
    # + 主动唤醒回合收尾两个事件（target_user，标题带唤醒名）。
    default_audience = {key for key, item in by_key.items() if item["subject"] != "none"}
    assert default_audience == DEFAULT_AUDIENCE_EVENTS
    assert {key for key, item in by_key.items() if item["self"]["zh"]} == SELF_EVENTS


async def test_preferences_scopes() -> None:
    app = create_app()
    async with _new_client(app) as admin:
        view = (await admin.get("/api/v1/notifications/me/preferences")).json()
    events = {item["key"]: item for item in view["events"]}
    tool = events["tool_approval.requested"]
    assert (tool["scope"], tool["projects"]) == ("platform", {})
    removed = events["project.member_removed"]
    assert removed["scope"] == "project"
