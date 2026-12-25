"""WHTEST-746 LLM 对话会话列表排序回归。

根因：分组文案按 updatedAtTs 派生（WHTEST-737），但列表仍按内部创建序返回；
老会话今天活跃（发消息/重命名）而较新会话已冷却时，列表顺序与派生分组错位，
前端侧栏/快捷抽屉出现重复或乱序分组头。修复：出站列表按真实更新时间由近到远
稳定排序（与分组同一时间回退链），无时间戳的旧会话保持原序垫底。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

import pytest
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_services.chat import CoreChatService
from wharttest_services.chat import approvals as approvals_module
from wharttest_services.chat import common as common_module
from wharttest_services.chat import sessions as sessions_module
from wharttest_services.chat import turns as turns_module

SESSIONS_URL = "/api/v1/chat/sessions"

# 与 WHTEST-737 回归同一固定时刻：2026-11-23T18:30:00Z（东八区为 2026-11-24 02:30）。
FIXED_UTC = datetime(2026, 11, 23, 18, 30, tzinfo=UTC)

_GROUP_RANK = {"今天": 0, "昨天": 1, "近 7 天": 2, "近 30 天": 3, "一个月前": 4}


def _freeze_chat_now(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return FIXED_UTC.astimezone(tz) if tz is not None else FIXED_UTC.replace(tzinfo=None)

    for module in (common_module, approvals_module, sessions_module, turns_module):
        monkeypatch.setattr(module, "datetime", _FrozenDatetime)


def _chat(app: Any) -> Any:
    return app.state.runtime.core.chat


def _age(app: Any, session_id: str, delta: timedelta) -> None:
    sess = next(s for s in _chat(app)._sessions if s["id"] == session_id)
    sess["updatedAtTs"] = (FIXED_UTC - delta).isoformat()


def _scramble(app: Any, ordered_ids: list[str]) -> None:
    """把内部存储摆成指定顺序（模拟旧快照创建序/未置顶的写入路径），其余会话垫底。"""
    sessions = _chat(app)._sessions
    by_id = {s["id"]: s for s in sessions}
    head = [by_id[sid] for sid in ordered_ids]
    tail = [s for s in sessions if s["id"] not in set(ordered_ids)]
    sessions[:] = head + tail


def _created_items(payload: dict[str, Any], created_ids: list[str]) -> list[dict[str, Any]]:
    wanted = set(created_ids)
    return [item for item in payload["items"] if item["id"] in wanted]


def _assert_group_sequence(groups: list[str]) -> None:
    """分组头必须连续（不重复出现）且按由近到远排列。"""
    seen: set[str] = set()
    prev: str | None = None
    ranks: list[int] = []
    for group in groups:
        if group != prev:
            assert group not in seen, f"分组头重复/乱序: {groups}"
            seen.add(group)
            prev = group
        ranks.append(_GROUP_RANK[group])
    assert ranks == sorted(ranks), f"分组未按由近到远排列: {groups}"


def test_repro_renamed_old_session_sorts_above_cooled_newer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺陷复现：s1/s2/s3 依次创建 → s2 老化 2 天 → 今天重命名 s1。

    列表必须按更新时间降序返回 [s1今天, s3今天, s2近7天]，
    而不是内部创建序 [s3今天, s2近7天, s1今天] 导致的 今天/近7天/今天 碎片。
    """
    _freeze_chat_now(monkeypatch)
    app = create_app()
    with AsgiTestClient(app) as client:
        s1 = client.post(SESSIONS_URL, json={"title": "老会话今天重命名"}).json()["id"]
        s2 = client.post(SESSIONS_URL, json={"title": "已冷却的较新会话"}).json()["id"]
        s3 = client.post(SESSIONS_URL, json={"title": "今天早些的会话"}).json()["id"]
        _age(app, s2, timedelta(days=2))
        _age(app, s3, timedelta(hours=1))
        client.request("PATCH", f"{SESSIONS_URL}/{s1}", json={"title": "今天活跃的老会话"})
        # 即便内部存储被摆成冷却会话在前的乱序（旧快照口径），出站仍须按更新时间排序。
        _scramble(app, [s2, s3, s1])

        payload = client.get(SESSIONS_URL, params={"tzOffsetMinutes": 480}).json()
        items = _created_items(payload, [s1, s2, s3])
        assert [item["id"] for item in items] == [s1, s3, s2]
        assert [item["group"] for item in items] == ["今天", "今天", "近 7 天"]
        _assert_group_sequence([item["group"] for item in items])
        assert items[0]["updatedAt"] == "刚刚"
        assert all("updatedAtTs" not in item for item in payload["items"])


def test_within_same_group_most_recent_first(monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze_chat_now(monkeypatch)
    app = create_app()
    with AsgiTestClient(app) as client:
        older = client.post(SESSIONS_URL, json={"title": "今天较早"}).json()["id"]
        newer = client.post(SESSIONS_URL, json={"title": "今天较晚"}).json()["id"]
        _age(app, older, timedelta(hours=2))
        _age(app, newer, timedelta(hours=1))
        _scramble(app, [older, newer])

        payload = client.get(SESSIONS_URL, params={"tzOffsetMinutes": 480}).json()
        items = _created_items(payload, [older, newer])
        assert [item["id"] for item in items] == [newer, older]
        assert [item["group"] for item in items] == ["今天", "今天"]


def test_legacy_without_timestamp_keep_original_order_at_bottom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_chat_now(monkeypatch)
    app = create_app()
    with AsgiTestClient(app) as client:
        fresh = client.post(SESSIONS_URL, json={"title": "有时间戳的新会话"}).json()["id"]
        # 无 updatedAtTs 也无消息时间戳的旧快照会话：保持原序垫底，不伪造时间。
        _chat(app)._sessions.insert(
            0,
            {
                "id": "sess-legacy-b",
                "title": "旧快照乙",
                "group": "更早",
                "updatedAt": "3 天前",
                "messages": [],
                "stats": {"tokenTotal": 0, "tokens": "0"},
            },
        )
        _chat(app)._sessions.insert(
            0,
            {
                "id": "sess-legacy-a",
                "title": "旧快照甲",
                "group": "更早",
                "updatedAt": "5 天前",
                "messages": [],
                "stats": {"tokenTotal": 0, "tokens": "0"},
            },
        )

        payload = client.get(SESSIONS_URL, params={"tzOffsetMinutes": 480}).json()
        ids = [item["id"] for item in payload["items"]]
        assert ids[0] == fresh
        legacy_ids = [sid for sid in ids if sid.startswith("sess-legacy-") or sid in {
            "sess-001", "sess-002", "sess-003", "sess-004", "sess-005"
        }]
        # 无时间戳会话整体垫底，且内部相对顺序不变（甲在乙前，种子按原序）。
        assert legacy_ids == [
            "sess-legacy-a",
            "sess-legacy-b",
            "sess-001",
            "sess-002",
            "sess-003",
            "sess-004",
            "sess-005",
        ]
        legacy_a = next(i for i in payload["items"] if i["id"] == "sess-legacy-a")
        assert (legacy_a["group"], legacy_a["updatedAt"]) == ("更早", "5 天前")


def test_sort_falls_back_to_last_message_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze_chat_now(monkeypatch)
    app = create_app()
    with AsgiTestClient(app) as client:
        fresh = client.post(SESSIONS_URL, json={"title": "有时间戳"}).json()["id"]
        _chat(app)._sessions.insert(
            0,
            {
                "id": "sess-msg-ts",
                "title": "仅消息时间戳",
                "group": "更早",
                "updatedAt": "刚刚",
                "messages": [
                    {
                        "id": "m-1",
                        "role": "assistant",
                        "content": "ok",
                        "timestamp": (FIXED_UTC - timedelta(days=12)).isoformat(),
                    }
                ],
                "stats": {"tokenTotal": 0, "tokens": "0"},
            },
        )
        _chat(app)._sessions.insert(
            0,
            {
                "id": "sess-no-ts",
                "title": "无任何时间戳",
                "group": "更早",
                "updatedAt": "3 天前",
                "messages": [],
                "stats": {"tokenTotal": 0, "tokens": "0"},
            },
        )

        payload = client.get(SESSIONS_URL, params={"tzOffsetMinutes": 480}).json()
        items = _created_items(payload, [fresh, "sess-msg-ts", "sess-no-ts"])
        # 排序与分组同一回退链：消息时间戳（12 天前）晚于无时间戳垫底。
        assert [item["id"] for item in items] == [fresh, "sess-msg-ts", "sess-no-ts"]
        assert items[1]["group"] == "近 30 天"


def test_keyword_filter_keeps_sorted_order(monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze_chat_now(monkeypatch)
    app = create_app()
    with AsgiTestClient(app) as client:
        jia = client.post(SESSIONS_URL, json={"title": "排序甲"}).json()["id"]
        yi = client.post(SESSIONS_URL, json={"title": "排序乙"}).json()["id"]
        client.post(SESSIONS_URL, json={"title": "无关会话"})
        _age(app, jia, timedelta(hours=3))  # 东八区已跨天 → 昨天
        _age(app, yi, timedelta(hours=1))  # 今天
        _scramble(app, [jia, yi])

        payload = client.get(
            SESSIONS_URL, params={"tzOffsetMinutes": 480, "keyword": "排序"}
        ).json()
        assert [item["id"] for item in payload["items"]] == [yi, jia]
        assert [item["group"] for item in payload["items"]] == ["今天", "昨天"]


def test_listing_does_not_mutate_storage_order(monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze_chat_now(monkeypatch)
    app = create_app()
    with AsgiTestClient(app) as client:
        older = client.post(SESSIONS_URL, json={"title": "较早"}).json()["id"]
        newer = client.post(SESSIONS_URL, json={"title": "较晚"}).json()["id"]
        _age(app, older, timedelta(days=2))
        _scramble(app, [older, newer])
        before = [s["id"] for s in _chat(app)._sessions]

        client.get(SESSIONS_URL, params={"tzOffsetMinutes": 480})
        assert [s["id"] for s in _chat(app)._sessions] == before


@pytest.mark.asyncio
async def test_sync_and_async_lists_share_same_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    _freeze_chat_now(monkeypatch)

    chat = CoreChatService()
    s1 = chat.create_session({"title": "同步异步同序一"})["id"]
    s2 = chat.create_session({"title": "同步异步同序二"})["id"]
    s3 = chat.create_session({"title": "同步异步同序三"})["id"]
    by_id = {s["id"]: s for s in chat._sessions}
    by_id[s1]["updatedAtTs"] = FIXED_UTC.isoformat()
    by_id[s2]["updatedAtTs"] = (FIXED_UTC - timedelta(days=2)).isoformat()
    by_id[s3]["updatedAtTs"] = (FIXED_UTC - timedelta(hours=1)).isoformat()
    chat._sessions[:] = [by_id[s2], by_id[s3], by_id[s1]]

    sync_items = chat.list_sessions(is_admin=True, tz_offset_minutes=480)["items"]
    async_items = (await chat.list_sessions_async(is_admin=True, tz_offset_minutes=480))["items"]
    assert [item["id"] for item in sync_items] == [s1, s3, s2]
    assert [item["id"] for item in async_items] == [s1, s3, s2]
    # 内部存储顺序不受出站排序影响。
    assert [s["id"] for s in chat._sessions] == [s2, s3, s1]
