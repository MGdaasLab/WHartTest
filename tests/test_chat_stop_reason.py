"""对话自动停止原因回归：步数到顶 / 模型中途出错 / 超时（流式与非流式两条路径）。

原缺陷：回合因「每轮最大步数」到顶（turn.finished status=exceed_max_iters，AgentScope 强制模型总结后
结束）或模型中途出错且已有输出时，半截内容按正常回复保存、界面没有任何提示——用户只看到对话
「自己停了」；超时只有「已停止」标签、不写原因。

修复后这三类回合都按 status=stopped / tag=已停止 持久化，并带 stopReason（max_iters / error /
timeout）与给界面用的短数据 stopDetail；用户停止、网络断流与一字未出的「调用异常」维持原样。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any

import httpx
import pytest
from wharttest_ai import DefaultAgentScopeRunner
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_services.ai_gateway import CoreAiGatewayService
from wharttest_services.chat import CoreChatService
from wharttest_services.chat.common import (
    STOP_DETAIL_MAX_CHARS,
    resolve_turn_stop_reason,
    summarize_stop_detail,
)

STUB_MODEL_CONFIG = {
    "provider": "OpenAI",
    "baseUrl": "https://api.example.com/v1",
    "apiKey": "test-key",
    "modelId": "stub-model",
    "name": "Stub 模型",
}
PARTIAL_TEXT = "已经完成一半的分析，接下来还要核对接口。"
PATHS = ["non_stream", "stream"]


def _event(kind: str, **data: Any) -> RuntimeEvent:
    return RuntimeEvent(type=kind, session_id="native-stop-reason", at="now", data=data)


@pytest.fixture(autouse=True)
def _isolated_storage(tmp_path: Path) -> Iterator[None]:
    """聊天服务的落盘一律进临时目录，不在工作目录留下 data/ 残留。"""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
        yield


class _ScriptedSession:
    """按剧本回放事件流的假会话。"""

    native_session_id = "native-stop-reason"

    def __init__(self, events: list[RuntimeEvent]) -> None:
        self._events = list(events)

    async def run_turn(self, _turn: TurnInput) -> AsyncIterator[RuntimeEvent]:
        for evt in self._events:
            yield evt

    async def close(self) -> None:
        return None


class _BlockingTurnSession:
    """先吐一段增量再挂起，模拟用户点「停止」那一刻。"""

    native_session_id = "native-stop-reason"

    def __init__(self) -> None:
        self.gate = asyncio.Event()

    async def run_turn(self, _turn: TurnInput) -> AsyncIterator[RuntimeEvent]:
        yield _event("text.delta", delta=PARTIAL_TEXT, text=PARTIAL_TEXT)
        await self.gate.wait()


class _FakeRunner:
    def __init__(self, session: Any) -> None:
        self.session = session

    async def create_session(self, _spec: CreateSessionInput) -> Any:
        return self.session


async def _turn(path: str, events: list[RuntimeEvent], *, title: str = "停止原因") -> dict[str, Any]:
    """用假 runner 把同一段事件流喂给指定路径，返回非流式响应或流式的 done 事件。"""
    chat = CoreChatService()
    sid = chat.create_session({"title": title})["id"]
    payload = {"content": "帮我分析这段逻辑", "modelConfig": STUB_MODEL_CONFIG}
    runner = _FakeRunner(_ScriptedSession(events))
    if path == "stream":
        stream_events = [evt async for evt in chat.stream_message(sid, payload, runner=runner)]
        assert stream_events[-1]["type"] == "done"
        return stream_events[-1]
    return await chat.send_message(sid, payload, runner=runner)


def _assistant(result: dict[str, Any]) -> dict[str, Any]:
    msg = result["assistantMessage"]
    # 落进会话的是同一条消息（流式 done 里的 session 与非流式响应里的 session 都带上）。
    stored = result["session"]["messages"][-1]
    assert stored["id"] == msg["id"]
    for key in ("status", "tag", "stopReason", "stopDetail", "content"):
        assert stored.get(key) == msg.get(key), key
    return msg


# ----------------------------------------------------------------------
# 1. 步数到顶：原缺陷是按正常回复展示、没有任何提示
# ----------------------------------------------------------------------
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.asyncio
async def test_max_iters_stop_is_flagged_with_effective_step_limit(path: str) -> None:
    result = await _turn(
        path,
        [
            _event("text.delta", delta=PARTIAL_TEXT, text=PARTIAL_TEXT),
            _event("turn.finished", status="exceed_max_iters", finishedReason="exceed_max_iters", maxIters=3),
        ],
        title="新对话",
    )
    msg = _assistant(result)
    assert msg["status"] == "stopped"
    assert msg["tag"] == "已停止"
    assert msg["stopReason"] == "max_iters"
    assert msg["stopDetail"] == "3"
    # 已输出的正文与真实模型标记照旧保留。
    assert PARTIAL_TEXT in str(msg["content"])
    assert msg["realLlm"] is True
    # 自动停止的回合不触发标题总结：占位标题保持原样。
    assert result["needsTitleSummary"] is False
    assert result["session"]["title"] == "新对话"


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.asyncio
async def test_max_iters_without_event_data_falls_back_to_turn_limit(path: str) -> None:
    """老 runtime 不下发 maxIters 时回退对话侧算出的生效上限（模型配置 maxIters）。"""
    chat = CoreChatService()
    sid = chat.create_session({"title": "回退步数"})["id"]
    payload = {
        "content": "帮我分析这段逻辑",
        "modelConfig": {**STUB_MODEL_CONFIG, "maxIters": 12},
    }
    events = [
        _event("text.delta", delta=PARTIAL_TEXT, text=PARTIAL_TEXT),
        _event("turn.finished", status="exceed_max_iters", finishedReason="exceed_max_iters"),
    ]
    runner = _FakeRunner(_ScriptedSession(events))
    if path == "stream":
        done = [evt async for evt in chat.stream_message(sid, payload, runner=runner)][-1]
    else:
        done = await chat.send_message(sid, payload, runner=runner)
    assert done["assistantMessage"]["stopReason"] == "max_iters"
    assert done["assistantMessage"]["stopDetail"] == "12"


# ----------------------------------------------------------------------
# 2. 模型中途出错且已有输出：原缺陷是半截内容按正常回复保存
# ----------------------------------------------------------------------
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.asyncio
async def test_model_error_after_output_is_flagged_with_summary(path: str) -> None:
    result = await _turn(
        path,
        [
            _event("text.delta", delta=PARTIAL_TEXT, text=PARTIAL_TEXT),
            _event("error", code="llm_error", message="  upstream 503\n please   retry "),
            _event("turn.finished", status="error", finishedReason="error", maxIters=80),
        ],
        title="新对话",
    )
    msg = _assistant(result)
    assert msg["status"] == "stopped"
    assert msg["tag"] == "已停止"
    assert msg["stopReason"] == "error"
    # 摘要去首尾空白并压成单行。
    assert msg["stopDetail"] == "upstream 503 please retry"
    assert PARTIAL_TEXT in str(msg["content"])
    assert result["needsTitleSummary"] is False
    assert result["session"]["title"] == "新对话"


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.asyncio
async def test_model_error_with_only_tool_cards_is_flagged(path: str) -> None:
    """一字未出但已有工具卡：同样算「已有输出」，工具卡照旧保留。"""
    result = await _turn(
        path,
        [
            _event("tool.result", tool="wharttest__sop_lookup", displayName="读取流程", output="ok"),
            _event("error", code="llm_error", message="rate limited"),
            _event("turn.finished", status="error", finishedReason="error"),
        ],
    )
    msg = _assistant(result)
    assert msg["status"] == "stopped"
    assert msg["tag"] == "已停止"
    assert msg["stopReason"] == "error"
    assert msg["stopDetail"] == "rate limited"
    assert len(msg["toolCalls"]) == 1
    assert msg["toolCalls"][0]["tool"] == "wharttest__sop_lookup"


# ----------------------------------------------------------------------
# 3. 超时：既有「已停止」口径保留，补上原因
# ----------------------------------------------------------------------
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.asyncio
async def test_timeout_with_output_carries_budget_seconds(path: str) -> None:
    result = await _turn(
        path,
        [
            _event("text.delta", delta=PARTIAL_TEXT, text=PARTIAL_TEXT),
            _event(
                "turn.finished",
                status="timeout",
                finishedReason="timeout",
                timeoutSeconds=900,
                message="本轮执行超过最长时限（900 秒），已自动停止。",
            ),
        ],
    )
    msg = _assistant(result)
    assert msg["status"] == "stopped"
    assert msg["tag"] == "已停止"
    assert msg["stopReason"] == "timeout"
    assert msg["stopDetail"] == "900"
    assert PARTIAL_TEXT in str(msg["content"])


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.asyncio
async def test_timeout_without_output_keeps_notice_and_adds_reason(path: str) -> None:
    """一字未出的超时：原有的正文提示语保留，另带原因。"""
    result = await _turn(
        path,
        [_event("turn.finished", status="timeout", finishedReason="timeout", timeoutSeconds=900)],
    )
    msg = _assistant(result)
    assert msg["content"] == "本轮执行超过最长时限，已自动停止。"
    assert msg["stopReason"] == "timeout"
    assert msg["stopDetail"] == "900"


# ----------------------------------------------------------------------
# 4. 不该带 stopReason 的情形维持原样
# ----------------------------------------------------------------------
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.asyncio
async def test_completed_turn_has_no_stop_reason(path: str) -> None:
    result = await _turn(
        path,
        [
            _event("text.delta", delta=PARTIAL_TEXT, text=PARTIAL_TEXT),
            _event("turn.finished", status="completed", finishedReason="completed", maxIters=80),
        ],
        title="新对话",
    )
    msg = _assistant(result)
    assert "stopReason" not in msg
    assert "stopDetail" not in msg
    assert "status" not in msg
    # 正常完成的回合照旧落定兜底标题。
    assert result["session"]["title"] == "帮我分析这段逻辑"


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("status", ["stopped"])
@pytest.mark.asyncio
async def test_non_automatic_finish_statuses_have_no_stop_reason(path: str, status: str) -> None:
    """非自动停止的收尾：不带 stopReason（stopped 状态本身也不再叠 stopReason）。"""
    result = await _turn(
        path,
        [
            _event("text.delta", delta=PARTIAL_TEXT, text=PARTIAL_TEXT),
            _event("turn.finished", status=status, finishedReason=status),
        ],
    )
    msg = _assistant(result)
    assert "stopReason" not in msg
    assert "stopDetail" not in msg
    assert "status" not in msg


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.asyncio
async def test_interrupted_finish_is_persisted_as_stopped_without_reason(path: str) -> None:
    """运行时以 interrupted 收尾的回合 = 被取消（用户显式停止 / 进程关停，WHTEST-994）。

    真实 AgentScope 在任务被取消时会吸收取消并补发 turn.finished(status=interrupted)：这一轮并没有
    完整结束，半截内容必须按「已停止」落库（不带 stopReason），不能当成一条完整回复。
    """
    result = await _turn(
        path,
        [
            _event("text.delta", delta=PARTIAL_TEXT, text=PARTIAL_TEXT),
            _event("turn.finished", status="interrupted", finishedReason="interrupted"),
        ],
    )
    msg = _assistant(result)
    assert msg["content"] == PARTIAL_TEXT
    assert msg["status"] == "stopped"
    assert msg["tag"] == "已停止"
    assert "stopReason" not in msg
    assert "stopDetail" not in msg


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.asyncio
async def test_error_without_output_keeps_call_failure_notice(path: str) -> None:
    """一字未出的报错：仍是「调用异常」提示，不改成已停止。"""
    result = await _turn(
        path,
        [
            _event("error", code="llm_error", message="boom"),
            _event("turn.finished", status="error", finishedReason="error", maxIters=80),
        ],
    )
    msg = _assistant(result)
    assert msg["tag"] == "调用异常"
    assert "调用大模型" in str(msg["content"])
    assert "stopReason" not in msg
    assert "stopDetail" not in msg
    assert msg.get("status") is None


@pytest.mark.asyncio
async def test_user_stop_has_no_stop_reason() -> None:
    """用户点停止（生成器被关闭）：仍由 _persist_stopped_reply 落库，不带 stopReason。"""
    chat = CoreChatService()
    sid = chat.create_session({"title": "用户停止"})["id"]
    runner = _FakeRunner(_BlockingTurnSession())
    stream = chat.stream_message(
        sid,
        {"content": "帮我分析这段逻辑", "modelConfig": STUB_MODEL_CONFIG},
        runner=runner,
    )
    assert (await anext(stream))["type"] == "start"
    assert (await anext(stream))["type"] == "delta"
    await stream.aclose()

    msg = chat.get_session(sid)["messages"][-1]
    assert msg["role"] == "assistant"
    assert msg["content"] == PARTIAL_TEXT
    assert msg["status"] == "stopped"
    assert msg["tag"] == "已停止"
    assert "stopReason" not in msg
    assert "stopDetail" not in msg


# ----------------------------------------------------------------------
# 5. 映射函数（纯函数，表驱动）
# ----------------------------------------------------------------------
class _StrReason(StrEnum):
    EXCEED_MAX_ITERS = "exceed_max_iters"
    ERROR = "error"


class _PlainReason(Enum):
    TIMEOUT = "timeout"


@pytest.mark.parametrize(
    ("status", "data", "kwargs", "expected"),
    [
        # timeout 优先；秒数取 data.timeoutSeconds
        ("timeout", {"timeoutSeconds": 900}, {}, ("timeout", "900")),
        (_PlainReason.TIMEOUT, {"timeoutSeconds": 900}, {}, ("timeout", "900")),
        ("timeout", {"timeoutSeconds": 7, "maxIters": 5}, {"fallback_max_iters": 80}, ("timeout", "7")),
        # 秒数缺失 / 非法（bool、带小数、字符串；浮点即使整值也只认 JSON 整数）→ 回退
        ("timeout", {"timeoutSeconds": 0}, {"fallback_timeout_seconds": 12.0}, ("timeout", "12")),
        ("timeout", {"timeoutSeconds": "abc"}, {"fallback_timeout_seconds": 30}, ("timeout", "30")),
        ("timeout", {"timeoutSeconds": True}, {"fallback_timeout_seconds": 30}, ("timeout", "30")),
        ("timeout", {"timeoutSeconds": 2.5}, {"fallback_timeout_seconds": 30}, ("timeout", "30")),
        ("timeout", {"timeoutSeconds": 2.0}, {"fallback_timeout_seconds": 7}, ("timeout", "7")),
        ("timeout", None, {"fallback_timeout_seconds": 900.6}, ("timeout", "901")),
        ("timeout", None, {"fallback_timeout_seconds": 0}, ("timeout", "")),
        ("timeout", None, {"fallback_timeout_seconds": -5}, ("timeout", "")),
        ("timeout", None, {"fallback_timeout_seconds": float("inf")}, ("timeout", "")),
        ("exceed_max_iters", None, {"fallback_max_iters": True}, ("max_iters", "")),
        ("exceed_max_iters", None, {"fallback_max_iters": "80"}, ("max_iters", "")),
        # 步数到顶：步数取 data.maxIters，缺了回退对话侧上限
        ("exceed_max_iters", {"maxIters": 3}, {}, ("max_iters", "3")),
        (_StrReason.EXCEED_MAX_ITERS, {"maxIters": 3}, {}, ("max_iters", "3")),
        (" exceed_max_iters ", {"maxIters": 3}, {}, ("max_iters", "3")),
        ("exceed_max_iters", {}, {"fallback_max_iters": 80}, ("max_iters", "80")),
        ("exceed_max_iters", {"maxIters": "abc"}, {"fallback_max_iters": 80}, ("max_iters", "80")),
        ("exceed_max_iters", {"maxIters": True}, {"fallback_max_iters": 80}, ("max_iters", "80")),
        ("exceed_max_iters", {"maxIters": 2.5}, {"fallback_max_iters": 80}, ("max_iters", "80")),
        ("exceed_max_iters", {"maxIters": 2.0}, {"fallback_max_iters": 9}, ("max_iters", "9")),
        ("exceed_max_iters", {}, {}, ("max_iters", "")),
        ("exceed_max_iters", None, {}, ("max_iters", "")),
        # 模型中途出错：只有已经有输出才算
        ("error", {}, {"has_output": True, "error_message": "  boom\n next  "}, ("error", "boom next")),
        ("error", None, {"has_output": True}, ("error", "")),
        ("error", {}, {"error_message": "boom"}, None),
        (_StrReason.ERROR, {}, {"has_output": True, "error_message": "boom"}, ("error", "boom")),
        # 正常完成 / 用户停止 / 网络断流 / 待审批：不是自动停止
        ("completed", {"maxIters": 80}, {"has_output": True, "error_message": "ignored"}, None),
        ("interrupted", {}, {"has_output": True, "error_message": "boom"}, None),
        ("stopped", {}, {"has_output": True, "error_message": "boom"}, None),
        ("awaiting_approval", {}, {}, None),
        (None, {}, {"has_output": True, "error_message": "boom"}, None),
        ("", None, {}, None),
    ],
)
def test_resolve_turn_stop_reason_table(
    status: Any, data: dict[str, Any] | None, kwargs: dict[str, Any], expected: tuple[str, str] | None
) -> None:
    assert resolve_turn_stop_reason(status, data, **kwargs) == expected


def test_timeout_seconds_fall_back_to_turn_timeout_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "123")
    assert resolve_turn_stop_reason("timeout", {}) == ("timeout", "123")
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "900.6")
    assert resolve_turn_stop_reason("timeout", None) == ("timeout", "901")


def test_summarize_stop_detail_strips_controls_and_truncates() -> None:
    assert summarize_stop_detail(None) == ""
    assert summarize_stop_detail(123) == "123"
    assert summarize_stop_detail("  \n\t上游 503，\u202e 请重试  ") == "上游 503， 请重试"
    # 行分隔符 U+2028 属于空白：压成单个空格，不会在界面里另起一行。
    assert summarize_stop_detail("a\x00b\u200bc\ufeffd\u2028e") == "abcd e"
    assert summarize_stop_detail("a\u00a0b\u3000c") == "a b c"
    long_text = "错" * (STOP_DETAIL_MAX_CHARS + 50)
    detail = summarize_stop_detail(long_text)
    assert len(detail) == STOP_DETAIL_MAX_CHARS
    assert detail == long_text[:STOP_DETAIL_MAX_CHARS]
    assert summarize_stop_detail("abcdef", max_chars=3) == "abc"
    assert summarize_stop_detail("abc", max_chars=0) == ""


# ----------------------------------------------------------------------
# 6. 端到端：真实 runtime + 一直要调工具的假模型，把「每轮最大步数」耗尽
# ----------------------------------------------------------------------
E2E_MODEL_CONFIG = {
    "id": "stop-reason-model",
    "name": "StopReasonModel",
    "provider": "OpenAI",
    "modelId": "gpt-stop-reason",
    "baseUrl": "https://mock-llm.local/v1",
    "apiKey": "sk-stop-reason",
    "isDefault": True,
    "stream": False,
}


def _tool_call_completion() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "cmp-tool",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-stop-reason",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "type": "function",
                                "function": {"name": "wharttest__noop", "arguments": "{}"},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )


def _text_completion(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "cmp-text",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-stop-reason",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )


def _looping_model_runner(
    tool_calls_before_summary: int | None,
) -> tuple[DefaultAgentScopeRunner, dict[str, int]]:
    """假模型：前 N 次调用一律返回工具调用，之后返回总结文本；None 表示永远调工具。

    未注册的工具会被 AgentScope 记成异常结果并继续下一轮，正好把「每轮最大步数」耗尽。
    """
    calls = {"n": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if tool_calls_before_summary is None or calls["n"] <= tool_calls_before_summary:
            return _tool_call_completion()
        return _text_completion("总结：已完成部分工作，剩余步骤未执行。")

    runner = DefaultAgentScopeRunner(
        ai_gateway=CoreAiGatewayService(),
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
        current_user_resolver=lambda: "u-admin",
    )
    return runner, calls


async def _run_real_turn(runner: DefaultAgentScopeRunner, max_iters: int) -> list[RuntimeEvent]:
    session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="",
            preset_id="platform-assistant",
            model_profile="gpt-stop-reason",
            metadata={"modelConfig": dict(E2E_MODEL_CONFIG), "stream": False, "requester": "u-admin", "maxIters": max_iters},
        )
    )
    try:
        return [evt async for evt in session.run_turn(TurnInput(prompt="你好"))]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_runtime_reports_effective_max_iters_when_step_limit_is_hit() -> None:
    """真实 runtime：步数耗尽时 turn.finished 的 status=exceed_max_iters，并带生效的步数上限。"""
    runner, calls = _looping_model_runner(None)
    events = await _run_real_turn(runner, max_iters=2)
    finished = events[-1]
    assert finished.type == "turn.finished"
    assert finished.data["status"] == "exceed_max_iters"
    assert finished.data["maxIters"] == 2
    # 2 步工具调用 + 1 次被强制「只输出文本」的总结调用，之后由 AgentScope 收尾。
    assert calls["n"] == 3

    # 正常完成的回合同样带步数上限，但状态不是 exceed_max_iters（对话侧不会误判成自动停止）。
    runner_ok, _ = _looping_model_runner(0)
    finished_ok = (await _run_real_turn(runner_ok, max_iters=7))[-1]
    assert finished_ok.type == "turn.finished"
    assert finished_ok.data["status"] == "completed"
    assert finished_ok.data["maxIters"] == 7


@pytest.mark.asyncio
async def test_chat_step_limit_from_real_runtime_is_flagged_as_auto_stopped() -> None:
    """端到端复现原缺陷：模型一直调工具把步数耗尽，AgentScope 强制总结收尾——这条回复必须标成自动停止。"""
    runner, calls = _looping_model_runner(2)
    chat = CoreChatService()
    sid = chat.create_session({"title": "步数到顶"})["id"]
    res = await chat.send_message(
        sid,
        {"content": "你好", "modelConfig": {**E2E_MODEL_CONFIG, "maxIters": 2}},
        runner=runner,
    )
    msg = _assistant(res)
    assert msg["status"] == "stopped"
    assert msg["tag"] == "已停止"
    assert msg["stopReason"] == "max_iters"
    assert msg["stopDetail"] == "2"
    # 强制总结的正文与工具卡照旧保留。
    assert "总结：已完成部分工作" in str(msg["content"])
    assert msg["toolCalls"]
    assert calls["n"] == 3
    assert res["needsTitleSummary"] is False
