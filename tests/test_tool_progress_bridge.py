"""工具执行期进度心跳（tool.progress，CONTRACTS-v1 C9）回归。

覆盖：
1. 工具有上报通道时逐批发出进度（requirement_generate 的拆批循环 + 落库前）；
2. 无通道（工具跑在回合之外 / 旧调用方）时静默不影响结果；
3. 单条进度文本超长截断（≤200 字符）与空白丢弃；
4. runtime 进度桥按序 yield（进度先于同一次执行的结果事件、带 toolCallId）；
5. 回合取消（生成器 aclose）后不再发出任何进度。

全部桩件不联网、不触库；runtime 桥用假 agent 流驱动真 `AgentScopeSession`。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

from agentscope.event import (
    ReplyEndEvent,
    TextBlockDeltaEvent,
    TextBlockStartEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolResultEndEvent,
)
from agentscope.message import ToolResultState
from wharttest_ai.domain_plugin_common import DomainDeps
from wharttest_ai.requirement_tools import (
    REQUIREMENT_DOC_DEDUPE_TOOL_NAME,
    RequirementDocDedupeInput,
    _run_split_batches,
    _SplitBatchesResult,
    build_requirement_tools,
)
from wharttest_ai.runtime import AgentScopeSession
from wharttest_ai.tool_progress import (
    PROGRESS_TEXT_MAX_CHARS,
    TOOL_PROGRESS_SINK,
    ToolProgressSink,
    report_tool_progress,
)
from wharttest_contracts import CreateSessionInput


class FakeOneShot:
    """一次性模型出口桩。"""

    def __init__(self, outputs: list[str] | str) -> None:
        self._outputs = [outputs] if isinstance(outputs, str) else list(outputs)
        self.calls = 0

    def model_key(self) -> str:
        return "mock-model-id"

    async def __call__(self, input: Any) -> Any:  # noqa: A002 - 契约形参名
        self.calls += 1
        text = self._outputs.pop(0) if len(self._outputs) > 1 else self._outputs[0]
        return type("OneShotOutput", (), {"text": text, "model_name": "mock-model", "model_id": "mock"})()


class SplitInvoker:
    """拆批动作桩：prepare-split 按请求形状应答（prompt 准备 / parse 校验两种）。"""

    def __init__(self) -> None:
        self.parse_calls = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, plugin_id: str, action: str, payload: dict[str, Any], **_: Any) -> Any:
        self.calls.append((action, dict(payload)))
        if action == "modules/apply-ai-split":
            # 逐批落库应答：每批桩回 1 条新增（聚合断言用）。
            return {
                "createdModules": [],
                "createdModuleCount": 0,
                "createdRequirementCount": 1,
                "updatedRequirementCount": 0,
                "archivedRequirementCount": 0,
            }
        if payload.get("parseRawText") is None:
            return {
                "versionId": "dver-1",
                "mode": "full",
                "systemPrompt": "sys",
                "prompt": "user",
                "targetModules": [str(payload.get("moduleId"))],
            }
        self.parse_calls += 1
        module = str(payload.get("moduleId"))
        return {
            "candidates": [
                {
                    "name": module,
                    "confidence": 90,
                    "requirements": [
                        {
                            "title": f"{module}-需求",
                            "priority": "P1",
                            "description": "d",
                            "changeType": "added",
                        }
                    ],
                }
            ],
        }


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _split_deps(invoker: SplitInvoker, one_shot: FakeOneShot) -> DomainDeps:
    return DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-1", "演示项目"),
        invoke_plugin_action=invoker,
        one_shot_factory=lambda tenant_id, project_id: _resolved(one_shot),
    )


async def _resolved(one_shot: FakeOneShot) -> FakeOneShot:
    return one_shot


def _two_module_plan() -> list[dict[str, str]]:
    return [
        {"moduleId": "登录", "name": "登录"},
        {"moduleId": "订单", "name": "订单"},
    ]


# --------------------------- 工具侧 ---------------------------


def test_split_batches_reports_progress_per_batch() -> None:
    """有上报通道时逐批发出「拆解中 第 N/M 批」：顺序与批次一致，模块名进文本。"""
    invoker = SplitInvoker()
    deps = _split_deps(invoker, FakeOneShot(json.dumps({"modules": []})))
    sink = ToolProgressSink()

    async def scenario() -> None:
        token = TOOL_PROGRESS_SINK.set(sink)
        try:
            outcome = await _run_split_batches(
                deps,
                tenant_id="t-1",
                project_id="p-1",
                doc_id="doc-1",
                prep={"versionId": "dver-1", "mode": "full"},
                plan=_two_module_plan(),
                language="zh",
            )
            assert [c["name"] for c in outcome.candidates] == ["登录", "订单"]
            assert outcome.warnings == []
        finally:
            TOOL_PROGRESS_SINK.reset(token)

    _run(scenario())
    items = sink.drain_nowait()
    assert items == [
        "拆解中 第 1/2 批（模块「登录」）",
        "拆解中 第 2/2 批（模块「订单」）",
    ]



def test_split_batches_apply_reports_progress_after_each_batch() -> None:
    """逐批入库（t-1180）：进度与落库时机对齐——每批「拆解中」后紧跟该批「已入库」。"""
    invoker = SplitInvoker()
    deps = _split_deps(invoker, FakeOneShot(json.dumps({"modules": []})))
    sink = ToolProgressSink()

    async def scenario() -> _SplitBatchesResult:
        token = TOOL_PROGRESS_SINK.set(sink)
        try:
            return await _run_split_batches(
                deps,
                tenant_id="t-1",
                project_id="p-1",
                doc_id="doc-1",
                prep={"versionId": "dver-1", "mode": "full"},
                plan=_two_module_plan(),
                language="zh",
                fallback_version_id="dver-1",
                apply=True,
            )
        finally:
            TOOL_PROGRESS_SINK.reset(token)

    outcome = _run(scenario())
    # 每批落库动作各一次：模块候选按批隔离，版本取批内 prepare 应答
    apply_payloads = [payload for action, payload in invoker.calls if action == "modules/apply-ai-split"]
    assert len(apply_payloads) == 2
    assert [m["name"] for m in apply_payloads[0]["modules"]] == ["登录"]
    assert [m["name"] for m in apply_payloads[1]["modules"]] == ["订单"]
    assert all(p["versionId"] == "dver-1" and p["createRequirements"] is True for p in apply_payloads)
    assert outcome.applied_modules == ["登录", "订单"]
    assert outcome.created == 2 and outcome.updated == 0
    # 进度按实际时机滚动：拆解中 → 已入库 → 拆解中 → 已入库
    items = sink.drain_nowait()
    assert items == [
        "拆解中 第 1/2 批（模块「登录」）",
        "已入库 第 1/2 批（模块「登录」）（新增 1 条、更新 0 条）",
        "拆解中 第 2/2 批（模块「订单」）",
        "已入库 第 2/2 批（模块「订单」）（新增 1 条、更新 0 条）",
    ]


def test_split_batches_without_sink_still_returns_candidates() -> None:
    """无通道（ContextVar 缺省 None）时逐批照常跑完：进度是纯旁路，绝不影响工具主流程。"""
    invoker = SplitInvoker()
    deps = _split_deps(invoker, FakeOneShot(json.dumps({"modules": []})))
    assert TOOL_PROGRESS_SINK.get() is None
    outcome = _run(
        _run_split_batches(
            deps,
            tenant_id="t-1",
            project_id="p-1",
            doc_id="doc-1",
            prep={"versionId": "dver-1", "mode": "full"},
            plan=_two_module_plan(),
            language="zh",
        )
    )
    assert [c["name"] for c in outcome.candidates] == ["登录", "订单"]
    assert outcome.warnings == []


def test_doc_dedupe_progress_points_without_sink_do_not_change_result() -> None:
    """dedupe 的两条进度点（分析前 / 落库前）在无通道时静默跳过，结果不变。"""

    class DedupeInvoker:
        def __init__(self) -> None:
            self.actions: list[str] = []

        async def __call__(self, plugin_id: str, action: str, payload: dict[str, Any], **_: Any) -> Any:
            self.actions.append(action)
            if action == "documents/review/get":
                return {
                    "document": {"name": "规格"},
                    "issues": [
                        {"code": "ISSUE-DOC-0001", "title": "a", "severity": "high"},
                        {"code": "ISSUE-DOC-0002", "title": "b", "severity": "low"},
                    ],
                }
            if action == "ai/prepare-doc-dedupe":
                return {"systemPrompt": "sys", "prompt": "user", "documentName": "规格"}
            if action == "ai/parse-doc-dedupe":
                return {"mergedCount": 1, "issuesView": [{"code": "ISSUE-DOC-0001", "title": "a", "severity": "high"}]}
            raise AssertionError(action)

    invoker = DedupeInvoker()
    deps = _split_deps(invoker, FakeOneShot(
        json.dumps({"groups": [{"main": "ISSUE-DOC-0001", "sources": ["ISSUE-DOC-0002"], "reason": "同一根因", "confidence": "high"}]})
    ))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_DOC_DEDUPE_TOOL_NAME].handler(RequirementDocDedupeInput(documentId="doc-1"))
    )
    assert result["ok"] is True and result["mergedCount"] == 1
    assert invoker.actions.count("ai/parse-doc-dedupe") == 1


def test_progress_text_truncated_and_blank_dropped() -> None:
    """单条进度 ≤200 字符（超长截断）；空白 / 已关闭的 sink 静默丢弃。"""
    sink = ToolProgressSink()
    long_text = "拆" * (PROGRESS_TEXT_MAX_CHARS + 100)
    sink.push(long_text)
    sink.push("   ")
    sink.closed = True
    sink.push("关闭后不收")
    sink.closed = False
    items = sink.drain_nowait()
    assert len(items) == 1
    assert len(items[0]) == PROGRESS_TEXT_MAX_CHARS


def test_report_tool_progress_without_sink_is_quiet() -> None:
    """无事件循环 / 无通道时薄助手直接返回，绝不抛错。"""
    assert _run(report_tool_progress("无通道也安静")) is None


def test_chat_turns_maps_progress_to_running_sse_card() -> None:
    """SSE 映射：tool.progress → 运行卡（progressText）；结果卡恒带 toolCallId 便于按 id 替换。"""
    from wharttest_services.chat.turns import ChatTurnsMixin

    progress_card = ChatTurnsMixin._build_tool_progress_card(
        {
            "text": "拆解中 第 1/2 批（模块「登录」）",
            "toolCallId": "tc-1",
            "tool": "wharttest__requirement_generate",
            "displayName": "需求拆解",
        }
    )
    assert progress_card == {
        "name": "需求拆解",
        "badge": "执行中",
        "status": "running",
        "progressText": "拆解中 第 1/2 批（模块「登录」）",
        "toolCallId": "tc-1",
        "tool": "wharttest__requirement_generate",
    }
    result_card = ChatTurnsMixin._build_tool_card_from_result(
        {
            "toolCallId": "tc-1",
            "tool": "wharttest__requirement_generate",
            "displayName": "需求拆解",
            "status": "done",
            "badge": "已完成",
            "output": "ok",
        }
    )
    # 结果卡不带 progressText：前端按同 id 合并时清掉旧进度（完成后被结果替代）。
    assert result_card["toolCallId"] == "tc-1"
    assert "progressText" not in result_card


# --------------------------- runtime 桥 ---------------------------


class FakeAgentStream:
    """假 agent 流：ToolCallEnd 后模拟工具执行期上报进度，再回结果收尾。"""

    state = SimpleNamespace(reply_id="")

    def __init__(self, *, stall: float = 0.0) -> None:
        self.stall = stall

    async def reply_stream(self, agent_input: Any, *, yield_final_msg: bool = False) -> Any:
        yield ToolCallStartEvent(
            reply_id="r1", tool_call_id="tc-1", tool_call_name="wharttest__requirement_generate"
        )
        yield ToolCallEndEvent(reply_id="r1", tool_call_id="tc-1")
        # 工具执行期：运行时阻塞在这里，进度经 ContextVar sink 推给合并层。
        await report_tool_progress("拆解中 第 1/2 批（模块「登录」）")
        await asyncio.sleep(self.stall)
        await report_tool_progress("正在写入需求库…")
        yield ToolResultEndEvent(reply_id="r1", tool_call_id="tc-1", state=ToolResultState.SUCCESS)
        yield ReplyEndEvent(session_id="s-1", reply_id="r1", finished_reason="completed", error=None)


def _session() -> AgentScopeSession:
    return AgentScopeSession(
        native_session_id="s-1",
        session_input=CreateSessionInput(tenant_id="t-1", project_id="p-1"),
        tool_bus=SimpleNamespace(),
    )


def _collect(coro: Any) -> list[Any]:

    async def drive() -> list[Any]:
        return [evt async for evt in coro]

    return _run(drive())


def test_runtime_bridge_yields_progress_in_order_with_tool_call_id() -> None:
    """进度按序夹在 tool.call 与 tool.result 之间，且带上正在执行调用的标识。"""
    session = _session()
    target = FakeAgentStream(stall=0.02)
    events = _collect(
        session._consume_agent_stream(target, SimpleNamespace(), emit_turn_started=False)
    )
    types = [evt.type for evt in events]
    assert types == ["tool.call", "tool.progress", "tool.progress", "tool.result", "turn.finished"]
    progress = [evt for evt in events if evt.type == "tool.progress"]
    assert [evt.data["text"] for evt in progress] == [
        "拆解中 第 1/2 批（模块「登录」）",
        "正在写入需求库…",
    ]
    for evt in progress:
        assert evt.data["toolCallId"] == "tc-1"
        assert evt.data["tool"] == "wharttest__requirement_generate"
    # 收尾是完整的回合结束事件。
    assert events[-1].type == "turn.finished"
    assert events[-1].data.get("finishedReason") == "completed"


def test_runtime_bridge_quiet_after_turn_cancelled() -> None:
    """回合取消（生成器 aclose）后：sink 关闭、ContextVar 复位，工具再上报也不产生事件。"""

    async def scenario() -> tuple[bool, list[str]]:
        session = _session()
        target = FakeAgentStream(stall=0.05)
        gen = session._consume_agent_stream(target, SimpleNamespace(), emit_turn_started=False)
        seen: list[str] = []
        async for evt in gen:
            seen.append(evt.type)
            if evt.type == "tool.call":
                break
        await gen.aclose()
        cancelled = TOOL_PROGRESS_SINK.get() is None
        # 取消后再上报：静默丢弃，不再进入任何队列。
        await report_tool_progress("取消后不该出现")
        return cancelled, seen

    restored, seen = _run(scenario())
    assert restored is True
    assert seen == ["tool.call"]

def test_runtime_bridge_swallows_queue_overflow_without_breaking_tool() -> None:
    """队列满时丢新保旧：工具主流程照常跑完，结果事件不受影响。"""

    async def scenario() -> list[str]:
        session = _session()

        class FloodStream:
            state = SimpleNamespace(reply_id="")

            async def reply_stream(self, agent_input: Any, *, yield_final_msg: bool = False) -> Any:
                yield ToolCallStartEvent(reply_id="r1", tool_call_id="tc-1", tool_call_name="t")
                yield ToolCallEndEvent(reply_id="r1", tool_call_id="tc-1")
                for i in range(200):
                    await report_tool_progress(f"进度 {i}")
                yield ToolResultEndEvent(reply_id="r1", tool_call_id="tc-1", state=ToolResultState.SUCCESS)
                yield ReplyEndEvent(session_id="s-1", reply_id="r1", finished_reason="completed", error=None)

        events = [
            evt
            async for evt in session._consume_agent_stream(
                FloodStream(), SimpleNamespace(), emit_turn_started=False
            )
        ]
        return [evt.type for evt in events]

    types = _run(scenario())
    assert types.count("tool.progress") <= 65
    assert types[-2:] == ["tool.result", "turn.finished"]


# --------------------------- 回合流异常中断（WHTEST-2348） ---------------------------


class _DroppedTextStream:
    """假 agent 流：有正文输出但结尾没有 ReplyEndEvent（上游断流被 SDK 静默吞掉）。"""

    name = "agent"
    state = SimpleNamespace(reply_id="r1")

    async def reply_stream(self, agent_input: Any, *, yield_final_msg: bool = False) -> Any:
        yield TextBlockStartEvent(session_id="s-1", reply_id="r1", block_id="b1")
        yield TextBlockDeltaEvent(session_id="s-1", reply_id="r1", block_id="b1", delta="写到一半")
        # 流在此戛然而止。


class _EmptyDroppedStream:
    """假 agent 流：无任何输出且结尾没有 ReplyEndEvent（对空回复不误报）。"""

    name = "agent"
    state = SimpleNamespace(reply_id="r1")

    async def reply_stream(self, agent_input: Any, *, yield_final_msg: bool = False) -> Any:
        return
        yield  # pragma: no cover - 让本方法成为异步生成器


def test_runtime_bridge_stream_drop_with_output_fails_the_turn() -> None:
    """有输出却没有 ReplyEndEvent：发 error 事件并按 interrupted 收尾，不再伪造 completed。

    否则 AI 任务批次会把半截输出当正常完成静默关成 done，对话里也没有任何提示。
    """
    session = _session()
    events = _collect(
        session._consume_agent_stream(
            _DroppedTextStream(), SimpleNamespace(), emit_turn_started=False
        )
    )
    types = [evt.type for evt in events]
    assert "text.delta" in types
    error = [evt for evt in events if evt.type == "error"]
    assert len(error) == 1
    assert error[0].data["code"] == "reply_stream_ended"
    assert error[0].data["message"]
    assert events[-1].type == "turn.finished"
    assert events[-1].data["finishedReason"] == "interrupted"
    assert "提前结束" in events[-1].data["message"]


def test_runtime_bridge_empty_stream_drop_stays_completed() -> None:
    """无输出的空流同样没有 ReplyEndEvent，但不带 error 事件、仍按 completed 收尾。"""
    session = _session()
    events = _collect(
        session._consume_agent_stream(
            _EmptyDroppedStream(), SimpleNamespace(), emit_turn_started=False
        )
    )
    assert [evt.type for evt in events] == ["turn.finished"]
    assert events[-1].data["finishedReason"] == "completed"