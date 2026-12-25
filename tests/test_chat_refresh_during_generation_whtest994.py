"""WHTEST-994 后端回归：生成过程中刷新页面（客户端断连），本轮生成必须在服务端继续。

复测口径（孙洪针 12-10）：「刷新后生成停了，不能停，要继续生成」「要改为刷新后不影响内容输出」。
修复前的真实路径：SSE 响应生成器就是回合唯一的驱动者，浏览器一断开 Starlette 就关掉它，
回合在 yield 点被打断、已生成部分落成「已停止」——刷新回来只能看到半截回复，后续内容永远不会再来。

修复后的契约（docs/CONTRACTS-v1.md C9）：
- 回合由服务端后台任务驱动，HTTP 响应只是一个订阅者；客户端断开只摘掉订阅，生成不停；
- 每个事件带递增 seq；GET /sessions/{id}/stream?from_seq=N 先回放已发生的事件再跟随实时事件，
  直到终态（done / stopped）——刷新后的页面据此接回同一条流，不丢、不重、不乱序；
- 回合已结束后续订阅只回 idle：完整回复已在会话详情里；
- 停止改为显式 POST /sessions/{id}/stop：服务端取消后台回合并落「已停止」，订阅者收到 stopped 终态；
- 会话详情 / 列表在回合进行中带 turnInProgress，刷新后的页面据此决定是否续订阅。

以原始 ASGI 方式驱动真实路由（与 WHTEST-805 / 1226 同机制）：对 StreamingResponse 的生成器执行
aclose() 并回 http.disconnect，模拟浏览器刷新导致的断连。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput

STUB_MODEL = {
    "id": "m-994",
    "name": "Stub 994",
    "provider": "OpenAI",
    "vendor": "openai-completions",
    "modelId": "stub-model",
    "modelType": "chat",
    "baseUrl": "https://api.example.test/v1",
    "apiKey": "sk-test-994",
    "enabled": True,
    "isDefault": True,
}
NATIVE_ID = "native-994"
PART_1 = "第一段内容。"
PART_2 = "第二段内容。"
PART_3 = "第三段内容。"


def _event(kind: str, **data: Any) -> RuntimeEvent:
    return RuntimeEvent(type=kind, session_id=NATIVE_ID, at="now", data=data)


class _GatedSession:
    """先吐前半段事件，然后停在闸门上（模型仍在生成）；放行后继续吐后半段。"""

    native_session_id = NATIVE_ID

    def __init__(self, head: list[RuntimeEvent], tail: list[RuntimeEvent], gate: asyncio.Event) -> None:
        self._head = list(head)
        self._tail = list(tail)
        self._gate = gate
        self.closed = False

    async def run_turn(self, _turn: TurnInput):  # type: ignore[override]
        for evt in self._head:
            yield evt
        await self._gate.wait()
        for evt in self._tail:
            yield evt

    async def close(self) -> None:
        self.closed = True


class _Runner:
    def __init__(self, session: _GatedSession) -> None:
        self._session = session

    async def create_session(self, _spec: CreateSessionInput) -> _GatedSession:
        return self._session

    async def close_all(self) -> None:
        return None


def _login(client: TestClient) -> None:
    resp = client.post(
        "/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"}
    )
    assert resp.status_code == 200, resp.text


def _parse_sse_events(chunks: list[bytes]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in b"".join(chunks).decode("utf-8").split("\n\n"):
        block = block.strip()
        if not block or block.startswith(":"):
            continue
        for line in block.splitlines():
            if line.startswith("data: "):
                text = line[6:].strip()
                if text and text != "[DONE]":
                    events.append(json.loads(text))
    return events


class _StreamCall:
    """一条真实 SSE 请求（原始 ASGI 驱动）：可随时读取已收到的事件、模拟刷新断连、等待结束。"""

    def __init__(
        self,
        admin: TestClient,
        app: Any,
        captured: list[Any],
        *,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        hold_after: Callable[[list[dict[str, Any]]], bool] | None = None,
    ) -> None:
        assert admin.portal is not None
        self._admin = admin
        self._captured = captured
        self.index = len(captured)
        body_bytes = json.dumps(body).encode("utf-8") if body is not None else b""
        path_only, _, query = path.partition("?")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path_only,
            "raw_path": path_only.encode(),
            "root_path": "",
            "query_string": query.encode(),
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
        self.sent: list[dict[str, Any]] = []
        request_sent = False
        release_receive = asyncio.Event()
        # 与 WHTEST-805 / 1226 同一手法：响应停在第 N 个事件之后的 send 上（生成器停在 yield 点），
        # 这时对它 aclose() 才等价于「浏览器刷新时 Starlette 关闭 SSE 生成器」。
        self.hold_reached = threading.Event()
        self._hold_release = asyncio.Event()
        self._hold_after = hold_after

        async def receive() -> dict[str, Any]:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            await release_receive.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            self.sent.append(message)
            if message.get("type") != "http.response.body":
                return
            self.sent_chunks.append(bytes(message.get("body") or b""))
            if self._hold_after is not None and self._hold_after(_parse_sse_events(self.sent_chunks)):
                self.hold_reached.set()
                await self._hold_release.wait()

        self.sent_chunks: list[bytes] = []
        self._release_receive = release_receive
        self.task = admin.portal.start_task_soon(app, scope, receive, send)

    def events(self) -> list[dict[str, Any]]:
        return _parse_sse_events(self.sent_chunks)

    def wait_for(self, what: str, predicate: Any, timeout: float = 10.0) -> list[dict[str, Any]]:
        """按真实状态轮询（不空等固定时长）：满足条件立即返回，超上限才判失败。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            events = self.events()
            if predicate(events):
                return events
            time.sleep(0.02)
        status = next((m.get("status") for m in self.sent if m.get("type") == "http.response.start"), None)
        raise AssertionError(
            f"{what}：{timeout}s 内未满足（HTTP {status}），已收到 {_types(self.events())}"
        )

    def disconnect(self) -> None:
        """模拟浏览器刷新：Starlette 关闭 SSE 响应生成器，随后连接断开。"""
        assert self._admin.portal is not None
        if self._hold_after is not None:
            assert self.hold_reached.wait(10), "响应没有停在预期的事件上，无法在 yield 点断连"
        self._admin.portal.call(self._captured[self.index].body_iterator.aclose)
        self._admin.portal.call(self._hold_release.set)
        self._admin.portal.call(self._release_receive.set)

    def finish(self, timeout: float = 10.0) -> None:
        # 只等响应自然结束：不回 http.disconnect，否则可能在首帧发出之前就把响应掐掉。
        assert self._admin.portal is not None
        self._admin.portal.call(self._hold_release.set)
        self.task.result(timeout=timeout)


def _types(events: list[dict[str, Any]]) -> list[str]:
    return [str(evt.get("type")) for evt in events]


def _contents(events: list[dict[str, Any]]) -> list[str]:
    return [str(evt.get("content") or "") for evt in events if evt.get("type") == "delta"]


@pytest.fixture()
def chat_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    captured: list[Any] = []
    from wharttest_server import chat_routes

    real_response = chat_routes.StreamingResponse

    class _CapturingStreamingResponse(real_response):  # type: ignore[misc,valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            captured.append(self)

    monkeypatch.setattr(chat_routes, "StreamingResponse", _CapturingStreamingResponse)
    app.state.captured_streams = captured
    return app


def _start_hanging_turn(
    admin: TestClient,
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tail: list[RuntimeEvent] | None = None,
) -> tuple[str, _StreamCall, asyncio.Event]:
    """登录、建桩模型，发起一轮停在「前两段已出、后续未出」的流式对话。"""
    rt = app.state.runtime
    gate = asyncio.Event()
    runner = _Runner(_GatedSession([_event("text.delta", delta=PART_1), _event("text.delta", delta=PART_2)], tail or [_event("text.delta", delta=PART_3), _event("turn.finished", status="completed", finishedReason="completed")], gate))
    monkeypatch.setattr(rt, "agent_runner", runner)
    model_resp = admin.post("/api/v1/ai/models", json=STUB_MODEL)
    assert model_resp.status_code in (200, 201), model_resp.text
    sid = admin.post("/api/v1/chat/sessions", json={"title": "刷新复现"}).json()["id"]
    call = _StreamCall(
        admin,
        app,
        app.state.captured_streams,
        method="POST",
        path=f"/api/v1/chat/sessions/{sid}/messages/stream",
        body={"content": "你好", "model": STUB_MODEL["id"]},
        hold_after=lambda ev: sum(1 for e in ev if e.get("type") == "delta") >= 2,
    )
    call.wait_for("断连前应已收到 start 与两段增量", lambda ev: _types(ev).count("delta") >= 2)
    return sid, call, gate


def _detail(admin: TestClient, sid: str) -> dict[str, Any]:
    return admin.get(f"/api/v1/chat/sessions/{sid}").json()


def test_refresh_during_generation_keeps_generating_and_resume_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chat_app: Any
) -> None:
    """修复前可复现：刷新断连后回复停在半截（甚至一个字没有）；修复后续订阅接回同一条流直到完整结束。"""
    with TestClient(chat_app) as admin:
        _login(admin)
        sid, send_call, gate = _start_hanging_turn(admin, chat_app, monkeypatch)
        assert _contents(send_call.events()) == [PART_1, PART_2]

        # 浏览器刷新：断开原始流式请求。
        send_call.disconnect()
        send_call.finish()

        # 断连后回合仍在服务端进行：回复尚未落盘，详情 / 列表都标出「生成中」。
        detail = _detail(admin, sid)
        assert [m["role"] for m in detail["messages"]] == ["user"], "回合未结束前不落半截回复"
        assert detail["turnInProgress"] is True
        listed = next(item for item in admin.get("/api/v1/chat/sessions").json()["items"] if item["id"] == sid)
        assert listed["turnInProgress"] is True

        # 刷新后的页面续订阅：先回放已发生的事件（start + 两段增量），顺序与 seq 都要正确。
        resume = _StreamCall(
            admin, chat_app, chat_app.state.captured_streams, method="GET",
            path=f"/api/v1/chat/sessions/{sid}/stream?from_seq=0",
            hold_after=lambda ev: sum(1 for e in ev if e.get("type") == "delta") >= 2,
        )
        assert resume.hold_reached.wait(10), "续订阅没有停在回放结束的点"
        replayed = resume.wait_for("续订阅应先回放 start 与两段增量", lambda ev: _types(ev).count("delta") >= 2)
        assert _types(replayed) == ["start", "delta", "delta"]
        assert _contents(replayed) == [PART_1, PART_2]
        assert [evt["seq"] for evt in replayed] == [1, 2, 3]

        # 模型继续生成：续订阅实时收到后续输出，直到 done。
        assert admin.portal is not None
        admin.portal.call(gate.set)
        resume.finish()
        events = resume.events()
        assert _types(events) == ["start", "delta", "delta", "delta", "done"]
        assert _contents(events) == [PART_1, PART_2, PART_3]
        seqs = [evt["seq"] for evt in events]
        assert seqs == [1, 2, 3, 4, 5]
        done = events[-1]
        assert done["assistantMessage"]["content"] == PART_1 + PART_2 + PART_3

        detail = _detail(admin, sid)
        reply = detail["messages"][-1]
        assert reply["role"] == "assistant"
        assert reply["content"] == PART_1 + PART_2 + PART_3
        assert reply.get("status") != "stopped"
        assert not detail.get("turnInProgress")
        resume.disconnect()

        # 刷新恰好落在回合结束的瞬间：页面拿到的快照仍是「生成中」，这时续订阅要能回放整条事件流
        # 直到 done，不会卡在半截（宽限期内保留事件日志）。
        late = _StreamCall(
            admin, chat_app, chat_app.state.captured_streams, method="GET",
            path=f"/api/v1/chat/sessions/{sid}/stream",
        )
        late.finish()
        assert _types(late.events()) == ["start", "delta", "delta", "delta", "done"]
        late.disconnect()

        # 没有回合的会话：续订阅只回 idle，页面照常展示详情里的消息。
        other = admin.post("/api/v1/chat/sessions", json={"title": "另一会话"}).json()["id"]
        idle = _StreamCall(
            admin, chat_app, chat_app.state.captured_streams, method="GET",
            path=f"/api/v1/chat/sessions/{other}/stream",
        )
        idle.finish()
        assert _types(idle.events()) == ["idle"]
        idle.disconnect()


def test_resume_from_seq_skips_events_already_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chat_app: Any
) -> None:
    """页面还在、连接被截断后重连：带上已应用到的 seq，只补其后的事件，不重复已渲染的输出。"""
    with TestClient(chat_app) as admin:
        _login(admin)
        sid, send_call, gate = _start_hanging_turn(admin, chat_app, monkeypatch)
        send_call.disconnect()
        send_call.finish()

        resume = _StreamCall(
            admin, chat_app, chat_app.state.captured_streams, method="GET",
            path=f"/api/v1/chat/sessions/{sid}/stream?from_seq=3",
        )
        assert admin.portal is not None
        admin.portal.call(gate.set)
        resume.finish()
        assert _types(resume.events()) == ["delta", "done"]
        assert _contents(resume.events()) == [PART_3]
        assert [evt["seq"] for evt in resume.events()] == [4, 5]
        resume.disconnect()


def test_stop_endpoint_stops_background_turn_and_persists_stopped_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chat_app: Any
) -> None:
    """停止不再靠断开连接：显式停止接口取消后台回合，落「已停止」并给订阅者 stopped 终态。"""
    with TestClient(chat_app) as admin:
        _login(admin)
        sid, send_call, gate = _start_hanging_turn(admin, chat_app, monkeypatch)
        send_call.disconnect()
        send_call.finish()

        # 刷新后的页面续订阅接上了这一轮，然后用户点「停止」。
        resume = _StreamCall(
            admin, chat_app, chat_app.state.captured_streams, method="GET",
            path=f"/api/v1/chat/sessions/{sid}/stream",
            hold_after=lambda ev: sum(1 for e in ev if e.get("type") == "delta") >= 2,
        )
        assert resume.hold_reached.wait(10), "续订阅没有停在回放结束的点"

        stopped = admin.post(f"/api/v1/chat/sessions/{sid}/stop")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json() == {"stopped": True}

        resume.finish()
        events = resume.events()
        assert _types(events) == ["start", "delta", "delta", "stopped"]
        detail = _detail(admin, sid)
        reply = detail["messages"][-1]
        assert reply["role"] == "assistant"
        assert reply["content"] == PART_1 + PART_2
        assert reply["status"] == "stopped"
        assert reply["tag"] == "已停止"
        assert "stopReason" not in reply
        assert detail["messageCount"] == 2
        resume.disconnect()

        # 已停止的回合不会再往下生成：放行闸门也不会冒出第三段。
        assert admin.portal is not None
        admin.portal.call(gate.set)
        assert _detail(admin, sid)["messages"][-1]["content"] == PART_1 + PART_2

        # 没有进行中的回合时停止是幂等的。
        again = admin.post(f"/api/v1/chat/sessions/{sid}/stop")
        assert again.status_code == 200
        assert again.json() == {"stopped": False}


def test_resume_and_stop_require_visible_session(chat_app: Any) -> None:
    """续订阅 / 停止与读会话同一可见性口径：看不到的会话一律 404，不泄露它是否在生成。"""
    with TestClient(chat_app) as admin:
        _login(admin)
        missing = "sess-not-exist"
        assert admin.get(f"/api/v1/chat/sessions/{missing}/stream").status_code == 404
        assert admin.post(f"/api/v1/chat/sessions/{missing}/stop").status_code == 404


def test_stop_when_runtime_absorbs_cancel_still_ends_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chat_app: Any
) -> None:
    """真实运行时会吸收取消、以 interrupted 收尾：显式停止后订阅者收到的是带「已停止」回复的 done 终态。"""
    with TestClient(chat_app) as admin:
        _login(admin)
        rt = chat_app.state.runtime

        class _AbsorbingSession(_GatedSession):
            async def run_turn(self, _turn: TurnInput):  # type: ignore[override]
                for evt in self._head:
                    yield evt
                try:
                    await self._gate.wait()
                except asyncio.CancelledError:
                    yield _event("turn.finished", status="interrupted", finishedReason="interrupted")

        monkeypatch.setattr(rt, "agent_runner", _Runner(_AbsorbingSession(
            [_event("text.delta", delta=PART_1), _event("text.delta", delta=PART_2)],
            [],
            asyncio.Event(),
        )))
        model_resp = admin.post("/api/v1/ai/models", json=STUB_MODEL)
        assert model_resp.status_code in (200, 201), model_resp.text
        sid = admin.post("/api/v1/chat/sessions", json={"title": "取消被吸收"}).json()["id"]
        call = _StreamCall(
            admin, chat_app, chat_app.state.captured_streams, method="POST",
            path=f"/api/v1/chat/sessions/{sid}/messages/stream",
            body={"content": "你好", "model": STUB_MODEL["id"]},
            hold_after=lambda ev: sum(1 for e in ev if e.get("type") == "delta") >= 2,
        )
        call.wait_for("断连前应已收到两段增量", lambda ev: _types(ev).count("delta") >= 2)
        call.disconnect()
        call.finish()

        resume = _StreamCall(
            admin, chat_app, chat_app.state.captured_streams, method="GET",
            path=f"/api/v1/chat/sessions/{sid}/stream",
        )
        assert admin.portal is not None
        admin.portal.call(resume._hold_release.set)
        stopped = admin.post(f"/api/v1/chat/sessions/{sid}/stop")
        assert stopped.json() == {"stopped": True}
        resume.finish()
        events = resume.events()
        assert _types(events) == ["start", "delta", "delta", "done"]
        assert events[-1]["assistantMessage"]["status"] == "stopped"
        assert events[-1]["assistantMessage"]["tag"] == "已停止"
        assert events[-1]["needsTitleSummary"] is False
        resume.disconnect()
        reply = _detail(admin, sid)["messages"][-1]
        assert reply["status"] == "stopped"
        assert "stopReason" not in reply
