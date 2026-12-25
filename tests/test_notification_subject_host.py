"""通知默认流转的宿主接入回归（docs/NOTIFICATIONS.md §3 / §12）。

覆盖：
1. 身份服务窄读：``notification_project_members``（``{成员名: user_id}`` 名单、跳过无 user_id 的遗留行、
   跨租户 / 不存在的项目回空字典）；``notification_member_user_id``（按 user_id / 姓名 / 邮箱定位，
   停用成员、显示名重名、不在指定项目里回空串）；
2. 中间件取名单：subject 路由在请求执行前把 ``{project_id: {成员名: user_id}}`` 交给通知服务
   （observation 的 ``members_before``），整份替换的路由成功后再取一次（``members_after``，键取自
   ``members_before``）；项目创建没有名单；失败请求不产生 observation；
3. 个人设置的项目级插件集合：导航覆盖把插件设成项目级 → 事件 ``scope == "project"``、带 ``projects``；
   平台级 → ``"platform"``、``projects == {}``；覆盖读不到（ServiceError）时接口不报错、按清单默认放置算。

依赖同时开工的 ndf-dispatch：``rt.core.notifications.project_members`` 与偏好服务的
``project_scoped_plugins`` 关键字参数——它们落地之前，第 2、3 节的用例会红。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import (
    PluginManifest,
    PluginNotificationEventSpec,
    ProjectMember,
    ServiceError,
)
from wharttest_server import create_app
from wharttest_services.notifications.catalog import (
    register_plugin_events,
    specs_from_manifest,
    unregister_plugin_events,
)

PWD = "Notify#2026"
PLUGIN_ID = "com.x.hostprobe"
ROLE_CODE = "hostprobe_member"


# ----------------------------------------------------------------------
# 辅助（与 tests/test_notifications_preferences_api.py 同口径）
# ----------------------------------------------------------------------
def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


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


_USED_PLUGIN_IDS: list[str] = []


@pytest.fixture(autouse=True)
def _isolate_plugin_registry() -> Any:
    """事件目录是模块级状态：本文件登记的插件事件用完即注销，不漏进同进程的其他用例。"""
    yield
    while _USED_PLUGIN_IDS:
        unregister_plugin_events(_USED_PLUGIN_IDS.pop())


def _register_probe_plugin() -> None:
    register_plugin_events(
        PLUGIN_ID,
        "宿主探针插件",
        specs_from_manifest(
            [
                PluginNotificationEventSpec(
                    key="run.finished",
                    title="执行结束",
                    titleEn="Run finished",
                    level="info",
                    link="/api-testing",
                    facts=[],
                )
            ]
        ),
    )
    _USED_PLUGIN_IDS.append(PLUGIN_ID)


# ----------------------------------------------------------------------
# 1. 身份服务窄读
# ----------------------------------------------------------------------
async def test_notification_project_members_roster() -> None:
    app = create_app()
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        uid = await _invite_member(admin, "roster-a@example.com", "名单成员甲")
        created = await admin.post("/api/v1/projects", json={"name": "名单窄读项目"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
        added = await admin.post(
            f"/api/v1/projects/{pid}/members", json={"name": "名单成员甲", "userId": uid}
        )
        assert added.status_code == 200, added.text
        # 建项目没带成员：加进来的第一名成员成为负责人。
        detail = await admin.get(f"/api/v1/projects/{pid}")
        assert detail.status_code == 200, detail.text
        owner_name = detail.json()["owner"]
    # 遗留成员行没有 user_id：名单里有这一行，但映射里只收挂得上账号的行。
    identity._project_members.setdefault(pid, []).append(ProjectMember(name="遗留成员"))
    assert identity.notification_project_members(pid) == {"名单成员甲": uid}
    # 跨租户与不存在的项目都是空字典：调用方只当「没有当事人」。
    assert identity.notification_project_members("other-tenant-proj") == {}
    assert identity.notification_project_members("ghost-project") == {}
    # 负责人窄读：整份替换成员前后各取一次，用来判断要不要补「成为项目负责人」。
    assert identity.notification_project_owner(pid) == owner_name
    assert identity.notification_project_owner("other-tenant-proj") == ""
    assert identity.notification_project_owner("ghost-project") == ""


async def test_notification_member_user_id_lookup() -> None:
    app = create_app()
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        uid_a = await _invite_member(admin, "lookup-a@example.com", "查找成员甲")
        uid_dup1 = await _invite_member(admin, "dup-1@example.com", "重名成员")
        uid_dup2 = await _invite_member(admin, "dup-2@example.com", "重名成员")
        created = await admin.post("/api/v1/projects", json={"name": "成员定位项目"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
        # 只给姓名：成员行由身份服务按显示名解析挂上 user_id。
        added = await admin.post(f"/api/v1/projects/{pid}/members", json={"name": "查找成员甲"})
        assert added.status_code == 200, added.text
    assert uid_dup2, "两名重名成员都在册"
    # 按 user_id / 显示名 / 邮箱（不分大小写）各一条正例。
    assert identity.notification_member_user_id(user_id=uid_a) == uid_a
    assert identity.notification_member_user_id(name="查找成员甲") == uid_a
    assert identity.notification_member_user_id(name="LOOKUP-A@example.com") == uid_a
    # project_id 非空：还要求这个人此时在该项目里。
    assert identity.notification_member_user_id(name="查找成员甲", project_id=pid) == uid_a
    assert identity.notification_member_user_id(user_id=uid_dup1, project_id=pid) == ""
    # 停用成员查不到（按 user_id 与按姓名都一样）。
    identity._users[uid_a]["status"] = "disabled"
    assert identity.notification_member_user_id(user_id=uid_a) == ""
    assert identity.notification_member_user_id(name="查找成员甲") == ""
    identity._users[uid_a]["status"] = "active"
    # 显示名重名有歧义：宁可漏发一条默认流转，也不发错人；user_id 仍能精确定位。
    assert identity.notification_member_user_id(name="重名成员") == ""
    assert identity.notification_member_user_id(user_id=uid_dup1) == uid_dup1
    # 不存在的账号与空参数都是空串。
    assert identity.notification_member_user_id(user_id="u-ghost") == ""
    assert identity.notification_member_user_id(name="") == ""


# ----------------------------------------------------------------------
# 2. 中间件取名单
# ----------------------------------------------------------------------
class _ObserveSpy:
    """observe_operation 的记录替身：只记 observation，返回全零（不触发任何投递）。"""

    def __init__(self) -> None:
        self.observations: list[dict[str, Any]] = []

    async def __call__(self, observation: dict[str, Any]) -> dict[str, Any]:
        self.observations.append(dict(observation))
        return {"matched": 0, "delivered": 0, "deduplicated": 0}


def _arm_capture(monkeypatch: pytest.MonkeyPatch, service: Any) -> _ObserveSpy:
    """把通知服务的 cares_about 预判换成「都关心」、observe_operation 换成记录替身。

    cares_about 现在要求有启用的规则订阅；ndf-dispatch 落地后默认去向路由零规则也关心。
    替身成真值让本节用例与两版语义都兼容，只驱动宿主的取名单与 observation 链路。
    """
    spy = _ObserveSpy()
    monkeypatch.setattr(service, "cares_about", lambda method, template: True)
    monkeypatch.setattr(service, "observe_operation", spy)
    return spy


async def _create_project_with_members(
    admin: AsyncClient, name: str, members: list[dict[str, Any]]
) -> str:
    created = await admin.post("/api/v1/projects", json={"name": name, "members": members})
    assert created.status_code == 200, created.text
    return str(created.json()["id"])


async def test_middleware_members_before_on_member_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    rt = app.state.runtime
    spy = _arm_capture(monkeypatch, rt.core.notifications)
    async with _new_client(app) as admin:
        uid_rm = await _invite_member(admin, "rm-a@example.com", "移除目标甲")
        uid_stay = await _invite_member(admin, "stay-a@example.com", "留任成员甲")
        pid = await _create_project_with_members(
            admin,
            "移除名单项目",
            [
                {"name": "移除目标甲", "userId": uid_rm},
                {"name": "留任成员甲", "userId": uid_stay},
            ],
        )
        spy.observations.clear()
        removed = await admin.delete(f"/api/v1/projects/{pid}/members/移除目标甲")
        assert removed.status_code == 200, removed.text
    assert len(spy.observations) == 1
    obs = spy.observations[0]
    assert (obs["method"], obs["template"]) == (
        "DELETE",
        "/api/v1/projects/{project_id}/members/{member_name}",
    )
    # 请求执行前的名单里被移除成员还挂着 user_id（事后已查不到，只能用请求前的名单）。
    roster = obs["members_before"][pid]
    assert roster.get("移除目标甲") == uid_rm
    assert roster.get("留任成员甲") == uid_stay
    # 单个移除不是整份替换：没有事后名单。
    assert not obs.get("members_after")


async def test_middleware_members_after_on_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    rt = app.state.runtime
    spy = _arm_capture(monkeypatch, rt.core.notifications)
    async with _new_client(app) as admin:
        uid_stay = await _invite_member(admin, "stay-b@example.com", "留任成员乙")
        uid_new = await _invite_member(admin, "new-b@example.com", "新进成员乙")
        pid = await _create_project_with_members(
            admin, "替换名单项目", [{"name": "留任成员乙", "userId": uid_stay}]
        )
        spy.observations.clear()
        replaced = await admin.put(
            f"/api/v1/projects/{pid}/members",
            json={
                "items": [
                    {"name": "留任成员乙", "userId": uid_stay},
                    {"name": "新进成员乙", "userId": uid_new},
                ]
            },
        )
        assert replaced.status_code == 200, replaced.text
    assert len(spy.observations) == 1
    obs = spy.observations[0]
    assert (obs["method"], obs["template"]) == ("PUT", "/api/v1/projects/{project_id}/members")
    assert obs["members_before"][pid].get("留任成员乙") == uid_stay
    assert "新进成员乙" not in obs["members_before"][pid]
    # 整份替换：成功后再取一次，键取自请求前取到的项目 id。
    assert set(obs["members_after"]) == {pid}
    assert obs["members_after"][pid].get("新进成员乙") == uid_new
    assert obs["members_after"][pid].get("留任成员乙") == uid_stay


async def test_middleware_project_create_has_no_roster(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    rt = app.state.runtime
    spy = _arm_capture(monkeypatch, rt.core.notifications)
    async with _new_client(app) as admin:
        created = await admin.post("/api/v1/projects", json={"name": "无名单项目"})
        assert created.status_code == 200, created.text
    assert len(spy.observations) == 1
    obs = spy.observations[0]
    # 项目创建不在 SUBJECT_ROUTES 里：没有名单可取，请求前后都是空。
    assert obs["members_before"] == {}
    assert obs["members_after"] == {}


async def test_middleware_project_create_with_members_captures_roster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """新建项目内联成员：项目 id 从成功响应取，成功后读名单与负责人供合成「被加入项目」。"""
    app = create_app()
    rt = app.state.runtime
    spy = _arm_capture(monkeypatch, rt.core.notifications)
    async with _new_client(app) as admin:
        uid = await _invite_member(admin, "create-roster-a@example.com", "建项成员甲")
        spy.observations.clear()
        created = await admin.post(
            "/api/v1/projects",
            json={"name": "建项带人项目", "members": [{"name": "建项成员甲", "userId": uid}]},
        )
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
    assert len(spy.observations) == 1
    obs = spy.observations[0]
    assert (obs["method"], obs["template"]) == ("POST", "/api/v1/projects")
    assert obs["created_project_id"] == pid
    assert obs["members_before"] == {}
    assert obs["members_after"] == {pid: {"建项成员甲": uid}}
    assert obs["owners_before"] == {}
    assert obs["owners_after"] == {pid: "建项成员甲"}


async def test_middleware_failed_request_no_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    rt = app.state.runtime
    spy = _arm_capture(monkeypatch, rt.core.notifications)
    async with _new_client(app) as admin:
        uid_first = await _invite_member(admin, "first-c@example.com", "首任成员丙")
        uid_last = await _invite_member(admin, "last-c@example.com", "末任成员丙")
        pid = await _create_project_with_members(
            admin,
            "失败请求项目",
            [
                {"name": "首任成员丙", "userId": uid_first},
                {"name": "末任成员丙", "userId": uid_last},
            ],
        )
        removed = await admin.delete(f"/api/v1/projects/{pid}/members/首任成员丙")
        assert removed.status_code == 200, removed.text
        spy.observations.clear()
        # 项目只剩 1 名成员时再移除 → 400（项目至少需要保留 1 名成员）。
        denied = await admin.delete(f"/api/v1/projects/{pid}/members/末任成员丙")
        assert denied.status_code == 400, denied.text
        # 失败请求没有成功的写操作：不产生 observation（请求前的纯内存预读允许发生）。
        assert spy.observations == []


# ----------------------------------------------------------------------
# 3. 个人设置的项目级插件集合
# ----------------------------------------------------------------------
async def test_preferences_plugin_event_platform_vs_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app()
    rt = app.state.runtime
    _register_probe_plugin()
    # 内存模式注册表里没有这个插件：放一个最小清单条目（kind=module，非核心），让真实的作用域判定跑通。
    rt.registry[PLUGIN_ID] = SimpleNamespace(manifest=PluginManifest(id=PLUGIN_ID, name="宿主探针插件"))
    event_key = f"{PLUGIN_ID}/run.finished"

    def _event_entry(view: dict[str, Any]) -> dict[str, Any]:
        return {item["key"]: item for item in view["events"]}[event_key]

    async with _new_client(app) as client:
        # 平台级（清单默认放置）：scope == "platform"、projects == {}。
        view = (await client.get("/api/v1/notifications/me/preferences")).json()
        entry = _event_entry(view)
        assert entry["scope"] == "platform"
        assert entry["projects"] == {}

    # 导航覆盖把插件设成项目级：scope == "project"、带 projects 覆盖。
    async def _project_override(tenant_id: str) -> dict[str, dict[str, Any]]:
        return {PLUGIN_ID: {"scope": "project", "mode": "group"}}

    monkeypatch.setattr(rt.plugin_nav_store, "list_for_tenant_async", _project_override)
    async with _new_client(app) as client:
        view = (await client.get("/api/v1/notifications/me/preferences")).json()
        entry = _event_entry(view)
        assert entry["scope"] == "project"
        assert isinstance(entry["projects"], dict)


async def test_preferences_survives_unreadable_nav_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """覆盖读不到（ServiceError）：接口不报错，按清单默认放置算——只影响事件列在哪一栏。"""
    app = create_app()
    rt = app.state.runtime
    _register_probe_plugin()
    rt.registry[PLUGIN_ID] = SimpleNamespace(manifest=PluginManifest(id=PLUGIN_ID, name="宿主探针插件"))

    async def _raise(tenant_id: str) -> dict[str, dict[str, Any]]:
        raise ServiceError("nav_store_unavailable", "导航覆盖暂不可读", http_status=503)

    monkeypatch.setattr(rt.plugin_nav_store, "list_for_tenant_async", _raise)
    async with _new_client(app) as client:
        view = (await client.get("/api/v1/notifications/me/preferences")).json()
        entry = {item["key"]: item for item in view["events"]}[f"{PLUGIN_ID}/run.finished"]
        assert entry["scope"] == "platform"
        assert entry["projects"] == {}


async def test_preferences_tolerates_stale_plugin_event_registration() -> None:
    """事件还在目录、插件本体已经不在册（卸载 / reload 的注销宽限窗口）：接口不报错，按平台级算。

    reconcile 对消失的插件有注销宽限：窗口内 plugin_ids_with_events() 会给出解析不到的 id，
    项目级集合的逐个解析必须吞掉 plugin_not_found，不能让一个过期 id 打挂整个偏好接口。
    """
    app = create_app()
    _register_probe_plugin()
    # 故意不放 rt.registry：PLUGIN_ID 解析不到。
    async with _new_client(app) as client:
        view = (await client.get("/api/v1/notifications/me/preferences")).json()
        entry = {item["key"]: item for item in view["events"]}[f"{PLUGIN_ID}/run.finished"]
        assert entry["scope"] == "platform"
        assert entry["projects"] == {}
        # 存量行为不受影响：平台事件照常在目录里。
        assert "tool_approval.requested" in {
            item["key"] for item in view["events"]
        }
