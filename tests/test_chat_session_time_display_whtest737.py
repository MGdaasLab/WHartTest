"""WHTEST-737 LLM 对话会话时间展示回归。

根因：会话 ``updatedAt`` 在所有写入点被硬编码为「刚刚」，且从未记录真实时间戳，
导致对话列表无论何时都显示「刚刚」。修复：写入时记录 ``updatedAtTs``（唯一事实源），
读取时按真实时间派生 ``group`` / ``updatedAt``（查看者时区，与 WHTEST-699 同一约定）；
没有 timestamps 的旧快照保留原文案，不伪造时间；出站副本不暴露内部字段 updatedAtTs。
"""

from __future__ import annotations

import os
import time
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
from wharttest_services.chat.common import session_time_display

SESSIONS_URL = "/api/v1/chat/sessions"

# 固定当前时刻为 2026-11-23T18:30:00Z（东八区为 2026-11-24 02:30）。
FIXED_UTC = datetime(2026, 11, 23, 18, 30, tzinfo=UTC)


def _freeze_chat_now(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return FIXED_UTC.astimezone(tz) if tz is not None else FIXED_UTC.replace(tzinfo=None)

    for module in (common_module, approvals_module, sessions_module, turns_module):
        monkeypatch.setattr(module, "datetime", _FrozenDatetime)


@pytest.fixture
def utc_server_tz() -> Any:
    """把进程本地时区固定为 UTC（部署容器口径），验证缺失偏移时的回退。"""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


def _age_session(app: Any, session_id: str, delta: timedelta) -> None:
    sess = next(s for s in app.state.runtime.core.chat._sessions if s["id"] == session_id)
    sess["updatedAtTs"] = (FIXED_UTC - delta).isoformat()


def _listed(app_client: AsgiTestClient, session_id: str, tz: int | None = None) -> dict[str, Any]:
    params = {"tzOffsetMinutes": tz} if tz is not None else {}
    payload = app_client.get(SESSIONS_URL, params=params).json()
    return next(item for item in payload["items"] if item["id"] == session_id)


# ----------------------------------------------------------------------
# 纯函数：真实时间 → 展示口径
# ----------------------------------------------------------------------
def test_display_within_one_minute_is_just_now() -> None:
    for tz in (480, 0, -300, None):
        assert session_time_display(
            (FIXED_UTC - timedelta(seconds=30)).isoformat(), FIXED_UTC, tz
        ) == ("今天", "刚刚")
    # 轻微时钟偏差（更新时间略晚于当前）不得显示负数或报错。
    assert session_time_display(
        (FIXED_UTC + timedelta(seconds=10)).isoformat(), FIXED_UTC, 480
    ) == ("今天", "刚刚")


def test_display_today_uses_viewer_timezone() -> None:
    ts = (FIXED_UTC - timedelta(hours=1)).isoformat()  # 17:30Z
    assert session_time_display(ts, FIXED_UTC, 480) == ("今天", "01:30")  # 东八区次日凌晨
    assert session_time_display(ts, FIXED_UTC, 0) == ("今天", "17:30")
    assert session_time_display(ts, FIXED_UTC, -300) == ("今天", "12:30")


def test_display_yesterday_and_earlier() -> None:
    # 3 小时前：东八区已跨天 → 昨天；UTC 仍是当天。
    ts_3h = (FIXED_UTC - timedelta(hours=3)).isoformat()
    assert session_time_display(ts_3h, FIXED_UTC, 480) == ("昨天", "23:30")
    assert session_time_display(ts_3h, FIXED_UTC, 0) == ("今天", "15:30")
    # 2~7 天前：分组「近 7 天」，标签带日期。
    ts_2d = (FIXED_UTC - timedelta(days=2)).isoformat()
    assert session_time_display(ts_2d, FIXED_UTC, 480) == ("近 7 天", "11-22 02:30")
    ts_5d = (FIXED_UTC - timedelta(days=5)).isoformat()
    assert session_time_display(ts_5d, FIXED_UTC, 480) == ("近 7 天", "11-19 02:30")
    ts_7d = (FIXED_UTC - timedelta(days=7)).isoformat()
    assert session_time_display(ts_7d, FIXED_UTC, 480) == ("近 7 天", "11-17 02:30")
    # 8~30 天前：分组「近 30 天」。
    ts_8d = (FIXED_UTC - timedelta(days=8)).isoformat()
    assert session_time_display(ts_8d, FIXED_UTC, 480) == ("近 30 天", "11-16 02:30")
    ts_30d = (FIXED_UTC - timedelta(days=30)).isoformat()
    assert session_time_display(ts_30d, FIXED_UTC, 480) == ("近 30 天", "10-25 02:30")
    # 超过 30 天：分组「一个月前」。
    ts_31d = (FIXED_UTC - timedelta(days=31)).isoformat()
    assert session_time_display(ts_31d, FIXED_UTC, 480) == ("一个月前", "10-24 02:30")
    # 跨年补年份，且归入「一个月前」。
    assert session_time_display("2025-12-30T10:00:00+00:00", FIXED_UTC, 480) == (
        "一个月前",
        "2025-12-30 18:00",
    )


def test_display_parses_z_suffix_and_naive_as_utc_and_clamps_offset() -> None:
    assert session_time_display("2026-11-23T17:30:00Z", FIXED_UTC, 0) == ("今天", "17:30")
    assert session_time_display("2026-11-23T17:30:00", FIXED_UTC, 0) == ("今天", "17:30")
    # 越界偏移钳制到 ±14 小时（与 oplogs / notifications 一致）。
    ts = (FIXED_UTC - timedelta(hours=1)).isoformat()
    assert session_time_display(ts, FIXED_UTC, 9999) == ("今天", "07:30")
    assert session_time_display(ts, FIXED_UTC, -9999) == ("今天", "03:30")


def test_display_invalid_timestamp_returns_none() -> None:
    assert session_time_display("", FIXED_UTC, 480) is None
    assert session_time_display("not-a-date", FIXED_UTC, 480) is None


def test_display_missing_offset_falls_back_to_server_local(utc_server_tz: Any) -> None:
    ts = (FIXED_UTC - timedelta(hours=1)).isoformat()
    assert session_time_display(ts, FIXED_UTC, None) == ("今天", "17:30")


# ----------------------------------------------------------------------
# 接口：创建 / 列表 / 详情 / 重命名 / 发送
# ----------------------------------------------------------------------
def test_created_session_shows_just_now_then_real_time_after_ageing(
    monkeypatch: pytest.MonkeyPatch, utc_server_tz: Any
) -> None:
    _freeze_chat_now(monkeypatch)
    app = create_app()
    with AsgiTestClient(app) as client:
        created = client.post(SESSIONS_URL, json={"title": "时间展示回归"}).json()
        sid = created["id"]
        assert created["updatedAt"] == "刚刚"
        assert created["group"] == "今天"
        assert "updatedAtTs" not in created  # 内部存储字段不出站

        # 1 小时前更新：东八区看到当天凌晨的真实时刻，不再是「刚刚」。
        _age_session(app, sid, timedelta(hours=1))
        item = _listed(client, sid, tz=480)
        assert item["updatedAt"] == "01:30"
        assert item["group"] == "今天"
        assert "updatedAtTs" not in item

        detail = client.get(f"{SESSIONS_URL}/{sid}", params={"tzOffsetMinutes": 480}).json()
        assert detail["updatedAt"] == "01:30"
        assert detail["group"] == "今天"
        assert "updatedAtTs" not in detail

        # 旧客户端不传偏移：回退服务器本地时间（此处固定 UTC）。
        assert _listed(client, sid)["updatedAt"] == "17:30"


def test_aged_sessions_group_by_yesterday_and_earlier(monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze_chat_now(monkeypatch)
    app = create_app()
    with AsgiTestClient(app) as client:
        cases = [
            ("昨天分组", timedelta(hours=3), "昨天", "23:30"),
            ("近7天分组", timedelta(days=5), "近 7 天", "11-19 02:30"),
            ("近30天分组", timedelta(days=15), "近 30 天", "11-09 02:30"),
            ("一个月前分组", timedelta(days=45), "一个月前", "10-10 02:30"),
        ]
        ids = []
        for title, delta, _group, _label in cases:
            sid = client.post(SESSIONS_URL, json={"title": title}).json()["id"]
            _age_session(app, sid, delta)
            ids.append(sid)
        sid_cross = client.post(SESSIONS_URL, json={"title": "跨年"}).json()["id"]
        sess = next(s for s in app.state.runtime.core.chat._sessions if s["id"] == sid_cross)
        sess["updatedAtTs"] = "2025-12-30T10:00:00+00:00"

        for sid, (_title, _delta, group, label) in zip(ids, cases, strict=True):
            item = _listed(client, sid, tz=480)
            assert (item["group"], item["updatedAt"]) == (group, label)
        cross = _listed(client, sid_cross, tz=480)
        assert (cross["group"], cross["updatedAt"]) == ("一个月前", "2025-12-30 18:00")


def test_rename_aged_session_refreshes_time(monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze_chat_now(monkeypatch)
    app = create_app()
    with AsgiTestClient(app) as client:
        sid = client.post(SESSIONS_URL, json={"title": "待重命名"}).json()["id"]
        _age_session(app, sid, timedelta(days=5))
        assert _listed(client, sid, tz=480)["updatedAt"] == "11-19 02:30"

        renamed = client.request("PATCH", f"{SESSIONS_URL}/{sid}", json={"title": "新名字"}).json()
        assert renamed["updatedAt"] == "刚刚"
        assert renamed["group"] == "今天"
        assert "updatedAtTs" not in renamed
        # 真实时间戳已刷新为当前时刻。
        sess = next(s for s in app.state.runtime.core.chat._sessions if s["id"] == sid)
        assert sess["updatedAtTs"] == FIXED_UTC.isoformat()


def test_summarize_title_pending_early_exit_outbound_matches_list(
    monkeypatch: pytest.MonkeyPatch, utc_server_tz: Any
) -> None:
    """WHTEST-745：onlyIfPending 早退副本也需要出站盖章。

    已有真实标题的会话老化后，summarize-title(onlyIfPending=true) 走早退路径：
    出站不得泄露内部字段 updatedAtTs，时间文案必须按真实时间派生、与列表一致，
    而不是存储态兼容旧消费方的「刚刚 / 今天」。
    """
    _freeze_chat_now(monkeypatch)
    app = create_app()
    with AsgiTestClient(app) as client:
        sid = client.post(SESSIONS_URL, json={"title": "已有真实标题"}).json()["id"]
        _age_session(app, sid, timedelta(days=5))
        listed = _listed(client, sid)  # 不传偏移：与 summarize-title 同走服务器本地回退

        resp = client.post(f"{SESSIONS_URL}/{sid}/summarize-title", json={"onlyIfPending": True})
        assert resp.status_code == 200
        body = resp.json()
        assert body["title"] == "已有真实标题"
        assert "updatedAtTs" not in body  # 内部存储字段不出站
        assert (body["group"], body["updatedAt"]) == ("近 7 天", "11-18 18:30")
        assert (body["group"], body["updatedAt"]) == (listed["group"], listed["updatedAt"])
        # 只弹出出站副本的字段，存储态事实源不受影响。
        sess = next(s for s in app.state.runtime.core.chat._sessions if s["id"] == sid)
        assert sess["updatedAtTs"] == (FIXED_UTC - timedelta(days=5)).isoformat()


def test_legacy_sessions_without_timestamp_keep_their_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_chat_now(monkeypatch)
    app = create_app()
    with AsgiTestClient(app) as client:
        # 演示种子会话没有 updatedAtTs：保留原展示口径，不伪造时间。
        legacy = _listed(client, "sess-002", tz=480)
        assert legacy["updatedAt"] == "11:08"
        assert legacy["group"] == "今天"

        app.state.runtime.core.chat._sessions.append(
            {
                "id": "sess-no-ts",
                "title": "旧快照会话",
                "group": "更早",
                "updatedAt": "3 天前",
                "messages": [],
                "stats": {"tokenTotal": 0, "tokens": "0"},
            }
        )
        item = _listed(client, "sess-no-ts", tz=480)
        assert (item["group"], item["updatedAt"]) == ("更早", "3 天前")


@pytest.mark.asyncio
async def test_send_message_refreshes_session_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    _freeze_chat_now(monkeypatch)

    chat = CoreChatService()
    session_id = chat.create_session({"title": "发送刷新"})["id"]
    sess = next(s for s in chat._sessions if s["id"] == session_id)
    sess["updatedAtTs"] = (FIXED_UTC - timedelta(days=5)).isoformat()
    assert chat.get_session(session_id, tz_offset_minutes=480)["updatedAt"] == "11-19 02:30"

    # 没有模型配置 → 走「未配置 API Key」分支，无需 runner。
    result = await chat.send_message(
        session_id,
        {"content": "现在几点", "tzOffsetMinutes": 480},
        runner=None,
        ai_gateway=None,
    )
    assert result["session"]["updatedAt"] == "刚刚"
    assert result["session"]["group"] == "今天"
    assert "updatedAtTs" not in result["session"]
    assert chat.get_session(session_id)["updatedAt"] == "刚刚"


@pytest.mark.asyncio
async def test_implicit_session_creation_records_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    _freeze_chat_now(monkeypatch)

    chat = CoreChatService()
    result = await chat.send_message(
        "sess-implicit-737",
        {"content": "直接发消息建会话", "tzOffsetMinutes": 480},
        runner=None,
        ai_gateway=None,
    )
    assert result["session"]["updatedAt"] == "刚刚"
    sess = next(s for s in chat._sessions if s["id"] == "sess-implicit-737")
    assert sess["updatedAtTs"] == FIXED_UTC.isoformat()
    # 老化后按真实时间展示（WHTEST-1263：展示优先取最后一次发送时间，两个字段同步老化）。
    aged = (FIXED_UTC - timedelta(hours=3)).isoformat()
    sess["updatedAtTs"] = aged
    sess["lastSentAtTs"] = aged
    detail = chat.get_session("sess-implicit-737", tz_offset_minutes=480)
    assert (detail["group"], detail["updatedAt"]) == ("昨天", "23:30")


def test_message_timestamp_fallback_and_promote_on_rename(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_chat_now(monkeypatch)
    app = create_app()
    with AsgiTestClient(app) as client:
        older_id = client.post(SESSIONS_URL, json={"title": "较早会话"}).json()["id"]
        newer_id = client.post(SESSIONS_URL, json={"title": "较新会话"}).json()["id"]
        _age_session(app, older_id, timedelta(days=45))
        assert _listed(client, older_id, tz=480)["group"] == "一个月前"

        # 仅有最后一条消息 timestamp 时，也能派生准确的时间分档。
        app.state.runtime.core.chat._sessions.append(
            {
                "id": "sess-msg-ts-only",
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
            }
        )
        msg_ts_item = _listed(client, "sess-msg-ts-only", tz=480)
        assert msg_ts_item["group"] == "近 30 天"
        assert msg_ts_item["updatedAt"] == "11-12 02:30"

        # 重命名较早会话后应更新到「今天」并提升至列表顶部（位于较新会话之前）。
        client.request("PATCH", f"{SESSIONS_URL}/{older_id}", json={"title": "已激活的旧会话"})
        items = client.get(SESSIONS_URL, params={"tzOffsetMinutes": 480}).json()["items"]
        ids = [item["id"] for item in items]
        assert ids.index(older_id) < ids.index(newer_id)
