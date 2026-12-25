"""WHTEST-1241 收尾：模型回合与上下文面板按会话取专题提示词。

根因：「使用中」早已按会话各自的所选展示，但服务端取提示词的三处（回合、上下文面板的动态分组、
旧快照静态分组的同步）仍读全局生效项——同一用户开着的两个会话只能靠前端切会话时把全局生效项
同步成它的所选来过渡，两个标签页各聊各的或并发回合就会串。

修法：判定收口在 CoreChatService.resolve_session_prompt 一处——用户专题会话用它自己记住的那一条
（会话上的 promptId）；会话没有选择 / 主会话 / 系统执行会话 / 所选提示词已停用或删除时，沿用全局
生效的那一条（既有口径，与前端「使用中」的判定一致）。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_services.chat import DEFAULT_MAIN_SESSION_SYSTEM_PROMPT, CoreChatService

STUB_MODEL_CONFIG = {
    "provider": "OpenAI",
    "baseUrl": "https://api.example.com/v1",
    "apiKey": "test-key",
    "modelId": "stub-model",
    "name": "Stub 模型",
}
OWNER = {"owner_user_id": "u-1", "tenant_id": "t-1"}


@pytest.fixture(autouse=True)
def _isolated_storage(tmp_path: Path) -> Iterator[None]:
    """聊天服务的落盘一律进临时目录，不在工作目录留下 data/ 残留。"""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
        yield


def _prompt(prompt_id: str, name: str, content: str, *, is_default: bool = False) -> dict[str, Any]:
    return {
        "id": prompt_id,
        "name": name,
        "type": "general",
        "desc": "",
        "content": content,
        "isDefault": is_default,
        "enabled": True,
        "updated": "刚刚",
        "tokens": 0.5,
    }


def _chat_with_prompts() -> CoreChatService:
    chat = CoreChatService()
    chat._prompts = [
        _prompt("p-alpha", "通用助手", "PROMPT-ALPHA", is_default=True),
        _prompt("p-beta", "用例专家", "PROMPT-BETA"),
        _prompt("p-gamma", "评审专家", "PROMPT-GAMMA"),
    ]
    chat._active_prompt_id = "p-alpha"
    chat._memories = []
    return chat


class _EchoSession:
    native_session_id = "native-prompt"

    async def run_turn(self, turn_input: TurnInput) -> AsyncIterator[RuntimeEvent]:
        now = datetime.now(UTC).isoformat()
        yield RuntimeEvent(
            type="text.delta",
            session_id=self.native_session_id,
            at=now,
            data={"delta": "ok", "text": "ok"},
        )
        yield RuntimeEvent(
            type="turn.finished",
            session_id=self.native_session_id,
            at=now,
            data={"status": "completed"},
        )

    async def close(self) -> None:
        return None


class _PromptCapturingRunner:
    """记下每次建模型会话时交给模型的系统提示词，以及它属于哪个对话会话。"""

    def __init__(self) -> None:
        self.turns: list[tuple[str, str]] = []

    async def create_session(self, spec: CreateSessionInput) -> _EchoSession:
        session_id = str(spec.metadata.get("chatSessionId") or "")
        if not session_id:
            # 标题总结等不是对话回合的调用，不参与断言。
            return _EchoSession()
        # 让出事件循环：并发发出的两个回合从这一拍起交错运行，各自的准备与取值彼此穿插。
        await asyncio.sleep(0)
        self.turns.append((session_id, str(spec.metadata.get("systemPrompt") or "")))
        return _EchoSession()

    async def close_all(self) -> None:
        return None


def _raw_session(chat: CoreChatService, session_id: str) -> dict[str, Any]:
    return next(s for s in chat._sessions if s.get("id") == session_id)


async def _send(
    chat: CoreChatService, session_id: str, runner: _PromptCapturingRunner, **extra: Any
) -> None:
    await chat.send_message(
        session_id,
        {"content": "你好", "modelConfig": STUB_MODEL_CONFIG},
        runner=runner,
        **OWNER,
        **extra,
    )


async def _stream(chat: CoreChatService, session_id: str, runner: _PromptCapturingRunner) -> None:
    events = [
        evt
        async for evt in chat.stream_message(
            session_id,
            {"content": "你好", "modelConfig": STUB_MODEL_CONFIG},
            runner=runner,
            **OWNER,
        )
    ]
    assert any(evt["type"] == "done" for evt in events), events


async def _system_prompt_of(
    chat: CoreChatService, session_id: str, runner: _PromptCapturingRunner
) -> str:
    runner.turns.clear()
    await _send(chat, session_id, runner)
    assert len(runner.turns) == 1, runner.turns
    return runner.turns[0][1]


async def test_concurrent_turns_each_take_their_own_sessions_prompt() -> None:
    chat = _chat_with_prompts()
    runner = _PromptCapturingRunner()
    sid_a = chat.create_session({"title": "会话 A"}, **OWNER)["id"]
    sid_b = chat.create_session({"title": "会话 B"}, **OWNER)["id"]
    # 两个会话各选不同的提示词（界面在抽屉里切换后落到会话上的字段），全局生效项仍是第三条。
    chat.rename_session(sid_a, {"promptId": "p-beta"}, **OWNER)
    chat.rename_session(sid_b, {"promptId": "p-gamma"}, **OWNER)
    assert chat.list_prompts()["activePromptId"] == "p-alpha"

    # 同一用户同一时刻各发一轮（非流式 + 流式两条入口）：各取各的，互不影响。
    await asyncio.gather(_send(chat, sid_a, runner), _stream(chat, sid_b, runner))
    assert sorted(runner.turns) == sorted([(sid_a, "PROMPT-BETA"), (sid_b, "PROMPT-GAMMA")])

    # 期间别的入口切了全局生效项：两个会话的下一轮仍是各自所选，不跟着漂移。
    chat.select_active_prompt("p-gamma")
    runner.turns.clear()
    await asyncio.gather(_stream(chat, sid_a, runner), _send(chat, sid_b, runner))
    assert sorted(runner.turns) == sorted([(sid_a, "PROMPT-BETA"), (sid_b, "PROMPT-GAMMA")])


async def test_unselected_and_invalid_choices_fall_back_to_the_global_default() -> None:
    chat = _chat_with_prompts()
    runner = _PromptCapturingRunner()

    # 没有选择：升级前的旧会话没有 promptId 字段，沿用现有默认（此刻的全局生效项）。
    legacy_id = chat.create_session({"title": "旧会话"}, **OWNER)["id"]
    _raw_session(chat, legacy_id).pop("promptId", None)
    assert await _system_prompt_of(chat, legacy_id, runner) == "PROMPT-ALPHA"

    # 所选提示词被停用：回落到全局生效项，不把一条用不了的提示词发给模型。
    disabled_id = chat.create_session({"title": "所选已停用"}, **OWNER)["id"]
    chat.rename_session(disabled_id, {"promptId": "p-beta"}, **OWNER)
    chat.save_prompt(
        {"name": "用例专家", "type": "general", "content": "PROMPT-BETA", "enabled": False},
        prompt_id="p-beta",
    )
    assert await _system_prompt_of(chat, disabled_id, runner) == "PROMPT-ALPHA"

    # 所选提示词被删除：同一口径。
    deleted_id = chat.create_session({"title": "所选已删除"}, **OWNER)["id"]
    chat.rename_session(deleted_id, {"promptId": "p-gamma"}, **OWNER)
    chat.delete_prompt("p-gamma")
    assert await _system_prompt_of(chat, deleted_id, runner) == "PROMPT-ALPHA"


async def test_main_and_system_execution_sessions_keep_their_prompt() -> None:
    chat = _chat_with_prompts()
    runner = _PromptCapturingRunner()

    # 主会话：专属的主会话提示词（每用户可自定义），不读专题提示词——字段上被塞了自选也一样。
    main_id, _created = chat.ensure_main_session(**OWNER)
    main_id = main_id["id"]
    _raw_session(chat, main_id)["promptId"] = "p-beta"
    await _send(chat, main_id, runner)
    assert runner.turns[-1] == (main_id, DEFAULT_MAIN_SESSION_SYSTEM_PROMPT)
    await _send(
        chat,
        main_id,
        runner,
        main_prompt={"name": "主会话自定义", "content": "MAIN-PROMPT-CONTENT", "customized": True},
    )
    assert runner.turns[-1] == (main_id, "MAIN-PROMPT-CONTENT")

    # 系统执行会话（主动唤醒、插件 AI 调用）：沿用全局生效项、随全局切换，不读会话上的自选。
    system_id = chat.create_session({"title": "系统执行会话"}, origin="system", **OWNER)["id"]
    _raw_session(chat, system_id)["promptId"] = "p-beta"
    assert await _system_prompt_of(chat, system_id, runner) == "PROMPT-ALPHA"
    chat.select_active_prompt("p-gamma")
    assert await _system_prompt_of(chat, system_id, runner) == "PROMPT-GAMMA"


def _system_prompt_item(chat: CoreChatService, session_id: str, **extra: Any) -> dict[str, Any]:
    window = chat.get_context_window(session_id=session_id, memory_items=[], **extra)
    sys_group = next(g for g in window["groups"] if g["id"] == "sys")
    return sys_group["items"][0]


def test_context_panel_reports_the_same_prompt_as_the_turn() -> None:
    chat = _chat_with_prompts()
    sid_a = chat.create_session({"title": "会话 A"}, **OWNER)["id"]
    sid_b = chat.create_session({"title": "会话 B"}, **OWNER)["id"]
    legacy_id = chat.create_session({"title": "旧会话"}, **OWNER)["id"]
    chat.rename_session(sid_a, {"promptId": "p-beta"}, **OWNER)
    chat.rename_session(sid_b, {"promptId": "p-gamma"}, **OWNER)

    def expect(session_id: str, name: str, **extra: Any) -> None:
        item = _system_prompt_item(chat, session_id, **extra)
        assert item["name"] == name, item
        assert "系统提示词" in item["desc"], item

    # 两个会话各显示各的；没有选择的会话显示全局生效项。
    expect(sid_a, "用例专家")
    expect(sid_b, "评审专家")
    expect(legacy_id, "通用助手")
    # 所选提示词被停用后，面板与回合同样回落到全局生效项。
    chat.save_prompt(
        {"name": "用例专家", "type": "general", "content": "PROMPT-BETA", "enabled": False},
        prompt_id="p-beta",
    )
    expect(sid_a, "通用助手")

    # 主会话：显示专属的主会话提示词（与「使用中」的专题提示词无关）。
    main_id, _created = chat.ensure_main_session(**OWNER)
    expect(
        main_id["id"],
        "主会话自定义",
        main_prompt={"name": "主会话自定义", "content": "x", "customized": True},
    )


def test_context_panel_with_legacy_static_groups_follows_the_session_too() -> None:
    """旧快照恢复出来的静态分组：同步「系统提示」那一项时同样按会话取。"""
    chat = _chat_with_prompts()
    chat._context_groups = [
        {
            "id": "sys",
            "label": "系统提示",
            "color": "var(--text-tertiary)",
            "icon": "bot",
            "action": "prompt",
            "items": [{"id": "sys", "name": "旧值", "desc": "旧值", "tokens": 1.0, "locked": True}],
        }
    ]
    sid_a = chat.create_session({"title": "会话 A"}, **OWNER)["id"]
    sid_b = chat.create_session({"title": "会话 B"}, **OWNER)["id"]
    chat.rename_session(sid_a, {"promptId": "p-beta"}, **OWNER)
    chat.rename_session(sid_b, {"promptId": "p-gamma"}, **OWNER)

    # 同一个服务实例先后看两个会话：每次都对齐到该会话自己的那一条。
    assert _system_prompt_item(chat, sid_a)["name"] == "用例专家"
    assert _system_prompt_item(chat, sid_b)["name"] == "评审专家"
    assert _system_prompt_item(chat, sid_a)["name"] == "用例专家"
