"""WHTEST-805 插件 bridge/ai/complete SSE 流：客户端断连时必须收尾落盘并记账。

根因：Starlette 在客户端断连时以 GeneratorExit / CancelledError（BaseException）收尾
SSE 生成器，原代码只在 `except Exception` 与模型 error 事件里调 `finish_plugin_ai_turn`，
助手回复永远不会写回会话（会话只留提问、已消耗 token 不进统计）；`finally` 的
close()/persist_state_async() 还处在已取消的作用域里，可能被再次取消。
修复：新增 `except (asyncio.CancelledError, GeneratorExit)` 分支，同步把已生成的部分
回复按 status="stopped"（tag「已停止」）落盘并记账 token，`finally` 用
`anyio.CancelScope(shield=True)` 保护清理；与主对话 turns.py `_persist_stopped_reply` 对齐。

测试以原始 ASGI 方式驱动真实路由（登录 + 桥接令牌全套校验），并在第二个增量事件
阻塞在 send 时对生成器执行 `aclose()`——这正是客户端断连后 Starlette 关闭生成器的
机制，时序完全确定。
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_server import plugin_bridge_routes

PLUGIN_ID = "custom.bridge-ai-805"

_MANIFEST = """manifestVersion: 1
id: custom.bridge-ai-805
name: Bridge AI 805
version: 0.1.0
kind: ui
tier: T2
distribution: source
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  apiAllowlist:
    - host.ai.complete
  slots:
    - slot: dashboard.card
      id: custom.bridge-ai-805.card
      label: AI 805
      contract: dashboard.card@1
"""


class _FakeStreamingSession:
    """最小 agent 会话桩：推流两个增量后挂起，模拟模型仍在慢慢生成。"""

    def __init__(self, hang: asyncio.Event) -> None:
        self._hang = hang
        self.closed = False

    async def run_turn(self, _ti: Any):
        yield SimpleNamespace(type="text.delta", data={"delta": "维度结论第一段落。"})
        yield SimpleNamespace(
            type="usage", data={"inputTokens": 200, "outputTokens": 80, "totalTokens": 280}
        )
        yield SimpleNamespace(type="text.delta", data={"delta": "第二段落。"})
        # 客户端此刻断连：后续内容永远不会被消费，挂起直到测试收尾放行。
        await self._hang.wait()
        yield SimpleNamespace(type="text.delta", data={"delta": "永远到不了"})  # pragma: no cover

    async def close(self) -> None:
        self.closed = True


def _login(client: TestClient) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"})
    assert resp.status_code == 200, resp.text


def _install_and_get_bridge_token(client: TestClient, rt: Any) -> str:
    assert client.portal is not None
    draft = client.portal.call(
        lambda: rt.plugin_studio.write_draft_files_async(
            draft_id=None,
            files={"wharttest.plugin.yaml": _MANIFEST, "index.html": "<html><body>ok</body></html>"},
            delete_files=None,
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
    )
    install = client.post(f"/api/v1/plugin-studio/drafts/{draft['draftId']}/install", json={"enable": True})
    assert install.status_code == 200, install.text

    comp = client.get("/api/ui/composition")
    assert comp.status_code == 200, comp.text
    slot = next(s for s in comp.json()["slots"]["dashboard.card"] if s["id"] == f"{PLUGIN_ID}.card")
    data = slot.get("data") or {}
    token = data.get("bridgeToken") or (data.get("client") or {}).get("bridgeToken") or ""
    assert token
    return token


def _sse_event_types(sent_messages: list[dict[str, Any]]) -> list[str]:
    types: list[str] = []
    for message in sent_messages:
        if message.get("type") != "http.response.body":
            continue
        body = message.get("body") or b""
        if b'"type": "' in body:
            types.append(str(body.split(b'"type": "')[1].split(b'"')[0], encoding="utf-8"))
    return types


def test_whtest_805_sse_client_disconnect_midstream_persists_stopped_reply_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    created: list[_FakeStreamingSession] = []
    model_hang = asyncio.Event()

    async def _fake_create_session(_inp: Any) -> _FakeStreamingSession:
        sess = _FakeStreamingSession(model_hang)
        created.append(sess)
        return sess

    monkeypatch.setattr(rt.agent_runner, "create_session", _fake_create_session)
    monkeypatch.setattr(
        rt.core.ai_gateway,
        "resolve_chat_model",
        lambda *_a, **_kw: {"id": "m-805", "name": "qwen-max", "modelId": "qwen-max"},
    )

    usage_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        rt.core.ai_gateway,
        "record_ai_usage",
        lambda **kw: usage_calls.append(kw),
        raising=False,
    )

    # 捕获路由返回的 StreamingResponse，拿到 SSE 生成器本体以便模拟断连关闭。
    captured: list[Any] = []
    _real_streaming_response = plugin_bridge_routes.StreamingResponse

    class _CapturingStreamingResponse(_real_streaming_response):  # type: ignore[misc,valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            captured.append(self)

    monkeypatch.setattr(plugin_bridge_routes, "StreamingResponse", _CapturingStreamingResponse)

    with TestClient(app) as admin:
        _login(admin)
        token = _install_and_get_bridge_token(admin, rt)

        body_bytes = json.dumps(
            {
                "prompt": "review exception flows",
                "sessionTitle": "文档评审 · 异常流程与边界条件 · 登录规范",
                "userMessage": "请围绕维度「异常流程与边界条件」审查文档。",
                "stream": True,
            }
        ).encode("utf-8")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": f"/api/v1/plugins/{PLUGIN_ID}/bridge/ai/complete",
            "raw_path": f"/api/v1/plugins/{PLUGIN_ID}/bridge/ai/complete".encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"accept", b"text/event-stream"),
                (b"x-wharttest-t2-bridge", token.encode("utf-8")),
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
        # 第二个增量事件阻塞在 send 里 → 生成器停在它的 yield 上，此刻断连（aclose）。
        gate = asyncio.Event()
        gate_reached = threading.Event()
        release_receive = asyncio.Event()

        async def receive() -> dict[str, Any]:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            await release_receive.wait()  # 断连后不再有 receive 事件；收尾时放行以便应用退出
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            sent_messages.append(message)
            if message.get("type") == "http.response.body":
                body = message.get("body") or b""
                delta_count = sum(
                    1
                    for m in sent_messages
                    if m.get("type") == "http.response.body" and b'"type": "delta"' in (m.get("body") or b"")
                )
                if b'"type": "delta"' in body and delta_count >= 2:
                    gate_reached.set()
                    await gate.wait()

        assert admin.portal is not None
        app_task = admin.portal.start_task_soon(app, scope, receive, send)
        try:
            assert gate_reached.wait(10), "断连前应已收到两个增量 SSE 事件"
            assert captured, "SSE 响应未被创建"
            generator = captured[0].body_iterator

            # 客户端断连：Starlette 关闭 SSE 生成器（aclose 注入 GeneratorExit）。
            admin.portal.call(generator.aclose)
            # 放行被挂起的 send，让响应自然收尾。
            admin.portal.call(gate.set)
            app_task.result(timeout=10)

            # SSE 只应发出 start + 两个增量，绝无 done / error。
            assert _sse_event_types(sent_messages) == ["start", "delta", "delta"]

            # 缺陷复现点 1：断连收尾后 agent 会话必须被关闭（shield 保护的 finally）。
            assert len(created) == 1
            assert created[0].closed is True

            # 缺陷复现点 2：已消耗 token 必须记账。
            assert usage_calls == [
                {
                    "module": f"plugin:{PLUGIN_ID}",
                    "model_id": "m-805",
                    "model_name": "qwen-max",
                    "input_tokens": 200,
                    "output_tokens": 80,
                    "total_tokens": 280,
                }
            ]

            # 缺陷复现点 3：会话必须有助手回复（含已生成的部分内容），带「已停止」标记。
            start_body = next(
                m["body"] for m in sent_messages if b'"type": "start"' in (m.get("body") or b"")
            )
            chat_sid = str(json.loads(start_body.split(b"data: ", 1)[1].decode("utf-8"))["chatSessionId"])
            assert chat_sid

            persisted = admin.get(f"/api/v1/chat/sessions/{chat_sid}")
            assert persisted.status_code == 200, persisted.text
            sess_body = persisted.json()
            assert sess_body["title"] == "文档评审 · 异常流程与边界条件 · 登录规范"
            assert sess_body["messageCount"] == 2
            reply = sess_body["messages"][1]
            assert reply["role"] == "assistant"
            assert reply["content"] == "维度结论第一段落。第二段落。"
            assert reply["status"] == "stopped"
            assert reply["tag"] == "已停止"
            assert reply["tokens"] == 280
            assert int(sess_body.get("stats", {}).get("tokenTotal") or 0) == 280
        finally:
            # 无论断言成败都放行所有挂起点，保证 portal 事件循环能干净退出。
            admin.portal.call(gate.set)
            admin.portal.call(release_receive.set)
            admin.portal.call(model_hang.set)


class _NoOutputHangSession:
    """模型一字未出（在首次输出前挂起）：断连时仍要落「已停止」占位，不留只有提问的记录。"""

    def __init__(self, hang: asyncio.Event) -> None:
        self._hang = hang
        self.closed = False

    async def run_turn(self, _ti: Any):
        await self._hang.wait()
        yield SimpleNamespace(type="text.delta", data={"delta": "永远到不了"})  # pragma: no cover

    async def close(self) -> None:
        self.closed = True


def test_whtest_805_sse_disconnect_before_any_output_still_records_stopped_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    created: list[_NoOutputHangSession] = []
    model_hang = asyncio.Event()

    async def _fake_create_session(_inp: Any) -> _NoOutputHangSession:
        sess = _NoOutputHangSession(model_hang)
        created.append(sess)
        return sess

    monkeypatch.setattr(rt.agent_runner, "create_session", _fake_create_session)
    monkeypatch.setattr(
        rt.core.ai_gateway,
        "resolve_chat_model",
        lambda *_a, **_kw: {"id": "m-805", "name": "qwen-max", "modelId": "qwen-max"},
    )

    captured: list[Any] = []
    _real_streaming_response = plugin_bridge_routes.StreamingResponse

    class _CapturingStreamingResponse(_real_streaming_response):  # type: ignore[misc,valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            captured.append(self)

    monkeypatch.setattr(plugin_bridge_routes, "StreamingResponse", _CapturingStreamingResponse)

    with TestClient(app) as admin:
        _login(admin)
        token = _install_and_get_bridge_token(admin, rt)
        body_bytes = json.dumps(
            {
                "prompt": "review exception flows",
                "sessionTitle": "用例生成 · REQ-0001",
                "userMessage": "【用户提示词】请生成用例",
                "stream": True,
            }
        ).encode("utf-8")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": f"/api/v1/plugins/{PLUGIN_ID}/bridge/ai/complete",
            "raw_path": f"/api/v1/plugins/{PLUGIN_ID}/bridge/ai/complete".encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"accept", b"text/event-stream"),
                (b"x-wharttest-t2-bridge", token.encode("utf-8")),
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
            if message.get("type") == "http.response.body" and b'"type": "start"' in (
                message.get("body") or b""
            ):
                gate_reached.set()
                await gate.wait()

        assert admin.portal is not None
        app_task = admin.portal.start_task_soon(app, scope, receive, send)
        try:
            assert gate_reached.wait(10), "应已收到 start 事件"
            generator = captured[0].body_iterator
            admin.portal.call(generator.aclose)
            admin.portal.call(gate.set)
            app_task.result(timeout=10)

            assert _sse_event_types(sent_messages) == ["start"]
            # 断连发生在模型会话创建之前也无妨：占位提问已落库，必须收口为「已停止」。
            assert created == []
            start_body = next(
                m["body"] for m in sent_messages if b'"type": "start"' in (m.get("body") or b"")
            )
            chat_sid = str(
                json.loads(start_body.split(b"data: ", 1)[1].decode("utf-8"))["chatSessionId"]
            )
            persisted = admin.get(f"/api/v1/chat/sessions/{chat_sid}")
            assert persisted.status_code == 200, persisted.text
            sess_body = persisted.json()
            assert sess_body["messageCount"] == 2
            reply = sess_body["messages"][1]
            assert reply["role"] == "assistant"
            assert reply["status"] == "stopped"
            assert reply["tag"] == "已停止"
            assert reply["content"] == ""
        finally:
            admin.portal.call(gate.set)
            admin.portal.call(release_receive.set)
            admin.portal.call(model_hang.set)
