"""对话「停止生成」回归用例（t-465）。

前端点停止会中断 SSE：后端必须在生成器取消 / 关闭时把已累积的
正文、thinking 与工具卡写回会话，并标记 status=stopped / tag「已停止」，
同时把 CancelledError 继续向上抛（不吞成 500 兜底）。
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_services.chat import CoreChatService

STUB_MODEL_CONFIG = {
    "provider": "OpenAI",
    "baseUrl": "https://api.example.com/v1",
    "apiKey": "test-key",
    "modelId": "stub-model",
    "name": "Stub 模型",
}


def _event(kind: str, **data: Any) -> RuntimeEvent:
    return RuntimeEvent(type=kind, session_id="native-stop", at="now", data=data)


class _BlockingTurnSession:
    """run_turn 先吐增量，然后挂起等待取消，模拟用户点「停止」的那一刻。"""

    native_session_id = "native-stop"

    def __init__(self) -> None:
        self.reached_gate = asyncio.Event()
        self.gate = asyncio.Event()

    async def run_turn(self, _turn: TurnInput):
        yield _event("text.delta", delta="第一段")
        yield _event("thinking.delta", delta="还在推理")
        self.reached_gate.set()
        await self.gate.wait()


class _FakeRunner:
    def __init__(self, session: _BlockingTurnSession) -> None:
        self.session = session

    async def create_session(self, _spec: CreateSessionInput) -> _BlockingTurnSession:
        return self.session


def _start_stream(chat: CoreChatService, session_id: str, runner: Any):
    return chat.stream_message(
        session_id,
        {"content": "帮我分析一下这段代码", "modelConfig": STUB_MODEL_CONFIG},
        runner=runner,
    )


async def _consume_until_gate(chat: CoreChatService, session_id: str, runner: _FakeRunner) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    async def _consume() -> None:
        async for evt in _start_stream(chat, session_id, runner):
            events.append(evt)

    task = asyncio.create_task(_consume())
    await asyncio.wait_for(runner.session.reached_gate.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return events


@pytest.mark.asyncio
async def test_cancelled_stream_keeps_partial_content_as_stopped() -> None:
    chat = CoreChatService()
    session_id = chat.create_session({"title": "停止生成"})["id"]
    runner = _FakeRunner(_BlockingTurnSession())

    events = await _consume_until_gate(chat, session_id, runner)

    assert events[0]["type"] == "start"
    assert any(evt["type"] == "delta" and evt.get("content") == "第一段" for evt in events)
    assert any(evt["type"] == "delta" and evt.get("thinking") == "还在推理" for evt in events)

    detail = chat.get_session(session_id)
    assistant = detail["messages"][-1]
    assert assistant["role"] == "assistant"
    assert assistant["content"] == "第一段"
    assert assistant["thinking"] == "还在推理"
    assert assistant["status"] == "stopped"
    assert assistant["tag"] == "已停止"
    # 用户消息 + 停止的 assistant 消息都留在会话里，计数与列表口径一致。
    assert detail["messageCount"] == 2
    assert [msg["role"] for msg in detail["messages"]] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_closed_stream_generator_persists_partial_without_duplicate() -> None:
    """客户端直接断开（GeneratorExit）同样落盘 partial，且不会重复追加消息。"""
    chat = CoreChatService()
    session_id = chat.create_session({"title": "断开连接"})["id"]
    runner = _FakeRunner(_BlockingTurnSession())

    stream = _start_stream(chat, session_id, runner)
    assert (await anext(stream))["type"] == "start"
    delta = await anext(stream)
    assert delta["type"] == "delta" and delta["content"] == "第一段"
    thinking = await anext(stream)
    assert thinking["type"] == "delta" and thinking["thinking"] == "还在推理"

    await stream.aclose()

    detail = chat.get_session(session_id)
    assert len(detail["messages"]) == 2
    assistant = detail["messages"][-1]
    assert assistant["content"] == "第一段"
    assert assistant["status"] == "stopped"
    assert assistant["tag"] == "已停止"


@pytest.mark.asyncio
async def test_cancel_before_any_output_still_leaves_stopped_reply() -> None:
    """生成刚开始（模型会话已建、一个字未出）就被停止：也要落一条空的「已停止」回复（WHTEST-1226）。

    旧口径是「不留空的已停止气泡」——直接不落助手消息，刷新后该回合只剩提问、分不清是停了还是丢答。
    现在改为照常落库，由界面不画空气泡、只显示「对话已暂停」。
    """

    class _NoOutputSession:
        native_session_id = "native-empty"
        reached_gate = asyncio.Event()

        async def run_turn(self, _turn: TurnInput):
            self.reached_gate.set()
            await asyncio.Event().wait()
            yield _event("text.delta", delta="不会到达")

    session = _NoOutputSession()
    runner = _FakeRunner(session)  # type: ignore[arg-type]
    chat = CoreChatService()
    session_id = chat.create_session({"title": "立刻停止"})["id"]

    events = await _consume_until_gate(chat, session_id, runner)

    assert [evt["type"] for evt in events] == ["start"]
    detail = chat.get_session(session_id)
    assert [msg["role"] for msg in detail["messages"]] == ["user", "assistant"]
    reply = detail["messages"][-1]
    assert reply["content"] == ""
    assert reply["status"] == "stopped"
    assert reply["tag"] == "已停止"
    assert "stopReason" not in reply
    assert detail["messageCount"] == 2


@pytest.mark.asyncio
async def test_runtime_absorbed_cancel_finishes_as_stopped_reply() -> None:
    """停止时取消可能被运行时吸收、以 interrupted 收尾（WHTEST-994，真实 AgentScope 就是这样）。

    这一轮并没有完整结束：必须按「已停止」落库，不能把半截内容当成一条完整回复。
    """
    class _AbsorbingSession:
        native_session_id = "native-absorb"

        def __init__(self) -> None:
            self.reached_gate = asyncio.Event()

        async def run_turn(self, _turn: TurnInput):
            yield _event("text.delta", delta="已经出来的一半")
            self.reached_gate.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # 运行时吸收取消，补一个 interrupted 收尾后正常结束。
                yield _event("turn.finished", status="interrupted", finishedReason="interrupted")

    session = _AbsorbingSession()
    chat = CoreChatService()
    session_id = chat.create_session({"title": "取消被吸收"})["id"]
    stream = chat.stream_message(
        session_id, {"content": "继续分析", "modelConfig": STUB_MODEL_CONFIG}, runner=_FakeRunner(session)
    )
    events: list[dict[str, Any]] = []
    consume = asyncio.create_task(_collect(stream, events))
    await asyncio.wait_for(session.reached_gate.wait(), timeout=5)
    # 用户停止：对驱动回合的任务发起取消。运行时吸收了它、补一个 interrupted 收尾后正常结束，
    # 所以这里不再断言 CancelledError 冒出来——要钉住的是落库结果。
    consume.cancel()
    await asyncio.gather(consume, return_exceptions=True)

    reply = chat.get_session(session_id)["messages"][-1]
    assert reply["content"] == "已经出来的一半"
    assert reply["status"] == "stopped"
    assert reply["tag"] == "已停止"
    assert "stopReason" not in reply


async def _collect(stream: Any, bucket: list[dict[str, Any]]) -> None:
    async for evt in stream:
        bucket.append(evt)
