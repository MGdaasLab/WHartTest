"""插件 AI 任务回合接入共享 ChatTurnHub 的行为（AI 对话页的「生成中」可见性）。

任务回合（`aiJobs` 批次，工具模式）此前不经 hub：AI 对话页看不到 turnInProgress、
`/stream` 续订阅不到、停止无效——生成中的会话只有一条空气泡。接入后与普通对话同一套
WHTEST-994 机制：

- 会话出站标 `turnInProgress`（等价于 `turn_hub.is_running`，`_stamp_turn_state` 的依据）；
- `/stream?fromSeq=0` 回放 start / delta / tool_call / done 事件（done 带落库后的会话快照）；
- AI 对话页停止（`hub.stop`）把回合落「已停止」，任务批次按 `plugin_ai_turn_stopped`
  上报失败（不自动重试，违背用户停止意图的重试没有意义）；
- 任务取消（调用协程被取消）同样停掉后台回合；
- T2 桥路径（不传 hub）行为不变。
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from types import SimpleNamespace
from typing import Any

import pytest
from wharttest_contracts import CreateSessionInput, ServiceError
from wharttest_server.chat_turn_hub import ChatTurnHub, get_chat_turn_hub
from wharttest_server.plugin_ai_service import PluginAiTurnSetup, run_plugin_ai_turn


class _FakeAgentSession:
    """按脚本产回合事件的假 AgentScope 会话；gate 未设置时在首个事件前挂起（模拟生成中）。"""

    def __init__(self, script: list[SimpleNamespace] | None = None, gate: asyncio.Event | None = None) -> None:
        self.script = list(script or [])
        self.gate = gate
        self.closed = False
        self.close_after_gate = asyncio.Event()

    async def run_turn(self, _turn_input: Any):
        for evt in self.script:
            if self.gate is not None:
                await self.gate.wait()
            yield evt
        if self.gate is not None:
            self.close_after_gate.set()
            await self.close_after_gate.wait()

    async def close(self) -> None:
        self.closed = True


class _FakeRunner:
    def __init__(self, session: _FakeAgentSession) -> None:
        self.session = session
        self.created: list[Any] = []

    async def create_session(self, session_input: Any) -> _FakeAgentSession:
        self.created.append(session_input)
        return self.session


class _FakeChatService:
    """begin / finish_plugin_ai_turn 的最小内存实现（记录调用与落库消息）。"""

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.finish_calls: list[dict[str, Any]] = []
        self._counter = 0

    def begin_plugin_ai_turn(
        self,
        *,
        title: str,
        user_content: str,
        plugin_id: str = "",
        owner_user_id: str | None = None,
        owner_display_name: str | None = None,
        tenant_id: str | None = None,
        project_id: str | None = None,
        layer: str = "project",
        model_name: str = "",
        model_id: str = "",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        self._counter += 1
        sid = str(session_id or "").strip() or f"cs-{self._counter}"
        sess: dict[str, Any] = {"id": sid, "title": title, "projectId": project_id or "", "messages": []}
        user_msg = {"id": f"msg-u{self._counter}", "role": "user", "content": user_content}
        assistant = {"id": f"msg-a{self._counter}", "role": "assistant", "content": ""}
        sess["messages"] = [user_msg, assistant]
        self.sessions[sid] = sess
        return {"session": dict(sess), "userMessage": user_msg, "assistantMessage": assistant}

    def finish_plugin_ai_turn(
        self,
        session_id: str,
        *,
        assistant_msg_id: str,
        assistant_content: str,
        thinking: str | None = None,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        project_id: str | None = None,
        model_name: str = "",
        model_id: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        total_tokens: int = 0,
        tool_calls: list[dict[str, Any]] | None = None,
        status: str = "done",
        error_message: str | None = None,
        stop_reason: str | None = None,
        stop_detail: str | None = None,
    ) -> dict[str, Any] | None:
        self.finish_calls.append(
            {
                "session_id": session_id,
                "assistant_msg_id": assistant_msg_id,
                "content": assistant_content,
                "thinking": thinking,
                "tool_calls": list(tool_calls or []),
                "status": status,
                "error_message": error_message,
                "stop_reason": stop_reason,
                "stop_detail": stop_detail,
            }
        )
        sess = self.sessions.get(session_id)
        reply: dict[str, Any] = {
            "id": assistant_msg_id,
            "role": "assistant",
            "content": assistant_content,
            "status": status,
        }
        if error_message:
            reply["errorMessage"] = error_message
        if stop_reason:
            reply["stopReason"] = stop_reason
            reply["stopDetail"] = stop_detail or ""
        if thinking:
            reply["thinking"] = thinking
        if tool_calls:
            reply["toolCalls"] = list(tool_calls)
        if sess is not None:
            sess["messages"].append(reply)
        return {"session": dict(sess) if sess else {}, "assistantMessage": reply}


class _FakeRuntime:
    def __init__(self, runner: _FakeRunner, chat: _FakeChatService) -> None:
        self.agent_runner = runner
        self.core = SimpleNamespace(
            chat=chat,
            ai_gateway=SimpleNamespace(record_ai_usage=lambda **_kw: None),
        )
        self.persisted: list[str] = []

    async def persist_state_async(self, *, only: str = "") -> None:
        self.persisted.append(only)

    def persist_state(self, *, only: str = "") -> None:  # pragma: no cover - 同步兜底路径
        self.persisted.append(only)


async def _raise_persist_failure(*, only: str = "") -> None:
    """WHTEST-1510 用例注入：persist_state_async 失败（罕见 IO 故障）。"""
    raise RuntimeError("persist boom")


def _setup(**overrides: Any) -> PluginAiTurnSetup:
    session_input = CreateSessionInput(
        tenant_id="t-1",
        project_id="p-1",
        preset_id="plugin-bridge",
        model_profile="m-1",
        mcp_tools=[],
        metadata={},
    )
    defaults: dict[str, Any] = {
        "plugin_id": "com.wharttest.test-cases",
        "tenant_id": "t-1",
        "user_id": "u-1",
        "project_id": "p-1",
        "prompt": "生成 3 条用例",
        "plugin_manifest": None,
        "model_cfg": {"id": "m-1", "name": "M", "modelId": "m-1"},
        "effective_cfg": {"id": "m-1", "name": "M", "modelId": "m-1"},
        "limits": SimpleNamespace(max_prompt_chars=30_000),
        "max_tokens": 1024,
        "allowed_read_tools": [],
        "tools_enabled": False,
        "job_tools": [],
        "session_input": session_input,
        "model_display": "M",
        "target_model_id": "m-1",
        "host_tool_scope": {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1"},
        "record_to_chat": True,
        "session_title": "用例生成 · R-1",
        "raw_user_msg": "【用户提示词】生成 3 条用例",
        "req_session_id": None,
        "owner_display_name": "Tester",
    }
    defaults.update(overrides)
    return PluginAiTurnSetup(**defaults)


def _happy_script() -> list[SimpleNamespace]:
    return [
        SimpleNamespace(type="text.delta", data={"delta": "开始"}),
        SimpleNamespace(type="thinking.delta", data={"delta": "思考中"}),
        SimpleNamespace(
            type="tool.result",
            data={"tool": "create_test_case", "displayName": "新建用例", "status": "done", "output": "已保存 1 条"},
        ),
        SimpleNamespace(type="text.delta", data={"delta": "完成"}),
        SimpleNamespace(type="usage", data={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}),
    ]


async def _wait_until(predicate: Any, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def _event_types(hub: ChatTurnHub, session_id: str) -> list[str]:
    turn = hub.resumable(session_id)
    assert turn is not None
    return [str(evt.get("type") or "") for evt in turn.events]


# ---------- hub 注册表 ----------


def test_hub_registry_is_per_runtime() -> None:
    class _RT:
        """仅用于占位的 runtime：注册表按对象弱引用，同对象同 hub、异对象异 hub。"""

    rt1, rt2 = _RT(), _RT()
    assert get_chat_turn_hub(rt1) is get_chat_turn_hub(rt1)
    assert get_chat_turn_hub(rt1) is not get_chat_turn_hub(rt2)
    assert isinstance(get_chat_turn_hub(rt1), ChatTurnHub)


# ---------- hub 驱动的回合 ----------


async def test_hub_turn_streams_events_and_returns_result() -> None:
    chat = _FakeChatService()
    session = _FakeAgentSession(script=_happy_script())
    rt = _FakeRuntime(_FakeRunner(session), chat)
    hub = ChatTurnHub()

    result = await run_plugin_ai_turn(rt, _setup(), turn_hub=hub)

    assert result["ok"] is True
    assert result["text"] == "开始完成"
    assert result["chatSessionId"] in chat.sessions
    # 事件流完整：start → 正文/思考增量 → 工具卡 → done（带落库后的会话快照）。
    turn = hub.resumable(result["chatSessionId"])
    assert turn is not None and turn.terminal == "done"
    types = [str(evt.get("type") or "") for evt in turn.events]
    assert types[0] == "start"
    assert "delta" in types and "tool_call" in types
    assert types[-1] == "done"
    done_event = turn.events[-1]
    assert done_event["userMessage"]["role"] == "user"
    assert done_event["assistantMessage"]["role"] == "assistant"
    assert done_event["session"]["id"] == result["chatSessionId"]
    tool_event = next(evt for evt in turn.events if evt.get("type") == "tool_call")
    assert tool_event["toolCall"]["name"] == "新建用例"
    assert tool_event["toolCall"]["status"] == "done"
    # 落库一次，正文 / 思考 / 工具卡齐全；会话已释放。
    assert len(chat.finish_calls) == 1
    call = chat.finish_calls[0]
    assert call["status"] == "done"
    assert call["content"] == "开始完成"
    assert call["thinking"] == "思考中"
    assert call["tool_calls"] and call["tool_calls"][0]["name"] == "新建用例"
    # 会话关闭已旁路化（不挡 runner 收尾）：有界等待它落地。
    await _wait_until(lambda: session.closed)
    # 回合已结束：is_running 为假（出站不再标 turnInProgress）。
    assert hub.is_running(result["chatSessionId"]) is False
    # begin 落用户消息占位后，回合终态（回复 / 已停止 / 失败原因）也必须在收尾时落盘一次，
    # 否则后台任务回合只靠后续无关写请求顺带落盘，重启后容易只剩没有回复的提问。
    assert rt.persisted.count("chat") == 2


async def test_hub_turn_carries_the_batch_queue_position_to_its_conversation() -> None:
    """批次在模型并发闸门前排队：会话面板的事件流带 queued{ahead}，轮到后带一个空位置清除，
    正文与落库都不含它。"""
    script = [
        SimpleNamespace(type="model.queued", data={"ahead": 3}),
        SimpleNamespace(type="model.queued", data={"ahead": 0}),
        SimpleNamespace(type="turn.started", data={}),
        SimpleNamespace(type="text.delta", data={"delta": "开始"}),
        SimpleNamespace(type="usage", data={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}),
    ]
    chat = _FakeChatService()
    rt = _FakeRuntime(_FakeRunner(_FakeAgentSession(script=script)), chat)
    hub = ChatTurnHub()

    result = await run_plugin_ai_turn(rt, _setup(), turn_hub=hub)

    assert result["ok"] is True and result["text"] == "开始"
    turn = hub.resumable(result["chatSessionId"])
    assert turn is not None
    queued = [(evt.get("type"), evt.get("ahead")) for evt in turn.events if evt.get("type") == "queued"]
    assert queued == [("queued", 3), ("queued", 0), ("queued", None)]
    kinds = [str(evt.get("type") or "") for evt in turn.events]
    assert kinds.index("queued") < kinds.index("delta")
    assert chat.finish_calls[0]["content"] == "开始"


async def test_generate_in_progress_is_marked_and_stop_lands_stopped() -> None:
    chat = _FakeChatService()
    gate = asyncio.Event()
    session = _FakeAgentSession(script=_happy_script(), gate=gate)
    rt = _FakeRuntime(_FakeRunner(session), chat)
    hub = ChatTurnHub()
    chat_session_holder: dict[str, str] = {}

    original_begin = chat.begin_plugin_ai_turn

    def _begin(**kwargs: Any) -> dict[str, Any]:
        started = original_begin(**kwargs)
        chat_session_holder["id"] = str(started["session"].get("id") or "")
        return started

    chat.begin_plugin_ai_turn = _begin  # type: ignore[method-assign]

    task = asyncio.create_task(run_plugin_ai_turn(rt, _setup(), turn_hub=hub))
    # 生成中：begin 已落库、hub 里有未完成回合（等价于会话出站会标 turnInProgress）。
    await _wait_until(lambda: hub.is_running(chat_session_holder.get("id", "")))
    assert chat_session_holder["id"] in chat.sessions

    # AI 对话页停止：后台回合取消，回合按「已停止」落库，调用方收到可识别错误码。
    assert await hub.stop(chat_session_holder["id"]) is True
    with pytest.raises(ServiceError) as exc_info:
        await task
    assert exc_info.value.code == "plugin_ai_turn_stopped"

    await _wait_until(lambda: session.closed)
    assert chat.finish_calls[-1]["status"] == "stopped"
    turn = hub.resumable(chat_session_holder["id"])
    assert turn is not None and turn.terminal == "stopped"
    types = [str(evt.get("type") or "") for evt in turn.events]
    assert types[-1] == "stopped"
    stopped_event = turn.events[-1]
    assert stopped_event["session"]["id"] == chat_session_holder["id"]


async def test_caller_cancel_stops_background_turn() -> None:
    chat = _FakeChatService()
    gate = asyncio.Event()
    session = _FakeAgentSession(script=_happy_script(), gate=gate)
    rt = _FakeRuntime(_FakeRunner(session), chat)
    hub = ChatTurnHub()
    chat_session_holder: dict[str, str] = {}

    original_begin = chat.begin_plugin_ai_turn

    def _begin(**kwargs: Any) -> dict[str, Any]:
        started = original_begin(**kwargs)
        chat_session_holder["id"] = str(started["session"].get("id") or "")
        return started

    chat.begin_plugin_ai_turn = _begin  # type: ignore[method-assign]

    task = asyncio.create_task(run_plugin_ai_turn(rt, _setup(), turn_hub=hub))
    await _wait_until(lambda: hub.is_running(chat_session_holder.get("id", "")))

    # 插件页取消任务：调用协程被取消，后台回合也要停（落「已停止」并释放会话）。
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task

    await _wait_until(lambda: session.closed)
    assert chat.finish_calls[-1]["status"] == "stopped"
    assert hub.is_running(chat_session_holder["id"]) is False


async def test_slow_persist_does_not_delay_hub_registration_and_cancel_lands_stopped() -> None:
    """占位落库排队不得拖住回合登记；取消落在 begin 之后仍落「已停止」而不是 error。

    persist_state_async 要先拿运行时全局锁再串行写库，库慢或并发多时能排几十秒。此前它夹在
    begin（会话与用户消息已可见）和 hub.start 之间：这段时间出站的会话没有 turnInProgress，
    AI 对话页既不画思考行也不续订阅，模型调用也被一起拖住——用户点进系统会话看到的是一片
    空白。现在回合先登记进 hub，落盘在旁边单独跑。

    任务取消落在 begin 之后（persist 仍未返回）时，与回合内取消同一口径落「已停止」
    （WHTEST-805）：取消不是模型调用失败，不能按 error + 兜底文案把「手动取消」记成
    「调用失败：大模型调用失败」。
    """
    chat = _FakeChatService()
    gate = asyncio.Event()
    session = _FakeAgentSession(script=_happy_script(), gate=gate)
    rt = _FakeRuntime(_FakeRunner(session), chat)
    persist_gate = asyncio.Event()

    async def _blocked_persist(*, only: str = "") -> None:
        await persist_gate.wait()

    rt.persist_state_async = _blocked_persist  # type: ignore[method-assign]
    hub = ChatTurnHub()
    started: list[str] = []

    task = asyncio.create_task(
        run_plugin_ai_turn(rt, _setup(), turn_hub=hub, on_turn_started=started.append)
    )
    try:
        # persist 一直没返回：回合照样登记进 hub（等价于会话出站会标 turnInProgress），
        # 调用方也拿到了可续订阅的会话 id，且模型还在生成、没有收口。
        await _wait_until(lambda: bool(started))
        assert hub.is_running(started[0]) is True
        assert started[0] in chat.sessions
        assert chat.finish_calls == []

        # 插件页取消任务：后台回合停掉，占位按「已停止」收口，hub 里不再有进行中的回合。
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

        await _wait_until(lambda: session.closed and bool(chat.finish_calls))
        assert chat.finish_calls[-1]["status"] == "stopped"
        await _wait_until(lambda: not hub.is_running(started[0]))
    finally:
        gate.set()
        persist_gate.set()


async def test_recancel_during_turn_finish_surfaces_as_stopped() -> None:
    """停止落在收尾阶段（回合终态落盘还在排队）时又被取消一次：调用方拿到的仍是「已停止」。

    终态落盘要排运行时全局锁，库慢或并发多时能排上几秒；这段时间里任务取消紧跟着对话停止
    到达，回合任务不能再以「被取消」收场——否则 CancelledError 穿到任务 runner，批次无声退出，
    任务行永远停在生成中。
    """
    chat = _FakeChatService()
    gate = asyncio.Event()
    session = _FakeAgentSession(script=_happy_script(), gate=gate)
    rt = _FakeRuntime(_FakeRunner(session), chat)
    persist_gate = asyncio.Event()

    async def _blocked_persist(*, only: str = "") -> None:
        await persist_gate.wait()

    rt.persist_state_async = _blocked_persist  # type: ignore[method-assign]
    hub = ChatTurnHub(stop_wait=0.0)
    started: list[str] = []
    task = asyncio.create_task(
        run_plugin_ai_turn(rt, _setup(), turn_hub=hub, on_turn_started=started.append)
    )
    try:
        await _wait_until(lambda: bool(started))
        assert await hub.stop(started[0]) is True
        turn = hub.resumable(started[0])
        assert turn is not None
        await _wait_until(lambda: turn.finished)
        assert turn.terminal == "stopped"
        assert task.done() is False  # 调用方还在等回合收尾（终态落盘未完成）

        turn.task.cancel()  # 收尾阶段的再次取消
        persist_gate.set()
        with pytest.raises(ServiceError) as exc_info:
            await asyncio.wait_for(task, 3)
        assert exc_info.value.code == "plugin_ai_turn_stopped"
        assert exc_info.value.chat_session_id == started[0]
        assert chat.finish_calls[-1]["status"] == "stopped"
        await _wait_until(lambda: session.closed)
        assert hub.is_running(started[0]) is False
    finally:
        gate.set()
        persist_gate.set()


async def test_hub_turn_task_ending_cancelled_surfaces_as_stopped() -> None:
    """后台回合任务以 cancelled 收场而调用方自己没被取消：批次拿到「已停止」而不是 CancelledError。

    调用方没被取消却等到 CancelledError，只可能是回合任务自己被取消（登记后还没第一次执行就被
    停掉等）。此前它原样穿到任务 runner，批次任务无声退出、任务行永远 pending。
    """

    class _KillAtRegistration(ChatTurnHub):
        async def start(self, session_id: str, source: Any, **kwargs: Any) -> Any:
            turn = await super().start(session_id, source, **kwargs)
            turn.task.cancel()
            return turn

    chat = _FakeChatService()
    gate = asyncio.Event()
    session = _FakeAgentSession(script=_happy_script(), gate=gate)
    rt = _FakeRuntime(_FakeRunner(session), chat)
    hub = _KillAtRegistration()

    with pytest.raises(ServiceError) as exc_info:
        await asyncio.wait_for(run_plugin_ai_turn(rt, _setup(), turn_hub=hub), 3)

    assert exc_info.value.code == "plugin_ai_turn_stopped"
    assert exc_info.value.chat_session_id in chat.sessions
    assert chat.finish_calls[-1]["status"] == "stopped"
    # 会话关闭已旁路化（不挡 runner 收尾）：有界等待它落地。
    await _wait_until(lambda: session.closed)
    assert hub.is_running(str(exc_info.value.chat_session_id)) is False
    # 调用方没被取消：这次「已停止」不是取消的传播。
    assert asyncio.current_task() is not None
    assert asyncio.current_task().cancelling() == 0


async def test_persist_failure_after_begin_does_not_fail_the_turn() -> None:
    """占位落库失败只告警：回合照常跑完并按 done 收口。

    落盘只管持久化，不参与回合时序；回合终态由 on_finished 再落一次（同样只告警）。此前
    persist 失败会让整个批次按失败重试，一次数据库抖动白烧一轮模型调用。
    """
    chat = _FakeChatService()
    session = _FakeAgentSession(script=_happy_script())
    rt = _FakeRuntime(_FakeRunner(session), chat)
    rt.persist_state_async = _raise_persist_failure  # type: ignore[method-assign]
    hub = ChatTurnHub()

    result = await run_plugin_ai_turn(rt, _setup(), turn_hub=hub)

    assert result["ok"] is True
    assert chat.finish_calls[-1]["status"] == "done"
    # 会话关闭已旁路化（不挡 runner 收尾）：有界等待它落地。
    await _wait_until(lambda: session.closed)
    assert hub.is_running(str(result["chatSessionId"])) is False


async def test_turn_started_reports_the_registered_session_once() -> None:
    """on_turn_started 在回合登记进 hub 之后回调一次：此刻续订阅已经接得上。"""
    chat = _FakeChatService()
    gate = asyncio.Event()
    session = _FakeAgentSession(script=_happy_script(), gate=gate)
    rt = _FakeRuntime(_FakeRunner(session), chat)
    hub = ChatTurnHub()
    started: list[str] = []

    def _on_started(session_id: str) -> None:
        # 回调发生时会话必须已经在 hub 里（出站带 turnInProgress），否则页面会打开一条空会话。
        assert hub.is_running(session_id) is True
        started.append(session_id)

    task = asyncio.create_task(
        run_plugin_ai_turn(rt, _setup(), turn_hub=hub, on_turn_started=_on_started)
    )
    try:
        await _wait_until(lambda: bool(started))
        assert started == [next(iter(chat.sessions))]
    finally:
        gate.set()
        result = await task
    assert started == [str(result["chatSessionId"])]


async def test_turn_started_callback_failure_does_not_break_the_turn() -> None:
    """回调抛错只告警：已在跑的回合不受影响。"""
    chat = _FakeChatService()
    session = _FakeAgentSession(script=_happy_script())
    rt = _FakeRuntime(_FakeRunner(session), chat)
    hub = ChatTurnHub()

    def _boom(_session_id: str) -> None:
        raise RuntimeError("notify boom")

    result = await run_plugin_ai_turn(rt, _setup(), turn_hub=hub, on_turn_started=_boom)

    assert result["ok"] is True
    assert chat.finish_calls[-1]["status"] == "done"


async def test_turn_failure_before_hub_takeover_finalizes_the_chat_turn() -> None:
    """占位已落库而回合没能在 hub 里立起来：占位按 error 收口，不留无回答的提问（WHTEST-1510）。"""
    chat = _FakeChatService()
    session = _FakeAgentSession(script=_happy_script())
    rt = _FakeRuntime(_FakeRunner(session), chat)
    hub = ChatTurnHub()

    async def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("hub start boom")

    hub.start = _boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="hub start boom"):
        await run_plugin_ai_turn(rt, _setup(), turn_hub=hub)
    assert chat.finish_calls[-1]["status"] == "error"
    # 会话关闭已旁路化（不挡 runner 收尾）：有界等待它落地。
    await _wait_until(lambda: session.closed)


# ---------- 任务回合写工具落库 → 通知发起人页面重拉 ----------

_WRITE_TOOL = "wharttest__plugin_com_wharttest_test_cases__create_test_case"
_READ_TOOL = "wharttest__plugin_com_wharttest_test_cases__list_test_cases"


class _EventHub:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str, dict[str, Any]]] = []

    def publish(self, tenant_id: str, user_id: str, event_type: str, data: dict[str, Any]) -> int:
        self.events.append((tenant_id, user_id, event_type, data))
        return 1


def _tool_result(tool: str, status: str) -> SimpleNamespace:
    return SimpleNamespace(
        type="tool.result",
        data={"tool": tool, "displayName": "用例工具", "status": status, "output": "{}"},
    )


async def test_job_write_tool_notifies_the_owner_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任务回合里的写工具一落库就投 plugin_data_changed 给发起人；读工具与失败调用不投。

    对话里的写工具靠订阅回合流派发刷新，任务回合没人订阅时那条路不成立——页面只能等整个
    任务收尾后的轮询，用例明明已经逐条写进去了，列表却要晚半天才回显。
    """
    from wharttest_server import plugin_ai_service

    monkeypatch.setattr(
        plugin_ai_service,
        "get_platform_tool",
        lambda name: SimpleNamespace(mode="写" if name == _WRITE_TOOL else "读"),
    )
    chat = _FakeChatService()
    session = _FakeAgentSession(
        script=[
            _tool_result(_READ_TOOL, "done"),
            _tool_result(_WRITE_TOOL, "done"),
            _tool_result(_WRITE_TOOL, "error"),
        ]
    )
    rt = _FakeRuntime(_FakeRunner(session), chat)
    rt.chat_events = _EventHub()  # type: ignore[attr-defined]
    hub = ChatTurnHub()

    result = await run_plugin_ai_turn(
        rt, _setup(job_tools=[_READ_TOOL, _WRITE_TOOL]), turn_hub=hub
    )

    assert result["ok"] is True
    # 按发起人的租户 / 用户投递（只有 TA 自己打开的标签页收得到）；
    # 出错的调用没有落库，不投。
    assert rt.chat_events.events == [
        (
            "t-1",
            "u-1",
            "plugin_data_changed",
            {"pluginId": "com.wharttest.test-cases", "tool": _WRITE_TOOL},
        )
    ]


async def test_job_turn_without_an_event_hub_still_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """运行时没有实时通道（裁剪过的运行时 / 测试桩）时静默跳过通知。"""
    from wharttest_server import plugin_ai_service

    monkeypatch.setattr(
        plugin_ai_service, "get_platform_tool", lambda _name: SimpleNamespace(mode="写")
    )
    chat = _FakeChatService()
    session = _FakeAgentSession(script=[_tool_result(_WRITE_TOOL, "done")])
    rt = _FakeRuntime(_FakeRunner(session), chat)
    hub = ChatTurnHub()

    result = await run_plugin_ai_turn(
        rt, _setup(job_tools=[_WRITE_TOOL]), turn_hub=hub
    )

    assert result["ok"] is True
    assert chat.finish_calls[-1]["status"] == "done"


async def test_hub_failure_terminal_surfaces_plugin_ai_failed() -> None:
    chat = _FakeChatService()

    class _ErrorAgentSession:
        async def run_turn(self, _input: Any):
            yield SimpleNamespace(type="error", data={"message": "网关超时"})

        async def close(self) -> None:
            return None

    session = _ErrorAgentSession()
    rt = _FakeRuntime(_FakeRunner(session), chat)  # type: ignore[arg-type]
    hub = ChatTurnHub()

    with pytest.raises(ServiceError) as exc_info:
        await run_plugin_ai_turn(rt, _setup(), turn_hub=hub)
    assert exc_info.value.code == "plugin_ai_failed"
    assert chat.finish_calls[-1]["status"] == "error"
    # 事件流落了 error 终态事件（订阅者与发送流同口径收尾）。
    turn = hub.resumable(chat.finish_calls[-1]["session_id"])
    assert turn is not None and turn.terminal == "failed"


async def test_denied_job_tools_keep_original_error_code() -> None:
    """WHTEST-1509：工具被拒（永久错误）经 hub 后不得降级成 plugin_ai_failed。

    hub 的 failed 终态不携带原始 ServiceError；若收尾一律改抛 plugin_ai_failed，
    runner 会把批次当瞬态错误重试三次白烧 token，文案也退化为「大模型调用失败」。
    """
    chat = _FakeChatService()

    class _DeniedAgentSession:
        async def run_turn(self, _input: Any):
            yield SimpleNamespace(
                type="tool.result",
                data={
                    "tool": "create_test_case",
                    "displayName": "新建用例",
                    "status": "denied",
                    "output": "被审批规则拒绝",
                },
            )

        async def close(self) -> None:
            return None

    session = _DeniedAgentSession()
    rt = _FakeRuntime(_FakeRunner(session), chat)  # type: ignore[arg-type]
    hub = ChatTurnHub()

    with pytest.raises(ServiceError) as exc_info:
        await run_plugin_ai_turn(rt, _setup(job_tools=["create_test_case"]), turn_hub=hub)
    assert exc_info.value.code == "plugin_ai_tools_blocked"
    assert exc_info.value.http_status == 403
    assert "create_test_case" in exc_info.value.message
    # 已有工具卡输出时按「已停止 + error 原因」收口（与主对话自动停止同一口径）。
    last = chat.finish_calls[-1]
    assert last["status"] == "stopped" and last["stop_reason"] == "error"
    assert "工具审批规则拒绝" in last["stop_detail"]
    turn = hub.resumable(chat.finish_calls[-1]["session_id"])
    assert turn is not None and turn.terminal == "failed"


async def test_bridge_path_without_hub_unchanged() -> None:
    chat = _FakeChatService()
    session = _FakeAgentSession(script=_happy_script())
    rt = _FakeRuntime(_FakeRunner(session), chat)

    # 不传 hub（T2 桥路径）：一次调用同步返回，不经 hub 登记。
    result = await run_plugin_ai_turn(rt, _setup())
    assert result["ok"] is True
    assert result["text"] == "开始完成"
    assert result["chatSessionId"] in chat.sessions
    # 会话关闭已旁路化（不挡 runner 收尾）：有界等待它落地。
    await _wait_until(lambda: session.closed)


# ---------- 异常终态（turn.finished）不再被当成正常完成（WHTEST-2348） ----------


class _ScriptedFinishSession:
    """以正常事件流收尾但 turn.finished 带异常终态的假会话（AgentScope 的实际行为）。"""

    def __init__(self, finished: dict[str, Any], text: str = "已写 2 条…") -> None:
        self.finished = finished
        self.text = text
        self.closed = False

    async def run_turn(self, _turn_input: Any):
        if self.text:
            yield SimpleNamespace(type="text.delta", data={"delta": self.text})
        yield SimpleNamespace(type="turn.finished", data=dict(self.finished))

    async def close(self) -> None:
        self.closed = True


async def test_turn_finished_exceed_max_iters_fails_the_turn() -> None:
    chat = _FakeChatService()
    session = _ScriptedFinishSession(
        {"status": "exceed_max_iters", "finishedReason": "exceed_max_iters", "maxIters": 6}
    )
    rt = _FakeRuntime(_FakeRunner(session), chat)  # type: ignore[arg-type]
    hub = ChatTurnHub()

    with pytest.raises(ServiceError) as exc_info:
        await run_plugin_ai_turn(rt, _setup(), turn_hub=hub)
    assert exc_info.value.code == "plugin_ai_max_iters"
    assert "步数上限" in exc_info.value.message
    # 聊天回合按「已停止」收口并带原因，对话里不再只看到输出戛然而止。
    last = chat.finish_calls[-1]
    assert last["status"] == "stopped"
    assert last["stop_reason"] == "max_iters" and last["stop_detail"] == "6"
    turn = hub.resumable(last["session_id"])
    assert turn is not None and turn.terminal == "failed"
    # 会话关闭已旁路化（不挡 runner 收尾）：有界等待它落地。
    await _wait_until(lambda: session.closed)


async def test_turn_finished_timeout_keeps_the_budget_message() -> None:
    chat = _FakeChatService()
    session = _ScriptedFinishSession(
        {
            "status": "timeout",
            "finishedReason": "timeout",
            "message": "本轮执行超过最长时限（60 秒），已自动停止。",
            "timeoutSeconds": 60,
        }
    )
    rt = _FakeRuntime(_FakeRunner(session), chat)  # type: ignore[arg-type]
    hub = ChatTurnHub()

    with pytest.raises(ServiceError) as exc_info:
        await run_plugin_ai_turn(rt, _setup(), turn_hub=hub)
    assert exc_info.value.code == "plugin_ai_turn_timeout"
    assert "最长时限" in exc_info.value.message
    last = chat.finish_calls[-1]
    assert last["status"] == "stopped" and last["stop_reason"] == "timeout"
    assert last["stop_detail"] == "60"


async def test_turn_finished_interrupted_maps_to_stopped_without_retry() -> None:
    """AgentScope 吸收取消后补发的 interrupted 收尾：按已停止上报（409，runner 不自动重试）。"""
    chat = _FakeChatService()
    session = _ScriptedFinishSession({"status": "interrupted", "finishedReason": "interrupted"})
    rt = _FakeRuntime(_FakeRunner(session), chat)  # type: ignore[arg-type]
    hub = ChatTurnHub()

    with pytest.raises(ServiceError) as exc_info:
        await run_plugin_ai_turn(rt, _setup(), turn_hub=hub)
    assert exc_info.value.code == "plugin_ai_turn_stopped"
    assert exc_info.value.http_status == 409
    last = chat.finish_calls[-1]
    assert last["status"] == "stopped" and last["stop_reason"] is None


async def test_error_after_partial_output_lands_stopped_with_error_reason() -> None:
    """模型中途出错但已有输出：按「已停止 + stopReason=error」落盘，不把半截正文当完整回复。"""
    chat = _FakeChatService()

    class _PartialThenErrorAgentSession:
        async def run_turn(self, _input: Any):
            yield SimpleNamespace(type="text.delta", data={"delta": "已经生成了一部分用例"})
            yield SimpleNamespace(type="error", data={"message": "上游连接被重置"})

        async def close(self) -> None:
            return None

    session = _PartialThenErrorAgentSession()
    rt = _FakeRuntime(_FakeRunner(session), chat)  # type: ignore[arg-type]
    hub = ChatTurnHub()

    with pytest.raises(ServiceError) as exc_info:
        await run_plugin_ai_turn(rt, _setup(), turn_hub=hub)
    assert exc_info.value.code == "plugin_ai_failed"
    last = chat.finish_calls[-1]
    assert last["status"] == "stopped"
    assert last["content"] == "已经生成了一部分用例"
    assert last["stop_reason"] == "error"
    assert "上游连接被重置" in str(last["stop_detail"])
    assert rt.persisted.count("chat") == 2


async def test_error_before_any_output_lands_error_with_failure_message() -> None:
    chat = _FakeChatService()

    class _ErrorAgentSession:
        async def run_turn(self, _input: Any):
            yield SimpleNamespace(type="error", data={"message": "网关超时"})

        async def close(self) -> None:
            return None

    session = _ErrorAgentSession()
    rt = _FakeRuntime(_FakeRunner(session), chat)  # type: ignore[arg-type]
    hub = ChatTurnHub()

    with pytest.raises(ServiceError) as exc_info:
        await run_plugin_ai_turn(rt, _setup(), turn_hub=hub)
    assert exc_info.value.code == "plugin_ai_failed"
    last = chat.finish_calls[-1]
    assert last["status"] == "error"
    assert last["stop_reason"] is None
    assert last["error_message"] == "网关超时"


async def test_bridge_path_fails_on_exceed_max_iters_finished() -> None:
    """非 hub 路径（T2 桥 / recordToChat=False 口径）同一拦截。"""
    chat = _FakeChatService()
    session = _ScriptedFinishSession(
        {"status": "exceed_max_iters", "finishedReason": "exceed_max_iters", "maxIters": 6}
    )
    rt = _FakeRuntime(_FakeRunner(session), chat)  # type: ignore[arg-type]

    with pytest.raises(ServiceError) as exc_info:
        await run_plugin_ai_turn(rt, _setup())
    assert exc_info.value.code == "plugin_ai_max_iters"
    last = chat.finish_calls[-1]
    assert last["status"] == "stopped" and last["stop_reason"] == "max_iters"
    # 会话关闭已旁路化（不挡 runner 收尾）：有界等待它落地。
    await _wait_until(lambda: session.closed)
