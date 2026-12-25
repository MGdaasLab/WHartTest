"""通知事件目录的插件登记与个人订阅偏好（纯单元，不起 app）。

覆盖 docs/NOTIFICATIONS.md §11 / §12.3 的目录登记（``notification.event@1``）、
``tool_approval.requested`` 静态事件、``OperationEvent`` 业务字段与偏好纯函数。
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError
from wharttest_contracts import (
    PluginNotificationEvent,
    PluginNotificationEventSpec,
)
from wharttest_services.notifications import catalog as catalog_module
from wharttest_services.notifications.catalog import (
    EVENTS,
    FACT_LABELS,
    GROUPS,
    ROUTE_BINDINGS,
    all_events,
    all_groups,
    catalog_payload,
    event_spec,
    events_for_route,
    match_route,
    plugin_event_key,
    plugin_group_key,
    register_plugin_events,
    registered_plugin_events,
    specs_from_manifest,
    unregister_plugin_events,
)
from wharttest_services.notifications.events import OperationEvent, build_operation_event
from wharttest_services.notifications.preferences import (
    DEFAULT_MODE,
    INAPP_CHANNEL,
    MAX_EVENT_ENTRIES,
    MAX_PROJECT_OVERRIDES,
    MODES,
    PreferenceError,
    apply_update,
    empty_preferences,
    normalize_preferences,
    resolve_mode,
    selected_channels,
)

# ----------------------------------------------------------------------
# 目录登记：全局状态的用例隔离
# ----------------------------------------------------------------------
_USED_PLUGIN_IDS: list[str] = []


@pytest.fixture(autouse=True)
def _isolate_plugin_registry() -> Any:
    """目录登记表是模块级状态，同进程里其他通知测试文件（个人设置、宿主接入等）与它共享。

    两层隔离：用例经 ``_register`` 登记的 id 在用例后按公开 API 注销；快照还原兜底——
    不管用例以什么方式登记（上限用例直接调 ``register_plugin_events``）、或半路失败漏了
    注销，结束后登记表都回到用例前的样子，键索引随之重建，本文件任何用例都漏不出去。
    """
    saved = dict(catalog_module._PLUGIN_EVENTS)
    yield
    while _USED_PLUGIN_IDS:
        unregister_plugin_events(_USED_PLUGIN_IDS.pop())
    with catalog_module._REGISTRY_LOCK:
        catalog_module._PLUGIN_EVENTS.clear()
        catalog_module._PLUGIN_EVENTS.update(saved)
        catalog_module._rebuild_events_by_key()


def _register(
    plugin_id: str,
    plugin_name: str,
    events: list[PluginNotificationEventSpec],
    plugin_name_en: str = "",
) -> None:
    register_plugin_events(
        plugin_id, plugin_name, specs_from_manifest(events), plugin_name_en=plugin_name_en
    )
    _USED_PLUGIN_IDS.append(plugin_id)


def _event(
    key: str = "run.finished",
    title: str = "执行结束",
    title_en: str = "Run finished",
    level: str = "info",
    link: str = "/api-testing",
    facts: list[dict[str, str]] | None = None,
) -> PluginNotificationEventSpec:
    return PluginNotificationEventSpec(
        key=key,
        title=title,
        titleEn=title_en,
        level=level,
        link=link,
        facts=facts or [],
    )


def test_key_and_group_shaping() -> None:
    assert plugin_event_key("com.x.p", "run.finished") == "com.x.p/run.finished"
    assert plugin_group_key("com.x.p") == "plugin:com.x.p"


def test_registered_plugin_events_enter_the_catalog_as_actor() -> None:
    _register(
        "com.x.p",
        "接口测试",
        [
            _event(
                facts=[{"key": "status", "label": "状态", "labelEn": "Status"}, {"key": "passed"}]
            )
        ],
    )
    spec = event_spec("com.x.p/run.finished")
    assert spec is not None
    assert spec.subject == "actor"
    assert spec.has_default_audience
    assert not hasattr(spec, "audience")
    assert spec.plugin_id == "com.x.p"
    assert spec.group == "plugin:com.x.p"
    assert spec.level == "info"
    assert spec.link == "/api-testing"
    assert spec.facts == ("status", "passed")
    # 事实标签：清单声明了就用声明，没声明的键回退显示键名。
    assert spec.fact_labels == {"status": ("状态", "Status"), "passed": ("passed", "passed")}

    payload = catalog_payload()
    assert "plugin:com.x.p" in {group["key"] for group in payload["groups"]}
    by_key = {item["key"]: item for item in payload["events"]}
    assert by_key["com.x.p/run.finished"]["subject"] == "actor"
    assert by_key["com.x.p/run.finished"]["self"] == {"zh": "", "en": ""}
    assert by_key["com.x.p/run.finished"]["group"] == "plugin:com.x.p"
    # 静态事件条目没有当事人（只走管理员规则），且每个条目都带 subject 与 self 字段、不带 audience。
    assert by_key["auth.login"]["subject"] == "none"
    assert all("audience" not in item for item in payload["events"])
    assert all("subject" in item and "self" in item for item in payload["events"])


def test_tool_approval_requested_is_an_actor_static_event() -> None:
    spec = event_spec("tool_approval.requested")
    assert spec is not None
    assert spec.subject == "actor"
    assert spec.has_default_audience
    assert spec.level == "warning"
    assert spec.link == "/app/chat"
    assert spec.group == "approval"
    assert spec.plugin_id == ""
    assert spec.facts == ("tool",)
    assert FACT_LABELS["tool"] == ("工具", "Tool")
    # 与 tool_approval.decided 同一口径：挂在流式响应上，不绑路由、由对话路由显式触发。
    assert all(binding.event != "tool_approval.requested" for binding in ROUTE_BINDINGS)
    tool = "POST", "/api/v1/chat/sessions/{session_id}/approvals/{request_id}"
    assert match_route(*tool, {"decision": "deny"}) is None


def test_unregister_restores_the_catalog() -> None:
    baseline = catalog_payload()
    assert event_spec("com.x.p/run.finished") is None
    _register("com.x.p", "接口测试", [_event()])
    assert event_spec("com.x.p/run.finished") is not None
    assert catalog_payload() != baseline
    unregister_plugin_events("com.x.p")
    assert event_spec("com.x.p/run.finished") is None
    assert catalog_payload() == baseline
    # 没登记过的插件注销是无操作。
    unregister_plugin_events("com.x.never")


def test_reregister_replaces_instead_of_accumulating() -> None:
    _register("com.x.p", "接口测试", [_event(title="执行结束")])
    _register(
        "com.x.p",
        "接口测试",
        [_event(title="执行完成"), _event(key="run.failed", title="执行失败", title_en="Run failed")],
    )
    assert len(registered_plugin_events("com.x.p")) == 2
    assert event_spec("com.x.p/run.finished") is not None
    assert event_spec("com.x.p/run.finished").label_zh == "执行完成"  # type: ignore[union-attr]
    assert event_spec("com.x.p/run.failed") is not None
    assert len(all_events()) == len(EVENTS) + 2


def test_plugin_events_do_not_touch_route_bindings() -> None:
    _register("com.x.p", "接口测试", [_event()])
    assert events_for_route("POST", "/api/v1/users/invite") == ("user.invited",)
    assert match_route("POST", "/api/v1/users/invite", {}) == "user.invited"
    assert events_for_route("POST", "com.x.p/run.finished") == ()
    assert event_spec("user.invited") is not None


def test_all_events_and_all_groups_ordering() -> None:
    _register("com.b.plugin", "B插件", [_event(key="x.y", title="B事件", title_en="B event")])
    _register("com.a.plugin", "A插件", [_event(key="x.y", title="A事件", title_en="A event")])
    events = all_events()
    assert events[: len(EVENTS)] == EVENTS
    assert [spec.plugin_id for spec in events[len(EVENTS) :]] == ["com.a.plugin", "com.b.plugin"]
    groups = all_groups()
    assert groups[: len(GROUPS)] == GROUPS
    plugin_groups = groups[len(GROUPS) :]
    assert [group.key for group in plugin_groups] == [
        "plugin:com.a.plugin",
        "plugin:com.b.plugin",
    ]
    assert [group.label_zh for group in plugin_groups] == ["A插件", "B插件"]


def test_specs_from_manifest_label_fallbacks() -> None:
    # 契约层要求 title 非空；回退链只可能被绕过契约的构造触达，用 model_construct 直测。
    no_title = PluginNotificationEventSpec.model_construct(
        key="run.finished", title="", title_en="Run finished", level="info", link="", facts=[]
    )
    (spec,) = specs_from_manifest([no_title])
    assert (spec.label_zh, spec.label_en) == ("Run finished", "Run finished")
    no_labels = PluginNotificationEventSpec.model_construct(
        key="run.done", title="", title_en="", level="info", link="", facts=[]
    )
    (spec,) = specs_from_manifest([no_labels])
    assert (spec.label_zh, spec.label_en, spec.verb_zh, spec.verb_en) == ("run.done",) * 4


def _plugin_group_labels() -> dict[str, tuple[str, str]]:
    from_groups = {
        group.key: (group.label_zh, group.label_en) for group in all_groups()
    }
    from_payload = {
        item["key"]: (item["label"]["zh"], item["label"]["en"]) for item in catalog_payload()["groups"]
    }
    assert from_groups == from_payload, "all_groups 与 catalog_payload 的分组标签必须一致"
    return from_groups


def test_plugin_group_uses_the_english_name_when_provided() -> None:
    _register("com.x.p", "接口测试", [_event()], plugin_name_en="API Testing")
    labels = _plugin_group_labels()
    assert labels["plugin:com.x.p"] == ("接口测试", "API Testing")


def test_plugin_group_falls_back_to_the_chinese_name_without_english() -> None:
    _register("com.x.p", "接口测试", [_event()])
    assert _plugin_group_labels()["plugin:com.x.p"] == ("接口测试", "接口测试")


def test_plugin_group_english_name_of_blanks_is_treated_as_missing() -> None:
    _register("com.x.p", "接口测试", [_event()], plugin_name_en="   ")
    assert _plugin_group_labels()["plugin:com.x.p"] == ("接口测试", "接口测试")


def test_register_rejects_invalid_input() -> None:
    with pytest.raises(ValueError):
        register_plugin_events("", "无名插件", [_event()])
    with pytest.raises(ValueError):
        register_plugin_events("com.x.dup", "重复", [_event(key="a.b"), _event(key="a.b")])
    with pytest.raises(ValueError):
        # 单个插件的事件条数上限与契约一致。
        register_plugin_events("com.x.many", "太多", [_event(key=f"e{i}") for i in range(21)])
    for i in range(200):
        # 走 _register 让这 200 个 id 进清理列表；快照夹具是兜底，但别依赖它。
        _register(f"com.bulk.{i}", f"插件{i}", [])
    with pytest.raises(ValueError):
        register_plugin_events("com.bulk.over", "超限", [])


def _spec_with_link(link: str) -> PluginNotificationEventSpec:
    return PluginNotificationEventSpec(
        key="run.finished", title="执行结束", titleEn="Run finished", link=link, facts=[]
    )


def test_manifest_link_rejects_dot_segments() -> None:
    """清单 link 不放行点段：``/a/../..`` 这类路径经浏览器归一化会跳到任意站内路径。

    点段被 `_NOTIFICATION_LINK_RE` 的字符类放行（`.` 在段内合法），必须单独按段拒绝。
    """
    for link in ("/..", "/../evil", "/a/../..", "/."):
        with pytest.raises(ValidationError):
            _spec_with_link(link)
    # 正常相对路径不受影响。
    assert _spec_with_link("/api-testing").link == "/api-testing"
    assert _spec_with_link("/a/b_-~.9").link == "/a/b_-~.9"


def test_notification_event_link_query_negatives() -> None:
    """上报事件的 ``linkQuery`` 只收 ``?`` / ``#`` 开头的短查询串：超长、前缀不对、空白与反斜杠都被拒。"""
    base: dict[str, Any] = {"event": "run.finished", "instance_key": "sess-1"}
    with pytest.raises(ValidationError):
        PluginNotificationEvent(**base, link_query=f"?{'a' * 200}")  # 超过 200 字符
    with pytest.raises(ValidationError):
        PluginNotificationEvent(**base, link_query="run.finished?x=1")  # 不以 ? / # 开头
    with pytest.raises(ValidationError):
        PluginNotificationEvent(**base, link_query="?q=a b")  # 含空格
    with pytest.raises(ValidationError):
        PluginNotificationEvent(**base, link_query="?q=a\\b")  # 含反斜杠
    # 正常取值照旧通过（linkQuery 是查询串或锚点二选一，`#` 不在字符类里）。
    assert PluginNotificationEvent(**base, link_query="?session=1").link_query == "?session=1"
    assert PluginNotificationEvent(**base, link_query="#run").link_query == "#run"


# ----------------------------------------------------------------------
# OperationEvent 的业务字段
# ----------------------------------------------------------------------
def test_operation_event_business_fields_default_to_empty() -> None:
    event = OperationEvent(key="auth.login", tenant_id="t-1")
    assert (event.project_id, event.plugin_id, event.link, event.instance_key) == ("", "", "", "")
    assert event.anonymous is False
    assert event.subject_ids == ()


def test_build_operation_event_still_returns_none_for_unbound_routes() -> None:
    assert (
        build_operation_event(
            {"method": "POST", "template": "/api/v1/definitely/not/bound", "body": {}}
        )
        is None
    )


# ----------------------------------------------------------------------
# 个人订阅偏好（纯函数）
# ----------------------------------------------------------------------
# 事件 -> 个人设置栏位：run.finished 是插件事件（宿主按租户算，这里按项目级算），审批事件是平台级。
EVENT_SCOPES = {"com.x.p/run.finished": "project", "tool_approval.requested": "platform"}
KNOWN_PROJECTS = {"p1", "p2"}
AVAILABLE_CHANNELS = ("inapp", "email", "webhook")


def _apply(prefs: Any, **kwargs: Any) -> Any:
    kwargs.setdefault("event_scope", lambda key: EVENT_SCOPES.get(key, ""))
    kwargs.setdefault("known_project", lambda pid: pid in KNOWN_PROJECTS)
    kwargs.setdefault("available_channels", AVAILABLE_CHANNELS)
    return apply_update(prefs, **kwargs)


def _expect_rejection(field: str, reason: str, **kwargs: Any) -> None:
    with pytest.raises(PreferenceError) as exc_info:
        _apply(empty_preferences(), **kwargs)
    assert (exc_info.value.field, exc_info.value.reason) == (field, reason)


def test_preferences_constants_and_empty_shape() -> None:
    assert MODES == ("own", "off")
    assert DEFAULT_MODE == "own"
    assert INAPP_CHANNEL == "inapp"
    assert empty_preferences() == {"channels": ["inapp"], "events": {}}


def test_normalize_preferences_tolerates_dirty_input() -> None:
    assert normalize_preferences(None) == {"channels": ["inapp"], "events": {}}
    assert normalize_preferences([]) == {"channels": ["inapp"], "events": {}}
    normalized = normalize_preferences(
        {
            "channels": ["email", "inapp", "email", 42],
            "events": {
                "a/b": {"default": "own", "projects": {}},  # 与默认等价 -> 整条删
                "c/d": "junk",  # 形态不对 -> 丢
                "e/f": {"default": "weird"},  # 非法 mode -> 丢
                "g/h": {"default": "all"},  # 存量 all 按 own 处理 -> 与默认等价，整条删
                "i/j": {"default": "own", "projects": {"p1": "own"}},  # 覆盖与 default 相同 -> 整条删
                "k/l": {"default": "own", "projects": {"p1": "off", "p2": "own"}},  # p2 删、p1 留
                # 存量 default=all 读入按 own：下面的项目覆盖一起保留，覆盖里的 all 丢弃。
                "m/n": {"default": "all", "projects": {"p1": "off", "p2": "all"}},
                "o/p": {"default": "off", "projects": {"p1": "all"}},  # 覆盖里的 all 已下线 -> 删
            },
        }
    )
    assert normalized["channels"] == ["inapp", "email"]
    assert normalized["events"] == {
        "k/l": {"default": "own", "projects": {"p1": "off"}},
        "m/n": {"default": "own", "projects": {"p1": "off"}},
        "o/p": {"default": "off", "projects": {}},
    }


def test_selected_channels_keeps_inapp_first() -> None:
    assert selected_channels({"channels": ["email", "inapp"]}) == ["inapp", "email"]
    assert selected_channels({"channels": ["email"]}) == ["inapp", "email"]
    assert selected_channels({}) == ["inapp"]
    assert selected_channels({"channels": "bogus"}) == ["inapp"]


def test_resolve_mode_falls_back_through_three_levels() -> None:
    prefs = normalize_preferences(
        {"events": {"p/run": {"default": "off", "projects": {"p1": "own", "p2": "off"}}}}
    )
    assert resolve_mode(prefs, "p/run", "p1") == "own"  # 项目覆盖最优先
    assert resolve_mode(prefs, "p/run", "p2") == "off"
    assert resolve_mode(prefs, "p/run", "p9") == "off"  # 没有覆盖 -> default
    assert resolve_mode(prefs, "p/run", "") == "off"  # 平台级只看 default
    assert resolve_mode(prefs, "p/other", "p1") == "own"  # 没有该事件的条目 -> own
    hand_built = {"events": {"p/run": {"default": "own", "projects": {"p1": "off"}}}}
    assert resolve_mode(hand_built, "p/run", "") == "own"
    # 未经 normalize 的存量 all 不再是合法模式：按默认收处理。
    assert resolve_mode({"events": {"p/run": {"default": "all"}}}, "p/run", "") == "own"


def test_apply_update_success_paths() -> None:
    base = empty_preferences()
    updated = _apply(
        base,
        channels=["email", "inapp"],
        events={"com.x.p/run.finished": {"default": "off", "projects": {"p1": "own"}}},
    )
    assert updated == {
        "channels": ["inapp", "email"],
        "events": {"com.x.p/run.finished": {"default": "off", "projects": {"p1": "own"}}},
    }
    # 不修改入参。
    assert base == empty_preferences()
    # events 按键合并：null 删除、没出现的键保持不变；与默认等价的提交结果落成「无条目」。
    merged = _apply(
        updated,
        events={"com.x.p/run.finished": None, "tool_approval.requested": {"default": "off"}},
    )
    assert merged["events"] == {"tool_approval.requested": {"default": "off", "projects": {}}}
    # 整条替换：旧条目里的项目覆盖不保留。
    replaced = _apply(
        updated,
        events={"com.x.p/run.finished": {"default": "own", "projects": {"p2": "off"}}},
    )
    assert replaced["events"]["com.x.p/run.finished"] == {
        "default": "own",
        "projects": {"p2": "off"},
    }
    reset = _apply(updated, events={"com.x.p/run.finished": {"default": "own"}})
    assert reset["events"] == {}
    # channels / events 都为 None 时原样返回归一结果。
    assert _apply(updated) == updated


def test_apply_update_channel_errors() -> None:
    _expect_rejection("channels", "invalid", channels="inapp")
    _expect_rejection("channels", "channel_unavailable", channels=["email"])
    _expect_rejection("channels", "channel_unavailable", channels=["inapp", "sms"])
    _expect_rejection("channels", "channel_unavailable", channels=["inapp", 42])


def test_apply_update_event_errors() -> None:
    _expect_rejection("events", "invalid", events=[])
    too_many = {f"com.x.p/e{i}": {"default": "off"} for i in range(MAX_EVENT_ENTRIES + 1)}
    _expect_rejection(
        "events", "too_many_events", events=too_many, event_scope=lambda key: "project"
    )
    _expect_rejection("events", "unknown_event", events={"nope/event": {"default": "off"}})
    _expect_rejection(
        "events", "unknown_project", events={"com.x.p/run.finished": {"projects": {"p9": "off"}}}
    )
    _expect_rejection(
        "events", "invalid", events={"com.x.p/run.finished": {"default": "sometimes"}}
    )
    _expect_rejection(
        "events", "invalid", events={"com.x.p/run.finished": {"projects": {"p1": "some"}}}
    )
    _expect_rejection("events", "invalid", events={"com.x.p/run.finished": "all"})
    _expect_rejection(
        "events", "invalid", events={"com.x.p/run.finished": {"default": "all", "extra": 1}}
    )
    _expect_rejection(
        "events", "invalid", events={"com.x.p/run.finished": {"projects": {"": "all"}}}
    )
    # 平台级事件不接受项目覆盖（先于逐个项目的校验）。
    _expect_rejection(
        "events", "not_project_scoped", events={"tool_approval.requested": {"projects": {"p1": "off"}}}
    )
    # 覆盖总数（合并后跨全部条目）超上限。
    flood_projects = {f"p{i}": "own" for i in range(MAX_PROJECT_OVERRIDES + 1)}
    flood = {"com.x.p/run.finished": {"default": "off", "projects": flood_projects}}
    _expect_rejection(
        "events",
        "too_many_projects",
        events=flood,
        event_scope=lambda key: "project",
        known_project=lambda pid: True,
    )
    assert MAX_PROJECT_OVERRIDES == 500
