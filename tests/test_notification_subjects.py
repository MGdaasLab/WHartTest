"""默认受众（当事人）的纯单元：目录归类、SUBJECT_ROUTES、名单差集与事件构造（不起 app）。

覆盖 docs/NOTIFICATIONS.md §3 / §12：事件目录声明的 ``subject`` / ``scope`` / ``self`` 文案、
请求前后成员名单里的当事人解析与整份替换的增删差集、``all`` 偏好的存量归一。
"""

from __future__ import annotations

from typing import Any

import pytest
from wharttest_contracts import PluginNotificationEventSpec
from wharttest_services.notifications.catalog import (
    EVENTS,
    ROUTE_BINDINGS,
    SCOPES,
    SUBJECTS,
    catalog_payload,
    event_spec,
    specs_from_manifest,
)
from wharttest_services.notifications.events import (
    build_operation_event,
    build_operation_events,
)
from wharttest_services.notifications.preferences import (
    PreferenceError,
    apply_update,
    empty_preferences,
    normalize_preferences,
)
from wharttest_services.notifications.subjects import (
    SUBJECT_ROUTES,
    member_diff,
    member_role_diff,
    needs_members_after,
    subject_capture_route,
)

# 静态目录里带默认受众的事件（key -> (subject, scope, self_zh, self_en)）。
# tool_approval.requested 也是默认受众（actor），但它没有当事人文案，单测单列。
EXPECTED_SELF_EVENTS: dict[str, tuple[str, str, str, str]] = {
    "user.password_reset": ("target_user", "platform", "密码已被重置", "Password reset"),
    "user.updated": ("target_user", "platform", "成员信息已更新", "Profile updated"),
    "user.role_changed": ("target_user", "platform", "角色已变更", "Role changed"),
    "project.member_added": ("target_user", "project", "被加入项目", "Added to project"),
    "project.member_removed": ("target_user", "project", "被移出项目", "Removed from project"),
    "project.member_role_changed": ("target_user", "project", "项目角色已变更", "Project role changed"),
    "project.owner_changed": ("target_user", "project", "成为项目负责人", "Made project owner"),
    "project.archived": ("project_members", "project", "项目已归档", "Project archived"),
    "project.restored": ("project_members", "project", "项目已恢复", "Project restored"),
    "project.deleted": ("project_members", "project", "项目已删除", "Project deleted"),
}


def test_static_default_audience_events() -> None:
    # 默认受众的静态事件 = 表里 10 个（有当事人文案）+ tool_approval.requested（actor，无当事人文案）
    # + 主动唤醒回合收尾两个事件（target_user，无当事人文案：标题必须带唤醒名，见 §12.5）。
    default_audience = {spec.key for spec in EVENTS if spec.has_default_audience}
    assert default_audience == set(EXPECTED_SELF_EVENTS) | {
        "tool_approval.requested",
        "wakeup.turn_completed",
        "wakeup.turn_failed",
    }
    self_events = {spec.key for spec in EVENTS if spec.self_zh and spec.self_en}
    assert self_events == set(EXPECTED_SELF_EVENTS)
    for key, (subject, scope, self_zh, self_en) in EXPECTED_SELF_EVENTS.items():
        spec = event_spec(key)
        assert spec is not None
        assert (spec.subject, spec.scope) == (subject, scope)
        assert (spec.self_zh, spec.self_en) == (self_zh, self_en)
    # 标题要带对象名（「事件名：唤醒名」）的 target_user 事件不带当事人文案。
    name_titled = {"wakeup.turn_completed", "wakeup.turn_failed"}
    for spec in EVENTS:
        assert spec.subject in SUBJECTS
        assert spec.scope in SCOPES
        # 当事人文案当且仅当事件有具体的当事人且标题不依赖对象名（actor 事件的标题沿用原标签，
        # 不算当事人文案；主动唤醒事件标题必须带唤醒名，同样不带）。
        assert (bool(spec.self_zh) and bool(spec.self_en)) == (
            spec.subject in ("target_user", "project_members") and spec.key not in name_titled
        )
    approval = event_spec("tool_approval.requested")
    assert approval is not None
    assert approval.subject == "actor"
    assert approval.has_default_audience
    assert (approval.self_zh, approval.self_en) == ("", "")


def test_catalog_payload_fields() -> None:
    payload = catalog_payload()
    for item in payload["events"]:
        assert "audience" not in item
        assert item["subject"] in SUBJECTS
        assert set(item["self"]) == {"zh", "en"}
    by_key = {item["key"]: item for item in payload["events"]}
    assert by_key["project.member_removed"]["subject"] == "target_user"
    assert by_key["project.member_removed"]["self"] == {
        "zh": "被移出项目",
        "en": "Removed from project",
    }


def test_plugin_events_subject_actor() -> None:
    manifest_event = PluginNotificationEventSpec(
        key="run.finished",
        title="执行结束",
        titleEn="Run finished",
        level="info",
        link="/api-testing",
        facts=[],
    )
    (spec,) = specs_from_manifest([manifest_event])
    assert spec.subject == "actor"
    assert spec.has_default_audience
    assert not hasattr(spec, "audience")


def test_subject_routes_match_route_bindings() -> None:
    bound = {(binding.method, binding.template) for binding in ROUTE_BINDINGS}
    subject_routes = {(method, template) for method, _, template in SUBJECT_ROUTES}
    # SUBJECT_ROUTES 的模板必须对应真实路由绑定，方法一致。
    assert subject_routes <= bound
    # 有默认受众的项目级生命周期 / 成员事件，绑定的路由必须都能在请求前取到名单。
    for key in (
        "project.member_removed",
        "project.owner_changed",
        "project.archived",
        "project.restored",
        "project.deleted",
    ):
        spec = event_spec(key)
        assert spec is not None and spec.has_default_audience
        for binding in ROUTE_BINDINGS:
            if binding.event == key:
                assert (binding.method, binding.template) in subject_routes


def test_subject_capture_route() -> None:
    assert subject_capture_route("DELETE", "/api/v1/projects/p1") == (
        "/api/v1/projects/{project_id}",
        "p1",
    )
    assert subject_capture_route("POST", "/api/v1/projects/p1/archive") == (
        "/api/v1/projects/{project_id}/archive",
        "p1",
    )
    assert subject_capture_route("POST", "/api/v1/projects/p1/restore") == (
        "/api/v1/projects/{project_id}/restore",
        "p1",
    )
    assert subject_capture_route("POST", "/api/v1/projects/p1/members") == (
        "/api/v1/projects/{project_id}/members",
        "p1",
    )
    # 成员名带中文 / 百分号编码（含编码斜杠）的路径照常匹配，返回段按 URL 解码。
    assert subject_capture_route("DELETE", "/api/v1/projects/p1/members/%E5%BC%A0%E4%B8%89") == (
        "/api/v1/projects/{project_id}/members/{member_name}",
        "p1",
    )
    assert subject_capture_route("DELETE", "/api/v1/projects/p%201/members/m%2Fx") == (
        "/api/v1/projects/{project_id}/members/{member_name}",
        "p 1",
    )
    assert subject_capture_route("PUT", "/api/v1/projects/p1/members/%E5%BC%A0%E4%B8%89/owner") == (
        "/api/v1/projects/{project_id}/members/{member_name}/owner",
        "p1",
    )
    assert subject_capture_route("PUT", "/api/v1/projects/p1/members") == (
        "/api/v1/projects/{project_id}/members",
        "p1",
    )
    assert subject_capture_route("PUT", "/api/v1/projects/p1") == (
        "/api/v1/projects/{project_id}",
        "p1",
    )
    # 不取名单的路由：方法不匹配或路径多出段落。
    assert subject_capture_route("GET", "/api/v1/projects/p1") is None
    assert subject_capture_route("POST", "/api/v1/projects/p1/secrets") is None
    assert subject_capture_route("PUT", "/api/v1/projects/p1/versions/v1") is None


def test_needs_members_after() -> None:
    # 整份写入成员的三条路由成功后要再取一次名单求差集；其余路由不要。
    assert needs_members_after("/api/v1/projects")
    assert needs_members_after("/api/v1/projects/{project_id}/members")
    assert needs_members_after("/api/v1/projects/{project_id}")
    assert not needs_members_after("/api/v1/projects/{project_id}/archive")
    assert not needs_members_after("/api/v1/projects/{project_id}/members/{member_name}")
    assert not needs_members_after("/api/v1/users/{user_id}")


def test_member_diff() -> None:
    before = {"carol": "u-3", "alice": "u-1", "zoe": ""}
    after = {"carol": "u-3", "zoe": "", "dave": "u-4", "bob": "u-2"}
    removed, added = member_diff(before, after)
    # 没有 user_id 的遗留行不参与；结果按成员名排序。
    assert removed == [("alice", "u-1")]
    assert added == [("bob", "u-2"), ("dave", "u-4")]
    # 名单没变 -> 两个差集都空。
    assert member_diff({"a": "u-1"}, {"a": "u-1", "b": ""}) == ([], [])
    assert member_diff({}, {}) == ([], [])


def _observation(**overrides: Any) -> dict[str, Any]:
    observation: dict[str, Any] = {
        "method": "PUT",
        "template": "/api/v1/users/{user_id}",
        "path": "/api/v1/users/u-9",
        "params": {"user_id": "u-9"},
        "body": {"displayName": "张三"},
        "tenant_id": "t-1",
        "actor_id": "admin-1",
        "actor_name": "管理员",
        "trace_id": "tr-1",
    }
    observation.update(overrides)
    return observation


def test_build_operation_events_subject_sources() -> None:
    # target_user 且对象是用户账号：路径参数就是当事人，不需要解析器。
    (updated,) = build_operation_events(_observation())
    assert updated.key == "user.updated"
    assert updated.subject_ids == ("u-9",)
    assert updated.project_id == ""

    # project.member_removed / owner_changed：请求执行前名单里路径成员那一行。
    (removed,) = build_operation_events(
        _observation(
            method="DELETE",
            template="/api/v1/projects/{project_id}/members/{member_name}",
            path="/api/v1/projects/p1/members/%E5%BC%A0%E4%B8%89",
            params={"project_id": "p1", "member_name": "张三"},
            body={},
            members_before={"p1": {"张三": "u-1", "李四": ""}},
        )
    )
    assert removed.key == "project.member_removed"
    assert (removed.project_id, removed.target_id, removed.subject_ids) == ("p1", "张三", ("u-1",))
    (owner,) = build_operation_events(
        _observation(
            method="PUT",
            template="/api/v1/projects/{project_id}/members/{member_name}/owner",
            params={"project_id": "p1", "member_name": "李四"},
            body={"name": "李四"},
            members_before={"p1": {"李四": "u-2"}},
        )
    )
    assert owner.key == "project.owner_changed"
    assert owner.subject_ids == ("u-2",)

    # 遗留行没有 user_id：解析不到就不发（留空），不抛错。
    (legacy,) = build_operation_events(
        _observation(
            method="DELETE",
            template="/api/v1/projects/{project_id}/members/{member_name}",
            params={"project_id": "p1", "member_name": "王五"},
            body={},
            members_before={"p1": {"王五": ""}},
        )
    )
    assert legacy.subject_ids == ()

    # project.deleted：请求执行前名单的全体非空 user_id（按成员名排序；别的项目不掺进来）。
    (deleted,) = build_operation_events(
        _observation(
            method="DELETE",
            template="/api/v1/projects/{project_id}",
            path="/api/v1/projects/p1",
            params={"project_id": "p1"},
            body={},
            members_before={"p1": {"carol": "u-3", "alice": "u-1", "bob": ""}, "p2": {"x": "u-9"}},
        )
    )
    assert deleted.key == "project.deleted"
    assert deleted.subject_ids == ("u-1", "u-3")
    assert deleted.project_id == "p1"
    assert deleted.target_id == "p1"

    # 名单整个缺失：按空名单处理，不抛错。
    (no_roster,) = build_operation_events(
        _observation(
            method="DELETE",
            template="/api/v1/projects/{project_id}",
            params={"project_id": "p1"},
            body={},
        )
    )
    assert no_roster.subject_ids == ()

    # project.member_added：请求体带成员，走解析器；没传解析器就留空。
    (added,) = build_operation_events(
        _observation(
            method="POST",
            template="/api/v1/projects/{project_id}/members",
            params={"project_id": "p1"},
            body={"name": "新成员"},
        ),
        subject_resolver=lambda spec, observation: ("u-new",),
    )
    assert added.key == "project.member_added"
    assert added.subject_ids == ("u-new",)
    assert added.project_id == "p1"
    (no_resolver,) = build_operation_events(
        _observation(
            method="POST",
            template="/api/v1/projects/{project_id}/members",
            params={"project_id": "p1"},
            body={"name": "新成员"},
        )
    )
    assert no_resolver.subject_ids == ()

    # 解析器抛错不外溢：留空。
    def _boom(spec: Any, observation: dict[str, Any]) -> tuple[str, ...]:
        raise RuntimeError("identity service down")

    (failing,) = build_operation_events(
        _observation(
            method="POST",
            template="/api/v1/projects/{project_id}/members",
            params={"project_id": "p1"},
            body={"name": "新成员"},
        ),
        subject_resolver=_boom,
    )
    assert failing.subject_ids == ()


def test_build_operation_events_replace_members_diff() -> None:
    before = {"alice": "u-1", "bob": "u-2", "zoe": ""}
    after = {"bob": "u-2", "carol": "u-3", "zoe": ""}

    # PUT /members：主事件之后按差集合成增删事件（先移出后加入）。
    events = build_operation_events(
        _observation(
            method="PUT",
            template="/api/v1/projects/{project_id}/members",
            params={"project_id": "p1"},
            body={"members": ["bob", "carol"]},
            members_before={"p1": before},
            members_after={"p1": after},
        )
    )
    assert [event.key for event in events] == [
        "project.members_updated",
        "project.member_removed",
        "project.member_added",
    ]
    main = events[0]
    assert main.subject_ids == ()  # 主事件没有当事人
    removed, added = events[1], events[2]
    assert (removed.target_id, removed.target_name, removed.subject_ids) == (
        "alice",
        "alice",
        ("u-1",),
    )
    assert (added.target_id, added.target_name, added.subject_ids) == ("carol", "carol", ("u-3",))
    for synthesized in (removed, added):
        # 其余字段沿用主事件；合成的 member_added / removed 是项目范围事件，带真实项目 id。
        assert synthesized.tenant_id == main.tenant_id
        assert synthesized.actor_id == main.actor_id
        assert synthesized.actor_name == main.actor_name
        assert synthesized.trace_id == main.trace_id
        assert synthesized.project_id == "p1"

    # PUT /projects/{id} 且请求体带 members 列表：同样合成。
    events = build_operation_events(
        _observation(
            template="/api/v1/projects/{project_id}",
            params={"project_id": "p1"},
            body={"name": "项目一", "members": ["bob", "carol"]},
            members_before={"p1": before},
            members_after={"p1": after},
        )
    )
    assert [event.key for event in events] == [
        "project.updated",
        "project.member_removed",
        "project.member_added",
    ]

    # 不带 members 的项目更新：不合成。
    plain = build_operation_events(
        _observation(template="/api/v1/projects/{project_id}", params={"project_id": "p1"}, body={"name": "项目一"})
    )
    assert [event.key for event in plain] == ["project.updated"]
    # 整份替换但没有 members_after（宿主没取到替换后的名单）：不合成。
    no_after = build_operation_events(
        _observation(
            method="PUT",
            template="/api/v1/projects/{project_id}/members",
            params={"project_id": "p1"},
            body={"members": ["bob"]},
            members_before={"p1": before},
        )
    )
    assert [event.key for event in no_after] == ["project.members_updated"]

    # 兼容入口 build_operation_event 仍返回主事件。
    main_only = build_operation_event(
        _observation(
            method="PUT",
            template="/api/v1/projects/{project_id}/members",
            params={"project_id": "p1"},
            body={"members": ["bob"]},
            members_before={"p1": before},
            members_after={"p1": after},
        )
    )
    assert main_only is not None
    assert main_only.key == "project.members_updated"
    assert main_only.subject_ids == ()


def test_member_role_diff_compares_members_in_both_rosters() -> None:
    before = {"alice": "成员", "bob": "成员", "carol": "成员"}
    after = {"bob": "管理员", "carol": "成员", "dave": "管理员"}
    # 只在前后都存在的成员里比：新增的 dave 不算角色变更。
    assert member_role_diff(before, after) == [("bob", "管理员")]
    assert member_role_diff({}, after) == []
    assert member_role_diff(before, {"alice": "成员", "bob": "成员", "carol": "成员"}) == []


def test_build_operation_events_replace_members_role_change() -> None:
    # WHTEST-1107：角色变了的成员各合成一条「项目角色已变更」，当事人是成员本人，事实带新角色。
    events = build_operation_events(
        _observation(
            method="PUT",
            template="/api/v1/projects/{project_id}/members",
            params={"project_id": "p1"},
            body={"members": ["alice", "bob"]},
            members_before={"p1": {"alice": "u-1", "bob": "u-2"}},
            members_after={"p1": {"alice": "u-1", "bob": "u-2"}},
            member_roles_before={"p1": {"alice": "成员", "bob": "成员"}},
            member_roles_after={"p1": {"alice": "管理员", "bob": "成员"}},
        )
    )
    assert [event.key for event in events] == [
        "project.members_updated",
        "project.member_role_changed",
    ]
    main, role = events
    assert (role.target_id, role.target_name, role.subject_ids) == ("alice", "alice", ("u-1",))
    assert role.facts == {"role": "管理员"}
    assert role.project_id == "p1"
    # 其余字段沿用主事件（操作人 / 租户 / trace）。
    assert (role.tenant_id, role.actor_id, role.trace_id) == (
        main.tenant_id,
        main.actor_id,
        main.trace_id,
    )
    # 没有角色信息（宿主没取到）时不合成。
    no_roles = build_operation_events(
        _observation(
            method="PUT",
            template="/api/v1/projects/{project_id}/members",
            params={"project_id": "p1"},
            body={"members": ["alice"]},
            members_before={"p1": {"alice": "u-1"}},
            members_after={"p1": {"alice": "u-1"}},
        )
    )
    assert [event.key for event in no_roles] == ["project.members_updated"]


def test_build_operation_events_project_created_notifies_invited_members() -> None:
    # 新建项目内联成员（WHTEST-1095）：项目此前不存在，请求后的整份名单都合成「被加入项目」。
    events = build_operation_events(
        _observation(
            method="POST",
            template="/api/v1/projects",
            path="/api/v1/projects",
            params={},
            body={"name": "新项目", "members": [{"name": "甲", "userId": "u-1"}, {"name": "乙"}]},
            created_project_id="p-new",
            # 只带姓名的成员由服务端落成成员行，user_id 从请求后的名单里取。
            members_after={"p-new": {"甲": "u-1", "乙": "u-2"}},
        )
    )
    assert events[0].key == "project.created"
    added = {event.target_id: event for event in events[1:]}
    assert set(added) == {"甲", "乙"}
    assert added["甲"].key == "project.member_added"
    assert added["甲"].project_id == "p-new"
    assert added["甲"].subject_ids == ("u-1",)
    assert added["乙"].subject_ids == ("u-2",)
    # 创建不补「成为项目负责人」：首个成员的 owner 是默认值，邀请通知已经覆盖。
    assert all(event.key != "project.owner_changed" for event in events)

    # 请求体不带成员：不合成、也不去取名单。
    plain = build_operation_events(
        _observation(
            method="POST",
            template="/api/v1/projects",
            path="/api/v1/projects",
            params={},
            body={"name": "空项目"},
        )
    )
    assert [event.key for event in plain] == ["project.created"]
    # 拿不到新项目的 id（响应解析失败）：无法定项目范围，不合成。
    unscoped = build_operation_events(
        _observation(
            method="POST",
            template="/api/v1/projects",
            path="/api/v1/projects",
            params={},
            body={"name": "新项目", "members": [{"name": "甲", "userId": "u-1"}]},
            members_after={"p-new": {"甲": "u-1"}},
        )
    )
    assert [event.key for event in unscoped] == ["project.created"]


def test_build_operation_events_replace_members_owner_changed() -> None:
    # 整份替换成员时负责人变了（WHTEST-1098）：请求前后各取一次负责人，只通知新负责人。
    roster = {"alice": "u-1", "bob": "u-2"}
    events = build_operation_events(
        _observation(
            method="PUT",
            template="/api/v1/projects/{project_id}/members",
            params={"project_id": "p1"},
            body={
                "items": [
                    {"name": "alice", "userId": "u-1"},
                    {"name": "bob", "userId": "u-2", "owner": True},
                ]
            },
            members_before={"p1": roster},
            members_after={"p1": roster},
            owners_before={"p1": "alice"},
            owners_after={"p1": "bob"},
        )
    )
    assert [event.key for event in events] == ["project.members_updated", "project.owner_changed"]
    owner = events[1]
    assert owner.project_id == "p1"
    assert (owner.target_id, owner.target_name, owner.subject_ids) == ("bob", "bob", ("u-2",))

    # 负责人没变：不合成。
    same = build_operation_events(
        _observation(
            method="PUT",
            template="/api/v1/projects/{project_id}/members",
            params={"project_id": "p1"},
            body={"items": [{"name": "alice", "userId": "u-1"}]},
            members_before={"p1": roster},
            members_after={"p1": roster},
            owners_before={"p1": "bob"},
            owners_after={"p1": "bob"},
        )
    )
    assert [event.key for event in same] == ["project.members_updated"]
    # 请求后取不到负责人（宿主没读到）：不合成。
    missing = build_operation_events(
        _observation(
            method="PUT",
            template="/api/v1/projects/{project_id}/members",
            params={"project_id": "p1"},
            body={"items": [{"name": "alice", "userId": "u-1"}]},
            members_before={"p1": roster},
            members_after={"p1": roster},
            owners_before={"p1": "alice"},
        )
    )
    assert [event.key for event in missing] == ["project.members_updated"]

    # 新负责人同时是新加入的成员：两条事实都合成（被加入 + 成为负责人）。
    new_owner = build_operation_events(
        _observation(
            method="PUT",
            template="/api/v1/projects/{project_id}/members",
            params={"project_id": "p1"},
            body={"items": [{"name": "bob", "userId": "u-2", "owner": True}]},
            members_before={"p1": {"alice": "u-1"}},
            members_after={"p1": {"alice": "u-1", "bob": "u-2"}},
            owners_before={"p1": "alice"},
            owners_after={"p1": "bob"},
        )
    )
    assert [event.key for event in new_owner] == [
        "project.members_updated",
        "project.member_added",
        "project.owner_changed",
    ]


_EVENT_SCOPES: dict[str, str] = {"plat.event": "platform", "proj.event": "project"}


def _event_scope(key: str) -> str:
    return _EVENT_SCOPES.get(key, "")


def _apply_update(events: Any) -> dict[str, Any]:
    return apply_update(
        empty_preferences(),
        events=events,
        event_scope=_event_scope,
        known_project=lambda pid: pid in {"p1", "p2"},
        available_channels=("inapp",),
    )


def test_preferences_all_is_dropped() -> None:
    # normalize：存量 default=all 读入按 own 处理——没有项目覆盖的整条与默认等价，删；
    # 带项目覆盖的保留覆盖（否则「全部项目都收 + 某项目不收」会把那条覆盖一起丢掉），覆盖里的 all 丢弃。
    normalized = normalize_preferences(
        {
            "events": {
                "a/b": {"default": "all"},
                "c/d": {"default": "all", "projects": {"p1": "off", "p2": "all"}},
            }
        }
    )
    assert normalized["events"] == {"c/d": {"default": "own", "projects": {"p1": "off"}}}

    # 提交 all：invalid；平台事件带项目覆盖：not_project_scoped；未知事件：unknown_event。
    with pytest.raises(PreferenceError) as invalid:
        _apply_update({"plat.event": {"default": "all"}})
    assert (invalid.value.field, invalid.value.reason) == ("events", "invalid")
    with pytest.raises(PreferenceError) as scoped:
        _apply_update({"plat.event": {"default": "off", "projects": {"p1": "off"}}})
    assert (scoped.value.field, scoped.value.reason) == ("events", "not_project_scoped")
    with pytest.raises(PreferenceError) as unknown:
        _apply_update({"ghost/event": {"default": "off"}})
    assert (unknown.value.field, unknown.value.reason) == ("events", "unknown_event")

    # 项目级事件接受项目覆盖。
    updated = _apply_update({"proj.event": {"default": "own", "projects": {"p1": "off"}}})
    assert updated["events"] == {"proj.event": {"default": "own", "projects": {"p1": "off"}}}
