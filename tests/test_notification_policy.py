"""平台通知策略（GET / PUT /api/v1/notifications/policy，docs/NOTIFICATIONS.md §15）回归。

覆盖：
1. 视图默认形态：只列带默认受众的事件、全部 ``enabled`` 为真、按目录顺序、subject / group /
   label / self 正确；本租户引用该事件的规则出现在 ``rules`` 里（停用的也列，带 ``enabled``）；
2. 关掉某一类：视图反映开关；默认流转经完整中间件闭环发不出去（当事人有值）；订阅它的
   管理员规则照常触发；个人设置 ``GET /me/preferences`` 不再列出该事件、非 ``null`` 提交回
   400（``unknown_event``）、``null`` 仍被接受；重新打开后默认流转与个人设置条目都恢复；
3. 关掉之后当事人有值但零规则：``submit_event_async`` 返回 ``{"matched": 1, "delivered": 0,
   "deduplicated": 0}``、不写任何投递记录（不能被接入闸算成丢弃）；
4. 校验：``events`` 不是字典 / 键不是字符串 / 值不是布尔 / 键不在目录 / 键没有默认受众 →
   400 ``notification_policy_invalid``（``data.field = "events"``）；空字典 200；
5. 权限：不持 ``notification.manage`` 的成员 PUT → 403；持 ``notification.view`` 的成员
   GET → 200、PUT → 403；个人收件箱不受影响；
6. 租户隔离：A 租户关掉不影响 B 租户；
7. 迁移链：0016 是 0015 之后的对齐节点，DDL 里有这张表；
8. PG 落表与重启存活（postgres_test_dsn，无 PG 自动 skip）：关掉 → 新建运行时读到仍是关的。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_services.notifications import CoreNotificationService
from wharttest_services.notifications.catalog import all_events
from wharttest_services.notifications.events import OperationEvent
from wharttest_services.persistence import CORE_SCHEMA_DDL

ADMIN_PWD = "123456"
PWD = "Notify#2026"
ADMIN_EMAIL = "admin@admin.com"
ROLE_CODE = "policy_member"

POLICY_PATH = "/api/v1/notifications/policy"


# ----------------------------------------------------------------------
# 辅助（与 tests/test_notifications.py / test_notification_default_flow_api.py 同口径）
# ----------------------------------------------------------------------
def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _provision(admin: AsyncClient, role_code: str, permissions: list[str], email: str) -> str:
    created = await admin.post(
        "/api/v1/roles",
        json={"name": role_code, "code": role_code, "permissions": permissions, "assignable": True},
    )
    assert created.status_code in (200, 409), created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": role_code,
            "initialPassword": PWD,
        },
    )
    assert invited.status_code == 200, invited.text
    return str(invited.json()["id"])


async def _invite_member(admin: AsyncClient, email: str, display: str) -> str:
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
    """随项目一次性建成员（project.created 没有默认受众、成员是内联建进来的：全程零通知）。"""
    created = await admin.post("/api/v1/projects", json={"name": name, "members": members})
    assert created.status_code == 200, created.text
    return str(created.json()["id"])


async def _add_rule(client: AsyncClient, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "channels": ["inapp"],
        "recipients": {"mode": "users", "users": ["u-admin"]},
        "dedupeMinutes": 0,
    }
    payload.update(overrides)
    resp = await client.post("/api/v1/notifications/rules", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _set_policy(client: AsyncClient, events: Any) -> Any:
    return await client.put(POLICY_PATH, json={"events": events})


async def _inbox(client: AsyncClient) -> dict[str, Any]:
    resp = await client.get("/api/v1/notifications/me")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _items_by_key(view: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["key"]: item for item in view["items"]}


# ----------------------------------------------------------------------
# 1. 视图默认形态
# ----------------------------------------------------------------------
async def test_policy_view_default_shape() -> None:
    app = create_app()
    async with _new_client(app) as admin:
        view = (await admin.get(POLICY_PATH)).json()
    items = view["items"]
    catalog_order = [spec.key for spec in all_events() if spec.has_default_audience]
    assert [item["key"] for item in items] == catalog_order, "只列带默认受众的事件，按目录顺序"
    assert all(item["enabled"] is True for item in items), "没有策略行 = 默认流转开着"
    assert all(item["rules"] == [] for item in items)
    by_key = _items_by_key(view)
    assert by_key["project.archived"] == {
        "key": "project.archived",
        "group": "project",
        "label": {"zh": "归档项目", "en": "Project archived"},
        "self": {"zh": "项目已归档", "en": "Project archived"},
        "subject": "project_members",
        "enabled": True,
        "rules": [],
    }
    assert by_key["user.updated"]["subject"] == "target_user"
    assert by_key["tool_approval.requested"]["subject"] == "actor"
    # actor 类事件没有当事人文案：self 给空串对，形状恒定。
    assert by_key["tool_approval.requested"]["self"] == {"zh": "", "en": ""}
    for key in ("user.invited", "role.updated", "project.created", "auth.login_failed"):
        assert key not in by_key, "没有默认受众的事件不出现在策略表里"


async def test_policy_view_lists_subscribing_rules_including_disabled() -> None:
    app = create_app()
    async with _new_client(app) as admin:
        active = await _add_rule(admin, name="归档转发", events=["project.archived"])
        disabled = await _add_rule(
            admin, name="停用的归档规则", events=["project.archived"], enabled=False
        )
        other = await _add_rule(admin, name="别的规则", events=["user.invited"])
        view = (await admin.get(POLICY_PATH)).json()
    archived = _items_by_key(view)["project.archived"]
    listed = {rule["id"]: rule for rule in archived["rules"]}
    assert set(listed) == {active["id"], disabled["id"]}, "停用的规则也列出来"
    assert listed[active["id"]] == {"id": active["id"], "name": "归档转发", "enabled": True}
    assert listed[disabled["id"]] == {"id": disabled["id"], "name": "停用的归档规则", "enabled": False}
    # 只订阅没有默认受众事件的规则不出现（这类事件不在策略表里）。
    assert other["id"] not in listed


# ----------------------------------------------------------------------
# 2. 关掉与重开：默认流转停、规则照发、个人设置联动
# ----------------------------------------------------------------------
async def test_disabled_event_stops_default_flow_but_rules_still_fire() -> None:
    app = create_app()
    service = app.state.runtime.core.notifications
    async with _new_client(app) as admin, _new_client(app) as member_a, _new_client(app) as member_b:
        uid_a = await _invite_member(admin, "pol-arc-a@example.com", "策略成员甲")
        uid_b = await _invite_member(admin, "pol-arc-b@example.com", "策略成员乙")
        put = await _set_policy(admin, {"project.archived": False})
        assert put.status_code == 200, put.text
        assert _items_by_key(put.json())["project.archived"]["enabled"] is False
        # 操作人 id 随写请求落库。
        assert service._policy[("t-1", "project.archived")]["updated_by"] == "u-admin"

        # 个人设置联动：事件从列表消失，非 null 提交按未知事件拒绝，null 仍被接受。
        prefs = (await admin.get("/api/v1/notifications/me/preferences")).json()
        assert "project.archived" not in {item["key"] for item in prefs["events"]}
        denied = await admin.put(
            "/api/v1/notifications/me/preferences",
            json={"events": {"project.archived": {"default": "off"}}},
        )
        assert (denied.status_code, denied.json()["data"]["reason"]) == (400, "unknown_event")
        reset = await admin.put(
            "/api/v1/notifications/me/preferences", json={"events": {"project.archived": None}}
        )
        assert reset.status_code == 200, reset.text

        # 订阅该事件的管理员规则照常触发：策略只管默认流转。
        rule = await _add_rule(
            admin,
            name="归档广播",
            events=["project.archived"],
            recipients={"mode": "users", "users": [uid_a]},
        )
        pid_off = await _create_project(
            admin,
            "策略关闭归档A",
            [
                {"name": "策略成员甲", "userId": uid_a},
                {"name": "策略成员乙", "userId": uid_b},
            ],
        )
        archived = await admin.post(f"/api/v1/projects/{pid_off}/archive")
        assert archived.status_code == 200, archived.text
        await _login(member_a, "pol-arc-a@example.com", PWD)
        await _login(member_b, "pol-arc-b@example.com", PWD)
        inbox_a, inbox_b = await _inbox(member_a), await _inbox(member_b)
        # 建项目时的邀请通知照常在；关掉的只是归档事件的默认流转。
        archived_a = [row for row in inbox_a["items"] if row["event"] == "project.archived"]
        assert len(archived_a) == 1, "关掉默认流转后只剩规则那一封信"
        assert archived_a[0]["ruleId"] == rule["id"]
        assert archived_a[0]["payload"]["origin"] == "rule"
        assert not [row for row in inbox_b["items"] if row["event"] == "project.archived"], (
            "当事人的默认流转不再发出"
        )

        # 重新打开：默认流转恢复，个人设置里重新出现。
        reopened = await _set_policy(admin, {"project.archived": True})
        assert _items_by_key(reopened.json())["project.archived"]["enabled"] is True
        prefs = (await admin.get("/api/v1/notifications/me/preferences")).json()
        assert "project.archived" in {item["key"] for item in prefs["events"]}
        pid_on = await _create_project(
            admin,
            "策略重开归档B",
            [
                {"name": "策略成员甲", "userId": uid_a},
                {"name": "策略成员乙", "userId": uid_b},
            ],
        )
        archived = await admin.post(f"/api/v1/projects/{pid_on}/archive")
        assert archived.status_code == 200, archived.text
        inbox_a, inbox_b = await _inbox(member_a), await _inbox(member_b)
        by_title = {item["title"]: item for item in inbox_a["items"]}
        assert by_title["项目已归档：策略重开归档B"]["payload"]["origin"] == "personal"
        assert by_title["项目已归档：策略重开归档B"]["ruleId"] == ""
        # 规则那封信是关闭期间发的（重开后默认流转已覆盖甲的站内信，规则不再重复发）；
        # 规则路径的标题是「事件名：对象名」，不用当事人文案。
        assert by_title["归档项目：策略关闭归档A"]["payload"]["origin"] == "rule"
        archived_b = [row for row in inbox_b["items"] if row["event"] == "project.archived"]
        assert len(archived_b) == 1
        assert archived_b[0]["payload"]["origin"] == "personal"


# ----------------------------------------------------------------------
# 3. 关掉之后当事人有值但零规则：零 IO 空转
# ----------------------------------------------------------------------
async def test_disabled_event_with_no_rules_returns_matched_one_without_writes() -> None:
    service = CoreNotificationService()
    service.set_policy(tenant_id="t-1", events={"project.archived": False}, actor_id="u-x")
    event = OperationEvent(
        key="project.archived",
        tenant_id="t-1",
        actor_id="u-admin",
        actor_name="段先生",
        target_name="示例项目",
        project_id="p-1",
        subject_ids=("u-1", "u-2"),
    )
    result = await service.submit_event_async(event)
    assert result == {"matched": 1, "delivered": 0, "deduplicated": 0}, (
        "关掉后零规则也要按「投给了零个收件人」计，不能返回全零让接入闸算成丢弃"
    )
    assert service.store._memory_rows() == [], "零 IO 空转不写任何投递记录"


# ----------------------------------------------------------------------
# 4. 校验
# ----------------------------------------------------------------------
def test_policy_service_validation_rejects_bad_payloads() -> None:
    service = CoreNotificationService()
    for bad in (
        None,
        ["project.archived"],
        "events",
        {1: False},
        {"project.archived": "no"},
        {"project.archived": 1},
        {"project.archived": None},
        {"ghost.event": False},
        {"role.updated": False},
        {"user.invited": True},
    ):
        with pytest.raises(ServiceError) as excinfo:
            service.set_policy(tenant_id="t-1", events=bad, actor_id="u-x")
        error = excinfo.value
        assert (error.code, error.http_status) == ("notification_policy_invalid", 400), bad
        assert (error.data or {}).get("field") == "events", bad
    # 空字典合法（什么都不改）；合法键通过。
    assert len(service.set_policy(tenant_id="t-1", events={}, actor_id="u-x")["items"]) >= 11
    service.set_policy(tenant_id="t-1", events={"user.updated": False}, actor_id="u-x")
    assert service.default_flow_enabled("t-1", "user.updated") is False


async def test_policy_api_validation_rejects_bad_payloads() -> None:
    app = create_app()
    async with _new_client(app) as admin:
        for bad in (None, ["project.archived"], {"role.updated": False}, {"project.archived": "no"}):
            resp = await _set_policy(admin, bad)
            assert (resp.status_code, resp.json()["code"]) == (400, "notification_policy_invalid"), bad
            assert resp.json()["data"]["field"] == "events", bad
        # 不带 events 字段的请求体同样被拒。
        resp = await admin.put(POLICY_PATH, json={})
        assert (resp.status_code, resp.json()["code"]) == (400, "notification_policy_invalid")
        ok = await _set_policy(admin, {})
        assert ok.status_code == 200, ok.text
        assert len(ok.json()["items"]) >= 11


# ----------------------------------------------------------------------
# 5. 权限
# ----------------------------------------------------------------------
async def test_policy_permissions() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as viewer, _new_client(app) as plain:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await _provision(admin, "policy_viewer", ["project.view", "notification.view"], "polview@example.com")
        await _provision(admin, "policy_plain", ["project.view"], "polplain@example.com")
        await _login(viewer, "polview@example.com", PWD)
        assert (await viewer.get(POLICY_PATH)).status_code == 200, "持 notification.view 可读"
        denied = await _set_policy(viewer, {"project.archived": False})
        assert denied.status_code == 403, denied.text
        await _login(plain, "polplain@example.com", PWD)
        assert (await plain.get(POLICY_PATH)).status_code == 403
        assert (await _set_policy(plain, {"project.archived": False})).status_code == 403
        # 个人收件箱不受策略权限影响。
        assert (await plain.get("/api/v1/notifications/me")).status_code == 200


# ----------------------------------------------------------------------
# 6. 租户隔离
# ----------------------------------------------------------------------
def test_policy_is_scoped_per_tenant() -> None:
    service = CoreNotificationService()
    service.set_policy(tenant_id="t-A", events={"project.archived": False}, actor_id="u-x")
    assert _items_by_key(service.policy_view("t-A"))["project.archived"]["enabled"] is False
    assert service.default_flow_enabled("t-A", "project.archived") is False
    # B 租户没有任何策略行：同一事件的默认流转照常。
    assert _items_by_key(service.policy_view("t-B"))["project.archived"]["enabled"] is True
    assert service.default_flow_enabled("t-B", "project.archived") is True
    assert service.default_flow_enabled("t-B", "user.updated") is True
    # 行按 (租户, 事件键) 唯一：只有 A 租户那一行。
    assert [row["id"] for row in service.store.load_policies()] == ["t-A:project.archived"]


# ----------------------------------------------------------------------
# 7. 迁移链
# ----------------------------------------------------------------------
def _load_migration(name: str) -> Any:
    root = next(
        parent
        for parent in Path(__file__).resolve().parents
        if (parent / "migrations").is_dir()
    )
    path = root / "migrations" / "versions" / f"{name}.py"
    assert path.is_file(), path
    spec = importlib.util.spec_from_file_location(f"migration_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_0016_is_an_alignment_node_on_the_chain() -> None:
    migration = _load_migration("0016_notification_policies")
    previous = _load_migration("0015_notification_preferences")
    assert migration.revision == "0016_notification_policies"
    assert migration.down_revision == previous.revision == "0015_notification_preferences"
    assert migration.upgrade_sql() is CORE_SCHEMA_DDL
    assert "CREATE TABLE IF NOT EXISTS core_notification_policies" in CORE_SCHEMA_DDL
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_notification_policies_event" in CORE_SCHEMA_DDL


# ----------------------------------------------------------------------
# 8. PG 落表与重启存活
# ----------------------------------------------------------------------
async def test_policy_survives_restart_in_postgres(postgres_test_dsn: str) -> None:
    from wharttest_server.runtime import PlatformRuntime

    first = PlatformRuntime(database_url=postgres_test_dsn)
    app = create_app(first)
    async with _new_client(app) as client:
        put = await _set_policy(
            client, {"project.archived": False, "user.updated": False}
        )
        assert put.status_code == 200, put.text
        assert first.core.notifications.default_flow_enabled("t-1", "project.archived") is False
        created_first = first.core.notifications._policy[("t-1", "project.archived")]["created_at"]
    await first.stop()

    # 模拟重启：策略随配置一起从 PG 载入，开关在第二个运行时里原样可用。
    second = PlatformRuntime(database_url=postgres_test_dsn)
    app2 = create_app(second)
    service2 = second.core.notifications
    async with _new_client(app2) as client:
        view = (await client.get(POLICY_PATH)).json()
        items = _items_by_key(view)
        assert items["project.archived"]["enabled"] is False
        assert items["user.updated"]["enabled"] is False
        assert items["project.restored"]["enabled"] is True, "没提交的事件不受影响"
        assert service2._policy[("t-1", "project.archived")]["created_at"] == created_first
        # 重开一个：created_at 沿用首行不漂移，另一个保持关闭。
        reopened = await _set_policy(client, {"project.archived": True})
        assert _items_by_key(reopened.json())["project.archived"]["enabled"] is True
        assert _items_by_key(reopened.json())["user.updated"]["enabled"] is False
        assert service2._policy[("t-1", "project.archived")]["created_at"] == created_first
    await second.stop()
