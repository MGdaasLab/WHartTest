"""个人通知设置（GET / PUT /api/v1/notifications/me/preferences）回归（docs/NOTIFICATIONS.md §12.3）。

覆盖：
1. GET 默认形态：站内信恒选；邮件可用性（平台没建通道 / 成员没邮箱）；带默认受众的事件目录
   （每项带 ``scope`` 与 ``self``，平台级事件的 ``projects`` 恒为空；``tool_approval.requested`` 恒在，
   插件事件按租户的项目级集合落栏）；projects 只含本人可见的进行中项目；
2. PUT 合并语义：channels 整体替换（站内信必须保留、必须可用），events 逐键整条替换（null 恢复默认），
   非法提交回 400 ``notification_preference_invalid``（``data.field`` + ``data.reason``），
   与默认等价的条目不落库；模式只有 ``own`` / ``off``（``all`` 拒绝）；
   平台级事件不接受项目覆盖（``not_project_scoped``）；
3. PG 真实落表与重启存活（postgres_test_dsn，无 PG 自动 skip）；
4. ``project_visible_to_user``：管理员 / 普通成员 / 停用成员 / 跨租户 / 不存在的成员或项目。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import PluginNotificationEventSpec, ServiceError
from wharttest_server import create_app
from wharttest_services.notifications.catalog import (
    register_plugin_events,
    specs_from_manifest,
    unregister_plugin_events,
)

PWD = "Notify#2026"

# 邮件通道的最小可用配置（与 tests/test_notifications.py 的 _EMAIL_CONFIG 同口径）。
_EMAIL_CONFIG: dict[str, Any] = {
    "host": "smtp.example.com",
    "port": 465,
    "security": "ssl",
    "username": "qa",
    "password": "smtp-pass-2026",
    "fromAddress": "qa-noreply@example.com",
    "fromName": "WHartTest 通知",
    "recipients": ["oncall@example.com"],
}


# ----------------------------------------------------------------------
# 辅助
# ----------------------------------------------------------------------
def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _invite_member(
    admin: AsyncClient, email: str, display: str, role_code: str = "prefmember"
) -> str:
    """建一个只读角色并邀请成员，返回成员 id（成员登录密码为 PWD）。角色已存在时复用。"""
    created = await admin.post(
        "/api/v1/roles",
        json={
            "name": role_code,
            "code": role_code,
            "permissions": ["project.view"],
            "assignable": True,
        },
    )
    assert created.status_code in (200, 409), created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={"email": email, "displayName": display, "role": role_code, "initialPassword": PWD},
    )
    assert invited.status_code == 200, invited.text
    return str(invited.json()["id"])


async def _create_email_channel(client: AsyncClient, name: str = "邮件通道") -> dict[str, Any]:
    resp = await client.post(
        "/api/v1/notifications/channels",
        json={"kind": "email", "name": name, "config": dict(_EMAIL_CONFIG)},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _channels_by_key(view: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["key"]: item for item in view["channels"]}


def _events_by_key(view: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["key"]: item for item in view["events"]}


_USED_PLUGIN_IDS: list[str] = []


@pytest.fixture(autouse=True)
def _isolate_plugin_registry() -> Any:
    """事件目录是模块级状态：本文件登记的插件事件用完即注销，不漏进同进程的其他用例。"""
    yield
    while _USED_PLUGIN_IDS:
        unregister_plugin_events(_USED_PLUGIN_IDS.pop())


def _register_plugin(plugin_id: str, plugin_name: str) -> None:
    register_plugin_events(
        plugin_id,
        plugin_name,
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
    _USED_PLUGIN_IDS.append(plugin_id)


# ----------------------------------------------------------------------
# 1. GET 默认形态
# ----------------------------------------------------------------------
# 目录里带默认受众的静态事件（11 个）：个人设置只列这些 + tool_approval.requested + 插件事件。
_STATIC_SUBJECT_EVENTS = {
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


async def test_get_preferences_default_shape() -> None:
    app = create_app()
    service = app.state.runtime.core.notifications
    async with _new_client(app) as client:
        view = (await client.get("/api/v1/notifications/me/preferences")).json()
        channels = _channels_by_key(view)
        # 个人「提醒方式」只有站内信与邮件；站内信恒选恒可用，没建邮件通道时邮件不可用。
        assert set(channels) == {"inapp", "email"}
        inapp, email = channels["inapp"], channels["email"]
        assert (inapp["selected"], inapp["available"], inapp["reason"]) == (True, True, "")
        assert inapp["label"] == {"zh": "站内信", "en": "In-app"}
        assert (email["selected"], email["available"], email["reason"]) == (
            False,
            False,
            "channel_disabled",
        )
        assert email["label"] == {"zh": "邮件", "en": "Email"}

        # 事件目录只列带默认受众的事件：11 个静态事件 + tool_approval.requested；subject=none 不出现。
        events = _events_by_key(view)
        assert _STATIC_SUBJECT_EVENTS <= set(events)
        assert "tool_approval.requested" in events
        for key in ("auth.login", "user.invited", "user.disabled", "role.updated", "project.created"):
            assert key not in events
        # 当事人文案与栏位：成员账号事件是平台栏、只给短文案；项目成员 / 生命周期事件是项目栏。
        updated = events["user.updated"]
        assert updated["scope"] == "platform"
        assert updated["self"] == {"zh": "成员信息已更新", "en": "Profile updated"}
        assert (updated["default"], updated["projects"]) == ("own", {})
        assert events["user.password_reset"]["self"] == {"zh": "密码已被重置", "en": "Password reset"}
        removed = events["project.member_removed"]
        assert removed["scope"] == "project"
        assert removed["self"] == {"zh": "被移出项目", "en": "Removed from project"}
        assert events["project.archived"]["scope"] == "project"
        # actor 类事件没有当事人文案：不带 self。
        tool = events["tool_approval.requested"]
        assert "self" not in tool
        assert tool["scope"] == "platform"
        assert (tool["default"], tool["projects"]) == ("own", {})
        assert tool["group"]["key"] == "approval"
        assert tool["group"]["label"]["zh"] == "审批"
        # 平台级事件的 projects 恒为空（目录里还没有项目级事件时全部如此）。
        assert all(item["projects"] == {} for item in events.values())

        # 插件事件登记后出现在目录里（分组取插件名）；路由层没传项目级插件集合时按平台栏放置。
        _register_plugin("com.x.api", "接口测试")
        view2 = (await client.get("/api/v1/notifications/me/preferences")).json()
        plugin_entry = _events_by_key(view2)["com.x.api/run.finished"]
        assert plugin_entry["scope"] == "platform"
        assert plugin_entry["group"] == {
            "key": "plugin:com.x.api",
            "label": {"zh": "接口测试", "en": "接口测试"},
        }
        # 路由层算好「项目级插件集合」后传进来：插件事件落到项目栏、projects 有值。
        scoped_view = service.preference_view(
            tenant_id="t-1",
            user_id="u-admin",
            user_email="admin@admin.com",
            projects=[],
            project_scoped_plugins=frozenset({"com.x.api"}),
        )
        scoped_entry = _events_by_key(scoped_view)["com.x.api/run.finished"]
        assert scoped_entry["scope"] == "project"
        assert scoped_entry["projects"] == {}
        assert "self" not in scoped_entry
        unregister_plugin_events("com.x.api")
        view3 = (await client.get("/api/v1/notifications/me/preferences")).json()
        assert "com.x.api/run.finished" not in _events_by_key(view3)


async def test_get_preferences_projects_only_active() -> None:
    app = create_app()
    async with _new_client(app) as client:
        created = await client.post("/api/v1/projects", json={"name": "通知项目列表用例"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
        view = (await client.get("/api/v1/notifications/me/preferences")).json()
        projects = [(item["id"], item["name"]) for item in view["projects"]]
        assert pid in {item_id for item_id, _name in projects}, "进行中的项目在列表里"
        # 有序（按名称、id 排序），前端拿到即可直接渲染选择器。
        assert projects == sorted(projects, key=lambda item: (item[1], item[0]))
        archived = await client.post(f"/api/v1/projects/{pid}/archive")
        assert archived.status_code == 200, archived.text
        after = (await client.get("/api/v1/notifications/me/preferences")).json()["projects"]
        assert pid not in {item["id"] for item in after}, "归档项目不进项目选择器"


async def test_email_option_availability_follows_channel_and_member_email() -> None:
    app = create_app()
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        uid_with = await _invite_member(admin, "hasemail@example.com", "有邮箱成员")
        uid_no = await _invite_member(admin, "noemail@example.com", "无邮箱成员")
        await _create_email_channel(admin)
    async with _new_client(app) as member_with:
        await _login(member_with, "hasemail@example.com", PWD)
        channels = _channels_by_key(
            (await member_with.get("/api/v1/notifications/me/preferences")).json()
        )
        assert (channels["email"]["available"], channels["email"]["reason"]) == (True, "")
    # 会话身份每请求按成员记录解析：先登录（邮箱还在），再清空邮箱，GET 即按「没有邮箱」渲染。
    async with _new_client(app) as member_no:
        await _login(member_no, "noemail@example.com", PWD)
        identity._users[uid_no]["email"] = ""
        channels = _channels_by_key(
            (await member_no.get("/api/v1/notifications/me/preferences")).json()
        )
        assert (channels["email"]["available"], channels["email"]["reason"]) == (False, "no_email")
        assert (channels["inapp"]["available"], channels["inapp"]["selected"]) == (True, True)
    assert uid_with, "邀请的两名成员都在册"


# ----------------------------------------------------------------------
# 2. PUT 合并语义与校验
# ----------------------------------------------------------------------
async def test_put_channels_merge_and_persist() -> None:
    app = create_app()
    service = app.state.runtime.core.notifications
    async with _new_client(app) as admin:
        # 通道没建时选邮件 -> channel_unavailable。
        denied = await admin.put(
            "/api/v1/notifications/me/preferences", json={"channels": ["email", "inapp"]}
        )
        assert (denied.status_code, denied.json()["code"]) == (400, "notification_preference_invalid")
        assert (denied.json()["data"]["field"], denied.json()["data"]["reason"]) == (
            "channels",
            "channel_unavailable",
        )
        # Webhook 即使启用了也不是个人提醒方式。
        hook = await admin.post(
            "/api/v1/notifications/channels",
            json={
                "kind": "webhook",
                "name": "群机器人",
                "config": {"url": "https://hooks.example.com/robot/send?access_token=abcd1234"},
            },
        )
        assert hook.status_code == 200, hook.text
        denied_hook = await admin.put(
            "/api/v1/notifications/me/preferences", json={"channels": ["inapp", "webhook"]}
        )
        assert (denied_hook.status_code, denied_hook.json()["data"]["reason"]) == (
            400,
            "channel_unavailable",
        )
        # 缺站内信 -> 400 field=channels。
        no_inapp = await admin.put(
            "/api/v1/notifications/me/preferences", json={"channels": ["email"]}
        )
        assert (no_inapp.status_code, no_inapp.json()["data"]["field"]) == (400, "channels")

        channel = await _create_email_channel(admin)
        assert channel["enabled"] is True
        ok = await admin.put(
            "/api/v1/notifications/me/preferences", json={"channels": ["email", "inapp"]}
        )
        assert ok.status_code == 200, ok.text
        channels = _channels_by_key(ok.json())
        assert (channels["inapp"]["selected"], channels["email"]["selected"]) == (True, True)
        # 服务状态与下一次 GET 一致。
        assert service._prefs[("t-1", "u-admin")]["channels"] == ["inapp", "email"]
        again = (await admin.get("/api/v1/notifications/me/preferences")).json()
        assert _channels_by_key(again)["email"]["selected"] is True
        # 重复保存 created_at 不漂移；回到默认（只勾站内信）后内存态被清掉。
        created_before = service._prefs_created[("t-1", "u-admin")]
        await admin.put("/api/v1/notifications/me/preferences", json={"channels": ["inapp"]})
        assert service._prefs_created[("t-1", "u-admin")] == created_before
        assert ("t-1", "u-admin") not in service._prefs


async def test_put_events_merge_replace_and_reset() -> None:
    app = create_app()
    # 再登记一个插件事件：验证「没出现的键保持不变」需要至少两条业务事件。
    _register_plugin("com.x.api", "接口测试")
    async with _new_client(app) as client:
        base = "/api/v1/notifications/me/preferences"
        seeded = await client.put(
            base,
            json={
                "events": {
                    "tool_approval.requested": {"default": "off", "projects": {}},
                    "project.member_removed": {"default": "off"},
                }
            },
        )
        assert seeded.status_code == 200, seeded.text
        events = _events_by_key(seeded.json())
        assert (events["tool_approval.requested"]["default"], events["tool_approval.requested"]["projects"]) == (
            "off",
            {},
        )
        assert events["project.member_removed"]["default"] == "off"

        # 同键整条替换：default 与覆盖都按提交值落地；未提交的键保持不变。
        # （覆盖只保留「与该条 default 不同」的值：default=off 时只有非 off 的覆盖才有意义。）
        override = await client.put(
            base,
            json={"events": {"project.member_removed": {"default": "off", "projects": {"ecommerce": "own"}}}},
        )
        assert override.status_code == 200, override.text
        events = _events_by_key(override.json())
        removed = events["project.member_removed"]
        assert (removed["default"], removed["projects"]) == ("off", {"ecommerce": "own"})
        assert events["tool_approval.requested"]["default"] == "off"

        # null = 恢复默认：条目回到缺省形态，别的键照旧。
        reset = await client.put(base, json={"events": {"tool_approval.requested": None}})
        assert reset.status_code == 200, reset.text
        events = _events_by_key(reset.json())
        tool = events["tool_approval.requested"]
        assert (tool["default"], tool["projects"]) == ("own", {})
        assert events["project.member_removed"]["projects"] == {"ecommerce": "own"}

        # PUT 响应与 GET 同形状：projects 由路由补回。
        assert reset.json()["projects"] == (await client.get(base)).json()["projects"]


async def test_concurrent_preferences_updates_stay_consistent() -> None:
    """同一成员两个并发保存（一个改 channels、一个改 events）：都不抛错、落库恰好一行、状态自洽。

    读-合并-写在同一把 ``_config_lock`` 内完成，两个写必然串行；这里不断言最终组合是哪一种，
    只断言一致性：store 行与内存态互洽、created_at 不漂移、再 GET 由同一份规范形态推导。
    """
    app = create_app()
    service = app.state.runtime.core.notifications
    async with _new_client(app) as admin:
        await _create_email_channel(admin)
        results = await asyncio.gather(
            service.update_preferences_async(
                tenant_id="t-1",
                user_id="u-admin",
                user_email="admin@admin.com",
                payload={"channels": ["email", "inapp"]},
                projects_visible=lambda _project_id: True,
            ),
            service.update_preferences_async(
                tenant_id="t-1",
                user_id="u-admin",
                user_email="admin@admin.com",
                payload={"events": {"tool_approval.requested": {"default": "off"}}},
                projects_visible=lambda _project_id: True,
            ),
        )
        assert len(results) == 2, "两个并发写都没有抛错（gather 会先抛出第一个异常）"
        rows = [row for row in service.store.load_preferences() if row["user_id"] == "u-admin"]
        assert len(rows) == 1, "该成员在 store 里恰好一行"
        saved = service._prefs.get(("t-1", "u-admin"))
        assert saved is not None
        assert json.loads(rows[0]["prefs_json"]) == saved, "store 行与内存态一致"
        # created_at 不漂移：内存记录的创建时间与落库行一致。
        assert service._prefs_created[("t-1", "u-admin")] == rows[0]["created_at"]
        # 再 GET 与内存态互洽（渠道 selected、事件 default 都从同一份规范形态推导）。
        view = (await admin.get("/api/v1/notifications/me/preferences")).json()
        channels = _channels_by_key(view)
        assert channels["inapp"]["selected"] is True
        assert channels["email"]["selected"] == ("email" in saved["channels"])
        events = _events_by_key(view)
        assert events["tool_approval.requested"]["default"] == (
            saved.get("events", {}).get("tool_approval.requested", {}).get("default") or "own"
        )


async def test_null_restores_default_for_offline_plugin_event() -> None:
    """已下线（注销）的插件事件：GET 看不见，但提交 null 仍能退订（WHTEST-928）；非 null 值仍拒。"""
    app = create_app()
    service = app.state.runtime.core.notifications
    _register_plugin("com.x.off", "下线插件")
    async with _new_client(app) as client:
        # 先把插件事件静音（落库）。
        ok = await client.put(
            "/api/v1/notifications/me/preferences",
            json={"events": {"com.x.off/run.finished": {"default": "off"}}},
        )
        assert ok.status_code == 200, ok.text
        assert ("t-1", "u-admin") in service._prefs
        # 插件停用：事件从目录注销，GET 的事件列表里没有它，但存量开关还在。
        unregister_plugin_events("com.x.off")
        view = (await client.get("/api/v1/notifications/me/preferences")).json()
        assert "com.x.off/run.finished" not in _events_by_key(view)
        assert "com.x.off/run.finished" in service._prefs[("t-1", "u-admin")]["events"]
        # 提交 null 恢复默认：200，这条记录从库里（与服务状态）消失。
        reset = await client.put(
            "/api/v1/notifications/me/preferences",
            json={"events": {"com.x.off/run.finished": None}},
        )
        assert reset.status_code == 200, reset.text
        assert ("t-1", "u-admin") not in service._prefs
        # 非 null 值给这个未登记的键仍然是 400 unknown_event。
        denied = await client.put(
            "/api/v1/notifications/me/preferences",
            json={"events": {"com.x.off/run.finished": {"default": "off"}}},
        )
        assert (denied.status_code, denied.json()["data"]["reason"]) == (400, "unknown_event")


async def test_put_events_validation_reasons() -> None:
    app = create_app()
    async with _new_client(app) as client:
        base = "/api/v1/notifications/me/preferences"

        async def _put(events: Any) -> dict[str, Any]:
            resp = await client.put(base, json={"events": events})
            body = resp.json()
            assert (resp.status_code, body["code"]) == (400, "notification_preference_invalid"), body
            return body

        unknown_event = await _put({"ghost/event": {"default": "off"}})
        assert unknown_event["data"]["reason"] == "unknown_event"

        unknown_project = await _put(
            {"project.member_removed": {"projects": {"ghost-project": "own"}}}
        )
        assert unknown_project["data"]["reason"] == "unknown_project"

        invalid_mode = await _put({"tool_approval.requested": {"default": "sometimes"}})
        assert invalid_mode["data"]["reason"] == "invalid"

        # 「收项目内全部」已下线：作为模式值提交一律按非法拒绝。
        rejected_all = await _put({"tool_approval.requested": {"default": "all"}})
        assert rejected_all["data"]["reason"] == "invalid"

        # 平台级事件不接受项目覆盖。
        not_scoped = await _put({"tool_approval.requested": {"projects": {"ecommerce": "off"}}})
        assert not_scoped["data"]["reason"] == "not_project_scoped"

        not_a_dict = await _put(["tool_approval.requested"])
        assert (not_a_dict["data"]["field"], not_a_dict["data"]["reason"]) == ("events", "invalid")

        flood = {f"ghost/e{i}": {"default": "off"} for i in range(201)}
        too_many = await _put(flood)
        assert too_many["data"]["reason"] == "too_many_events"


async def test_noop_submission_does_not_persist_prefs() -> None:
    app = create_app()
    service = app.state.runtime.core.notifications
    async with _new_client(app) as client:
        assert ("t-1", "u-admin") not in service._prefs
        noop = await client.put(
            "/api/v1/notifications/me/preferences",
            json={"events": {"tool_approval.requested": {"default": "own", "projects": {}}}},
        )
        assert noop.status_code == 200, noop.text
        assert ("t-1", "u-admin") not in service._prefs, "与默认等价的条目不落库"
        view = (await client.get("/api/v1/notifications/me/preferences")).json()
        assert _events_by_key(view)["tool_approval.requested"]["default"] == "own"
    # payload 不是 dict 时按 {} 处理（等于什么都不改）：服务被绕过路由直调时也不炸。
    view = service.update_preferences(
        tenant_id="t-1",
        user_id="u-admin",
        user_email="admin@admin.com",
        payload="junk",  # type: ignore[arg-type]
        projects_visible=lambda _project_id: True,
    )
    assert _events_by_key(view)["tool_approval.requested"]["default"] == "own"
    assert ("t-1", "u-admin") not in service._prefs


async def test_member_sees_only_own_projects_and_subscribes() -> None:
    app = create_app()
    service = app.state.runtime.core.notifications
    _register_plugin("com.x.member", "成员插件")
    plugin_key = "com.x.member/run.finished"
    async with _new_client(app) as admin:
        uid = await _invite_member(admin, "member1@example.com", "通知成员")
        created = await admin.post("/api/v1/projects", json={"name": "通知隔离项目"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
    async with _new_client(app) as member:
        await _login(member, "member1@example.com", PWD)
        view = (await member.get("/api/v1/notifications/me/preferences")).json()
        assert pid not in {item["id"] for item in view["projects"]}, "不参与的项目不进选择器"
        # 平台级事件不接受项目覆盖（tool_approval.requested 是平台栏）。
        denied = await member.put(
            "/api/v1/notifications/me/preferences",
            json={"events": {"tool_approval.requested": {"projects": {pid: "off"}}}},
        )
        assert (denied.status_code, denied.json()["data"]["reason"]) == (400, "not_project_scoped")
    # 项目级插件事件的覆盖由服务层校验（路由层算好 project_scoped_plugins 后传进来）：
    # 提交不参与的项目回 unknown_project；参与后（projects_visible 放行）同一提交通过。
    with pytest.raises(ServiceError) as excinfo:
        service.update_preferences(
            tenant_id="t-1",
            user_id=uid,
            user_email="member1@example.com",
            payload={"events": {plugin_key: {"projects": {pid: "off"}}}},
            projects_visible=lambda _project_id: False,
            project_scoped_plugins=frozenset({"com.x.member"}),
        )
    assert (excinfo.value.data or {}).get("reason") == "unknown_project"
    view = service.update_preferences(
        tenant_id="t-1",
        user_id=uid,
        user_email="member1@example.com",
        payload={"events": {plugin_key: {"projects": {pid: "off"}}}},
        projects_visible=lambda project_id: project_id == pid,
        project_scoped_plugins=frozenset({"com.x.member"}),
    )
    entry = _events_by_key(view)[plugin_key]
    assert (entry["scope"], entry["projects"]) == ("project", {pid: "off"})


# ----------------------------------------------------------------------
# 3. PG 真实落表与重启存活
# ----------------------------------------------------------------------
async def test_preferences_survive_restart_in_postgres(postgres_test_dsn: str) -> None:
    from wharttest_server.runtime import PlatformRuntime

    key = ("t-1", "u-admin")
    first = PlatformRuntime(database_url=postgres_test_dsn)
    app = create_app(first)
    async with _new_client(app) as client:
        await _create_email_channel(client)
        put = await client.put(
            "/api/v1/notifications/me/preferences",
            json={
                "channels": ["email", "inapp"],
                "events": {"tool_approval.requested": {"default": "off"}},
            },
        )
        assert put.status_code == 200, put.text
        assert first.core.notifications._prefs[key]["channels"] == ["inapp", "email"]
        created_first = first.core.notifications._prefs_created[key]
    await first.stop()

    # 模拟重启：偏好随配置一起从 PG 载入，个人开关在第二个运行时里原样可用。
    second = PlatformRuntime(database_url=postgres_test_dsn)
    app2 = create_app(second)
    service2 = second.core.notifications
    async with _new_client(app2) as client:
        view = (await client.get("/api/v1/notifications/me/preferences")).json()
        channels = _channels_by_key(view)
        assert (channels["email"]["selected"], channels["email"]["available"]) == (True, True)
        assert _events_by_key(view)["tool_approval.requested"]["default"] == "off"
        assert service2._prefs[key]["events"]["tool_approval.requested"]["default"] == "off"
        # 再次保存沿用首行 created_at；恢复默认（channels 与事件条目都回默认）后内存态清空。
        await client.put(
            "/api/v1/notifications/me/preferences",
            json={"channels": ["inapp"], "events": {"tool_approval.requested": None}},
        )
        assert service2._prefs_created[key] == created_first
        assert key not in service2._prefs
    await second.stop()


# ----------------------------------------------------------------------
# 4. project_visible_to_user（不依赖请求上下文的项目可见性）
# ----------------------------------------------------------------------
def test_project_visible_to_user_rules() -> None:
    app = create_app()
    identity = app.state.runtime.core.identity
    # 管理员（角色权限含 '*'）全可见：默认管理员与内置 admin 角色成员。
    assert identity.project_visible_to_user("ecommerce", "u-admin") is True
    assert identity.project_visible_to_user("ecommerce", "u-user3") is True
    # 普通成员按成员名单可见（李四在四个演示项目里都是成员）。
    assert identity.project_visible_to_user("ecommerce", "u-tester") is True
    assert identity.project_visible_to_user("growth", "u-tester") is True
    # 跨租户项目不可见。
    assert identity.project_visible_to_user("other-tenant-proj", "u-tester") is False
    # 不存在的项目 / 成员不可见。
    assert identity.project_visible_to_user("ghost-project", "u-tester") is False
    assert identity.project_visible_to_user("ecommerce", "u-ghost") is False
    # 停用成员不可见。
    identity._users["u-tester"]["status"] = "disabled"
    assert identity.project_visible_to_user("ecommerce", "u-tester") is False
    identity._users["u-tester"]["status"] = "active"
    assert identity.project_visible_to_user("ecommerce", "u-tester") is True


async def test_project_visible_to_user_member_list_branch() -> None:
    app = create_app()
    identity = app.state.runtime.core.identity
    async with _new_client(app) as admin:
        uid = await _invite_member(admin, "creator@example.com", "名单成员")
        created = await admin.post("/api/v1/projects", json={"name": "名单与负责人用例"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
    # 既不是创建者（管理员建的）也不在名单里 -> 不可见；管理员自己全可见。
    assert identity.project_visible_to_user(pid, uid) is False
    assert identity.project_visible_to_user(pid, "u-admin") is True
    async with _new_client(app) as admin:
        added = await admin.post(
            f"/api/v1/projects/{pid}/members", json={"name": "名单成员", "userId": uid}
        )
        assert added.status_code == 200, added.text
    # 单成员项目里该成员即 owner：成员名单的 user_id 分支命中。
    assert identity.project_visible_to_user(pid, uid) is True
