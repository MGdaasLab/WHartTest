"""WHTEST-699 对话消息时间时区回归。

根因：消息时间戳 ``HH:mm`` 原先用 ``datetime.now()``（服务器进程时区）生成，
部署容器默认 UTC，导致东八区用户看到的时间慢 8 小时。修复沿用 oplogs /
notifications / dashboard 的既有约定：前端随消息携带 ``tzOffsetMinutes``
（兼容 ``tz_offset_minutes``），服务端按查看者时区格式化；缺失时回退服务器
本地时间以兼容旧客户端。
"""

from __future__ import annotations

from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_services.chat import CoreChatService
from wharttest_services.chat import turns as turns_module
from wharttest_services.chat.turns import _message_now_str, _viewer_tz_offset_minutes

# 固定当前时刻为 2026-11-23T18:30:00Z（东八区为 2026-11-24 02:30）。
FIXED_UTC = datetime(2026, 11, 23, 18, 30, tzinfo=UTC)


def _freeze_turns_now(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return FIXED_UTC.astimezone(tz) if tz is not None else FIXED_UTC.replace(tzinfo=None)

    monkeypatch.setattr(turns_module, "datetime", _FrozenDatetime)


def test_viewer_tz_offset_reads_camel_and_snake_and_clamps() -> None:
    assert _viewer_tz_offset_minutes({"tzOffsetMinutes": 480}) == 480
    assert _viewer_tz_offset_minutes({"tz_offset_minutes": 480}) == 480
    # camelCase 优先于 snake_case。
    assert _viewer_tz_offset_minutes({"tzOffsetMinutes": 480, "tz_offset_minutes": -300}) == 480
    # 越界钳制到 ±14 小时（与 notifications / oplogs 一致）。
    assert _viewer_tz_offset_minutes({"tzOffsetMinutes": 9999}) == 14 * 60
    assert _viewer_tz_offset_minutes({"tzOffsetMinutes": -9999}) == -14 * 60
    # 缺失 / 非数值 / 布尔 → None（回退服务器本地时间）。
    assert _viewer_tz_offset_minutes({}) is None
    assert _viewer_tz_offset_minutes({"tzOffsetMinutes": "480"}) is None
    assert _viewer_tz_offset_minutes({"tzOffsetMinutes": True}) is None
    assert _viewer_tz_offset_minutes({"tzOffsetMinutes": None}) is None


def test_viewer_tz_offset_non_finite_returns_none() -> None:
    """WHTEST-708：json.loads 默认接受 NaN/±Infinity 字面量，int() 会抛 ValueError/OverflowError。"""
    for raw in (float("nan"), float("inf"), float("-inf")):
        assert _viewer_tz_offset_minutes({"tzOffsetMinutes": raw}) is None
        assert _viewer_tz_offset_minutes({"tz_offset_minutes": raw}) is None
    # 超大整数不受 float 有限性判断影响，仍走 ±14 小时钳制。
    assert _viewer_tz_offset_minutes({"tzOffsetMinutes": 10**400}) == 14 * 60
    assert _viewer_tz_offset_minutes({"tzOffsetMinutes": -(10**400)}) == -14 * 60


def test_message_now_str_formats_in_viewer_tz(monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze_turns_now(monkeypatch)
    assert _message_now_str(480) == "02:30"  # 东八区：18:30Z + 8h
    assert _message_now_str(-300) == "13:30"  # 西五区：18:30Z - 5h
    assert _message_now_str(0) == "18:30"  # UTC
    assert _message_now_str(14 * 60) == "08:30"  # +14h 进位到次日
    assert _message_now_str(-14 * 60) == "04:30"  # -14h
    # 缺失偏移回退服务器本地（冻结后的 naive now），兼容旧客户端。
    assert _message_now_str(None) == "18:30"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra_payload", "expected"),
    [
        ({"tzOffsetMinutes": 480}, "02:30"),
        ({"tz_offset_minutes": 480}, "02:30"),
        ({"tzOffsetMinutes": -300}, "13:30"),
        ({"tzOffsetMinutes": 9999}, "08:30"),
        ({}, "18:30"),
        ({"tzOffsetMinutes": "480"}, "18:30"),
        # WHTEST-708：非有限值按缺失回退服务器本地时间，不得抛未捕获异常。
        ({"tzOffsetMinutes": float("nan")}, "18:30"),
        ({"tzOffsetMinutes": float("inf")}, "18:30"),
        ({"tzOffsetMinutes": float("-inf")}, "18:30"),
        ({"tz_offset_minutes": float("nan")}, "18:30"),
    ],
)
async def test_send_message_time_uses_viewer_timezone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_payload: dict[str, Any],
    expected: str,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    _freeze_turns_now(monkeypatch)

    chat = CoreChatService()
    session_id = chat.create_session({"title": "时区回归"})["id"]
    # 没有模型配置 → 走「未配置 API Key」分支，无需 runner，消息时间仍按查看者时区生成。
    result = await chat.send_message(
        session_id,
        {"content": "现在几点", **extra_payload},
        runner=None,
        ai_gateway=None,
    )
    assert result["userMessage"]["time"] == expected
    assert result["assistantMessage"]["time"] == expected
    # 会话内落盘的两条消息时间一致。
    detail = chat.get_session(session_id)
    assert [m["time"] for m in detail["messages"]] == [expected, expected]


@pytest.mark.asyncio
async def test_stream_message_time_uses_viewer_timezone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    _freeze_turns_now(monkeypatch)

    chat = CoreChatService()
    session_id = chat.create_session({"title": "流式时区回归"})["id"]
    events = [
        evt
        async for evt in chat.stream_message(
            session_id,
            {"content": "现在几点", "tzOffsetMinutes": 480},
            runner=None,
            ai_gateway=None,
        )
    ]
    start = next(evt for evt in events if evt["type"] == "start")
    done = next(evt for evt in events if evt["type"] == "done")
    assert start["userMessage"]["time"] == "02:30"
    assert start["assistantMessage"]["time"] == "02:30"
    assert done["userMessage"]["time"] == "02:30"
    assert done["assistantMessage"]["time"] == "02:30"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [float("nan"), float("inf"), float("-inf")])
async def test_stream_message_non_finite_tz_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: float
) -> None:
    """WHTEST-708：流式入口携带 NaN/±Infinity 不得抛未捕获异常，回退服务器本地时间。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    _freeze_turns_now(monkeypatch)

    chat = CoreChatService()
    session_id = chat.create_session({"title": "流式非有限时区回归"})["id"]
    events = [
        evt
        async for evt in chat.stream_message(
            session_id,
            {"content": "现在几点", "tzOffsetMinutes": raw},
            runner=None,
            ai_gateway=None,
        )
    ]
    start = next(evt for evt in events if evt["type"] == "start")
    done = next(evt for evt in events if evt["type"] == "done")
    assert start["userMessage"]["time"] == "18:30"
    assert start["assistantMessage"]["time"] == "18:30"
    assert done["userMessage"]["time"] == "18:30"
    assert done["assistantMessage"]["time"] == "18:30"


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_routes_non_finite_tz_literal_no_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, literal: str
) -> None:
    """WHTEST-708：发送/流式路由收到非标准 JSON 字面量返回 200 而非 500 internal_error。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:")
    body = '{"content":"hi","tzOffsetMinutes": ' + literal + "}"
    headers = {"Content-Type": "application/json"}
    with TestClient(app) as client:
        sid = client.post("/api/v1/chat/sessions", json={"title": "WHTEST-708"}).json()["id"]
        r_send = client.post(
            f"/api/v1/chat/sessions/{sid}/messages", content=body, headers=headers
        )
        assert r_send.status_code == 200, r_send.text
        assert r_send.json()["userMessage"]["content"] == "hi"
        r_stream = client.post(
            f"/api/v1/chat/sessions/{sid}/messages/stream", content=body, headers=headers
        )
        assert r_stream.status_code == 200, r_stream.text
        assert '"type": "start"' in r_stream.text
        assert '"type": "done"' in r_stream.text
