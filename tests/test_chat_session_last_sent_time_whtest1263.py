"""WHTEST-1263 LLM 对话会话时间改为「最后一次发送对话的时间」回归。

原口径（WHTEST-737）：会话列表时间跟 updatedAtTs 走——助手回复、工具调用、审批、重命名等
任何写入都会把列表时间推到「刚刚」。产品裁决改为「最后一次发送对话的时间」：
- 发送（含流式 / 非流式 / 插件 AI 调用发起）时盖 lastSentAtTs；
- 展示（refresh_session_time_label）与排序（session_updated_dt）优先取它，助手侧更新不再挪动时间；
- 旧会话缺 lastSentAtTs 时回落 updatedAtTs 链，兼容存量数据。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from wharttest_services.chat.common import (
    refresh_session_time_label,
    session_updated_dt,
    touch_session_user_activity,
)


def _sess(**extra: Any) -> dict[str, Any]:
    sess: dict[str, Any] = {
        'id': 's-1263',
        'title': '会话',
        'group': '今天',
        'updatedAt': '刚刚',
        'messages': [],
    }
    sess.update(extra)
    return sess


def test_display_prefers_last_sent_time_over_newer_updates() -> None:
    """发送后助手侧又更新过（重命名 / 回复落盘）：列表时间仍是最后一次发送的时间。"""
    sent_at = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
    updated_at = datetime(2026, 12, 10, 3, 30, tzinfo=UTC)
    now = datetime(2026, 12, 10, 4, 0, tzinfo=UTC)
    sess = _sess(updatedAtTs=updated_at.isoformat())
    touch_session_user_activity(sess, now_dt=sent_at)
    refresh_session_time_label(sess, now_dt=now, tz_offset_minutes=480)
    # 2 小时前发送 → 东八区当天 10:00
    assert sess['updatedAt'] == '10:00', sess
    assert sess['group'] == '今天'


def test_display_falls_back_to_updated_ts_for_legacy_sessions() -> None:
    """旧会话没有 lastSentAtTs：按 updatedAtTs 派生（WHTEST-737 既有行为不回退）。"""
    updated_at = datetime(2026, 12, 8, 20, 0, tzinfo=UTC)
    now = datetime(2026, 12, 10, 4, 0, tzinfo=UTC)
    sess = _sess(updatedAtTs=updated_at.isoformat())
    refresh_session_time_label(sess, now_dt=now, tz_offset_minutes=480)
    # 昨天 04:00（东八区）
    assert sess['group'] == '昨天'
    assert sess['updatedAt'] == '04:00'


def test_session_updated_dt_prefers_last_sent_time() -> None:
    """排序口径（WHTEST-746）与展示同链：优先 lastSentAtTs。"""
    sent_at = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
    updated_at = datetime(2026, 12, 10, 3, 30, tzinfo=UTC)
    sess = _sess(updatedAtTs=updated_at.isoformat(), lastSentAtTs=sent_at.isoformat())
    assert session_updated_dt(sess) == sent_at

    legacy = _sess(updatedAtTs=updated_at.isoformat())
    assert session_updated_dt(legacy) == updated_at

    bare = _sess()
    assert session_updated_dt(bare) is None


def test_outbound_copy_strips_internal_fields() -> None:
    """出站副本不暴露内部时间戳字段（与 updatedAtTs 同一处理）。"""
    base = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
    sess = _sess(updatedAtTs=base.isoformat())
    touch_session_user_activity(sess, now_dt=base)
    refresh_session_time_label(
        sess, now_dt=datetime(2026, 12, 10, 2, 30, tzinfo=UTC), tz_offset_minutes=0
    )
    assert 'lastSentAtTs' not in sess
    assert 'updatedAtTs' not in sess


def test_rename_after_send_does_not_move_display_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """服务级：发送后重命名会话，列表显示时间仍是最后一次发送的时间。"""
    from wharttest_services.chat import CoreChatService

    svc = CoreChatService()
    created = svc.create_session(
        {"title": "重命名前的会话"},
        owner_user_id="u-1263",
        tenant_id="t-1",
    )
    sid = created["id"]
    raw = next(s for s in svc._sessions if s["id"] == sid)
    sent_at = datetime(2026, 12, 9, 23, 0, tzinfo=UTC)
    raw["lastSentAtTs"] = sent_at.isoformat()
    raw["updatedAtTs"] = sent_at.isoformat()

    frozen = type(
        "_FrozenDatetime",
        (datetime,),
        {
            "now": classmethod(
                lambda cls, tz=None: (
                    datetime(2026, 12, 10, 3, 0, tzinfo=tz) if tz is not None else datetime(2026, 12, 10, 3, 0)
                ),
            ),
        },
    )
    monkeypatch.setattr("wharttest_services.chat.sessions.datetime", frozen)
    svc.rename_session(
        sid, {"title": "改名后的会话"}, owner_user_id="u-1263", tenant_id="t-1"
    )
    out = svc.list_sessions(owner_user_id="u-1263", tenant_id="t-1")
    item = next(i for i in out["items"] if i["id"] == sid)
    # 改名发生在发送之后：显示时间不跟改名走，仍是最后一次发送（东八区 07:00）
    assert item['updatedAt'] == '07:00', item
    assert item['title'] == '改名后的会话'