"""t-773 后端回归：新建会话 / 刷新列表不得中断另一个会话正在进行的流式回合。

现象：对话页点「新建对话」时，另一个正在流式回复的会话有几率停止输出。
用例以原始 ASGI 方式驱动真实流式路由（与 WHTEST-994 同机制，客户端全程不断连），
期间对另一个会话反复 create_session + 列表 / 详情 / 已读刷新，断言：

- 流式回合收到全部增量并以 done 收尾（没有提前结束、没有按「已停止」收敛）；
- 该回合完整落进会话（正文 = 全部增量，status 不是 stopped）。

两条变体：假 runner（只验证服务 / 路由层）与真实 AgentScope 运行时
（回合预算 asyncio.timeout 与模型 HTTP 流都在环上）。
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import httpx
import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_ai import DefaultAgentScopeRunner
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput

PARTS = [f"第{i}段。" for i in range(1, 13)]
FULL_CONTENT = "".join(PARTS)
MODEL_ID = "m-t773"


class _SlowTurnSession:
    """逐 token 慢速产出：每段之间让出事件循环，给并发请求留出真实的交错窗口。"""

    native_session_id = "native-t773"

    def __init__(self, interval: float = 0.01) -> None:
        self._interval = interval
        self.closed = False

    async def run_turn(self, _ti: TurnInput):
        for part in PARTS:
            yield RuntimeEvent(
                type="text.delta", session_id=self.native_session_id, at="now", data={"delta": part}
            )
            await asyncio.sleep(self._interval)
        yield RuntimeEvent(
            type="usage",
            session_id=self.native_session_id,
            at="now",
            data={"inputTokens": 12, "outputTokens": 34, "totalTokens": 46},
        )
        yield RuntimeEvent(
            type="turn.finished",
            session_id=self.native_session_id,
            at="now",
            data={"status": "completed", "finishedReason": "stop"},
        )

    async def close(self) -> None:
        self.closed = True


class _FakeRunner:
    def __init__(self, interval: float = 0.01) -> None:
        self._interval = interval
        self.sessions: list[_SlowTurnSession] = []

    async def create_session(self, _inp: CreateSessionInput) -> _SlowTurnSession:
        sess = _SlowTurnSession(self._interval)
        self.sessions.append(sess)
        return sess

    async def close_all(self) -> None:
        return None


def _sse_chunk(content: str) -> bytes:
    payload = {
        "id": "cmp-t773",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "stub-model",
        "choices": [
            {"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}
        ],
    }
    return ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")


def _install_fake_runner(app: Any) -> None:
    app.state.runtime.agent_runner = _FakeRunner()


def _install_real_runtime(app: Any) -> None:
    """真实 DefaultAgentScopeRunner + 模型 HTTP 桩：经过 asyncio.timeout 回合预算与真实事件流。"""

    async def _handler(_request: httpx.Request) -> httpx.Response:
        async def _body() -> Any:
            for part in PARTS:
                yield _sse_chunk(part)
                await asyncio.sleep(0.01)
            yield b"data: [DONE]\n\n"

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_body())

    app.state.runtime.agent_runner = DefaultAgentScopeRunner(
        ai_gateway=app.state.runtime.core.ai_gateway,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
        current_user_resolver=lambda: "u-admin",
    )


def _login(client: TestClient) -> None:
    resp = client.post(
        "/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"}
    )
    assert resp.status_code == 200, resp.text


class _RawStream:
    """一条不断连的流式请求：在事件循环上以任务运行，测试线程同步发起并发请求。"""

    def __init__(self, client: TestClient, app: Any, session_id: str, body: dict[str, Any]) -> None:
        portal = client.portal
        assert portal is not None
        self.portal = portal
        path = f"/api/v1/chat/sessions/{session_id}/messages/stream"
        body_bytes = json.dumps(body).encode("utf-8")
        cookie = "; ".join(f"{k}={v}" for k, v in dict(client.cookies).items())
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
                (b"cookie", cookie.encode("utf-8")),
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "state": {},
        }
        self.raw_events: list[dict[str, Any]] = []
        self.first_delta = threading.Event()
        self.status: int | None = None
        self._request_sent = False
        self._release_receive = asyncio.Event()
        self._sse_buffer = b""

        async def receive() -> dict[str, Any]:
            if not self._request_sent:
                self._request_sent = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            # 客户端全程不断连：除非测试收尾显式放行。
            await self._release_receive.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                self.status = int(message["status"])
            elif message.get("type") == "http.response.body":
                self._on_body(message.get("body") or b"")

        self.task: Future[Any] = portal.start_task_soon(app, scope, receive, send)

    def _on_body(self, chunk: bytes) -> None:
        self._sse_buffer += chunk
        while b"\n\n" in self._sse_buffer:
            block, self._sse_buffer = self._sse_buffer.split(b"\n\n", 1)
            for line in block.split(b"\n"):
                if not line.startswith(b"data:"):
                    continue
                raw = line[5:].strip()
                if not raw or raw == b"[DONE]":
                    continue
                evt = json.loads(raw)
                self.raw_events.append(evt)
                if evt.get("type") == "delta":
                    self.first_delta.set()

    def events(self, kind: str) -> list[dict[str, Any]]:
        return [evt for evt in self.raw_events if evt.get("type") == kind]

    def finish(self, timeout: float = 30.0) -> list[dict[str, Any]]:
        self.task.result(timeout=timeout)
        return self.raw_events

    def release(self) -> None:
        self.portal.call(self._release_receive.set)


def _run_scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    install_runtime: Callable[[Any], None],
) -> None:
    """会话 A 流式输出期间，对会话 B 反复新建 + 列表 / 详情 / 已读刷新；断言 A 的回合完整。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    install_runtime(app)
    app.state.runtime.core.ai_gateway.save_model(
        {
            "id": MODEL_ID,
            "name": "Stub t773",
            "provider": "OpenAI",
            "modelId": "stub-model",
            "baseUrl": "https://api.example.test/v1",
            "apiKey": "sk-test-t773",
            "enabled": True,
            "isDefault": True,
        }
    )

    with TestClient(app) as client:
        _login(client)
        sid_a = client.post("/api/v1/chat/sessions", json={"title": "流式中的会话"}).json()["id"]

        stream = _RawStream(client, app, sid_a, {"content": "写一首长诗", "model": MODEL_ID})
        try:
            assert stream.first_delta.wait(10), "流式回合应已开始输出增量"
            # 另一个会话：新建 + 列表 / 详情 / 已读刷新，重复多轮，覆盖流式回合的整个生命周期。
            for _ in range(4):
                created = client.post("/api/v1/chat/sessions", json={"title": "新对话"})
                assert created.status_code == 200, created.text
                sid_b = created.json()["id"]
                listing = client.get(
                    "/api/v1/chat/sessions",
                    params={"ensureMain": "true", "summaryOnly": "true", "tzOffsetMinutes": "480"},
                )
                assert listing.status_code == 200, listing.text
                detail = client.get(
                    f"/api/v1/chat/sessions/{sid_b}",
                    params={"tzOffsetMinutes": "480", "limit": "40"},
                )
                assert detail.status_code == 200, detail.text
                marked = client.post(f"/api/v1/chat/sessions/{sid_b}/read")
                assert marked.status_code == 200, marked.text
            events = stream.finish(30)
        finally:
            stream.release()

        assert stream.status == 200, f"status={stream.status}"
        deltas = stream.events("delta")
        assert "".join(evt.get("content") or "" for evt in deltas) == FULL_CONTENT
        assert events[-1]["type"] == "done", f"最后一个事件应为 done：{events[-1]['type']}"

        detail = client.get(
            f"/api/v1/chat/sessions/{sid_a}", params={"tzOffsetMinutes": "480"}
        ).json()
        reply = detail["messages"][-1]
        assert reply["role"] == "assistant"
        assert reply["content"] == FULL_CONTENT
        assert reply.get("status") != "stopped", f"回合被按停止收敛：{reply}"


def test_creating_sessions_does_not_interrupt_stream_fake_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """服务 / 路由层：假 runner 逐 token 产出，排除运行时因素。"""
    _run_scenario(tmp_path, monkeypatch, install_runtime=_install_fake_runner)


def test_creating_sessions_does_not_interrupt_stream_real_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 AgentScope 运行时：回合预算 asyncio.timeout 与模型 HTTP 流都在环上。"""
    _run_scenario(tmp_path, monkeypatch, install_runtime=_install_real_runtime)
