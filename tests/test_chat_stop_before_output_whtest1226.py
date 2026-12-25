"""WHTEST-1226 / WHTEST-994：首个输出之前被停止的回合也要落一条「已停止」助手消息。

原缺陷：生成被停止 / 刷新断连时一个字还没输出，后端 `_persist_stopped_reply` 对没有正文 / 思考 /
工具卡的回合直接早退，会话里只剩用户提问——刷新后分不清「已停止」还是「丢答」，刷新恢复
（WHTEST-994）也因最后一轮不是 stopped 回复而不给「继续生成」。

修复后这种回合同样落一条 status=stopped / tag=已停止 的空助手消息；它不进模型历史，会话列表摘要
与轮次导轨取的仍是用户提问，不会显示成一条空回复。路由级用例沿用 WHTEST-994 的原始 ASGI 驱动：
SSE 事件阻塞在 send 时对 StreamingResponse 生成器执行 aclose()，模拟浏览器刷新 / 停止导致的断连。
"""

from __future__ import annotations

import asyncio
import copy
import json
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_services.chat import CoreChatService

STUB_MODEL_CONFIG = {
    "provider": "OpenAI",
    "baseUrl": "https://api.example.com/v1",
    "apiKey": "test-key",
    "modelId": "stub-model",
    "name": "Stub 模型",
}
QUESTION = "帮我分析这段逻辑"
THINKING_ONLY = "用户想让我分析一段逻辑，先理清输入。"
PARTIAL_TEXT = "已经完成一半的分析。"
SESSION_ID = "native-1226"
ROUTE_MODEL_ID = "m-1226"


@pytest.fixture(autouse=True)
def _isolated_storage(tmp_path: Path) -> Iterator[None]:
    """聊天服务的落盘一律进临时目录，不在工作目录留下 data/ 残留。"""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
        yield


def _event(kind: str, **data: Any) -> RuntimeEvent:
    return RuntimeEvent(type=kind, session_id=SESSION_ID, at="now", data=data)


class _ScriptedSession:
    """回放剧本里的事件；给了挂起闸门就停在剧本之后——那一点就是「模型还在生成」。

    生成器是惰性的：消费方停在某个事件上时回合不会自己往下跑，服务层用例因此不需要闸门，
    等到目标事件后直接 aclose()；路由级用例由事件循环驱动整条流，要靠闸门把回合留在生成中。
    """

    def __init__(
        self,
        events: list[RuntimeEvent],
        hang: asyncio.Event | None = None,
        tail: list[RuntimeEvent] | None = None,
    ) -> None:
        self._events = list(events)
        self.hang = hang
        self._tail = list(tail or [])

    @property
    def native_session_id(self) -> str:
        return SESSION_ID

    async def run_turn(self, _turn: TurnInput) -> AsyncIterator[RuntimeEvent]:
        for evt in self._events:
            yield evt
        if self.hang is not None:
            # 客户端此刻停止 / 刷新断连：后续内容永远不会被消费。
            await self.hang.wait()
        for evt in self._tail:
            yield evt

    async def close(self) -> None:
        return None


class _RecordingRunner:
    """按调用顺序发放会话，并记下每次建会话时交给模型的历史快照。"""

    def __init__(self, *sessions: _ScriptedSession) -> None:
        self._sessions = list(sessions)
        self.histories: list[list[dict[str, Any]]] = []

    async def create_session(self, spec: CreateSessionInput) -> _ScriptedSession:
        self.histories.append(copy.deepcopy(spec.metadata.get("history")))
        return self._sessions[min(len(self.histories) - 1, len(self._sessions) - 1)]

    async def close_all(self) -> None:
        return None


async def _stop_turn(
    chat: CoreChatService,
    runner: _RecordingRunner,
    *,
    title: str,
    until: Callable[[dict[str, Any]], bool] | None = None,
) -> str:
    """发一轮、消费到指定事件后关闭生成器（等价于客户端停止 / 断连），返回会话 id。

    默认在 start 事件后就停：此时模型会话还没建、任何输出都没到，正是「首轮输出前点停止」。
    """
    sid = chat.create_session({"title": title})["id"]
    stream = chat.stream_message(
        sid, {"content": QUESTION, "modelConfig": STUB_MODEL_CONFIG}, runner=runner
    )
    should_stop = until or (lambda event: event["type"] == "start")
    async for event in stream:
        if should_stop(event):
            break
    await stream.aclose()
    return sid


def _stopped_reply(chat: CoreChatService, sid: str) -> dict[str, Any]:
    messages = chat.get_session(sid)["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"], f"roles={[m['role'] for m in messages]}"
    assert messages[0]["content"] == QUESTION
    return messages[-1]


# ----------------------------------------------------------------------
# 1. 服务层：一字未出的停止回合也落「已停止」助手消息
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_stop_before_first_output_persists_empty_stopped_reply() -> None:
    """原缺陷：一字未出的停止回合不落助手消息，刷新后只剩提问。"""
    chat = CoreChatService()
    sid = await _stop_turn(chat, _RecordingRunner(_ScriptedSession([])), title="首轮输出前停止")

    reply = _stopped_reply(chat, sid)
    assert reply["content"] == ""
    assert reply["status"] == "stopped"
    assert reply["tag"] == "已停止"
    # 用户主动停止不是自动停止：不带原因；没有任何模型输出，不算真实调用、不计 token。
    assert "stopReason" not in reply
    assert "stopDetail" not in reply
    assert reply["realLlm"] is False
    assert reply["tokens"] == 0


@pytest.mark.asyncio
async def test_stop_with_only_thinking_keeps_thinking_and_marks_stopped() -> None:
    """WHTEST-994 截图二：只有思考过程、没有正文的回复被打断——同样按已停止落库。"""
    chat = CoreChatService()
    runner = _RecordingRunner(
        _ScriptedSession([_event("thinking.delta", delta=THINKING_ONLY, text=THINKING_ONLY)])
    )
    sid = await _stop_turn(
        chat,
        runner,
        title="仅思考时刷新",
        until=lambda event: event["type"] == "delta" and bool(event.get("thinking")),
    )

    reply = _stopped_reply(chat, sid)
    assert reply["thinking"] == THINKING_ONLY
    assert reply["content"] == ""
    assert reply["status"] == "stopped"
    assert reply["tag"] == "已停止"


# ----------------------------------------------------------------------
# 2. 空的已停止回复的边界：不进模型历史、不显示成一条空回复
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_stopped_empty_reply_is_not_sent_to_model_history() -> None:
    """下一轮发给模型的上下文跳过空的已停止回复，只剩用户提问。"""
    chat = CoreChatService()
    completed = [
        _event("text.delta", delta=PARTIAL_TEXT, text=PARTIAL_TEXT),
        _event("turn.finished", status="completed", finishedReason="completed"),
    ]
    runner = _RecordingRunner(_ScriptedSession([]), _ScriptedSession(completed))
    sid = await _stop_turn(chat, runner, title="空停止不进历史")
    _stopped_reply(chat, sid)

    await chat.send_message(sid, {"content": "继续", "modelConfig": STUB_MODEL_CONFIG}, runner=runner)

    # 历史在回合收尾时会被清空，建会话那一刻的快照才是真正交给模型的内容：
    # 空的已停止回复被跳过，上一轮只剩用户提问。
    assert runner.histories[-1] == [{"role": "user", "sender": "我", "content": QUESTION}]


@pytest.mark.asyncio
async def test_stopped_empty_reply_is_not_shown_as_an_empty_reply_in_previews() -> None:
    """会话列表摘要与轮次导轨仍显示用户提问，不会出现一条空回复。"""
    chat = CoreChatService()
    sid = await _stop_turn(chat, _RecordingRunner(_ScriptedSession([])), title="空回复预览")
    reply = _stopped_reply(chat, sid)

    listed = next(item for item in chat.list_sessions(summary_only=True)["items"] if item["id"] == sid)
    assert listed["latestTurnTitle"] == QUESTION
    assert listed["totalMessages"] == 2

    detail = chat.get_session(sid)
    assert detail["latestTurnTitle"] == QUESTION
    turn = detail["turnIndex"][-1]
    assert turn["title"] == QUESTION
    assert turn["replyId"] == reply["id"]
    assert turn["preview"] == ""


# ----------------------------------------------------------------------
# 3. 路由级：真实 SSE 路由在客户端断连后同样落「已停止」
# ----------------------------------------------------------------------
def _login(client: TestClient) -> None:
    resp = client.post(
        "/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"}
    )
    assert resp.status_code == 200, resp.text


def _disconnect_stream(
    admin: TestClient,
    app: Any,
    captured: list[Any],
    sid: str,
    hang: asyncio.Event,
    *,
    wait_event: str,
) -> None:
    """原始 ASGI 驱动真实流式路由：等到指定类型的 SSE 事件发出后关闭响应生成器（模拟断连）。

    只断开这一条订阅：回合在服务端继续（WHTEST-994），模型停在 hang 上等调用方放行。
    """
    body_bytes = json.dumps({"content": QUESTION, "model": ROUTE_MODEL_ID}).encode("utf-8")
    path = f"/api/v1/chat/sessions/{sid}/messages/stream"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"accept", b"text/event-stream"),
            (
                b"cookie",
                "; ".join(f"{k}={v}" for k, v in dict(admin.cookies).items()).encode("utf-8"),
            ),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
        "state": {},
    }
    sent_messages: list[dict[str, Any]] = []
    request_sent = False
    gate = asyncio.Event()
    gate_reached = threading.Event()
    release_receive = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        await release_receive.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent_messages.append(message)
        if message.get("type") == "http.response.body":
            body = message.get("body") or b""
            if f'"type": "{wait_event}"'.encode() in body:
                gate_reached.set()
                await gate.wait()

    assert admin.portal is not None
    app_task = admin.portal.start_task_soon(app, scope, receive, send)
    try:
        assert gate_reached.wait(10), f"断连前应已收到 {wait_event} SSE 事件"
        assert captured, "SSE 响应未被创建"
        # 模拟刷新 / 停止断连：Starlette 会关闭 SSE 生成器。
        admin.portal.call(captured[0].body_iterator.aclose)
        admin.portal.call(gate.set)
        app_task.result(timeout=10)
    finally:
        admin.portal.call(gate.set)
        admin.portal.call(release_receive.set)
        # 模型闸门（hang）由调用方掌握：断连之后回合仍在生成，何时放行由用例自己决定。


def _wait_for_stopped_reply(admin: TestClient, rt: Any, sid: str) -> dict[str, Any]:
    """生成器关闭后由事件循环完成收尾落库：等到会话里出现助手消息为止（有上限，不空等固定时长）。"""
    deadline = threading.Event()

    async def wait_reply() -> dict[str, Any] | None:
        for _ in range(250):
            messages = rt.core.chat.get_session(sid)["messages"]
            if len(messages) >= 2 and messages[-1].get("role") == "assistant":
                return messages[-1]
            await asyncio.sleep(0.02)
        deadline.set()
        return None

    reply = admin.portal.call(wait_reply) if admin.portal else None
    assert not deadline.is_set(), "断连后 5 秒内仍未落「已停止」助手消息"
    return reply or {}


def _completed_tail(text: str = PARTIAL_TEXT) -> list[RuntimeEvent]:
    """模型在「刷新」之后继续产出的内容：正文 + 正常结束。"""
    return [
        _event("text.delta", delta=text, text=text),
        _event("turn.finished", status="completed", finishedReason="completed"),
    ]


def _route_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: list[RuntimeEvent], hang: asyncio.Event):
    """真实路由 + 桩模型：回放 script 后停在闸门上（模型仍在生成），放行后继续吐正文并正常结束。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    monkeypatch.setattr(
        app.state.runtime,
        "agent_runner",
        _RecordingRunner(_ScriptedSession(script, hang=hang, tail=_completed_tail())),
    )
    captured: list[Any] = []
    from wharttest_server import chat_routes

    real_response = chat_routes.StreamingResponse

    class _CapturingStreamingResponse(real_response):  # type: ignore[misc,valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            captured.append(self)

    monkeypatch.setattr(chat_routes, "StreamingResponse", _CapturingStreamingResponse)
    return app, captured


def _stub_model(admin: TestClient, title: str) -> str:
    model_resp = admin.post(
        "/api/v1/ai/models",
        json={
            "id": ROUTE_MODEL_ID,
            "name": "Stub 1226",
            "provider": "OpenAI",
            "vendor": "openai-completions",
            "modelId": "stub-model",
            "modelType": "chat",
            "baseUrl": "https://api.example.test/v1",
            "apiKey": "sk-test-1226",
            "enabled": True,
            "isDefault": True,
        },
    )
    assert model_resp.status_code in (200, 201), model_resp.text
    return admin.post("/api/v1/chat/sessions", json={"title": title}).json()["id"]


@pytest.mark.parametrize(
    ("script", "wait_event", "expected_thinking"),
    [
        pytest.param([], "start", None, id="no-output"),
        pytest.param(
            [_event("thinking.delta", delta=THINKING_ONLY, text=THINKING_ONLY)],
            "delta",
            THINKING_ONLY,
            id="thinking-only",
        ),
    ],
)
def test_disconnect_before_output_generation_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: list[RuntimeEvent],
    wait_event: str,
    expected_thinking: str | None,
) -> None:
    """真实路由：刷新 / 断连发生在首个正文之前（一字未出 / 只有思考），回合照常在服务端继续（WHTEST-994）。

    修复前这一刻断连等于停止：会话里只留下空的「已停止」回复，刷新回来「未输出内容」。
    """
    model_hang = asyncio.Event()
    app, captured = _route_app(tmp_path, monkeypatch, script, model_hang)
    rt = app.state.runtime
    with TestClient(app) as admin:
        _login(admin)
        sid = _stub_model(admin, "首轮输出前刷新")

        _disconnect_stream(admin, app, captured, sid, model_hang, wait_event=wait_event)

        # 断连后回合仍在进行：没有落任何助手消息，详情标出生成中。
        detail = admin.get(f"/api/v1/chat/sessions/{sid}").json()
        assert [m["role"] for m in detail["messages"]] == ["user"]
        assert detail["turnInProgress"] is True

        # 模型继续生成直到结束：会话里是完整回复，不是「已停止」。
        assert admin.portal is not None
        admin.portal.call(model_hang.set)
        reply = _wait_for_stopped_reply(admin, rt, sid)
        assert reply["content"] == PARTIAL_TEXT
        assert reply.get("thinking") == expected_thinking
        assert reply.get("status") != "stopped"
        assert "stopReason" not in reply
        assert not admin.get(f"/api/v1/chat/sessions/{sid}").json().get("turnInProgress")


@pytest.mark.parametrize(
    ("script", "wait_event", "expected_thinking"),
    [
        pytest.param([], "start", None, id="no-output"),
        pytest.param(
            [_event("thinking.delta", delta=THINKING_ONLY, text=THINKING_ONLY)],
            "delta",
            THINKING_ONLY,
            id="thinking-only",
        ),
    ],
)
def test_stop_before_output_keeps_stopped_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: list[RuntimeEvent],
    wait_event: str,
    expected_thinking: str | None,
) -> None:
    """真实路由：首个正文之前（一字未出 / 只有思考）被用户停止，会话里必须留下已停止的回复（WHTEST-1226）。

    生成不再跟随连接后，停止走显式的 POST /sessions/{id}/stop：页面刷新断连后再点停止是同一条路径。
    """
    model_hang = asyncio.Event()
    app, captured = _route_app(tmp_path, monkeypatch, script, model_hang)
    with TestClient(app) as admin:
        _login(admin)
        sid = _stub_model(admin, "首轮输出前停止")

        _disconnect_stream(admin, app, captured, sid, model_hang, wait_event=wait_event)

        stopped = admin.post(f"/api/v1/chat/sessions/{sid}/stop")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json() == {"stopped": True}

        detail = admin.get(f"/api/v1/chat/sessions/{sid}").json()
        roles = [m["role"] for m in detail["messages"]]
        assert roles == ["user", "assistant"], f"roles={roles}"
        reply = detail["messages"][-1]
        assert reply["status"] == "stopped"
        assert reply["tag"] == "已停止"
        assert reply["content"] == ""
        assert reply.get("thinking") == expected_thinking
        assert "stopReason" not in reply

        # 已停止的回合不会再往下生成：放行闸门也不会冒出后续正文。
        assert admin.portal is not None
        admin.portal.call(model_hang.set)
        after = admin.get(f"/api/v1/chat/sessions/{sid}").json()["messages"][-1]
        assert after["content"] == ""
        assert after["status"] == "stopped"
