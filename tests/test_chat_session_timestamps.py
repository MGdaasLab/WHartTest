from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_services.chat import CoreChatService
from wharttest_services.chat.common import refresh_session_time_label, touch_session_updated


def test_turn_messages_carry_paired_user_and_assistant_timestamps() -> None:
    """对话回合的用户提问与助手回复都带 ISO 时间戳，前端据此计算本轮耗时（耗时 14s 摘要行）。"""
    chat = CoreChatService()
    created = chat.create_session({"title": "耗时口径"}, owner_user_id="u-ts", tenant_id="t-1")
    result = asyncio.run(
        chat.send_message(
            created["id"],
            {"content": "你好"},
            owner_user_id="u-ts",
            tenant_id="t-1",
        )
    )
    user_ts = result["userMessage"]["timestamp"]
    reply_ts = result["assistantMessage"]["timestamp"]
    assert datetime.fromisoformat(user_ts) <= datetime.fromisoformat(reply_ts)


def test_refresh_session_time_label_supports_legacy_updated_at_iso_snapshots() -> None:
    now_utc = datetime(2026, 12, 1, 14, 30, 0, tzinfo=UTC)
    legacy_sess = {
        "id": "s-legacy-iso",
        "group": "今天",
        "updatedAt": "刚刚",
        "updatedAtIso": (now_utc - timedelta(hours=2)).isoformat(),
    }
    refresh_session_time_label(legacy_sess, now_dt=now_utc, tz_offset_minutes=480)
    assert legacy_sess["group"] == "今天"
    assert legacy_sess["updatedAt"] == "20:30"
    assert "updatedAtIso" not in legacy_sess
    assert "updatedAtTs" not in legacy_sess

    # Re-touching migrates storage to canonical updatedAtTs and drops updatedAtIso.
    migrated = {"id": "s-mig", "updatedAtIso": "2026-11-30T00:00:00+00:00"}
    touch_session_updated(migrated, now_dt=now_utc)
    assert migrated["updatedAtTs"] == now_utc.isoformat()
    assert "updatedAtIso" not in migrated


def test_record_plugin_ai_turn_updates_canonical_timestamp_and_strips_internal_fields() -> None:
    chat = CoreChatService()
    out = chat.record_plugin_ai_turn(
        title="插件评审记录",
        user_content="请评审需求",
        assistant_content='{"score": 95}',
        plugin_id="requirements",
    )
    assert out["updatedAt"] == "刚刚"
    assert out["group"] == "今天"
    assert "updatedAtTs" not in out
    assert "updatedAtIso" not in out

    raw = next(s for s in chat._sessions if s["id"] == out["id"])
    assert raw.get("updatedAtTs")
    # WHTEST-1263：展示时间优先取最后一次用户发送的时间，老化要同步改两个字段。
    aged = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    raw["updatedAtTs"] = aged
    raw["lastSentAtTs"] = aged
    fetched = chat.get_session(out["id"], tz_offset_minutes=480)
    assert fetched["updatedAt"] != "刚刚"
    assert "updatedAtTs" not in fetched


def test_dashboard_overview_recent_sessions_use_canonical_session_timestamp() -> None:
    app = create_app()
    rt = app.state.runtime
    with AsgiTestClient(app) as client:
        created = client.post("/api/v1/chat/sessions", json={"title": "概览时间校准"}).json()
        sid = created["id"]
        raw = next(s for s in rt.core.chat._sessions if s["id"] == sid)
        aged_utc = datetime.now(UTC) - timedelta(days=3)
        raw["updatedAtTs"] = aged_utc.isoformat()

        overview = client.get("/api/v1/dashboard/overview", params={"tzOffsetMinutes": 480}).json()
        target = next(item for item in overview["recentSessions"] if item["id"] == sid)
        assert target["updatedAt"] != "刚刚"
        assert "updatedAtTs" not in target
