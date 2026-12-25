"""项目可见性 = 成员名单唯一事实源（WHTEST-821）回归。

覆盖：
1. 管理员（角色权限含 ``*``）对任意项目可见——服务判定与列表接口各断言一次；
2. 非管理员按 userId 绑定在成员名单里：列表可见、详情 200；
3. 建项目不带成员（负责人即创建人）：创建人可见；管理员把成员整份替换成另一个用户后，
   创建人不可见——列表没有、详情与 select 回 404 ``project_not_found``，新成员与管理员仍可见；
4. 只有姓名、没绑 userId 的成员行（WHTEST-726 之前的遗留数据）不再按显示名放行任何人；
5. 停用用户照旧不可见。
"""

from __future__ import annotations

from typing import Any

from httpx import ASGITransport, AsyncClient
from wharttest_contracts import ProjectMember
from wharttest_server import create_app

PWD = "Visible#2026"


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _invite_member(
    admin: AsyncClient, email: str, display: str, role_code: str, permissions: list[str]
) -> str:
    """建一个指定权限的角色并邀请成员，返回成员 id（成员登录密码为 PWD）。角色已存在时复用。"""
    created = await admin.post(
        "/api/v1/roles",
        json={"name": role_code, "code": role_code, "permissions": permissions, "assignable": True},
    )
    assert created.status_code in (200, 409), created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={"email": email, "displayName": display, "role": role_code, "initialPassword": PWD},
    )
    assert invited.status_code == 200, invited.text
    return str(invited.json()["id"])


async def test_admin_sees_every_project() -> None:
    app = create_app()
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        uid = await _invite_member(
            admin, "vis-creator@example.com", "可见创建者", "viscreator", ["project.view", "project.write"]
        )
    async with _new_client(app) as creator:
        await _login(creator, "vis-creator@example.com", PWD)
        created = await creator.post("/api/v1/projects", json={"name": "创建者自留项目"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
    # 管理员不在名单里也全可见：服务判定与列表接口（未登录客户端回落管理员身份）各断言一次。
    assert identity.project_visible_to_user(pid, "u-admin") is True
    async with _new_client(app) as admin:
        view = (await admin.get("/api/v1/projects")).json()
        assert pid in {p["id"] for p in view["items"]}
    # 创建人此时按负责人姓名放行，自己可见。
    assert identity.project_visible_to_user(pid, uid) is True


async def test_member_bound_by_user_id_sees_project() -> None:
    app = create_app()
    async with _new_client(app) as admin:
        uid = await _invite_member(admin, "vis-member@example.com", "名单用户", "vismember", ["project.view"])
        created = await admin.post(
            "/api/v1/projects",
            json={
                "name": "名单项目",
                "members": [{"name": "名单用户", "userId": uid, "systemRole": "成员", "owner": True}],
            },
        )
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
    async with _new_client(app) as member:
        await _login(member, "vis-member@example.com", PWD)
        view = (await member.get("/api/v1/projects")).json()
        assert pid in {p["id"] for p in view["items"]}
        detail = await member.get(f"/api/v1/projects/{pid}")
        assert detail.status_code == 200, detail.text


async def test_creator_loses_access_after_members_replaced() -> None:
    app = create_app()
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        uid_creator = await _invite_member(
            admin, "vis-a@example.com", "成员甲", "visrolea", ["project.view", "project.write"]
        )
        uid_new = await _invite_member(admin, "vis-b@example.com", "成员乙", "visroleb", ["project.view"])
    async with _new_client(app) as creator:
        await _login(creator, "vis-a@example.com", PWD)
        created = await creator.post("/api/v1/projects", json={"name": "移交前项目"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
        view = (await creator.get("/api/v1/projects")).json()
        assert pid in {p["id"] for p in view["items"]}
    # 管理员把成员整份替换成另一个用户：创建人身份本身不带来访问权，被移出名单就不可见。
    async with _new_client(app) as admin:
        replaced = await admin.put(
            f"/api/v1/projects/{pid}/members",
            json={"items": [{"name": "成员乙", "userId": uid_new, "owner": True}]},
        )
        assert replaced.status_code == 200, replaced.text
    assert identity.project_visible_to_user(pid, uid_creator) is False
    assert identity.project_visible_to_user(pid, uid_new) is True
    assert identity.project_visible_to_user(pid, "u-admin") is True
    async with _new_client(app) as creator:
        await _login(creator, "vis-a@example.com", PWD)
        view = (await creator.get("/api/v1/projects")).json()
        assert pid not in {p["id"] for p in view["items"]}
        gone_detail = await creator.get(f"/api/v1/projects/{pid}")
        assert gone_detail.status_code == 404, gone_detail.text
        assert gone_detail.json()["code"] == "project_not_found"
        gone_select = await creator.post(f"/api/v1/projects/{pid}/select")
        assert gone_select.status_code == 404, gone_select.text
        assert gone_select.json()["code"] == "project_not_found"


async def test_name_only_member_row_grants_no_visibility() -> None:
    app = create_app()
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        uid = await _invite_member(admin, "vis-name@example.com", "重名用户", "visrolename", ["project.view"])
        created = await admin.post("/api/v1/projects", json={"name": "遗留名单项目"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
    # 遗留数据：一行「只有姓名、没绑账号」的成员行，姓名与该在用用户的显示名相同——
    # 显示名不唯一，按姓名放行会让不相干的人进到项目里（WHTEST-821 缺陷本身）。
    identity._project_members[pid] = [
        ProjectMember(name=str(identity._users[uid]["displayName"]), user_id="", system_role="管理员", owner=True)
    ]
    assert identity.project_visible_to_user(pid, uid) is False
    assert identity.project_visible_to_user(pid, "u-admin") is True
    async with _new_client(app) as user:
        await _login(user, "vis-name@example.com", PWD)
        view = (await user.get("/api/v1/projects")).json()
        assert pid not in {p["id"] for p in view["items"]}
        assert (await user.get(f"/api/v1/projects/{pid}")).status_code == 404


async def test_disabled_member_stays_invisible() -> None:
    app = create_app()
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        uid = await _invite_member(
            admin, "vis-disabled@example.com", "停用成员", "visdisabled", ["project.view"]
        )
        created = await admin.post(
            "/api/v1/projects",
            json={
                "name": "停用成员项目",
                "members": [{"name": "停用成员", "userId": uid, "systemRole": "成员", "owner": True}],
            },
        )
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
    assert identity.project_visible_to_user(pid, uid) is True
    identity._users[uid]["status"] = "disabled"
    assert identity.project_visible_to_user(pid, uid) is False
    identity._users[uid]["status"] = "active"
    assert identity.project_visible_to_user(pid, uid) is True


async def test_create_project_with_other_members_only_returns_ok() -> None:
    """WHTEST-1037：建项目成员里只填别人，项目已建成，接口不得因创建人不可见回 404。"""
    app = create_app()
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        uid_creator = await _invite_member(
            admin,
            "vis-owner2@example.com",
            "移交创建者",
            "visrolec2",
            ["project.view", "project.write", "project.member.manage"],
        )
        uid_other = await _invite_member(admin, "vis-peer@example.com", "受让成员", "visroled2", ["project.view"])
    async with _new_client(app) as creator:
        await _login(creator, "vis-owner2@example.com", PWD)
        created = await creator.post(
            "/api/v1/projects",
            json={
                "name": "建时就移交",
                "members": [{"name": "受让成员", "userId": uid_other, "owner": True}],
            },
        )
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
    # 项目确实落库：管理员看得到；创建人不在名单里，此后看不到（这是名单口径，不是 404 报错）。
    async with _new_client(app) as admin:
        view = (await admin.get("/api/v1/projects")).json()
        assert pid in {p["id"] for p in view["items"]}
    assert identity.project_visible_to_user(pid, uid_creator) is False
    assert identity.project_visible_to_user(pid, uid_other) is True
    async with _new_client(app) as creator:
        await _login(creator, "vis-owner2@example.com", PWD)
        view = (await creator.get("/api/v1/projects")).json()
        assert pid not in {p["id"] for p in view["items"]}
        assert (await creator.get(f"/api/v1/projects/{pid}")).status_code == 404


async def test_memberless_project_follows_creator_rename() -> None:
    """WHTEST-1038：没有名单的项目按创建人 user_id 认，改名不锁门；负责人跟随新显示名。"""
    app = create_app()
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        uid = await _invite_member(
            admin, "vis-rename@example.com", "改名创建者", "visroler", ["project.view", "project.write"]
        )
        old_name = str(identity._users[uid]["displayName"])
    async with _new_client(app) as creator:
        await _login(creator, "vis-rename@example.com", PWD)
        created = await creator.post("/api/v1/projects", json={"name": "改名不锁门"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
        view = (await creator.get("/api/v1/projects")).json()
        assert pid in {p["id"] for p in view["items"]}
    # 管理员改掉创建人的显示名：按 user_id 认不会被锁在门外，详情负责人跟随新显示名。
    async with _new_client(app) as admin:
        renamed = await admin.put(f"/api/v1/users/{uid}", json={"displayName": "改名之后"})
        assert renamed.status_code == 200, renamed.text
    assert identity.project_visible_to_user(pid, uid) is True
    async with _new_client(app) as creator:
        await _login(creator, "vis-rename@example.com", PWD)
        view = (await creator.get("/api/v1/projects")).json()
        assert pid in {p["id"] for p in view["items"]}
    async with _new_client(app) as admin:
        detail = await admin.get(f"/api/v1/projects/{pid}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["owner"] == "改名之后"
    # 创建人记录存在时不再按姓名放行：新邀请一个显示名恰好等于旧名的人看不到这个项目。
    async with _new_client(app) as admin:
        uid_same_name = await _invite_member(
            admin, "vis-samename@example.com", old_name, "visrolen2", ["project.view"]
        )
    assert identity.project_visible_to_user(pid, uid_same_name) is False


async def test_owner_name_fallback_for_legacy_data_without_creator_record() -> None:
    """老数据兜底分支（新数据不可达）：没有名单、也没有创建人记录时，才按负责人姓名放行。

    新建项目都会写 _project_creators（走创建人 user_id 分支），这条姓名兜底只剩还原自老快照的项目
    可达；这里 pop 掉创建人记录来模拟老数据，锁住分支行为——误删它会让老快照还原出来的项目失去负责人。
    """
    app = create_app()
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        uid = await _invite_member(
            admin,
            "vis-legacy@example.com",
            "老数据创建者",
            "visrolelegacy",
            ["project.view", "project.write"],
        )
        # 与创建人显示名相同的另一个在用用户：这条兜底只认姓名，重名会被一并放行。
        uid_same = await _invite_member(
            admin, "vis-legacy-twin@example.com", "老数据创建者", "visroletwin", ["project.view"]
        )
        uid_other = await _invite_member(
            admin, "vis-legacy-stranger@example.com", "无关路人", "visrolestr", ["project.view"]
        )
    async with _new_client(app) as creator:
        await _login(creator, "vis-legacy@example.com", PWD)
        created = await creator.post("/api/v1/projects", json={"name": "无创建人记录的老项目"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
    identity._project_creators.pop(pid, None)
    # 创建人按负责人姓名放行。
    assert identity.project_visible_to_user(pid, uid) is True
    async with _new_client(app) as creator:
        await _login(creator, "vis-legacy@example.com", PWD)
        view = (await creator.get("/api/v1/projects")).json()
        assert pid in {p["id"] for p in view["items"]}
    # 显示名与之相同的另一个在用用户也可见——兜底确实只认姓名，这正是新数据不再走它的原因。
    assert identity.project_visible_to_user(pid, uid_same) is True
    # 名字不相干的用户不可见；管理员照旧全可见。
    assert identity.project_visible_to_user(pid, uid_other) is False
    assert identity.project_visible_to_user(pid, "u-admin") is True
