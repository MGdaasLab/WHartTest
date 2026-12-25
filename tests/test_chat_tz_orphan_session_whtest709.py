"""WHTEST-709 时区解析失败不得留下孤儿空会话。

根因：``_viewer_tz_offset_minutes`` 原在新会话 insert 进 ``_sessions`` 之后才调用，
解析抛错无回滚，会话列表残留 messageCount=0 的空会话，构造请求可反复累积污染。
修复把时区解析提前到任何会话变更之前（与 empty_message 校验同段）；send_message
与 stream_message 共用该准备路径。WHTEST-708 已让 NaN/±Infinity 按缺失值回退
服务器本地时间（不再抛异常），本文件同时覆盖回退行为与「解析抛错不留孤儿」的
结构不变量（monkeypatch 强制抛错验证，不依赖具体非法输入）。
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

import pytest
from wharttest_services.chat import CoreChatService
from wharttest_services.chat import turns as turns_module

# 固定当前时刻为 2026-11-23T18:30:00Z；缺失偏移回退服务器本地（naive now）即 18:30。
FIXED_UTC = datetime(2026, 11, 23, 18, 30, tzinfo=UTC)


def _freeze_turns_now(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return FIXED_UTC.astimezone(tz) if tz is not None else FIXED_UTC.replace(tzinfo=None)

    monkeypatch.setattr(turns_module, "datetime", _FrozenDatetime)


def _raise_tz_parse(source: dict[str, Any]) -> int | None:
    raise ValueError("tz parse failed (WHTEST-709 probe)")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_offset",
    [
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="inf"),
        pytest.param(float("-inf"), id="-inf"),
    ],
)
async def test_send_message_non_finite_tz_falls_back_without_orphan_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_offset: float
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    _freeze_turns_now(monkeypatch)

    chat = CoreChatService()
    result = await chat.send_message(
        "sess-new", {"content": "hi", "tzOffsetMinutes": bad_offset}, runner=None, ai_gateway=None
    )
    # WHTEST-708：非有限值回退服务器本地时间，正常完成对话。
    assert result["userMessage"]["time"] == "18:30"
    # WHTEST-709：只建一个正常会话，无孤儿、无重复。
    assert [(s["id"], s.get("messageCount")) for s in chat._sessions] == [("sess-new", 2)]


@pytest.mark.asyncio
async def test_stream_message_non_finite_tz_falls_back_without_orphan_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    _freeze_turns_now(monkeypatch)

    chat = CoreChatService()
    events = [
        evt
        async for evt in chat.stream_message(
            "sess-new",
            {"content": "hi", "tzOffsetMinutes": float("nan")},
            runner=None,
            ai_gateway=None,
        )
    ]
    start = next(evt for evt in events if evt["type"] == "start")
    done = next(evt for evt in events if evt["type"] == "done")
    assert start["userMessage"]["time"] == "18:30"
    assert done["userMessage"]["time"] == "18:30"
    assert [(s["id"], s.get("messageCount")) for s in chat._sessions] == [("sess-new", 2)]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["send", "stream"])
async def test_tz_parse_failure_never_inserts_orphan_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    # 强制时区解析抛错：无论何种非法输入，解析失败都不得留下孤儿空会话。
    monkeypatch.setattr(turns_module, "_viewer_tz_offset_minutes", _raise_tz_parse)

    chat = CoreChatService()
    with pytest.raises(ValueError, match="WHTEST-709 probe"):
        if path == "send":
            await chat.send_message(
                "sess-new", {"content": "hi", "tzOffsetMinutes": 480}, runner=None, ai_gateway=None
            )
        else:
            async for _evt in chat.stream_message(
                "sess-new", {"content": "hi", "tzOffsetMinutes": 480}, runner=None, ai_gateway=None
            ):
                pass
    assert chat._sessions == []


@pytest.mark.asyncio
async def test_tz_parse_failure_does_not_touch_existing_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))

    chat = CoreChatService()
    session_id = chat.create_session({"title": "既有会话"})["id"]
    before = copy.deepcopy(chat._sessions)
    monkeypatch.setattr(turns_module, "_viewer_tz_offset_minutes", _raise_tz_parse)
    with pytest.raises(ValueError, match="WHTEST-709 probe"):
        await chat.send_message(
            session_id, {"content": "hi", "tzOffsetMinutes": 480}, runner=None, ai_gateway=None
        )
    # 校验先于会话变更：既有会话不追加消息、不被规范化改写。
    assert chat._sessions == before
