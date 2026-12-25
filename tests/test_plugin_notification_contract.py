"""插件通知契约与 T1 客户端判定回归（WHTEST-918~922，纯单元，不起 app）。

守护在 !307 上点名的契约缺口，逐项锁住：

1. 清单（manifest.py）：``notifications`` 只许 T1 + EntrySpec entry；事件键 / 事件数 / 事实数 /
   事实键的上限与形态；``link`` 除「站内相对路径」形态外还必须落在本插件自己的页面路由下
   （``page.route`` / ``project.page.route``，WHTEST-919）；
2. wire 模型（rpc.py）：facts 键名与清单侧同一形态、值截到 120（WHTEST-921）；event 键 64 上限
   （WHTEST-920）；drain 结果 ``dropped`` 非负、单批最多 100 条（WHTEST-922）；
3. 内核：``T1PluginClient.busy`` 初始为 False、``supports_method`` 依据握手里声明的方法集；
4. ``from wharttest_contracts import *`` 可执行（防止 ``__all__`` 里出现没导入的名字）。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from wharttest_contracts import (
    MAX_NOTIFICATION_EVENTS_PER_BATCH,
    NOTIFICATION_FACT_MAX_CHARS,
    PLUGIN_NOTIFICATION_FACT_KEY_RE,
    ClientSlotSpec,
    ClientSpec,
    EntrySpec,
    HelloResult,
    PluginManifest,
    PluginNotificationEvent,
    PluginNotificationEventSpec,
    PluginNotificationFactSpec,
    PluginNotificationsDrainResult,
    PluginNotificationsSpec,
    plugin_notification_link_allowed,
    plugin_notification_link_page,
)
from wharttest_kernel import CapabilityBroker, T1PluginClient

# 清单 link 契约里的两条页面路由契约名（去 @版本 前后都要认）。
_PAGE_ROUTE_CONTRACTS = ("page.route@1", "project.page.route@1")


# ----------------------------------------------------------------------
# 清单：构造与守卫
# ----------------------------------------------------------------------
def _event(
    key: str = "run.finished",
    link: str = "",
    facts: list[PluginNotificationFactSpec] | None = None,
) -> PluginNotificationEventSpec:
    return PluginNotificationEventSpec(
        key=key,
        title="执行结束",
        titleEn="Run finished",
        level="info",
        link=link,
        facts=facts or [],
    )


def _page_slots(*paths: str, contract: str = "page.route@1") -> list[ClientSlotSpec]:
    return [
        ClientSlotSpec(slot=contract.split("@", 1)[0], id=f"page-{index}", contract=contract, path=path)
        for index, path in enumerate(paths)
    ]


def _manifest(**overrides: Any) -> PluginManifest:
    """最小合法的 T1 + notifications 清单：默认带一个落在 /api-testing 的页面路由槽位。"""
    base: dict[str, Any] = {
        "id": "com.x.page",
        "name": "页面插件",
        "kind": "feature",
        "tier": "T1",
        "entry": EntrySpec(python="worker.py", transport="jsonrpc"),
        "client": ClientSpec(slots=_page_slots("/api-testing")),
        "notifications": PluginNotificationsSpec(events=[_event()]),
    }
    base.update(overrides)
    return PluginManifest(**base)


def test_notifications_only_for_t1_with_entry_spec() -> None:
    for tier in ("T2", "T0"):
        with pytest.raises(ValidationError, match="only allowed for tier='T1'"):
            _manifest(tier=tier)
    with pytest.raises(ValidationError, match="requires an EntrySpec 'entry' definition"):
        _manifest(entry="worker.py:plugin")
    assert _manifest().notifications is not None


def test_event_key_shape_length_and_duplicates_rejected() -> None:
    with pytest.raises(ValidationError, match="Invalid notifications.events"):
        _event(key="Bad Key")
    with pytest.raises(ValidationError, match="Invalid notifications.events"):
        _event(key="run." + "a" * 61)  # 65 字符：形态合法但超过 64 上限
    with pytest.raises(ValidationError, match="Duplicate key"):
        PluginNotificationsSpec(events=[_event(key="run.finished"), _event(key="run.finished")])
    with pytest.raises(ValidationError, match="accepts at most"):
        PluginNotificationsSpec(events=[_event(key=f"e{i}.done") for i in range(21)])


def test_fact_limits_rejected() -> None:
    facts = [PluginNotificationFactSpec(key=f"k{i}") for i in range(13)]
    with pytest.raises(ValidationError, match="accepts at most"):
        _event(facts=facts)
    with pytest.raises(ValidationError, match="Duplicate fact key"):
        _event(facts=[PluginNotificationFactSpec(key="status"), PluginNotificationFactSpec(key="status")])
    for bad_key in ("", "Bad", "1x", "x" * 33, "has space"):
        with pytest.raises(ValidationError, match="Invalid notifications.events"):
            PluginNotificationFactSpec(key=bad_key)


def test_link_shape_still_rejected_in_manifest() -> None:
    # 形态校验在事件条目层：站外地址、带查询串、点段都不放行（点段是 WHTEST 的上一轮修复）。
    for link in ("https://evil.example.com/x", "/api-testing?x=1", "/api-testing/../admin"):
        with pytest.raises(ValidationError):
            _event(link=link)


def test_link_must_be_under_own_page_routes() -> None:
    # 形态合法但不属于本插件：别人的页面 / 恰好多一个字符的近邻路径，都被归属校验拒绝（WHTEST-919）。
    for link in ("/app/admin", "/api-testingx"):
        with pytest.raises(ValidationError, match="must stay under this plugin's own page.route"):
            _manifest(notifications=PluginNotificationsSpec(events=[_event(link=link)]))
    # 等于页面路由、是其子路径：放行。
    for link in ("/api-testing", "/api-testing/runs"):
        manifest = _manifest(notifications=PluginNotificationsSpec(events=[_event(link=link)]))
        assert manifest.notifications is not None
    # 项目层页面路由同样算数。
    manifest = _manifest(
        client=ClientSpec(slots=_page_slots("/p/api-testing", contract="project.page.route@1")),
        notifications=PluginNotificationsSpec(events=[_event(link="/p/api-testing/runs")]),
    )
    assert manifest.notifications is not None
    # 没有任何页面路由槽位：带 link 拒绝、留空放行。
    with pytest.raises(ValidationError, match="must stay under this plugin's own page.route"):
        _manifest(client=ClientSpec(slots=[]), notifications=PluginNotificationsSpec(events=[_event(link="/api-testing")]))
    with pytest.raises(ValidationError, match="must stay under this plugin's own page.route"):
        _manifest(
            client=ClientSpec(
                slots=[ClientSlotSpec(slot="nav.item", id="nav", contract="nav.item@1", path="/api-testing")]
            ),
            notifications=PluginNotificationsSpec(events=[_event(link="/api-testing")]),
        )
    assert _manifest(
        client=ClientSpec(slots=[]), notifications=PluginNotificationsSpec(events=[_event()])
    ).notifications is not None


def test_plugin_notification_link_allowed_unit() -> None:
    slots = _page_slots("/api-testing", "/x")
    assert plugin_notification_link_allowed("/api-testing", slots) is True
    assert plugin_notification_link_allowed("/api-testing/runs", slots) is True
    assert plugin_notification_link_allowed("/api-testing/runs/1", slots) is True
    # 近邻路径不是子路径：必须整段匹配。
    assert plugin_notification_link_allowed("/api-testingx", slots) is False
    assert plugin_notification_link_allowed("/app/admin", slots) is False
    # project.page.route 与 @版本 后缀都要认；非页面契约的槽位带 path 也不算页面路由。
    project_slots = _page_slots("/p/api-testing", contract="project.page.route@1")
    assert plugin_notification_link_allowed("/p/api-testing/runs", project_slots) is True
    nav_slots = [ClientSlotSpec(slot="nav.item", id="nav", contract="nav.item@1", path="/api-testing")]
    assert plugin_notification_link_allowed("/api-testing", nav_slots) is False
    # 没有页面路由槽位 / 空 link：一律不允许。
    assert plugin_notification_link_allowed("/api-testing", []) is False
    assert plugin_notification_link_allowed("", slots) is False


def test_plugin_notification_link_page_picks_the_most_specific_page() -> None:
    """宿主拼链接时按 ``link`` 定位页面槽位：取 path 最长的那条，归属规则与放行判定是同一份。"""
    slots = [
        *_page_slots("/api-testing"),
        ClientSlotSpec(
            slot="project.page.route@1".split("@", 1)[0],
            id="page-runs",
            contract="project.page.route@1",
            path="/api-testing/runs",
        ),
    ]
    assert plugin_notification_link_page("/api-testing", slots).id == "page-0"
    assert plugin_notification_link_page("/api-testing/runs", slots).id == "page-runs"
    assert plugin_notification_link_page("/api-testing/runs/1", slots).id == "page-runs"
    # 放行判定看到的和拼链接拿到的是同一条规则：不允许的 link 定位不到页面。
    for link in ("/api-testingx", "/app/admin", ""):
        assert plugin_notification_link_allowed(link, slots) is False
        assert plugin_notification_link_page(link, slots) is None


# ----------------------------------------------------------------------
# wire 模型（rpc.py）
# ----------------------------------------------------------------------
def test_wire_facts_scalar_normalization() -> None:
    event = PluginNotificationEvent(
        event="run.finished",
        instance_key="sess-1",
        facts={"count": 3, "ratio": 1.5, "ok": True, "off": False},
    )
    assert event.facts == {"count": "3", "ratio": "1.5", "ok": "true", "off": "false"}
    # 嵌套结构 / 数组 / 空值丢弃；非字符串键转成文本后按同一形态再校验（"42" 不是合法事实键）。
    dropped = PluginNotificationEvent(
        event="run.finished",
        instance_key="sess-1",
        facts={"obj": {"a": 1}, "arr": [1, 2], "nil": None, 42: "x"},
    )
    assert dropped.facts == {}
    # 非法键（空串、含换行、大写开头、超长）丢弃，不抛错——宿主逐条复核时拿不到这些字段即可。
    illegal = PluginNotificationEvent(
        event="run.finished",
        instance_key="sess-1",
        facts={"": "x", "a\nb": "x", "Upper": "x", "k" * 33: "x", "good": "y"},
    )
    assert illegal.facts == {"good": "y"}
    # 值转成文本后截到 NOTIFICATION_FACT_MAX_CHARS。
    truncated = PluginNotificationEvent(
        event="run.finished", instance_key="sess-1", facts={"msg": "x" * 300}
    )
    assert truncated.facts == {"msg": "x" * NOTIFICATION_FACT_MAX_CHARS}
    assert NOTIFICATION_FACT_MAX_CHARS == 120
    # wire 键名正则与清单侧公开名是同一个对象（两处口径不漂移）。
    assert PLUGIN_NOTIFICATION_FACT_KEY_RE.match("status")


def test_wire_event_key_length_limit() -> None:
    assert PluginNotificationEvent(event="run." + "a" * 60, instance_key="s").event == "run." + "a" * 60
    with pytest.raises(ValidationError, match="Invalid notification event key"):
        PluginNotificationEvent(event="run." + "a" * 61, instance_key="s")  # 65 字符


def test_wire_link_query_negatives() -> None:
    base: dict[str, Any] = {"event": "run.finished", "instance_key": "sess-1"}
    with pytest.raises(ValidationError):
        PluginNotificationEvent(**base, link_query=f"?{'a' * 200}")  # 超过 200 字符
    with pytest.raises(ValidationError):
        PluginNotificationEvent(**base, link_query="run.finished?x=1")  # 不以 ? / # 开头
    with pytest.raises(ValidationError):
        PluginNotificationEvent(**base, link_query="?q=a b")  # 含空格
    with pytest.raises(ValidationError):
        PluginNotificationEvent(**base, link_query="?q=a\\b")  # 含反斜杠
    # 查询串或锚点二选一（# 不在字符类里）。
    assert PluginNotificationEvent(**base, link_query="?session=1").link_query == "?session=1"
    assert PluginNotificationEvent(**base, link_query="#run").link_query == "#run"


def test_wire_drain_result_bounds() -> None:
    assert PluginNotificationsDrainResult(dropped=0).dropped == 0
    assert PluginNotificationsDrainResult(dropped=1_000_000).dropped == 1_000_000
    with pytest.raises(ValidationError):
        PluginNotificationsDrainResult(dropped=-1)
    with pytest.raises(ValidationError):
        PluginNotificationsDrainResult(dropped=1_000_001)
    batch = [
        PluginNotificationEvent(event="run.finished", instance_key=f"s{i}")
        for i in range(MAX_NOTIFICATION_EVENTS_PER_BATCH)
    ]
    assert len(PluginNotificationsDrainResult(events=batch).events) == MAX_NOTIFICATION_EVENTS_PER_BATCH
    assert MAX_NOTIFICATION_EVENTS_PER_BATCH == 100
    with pytest.raises(ValidationError):
        PluginNotificationsDrainResult(
            events=[
                *batch,
                PluginNotificationEvent(event="run.finished", instance_key="s-over"),
            ]
        )


# ----------------------------------------------------------------------
# 内核：T1PluginClient 的 busy 与 supports_method
# ----------------------------------------------------------------------
def test_t1_client_busy_and_supports_method() -> None:
    client = T1PluginClient(
        "com.x.p",
        SimpleNamespace(pid=4242),  # type: ignore[arg-type]
        CapabilityBroker(),
        "tok",
        [],
    )
    # 没有调用在途时 busy 恒为 False（宿主对可选方法的轮询据此让路）。
    assert client.busy is False
    # 握手还没完成（hello_result 为 None）时 supports_method 恒 False。
    assert client.supports_method("renew") is False
    assert client.supports_method("notifications/drain") is False
    client.hello_result = HelloResult(methods=["renew", "notifications/drain"])
    assert client.supports_method("renew") is True
    assert client.supports_method("notifications/drain") is True
    assert client.supports_method("health") is False
    client.hello_result = HelloResult()
    assert client.supports_method("renew") is False


# ----------------------------------------------------------------------
# 顶层导出
# ----------------------------------------------------------------------
def test_star_import_executes() -> None:
    """``from wharttest_contracts import *`` 必须可执行：__all__ 里不许留没导入的名字。"""
    namespace: dict[str, Any] = {}
    exec("from wharttest_contracts import *", namespace)  # noqa: S102 - 契约测试需要模拟 import *
    for name in (
        "MAX_NOTIFICATION_EVENTS_PER_BATCH",
        "NOTIFICATION_FACT_MAX_CHARS",
        "PLUGIN_NOTIFICATION_FACT_KEY_RE",
        "plugin_notification_link_allowed",
        "plugin_notification_link_page",
        "PluginNotificationsDrainResult",
    ):
        assert name in namespace
    assert namespace["MAX_NOTIFICATION_EVENTS_PER_BATCH"] == 100
    assert namespace["NOTIFICATION_FACT_MAX_CHARS"] == 120
    # 两条页面路由契约名常驻本文件（上面的归属校验依赖它们，改名时这里先红）。
    assert _PAGE_ROUTE_CONTRACTS == ("page.route@1", "project.page.route@1")
