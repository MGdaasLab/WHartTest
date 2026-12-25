"""对话执行过程有序步骤（thinking 片段 / 工具调用按真实顺序交错）的回归。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_services.chat import CoreChatService


def test_thinking_steps_merge_contiguous_and_split_after_tool() -> None:
    chat = CoreChatService()
    steps: list[dict] = []
    chat._append_activity_thinking(steps, "第一段")
    chat._append_activity_thinking(steps, "思考")
    assert steps == [{"kind": "thinking", "text": "第一段思考"}]

    chat._record_activity_tool_step(steps, {"toolCallId": "tc-1", "name": "需求查询"})
    # 工具之后的空白分隔符不产生空思考步骤
    chat._append_activity_thinking(steps, "\n\n")
    assert steps[-1] == {"kind": "tool", "toolCallId": "tc-1"}

    chat._append_activity_thinking(steps, "\n\n第二段思考")
    assert steps == [
        {"kind": "thinking", "text": "第一段思考"},
        {"kind": "tool", "toolCallId": "tc-1"},
        {"kind": "thinking", "text": "\n\n第二段思考"},
    ]
    # 规范化后去掉空白并保留顺序
    assert chat._normalized_activity_steps(steps) == [
        {"kind": "thinking", "text": "第一段思考"},
        {"kind": "tool", "toolCallId": "tc-1"},
        {"kind": "thinking", "text": "第二段思考"},
    ]


def test_tool_steps_dedupe_by_id_and_keep_first_order() -> None:
    chat = CoreChatService()
    steps: list[dict] = []
    chat._record_activity_tool_step(steps, {"toolCallId": "tc-1", "name": "查询"})
    chat._record_activity_tool_step(steps, {"toolCallId": "tc-2", "name": "拆解"})
    # 进度 / 结果卡 / 同 id 重放不重复追加
    chat._record_activity_tool_step(steps, {"toolCallId": "tc-1", "status": "done"})
    assert [s.get("toolCallId") for s in steps] == ["tc-1", "tc-2"]

    chat._record_activity_tool_step(steps, {"approvalId": "apr-1", "toolCallId": "tc-3"})
    chat._record_activity_tool_step(steps, {"approvalId": "apr-1"})
    assert len(steps) == 3
    # 无任何标识的卡片不进入步骤
    chat._record_activity_tool_step(steps, {"name": "no-id"})
    assert len(steps) == 3


def test_running_and_pending_cards_merge_by_tool_call_id() -> None:
    chat = CoreChatService()
    running = chat._build_running_tool_card(
        {
            "toolCallId": "tc-9",
            "tool": "wharttest__requirement_query",
            "displayName": "需求查询",
        }
    )
    assert running == {
        "name": "需求查询",
        "badge": "执行中",
        "status": "running",
        "toolCallId": "tc-9",
        "tool": "wharttest__requirement_query",
    }

    delegated = chat._build_running_tool_card(
        {
            "toolCallId": "tc-10",
            "tool": "wharttest__subagent_run",
            "displayName": "子智能体 · 评审",
            "kind": "subagent",
            "agent": "评审",
            "arguments": {"task": "检查用例"},
        }
    )
    assert delegated["kind"] == "subagent"
    assert delegated["output"] == "任务：检查用例"

    pending = chat._build_pending_approval_card(
        {
            "requestId": "apr-9",
            "toolCallId": "tc-11",
            "tool": "write_file",
            "displayName": "写文件",
            "arguments": {"path": "a.txt"},
        }
    )
    assert pending["toolCallId"] == "tc-11"
    assert pending["approvalId"] == "apr-9"

    # 运行中卡被待审批卡原地替换（同 toolCallId），不产生重复卡
    cards: list[dict] = []
    chat._upsert_tool_card(
        cards,
        {"name": "写文件", "badge": "执行中", "status": "running", "toolCallId": "tc-11"},
    )
    merged = chat._upsert_tool_card(cards, pending)
    assert len(cards) == 1
    assert merged["status"] == "pending_approval"
    assert merged["toolCallId"] == "tc-11"
    assert merged["approvalId"] == "apr-9"


def test_legacy_message_falls_back_to_thinking_then_tool_cards() -> None:
    chat = CoreChatService()
    msg = {
        "role": "assistant",
        "thinking": "旧消息的合并思考",
        "toolCalls": [
            {"name": "需求查询", "status": "done", "toolCallId": "tc-1"},
            {"name": "需求拆解", "status": "done", "toolCallId": "tc-2"},
        ],
    }
    assert chat._activity_steps_from_message(msg) == [
        {"kind": "thinking", "text": "旧消息的合并思考"},
        {"kind": "tool", "toolCallId": "tc-1"},
        {"kind": "tool", "toolCallId": "tc-2"},
    ]

    # 已有有序步骤时不再用合并 thinking 覆盖
    ordered = {
        "thinking": "不应被采用",
        "toolCalls": [{"name": "查询", "toolCallId": "tc-1"}],
        "activitySteps": [
            {"kind": "thinking", "text": "第一段"},
            {"kind": "tool", "toolCallId": "tc-1"},
            {"kind": "thinking", "text": "第二段"},
        ],
    }
    assert chat._activity_steps_from_message(ordered) == [
        {"kind": "thinking", "text": "第一段"},
        {"kind": "tool", "toolCallId": "tc-1"},
        {"kind": "thinking", "text": "第二段"},
    ]


# ----------------------------------------------------------------------
# 流式 / 非流式端到端：思考与工具按真实顺序落成 activitySteps，正文只保留最终回答
# ----------------------------------------------------------------------
STUB_MODEL_CONFIG = {
    "provider": "OpenAI",
    "baseUrl": "https://api.example.com/v1",
    "apiKey": "test-key",
    "modelId": "stub-model",
    "name": "Stub 模型",
}


def _event(kind: str, **data: Any) -> RuntimeEvent:
    return RuntimeEvent(type=kind, session_id="native-steps", at="now", data=data)


class _ScriptedStepsSession:
    native_session_id = "native-steps"

    def __init__(self, events: list[RuntimeEvent]) -> None:
        self._events = list(events)

    async def run_turn(self, _turn: TurnInput) -> AsyncIterator[RuntimeEvent]:
        for evt in self._events:
            yield evt

    async def close(self) -> None:
        return None


class _FakeStepsRunner:
    def __init__(self, session: Any) -> None:
        self.session = session

    async def create_session(self, _spec: CreateSessionInput) -> Any:
        return self.session


STEPS_EVENTS = [
    _event("thinking.delta", delta="第一段思考", text="第一段思考"),
    _event(
        "tool.call",
        toolCallId="tc-1",
        tool="wharttest__demo_probe",
        displayName="平台探测",
    ),
    _event(
        "tool.result",
        toolCallId="tc-1",
        tool="wharttest__demo_probe",
        displayName="平台探测",
        status="done",
        badge="已完成",
        output="探测结果",
    ),
    _event("thinking.delta", delta="第二段思考", text="第二段思考"),
    _event("text.delta", delta="最终回答", text="最终回答"),
    _event("turn.finished", status="completed", finishedReason="completed"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["non_stream", "stream"])
async def test_turn_persists_ordered_activity_steps(path: str) -> None:
    chat = CoreChatService()
    sid = chat.create_session({"title": "有序步骤"})["id"]
    payload = {"content": "查一下平台状态", "modelConfig": STUB_MODEL_CONFIG}
    runner = _FakeStepsRunner(_ScriptedStepsSession(STEPS_EVENTS))
    if path == "stream":
        events = [evt async for evt in chat.stream_message(sid, payload, runner=runner)]
        done = events[-1]
        assert done["type"] == "done"
        # 普通工具开始执行时下发 tool_started 运行中卡片；结果仍走 tool_call
        started = [evt for evt in events if evt["type"] == "tool_started"]
        assert len(started) == 1
        assert started[0]["toolCall"]["status"] == "running"
        assert started[0]["toolCall"]["toolCallId"] == "tc-1"
        assert [evt["type"] for evt in events].count("tool_call") == 1
        msg = done["assistantMessage"]
    else:
        result = await chat.send_message(sid, payload, runner=runner)
        msg = result["assistantMessage"]

    # 最终回答只包含正文输出，不夹带中间思考
    assert msg["content"] == "最终回答"
    # 兼容字段仍保留合并思考，但展示以有序步骤为准
    assert msg["thinking"] == "第一段思考第二段思考"
    assert [card["toolCallId"] for card in msg["toolCalls"]] == ["tc-1"]
    assert msg["toolCalls"][0]["status"] == "done"
    assert msg["activitySteps"] == [
        {"kind": "thinking", "text": "第一段思考"},
        {"kind": "tool", "toolCallId": "tc-1"},
        {"kind": "thinking", "text": "第二段思考"},
    ]
    stored_sess = next(s for s in chat._sessions if s["id"] == sid)
    stored = next(m for m in stored_sess["messages"] if m["role"] == "assistant")
    assert stored["activitySteps"] == msg["activitySteps"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["non_stream", "stream"])
async def test_intermediate_outputs_become_text_steps_final_content_is_last_only(path: str) -> None:
    events = [
        _event("thinking.delta", delta="第一轮思考", text="第一轮思考"),
        _event("text.delta", delta="先查一下", text="先查一下"),
        _event("tool.call", toolCallId="tc-1", tool="wharttest__demo_probe", displayName="平台探测"),
        _event(
            "tool.result",
            toolCallId="tc-1",
            tool="wharttest__demo_probe",
            displayName="平台探测",
            status="done",
            badge="已完成",
            output="结果一",
        ),
        _event("thinking.delta", delta="第二轮思考", text="第二轮思考"),
        _event("text.delta", delta="再核对一下", text="再核对一下"),
        _event("tool.call", toolCallId="tc-2", tool="wharttest__demo_probe", displayName="平台探测"),
        _event(
            "tool.result",
            toolCallId="tc-2",
            tool="wharttest__demo_probe",
            displayName="平台探测",
            status="done",
            badge="已完成",
            output="结果二",
        ),
        _event("text.delta", delta="最终回答", text="最终回答"),
        _event("turn.finished", status="completed", finishedReason="completed"),
    ]
    chat = CoreChatService()
    sid = chat.create_session({"title": "中间输出分段"})["id"]
    payload = {"content": "查一下平台状态", "modelConfig": STUB_MODEL_CONFIG}
    runner = _FakeStepsRunner(_ScriptedStepsSession(events))
    if path == "stream":
        stream_events = [evt async for evt in chat.stream_message(sid, payload, runner=runner)]
        msg = stream_events[-1]["assistantMessage"]
        # 中间正文与最终正文都通过 delta 下发，前端在工具事件到来时把前者冻结进过程稿
        delta_text = "".join(
            str(evt.get("content") or "")
            for evt in stream_events
            if evt.get("type") == "delta"
        )
        assert delta_text == "先查一下再核对一下最终回答"
    else:
        result = await chat.send_message(sid, payload, runner=runner)
        msg = result["assistantMessage"]

    # 最终回答只含最后一段正文，不再把中间输出拼在一起
    assert msg["content"] == "最终回答"
    assert msg["thinking"] == "第一轮思考第二轮思考"
    assert [card["toolCallId"] for card in msg["toolCalls"]] == ["tc-1", "tc-2"]
    assert msg["activitySteps"] == [
        {"kind": "thinking", "text": "第一轮思考"},
        {"kind": "text", "text": "先查一下"},
        {"kind": "tool", "toolCallId": "tc-1"},
        {"kind": "thinking", "text": "第二轮思考"},
        {"kind": "text", "text": "再核对一下"},
        {"kind": "tool", "toolCallId": "tc-2"},
    ]
