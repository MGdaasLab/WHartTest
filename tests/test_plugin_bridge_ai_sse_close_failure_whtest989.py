"""WHTEST-989 回归：客户端断连收尾时 session.close() 抛错，stopped 回复仍必须落盘。

根因：MR !320 的断连收尾 finally（`anyio.CancelScope(shield=True)` 作用域）里
`session.close()` 与 `persist_state_async()` 顺序裸执行、无异常兜底——close() 一旦
抛错（模型后端连接异常等），断连分支刚按 status=stopped 写入内存的部分回复与 token
记账就不会持久化（PG 部署进程重启即丢失），且该异常会在 GeneratorExit/CancelledError
传播途中向上替换，干扰 Starlette 断连收尾，全程无日志。
修复：finally 内 close() 单独 try/except 并记结构化告警（tenant_id/trace_id/会话），
异常不外抛，保证 persist_state_async() 始终执行。

测试以原始 ASGI 方式驱动真实路由（登录 + 桥接令牌全套校验），在第二个增量事件阻塞在
send 时对生成器执行 `aclose()`（即客户端断连后 Starlette 关闭生成器的机制），且令
agent 会话的 close() 抛错：修复前 close 异常穿透 aclose 并跳过落盘；修复后收尾完整、
stopped 回复与 token 记账落盘、close 失败降级为结构化 warning。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_server import plugin_bridge_routes

PLUGIN_ID = "custom.bridge-ai-989"

_MANIFEST = """manifestVersion: 1
id: custom.bridge-ai-989
name: Bridge AI 989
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
      id: custom.bridge-ai-989.card
      label: AI 989
      contract: dashboard.card@1
"""


class _FakeCloseFailingSession:
    """最小 agent 会话桩：推流两个增量后挂起；close() 抛错（模拟模型后端连接异常）。"""

    def __init__(self, hang: asyncio.Event) -> None:
        self._hang = hang
        self.close_calls = 0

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
        self.close_calls += 1
        raise RuntimeError("模型后端连接异常")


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


def test_whtest_989_disconnect_with_session_close_failure_still_persists_stopped_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    created: list[_FakeCloseFailingSession] = []
    model_hang = asyncio.Event()

    async def _fake_create_session(_inp: Any) -> _FakeCloseFailingSession:
        sess = _FakeCloseFailingSession(model_hang)
        created.append(sess)
        return sess

    monkeypatch.setattr(rt.agent_runner, "create_session", _fake_create_session)
    monkeypatch.setattr(
        rt.core.ai_gateway,
        "resolve_chat_model",
        lambda *_a, **_kw: {"id": "m-989", "name": "qwen-max", "modelId": "qwen-max"},
    )

    usage_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        rt.core.ai_gateway,
        "record_ai_usage",
        lambda **kw: usage_calls.append(kw),
        raising=False,
    )

    # 包装真实落盘以观测 finally 的整份落盘是否执行（WHTEST-989 的核心断言）。
    _real_persist = rt.persist_state_async
    persist_calls: list[str | None] = []

    async def _spying_persist(*, only: str | None = None) -> None:
        persist_calls.append(only)
        await _real_persist(only=only)

    monkeypatch.setattr(rt, "persist_state_async", _spying_persist)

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
                "sessionTitle": "文档评审 · close 抛错断连 · WHTEST-989",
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
            with caplog.at_level(logging.WARNING, logger="wharttest_server.plugin_bridge"):
                assert gate_reached.wait(10), "断连前应已收到两个增量 SSE 事件"
                assert captured, "SSE 响应未被创建"
                generator = captured[0].body_iterator

                # 客户端断连：Starlette 关闭 SSE 生成器（aclose 注入 GeneratorExit）。
                # 修复前：finally 的 session.close() 抛错会在此穿透 aclose 并跳过落盘。
                admin.portal.call(generator.aclose)
                # 放行被挂起的 send，让响应自然收尾。
                admin.portal.call(gate.set)
                # 修复前：close 异常替换 GeneratorExit 向上传播，这里会抛出 RuntimeError。
                app_task.result(timeout=10)

            # 缺陷复现点 0：close 确实被尝试过，且失败没有打断流收尾——SSE 只有
            # start + 两个增量，没有 error 事件，应用正常结束。
            assert len(created) == 1 and created[0].close_calls == 1
            assert _sse_event_types(sent_messages) == ["start", "delta", "delta"]

            # 缺陷复现点 1（WHTEST-989 核心）：close() 抛错后 finally 的整份落盘仍执行。
            assert None in persist_calls, "session.close() 抛错时 persist_state_async 被跳过了"

            # 缺陷复现点 2：close 失败降级为结构化 warning（tenant/trace/会话可定位），不外抛。
            close_fail_logs = [r for r in caplog.records if "关闭 agent 会话失败" in r.getMessage()]
            assert len(close_fail_logs) == 1, [r.getMessage() for r in caplog.records]
            msg = close_fail_logs[0].getMessage()
            assert f"plugin={PLUGIN_ID}" in msg
            assert "tenant_id=" in msg
            assert "trace_id=tr-" in msg  # 中间件生成请求级 trace（无上游 x-trace-id 时）

            # 缺陷复现点 3：已消耗 token 必须记账（断连分支只记一次）。
            assert usage_calls == [
                {
                    "module": f"plugin:{PLUGIN_ID}",
                    "model_id": "m-989",
                    "model_name": "qwen-max",
                    "input_tokens": 200,
                    "output_tokens": 80,
                    "total_tokens": 280,
                }
            ]

            # 缺陷复现点 4：断连分支写入的 stopped 部分回复必须落盘并可读回。
            start_body = next(
                m["body"] for m in sent_messages if b'"type": "start"' in (m.get("body") or b"")
            )
            chat_sid = str(json.loads(start_body.split(b"data: ", 1)[1].decode("utf-8"))["chatSessionId"])
            assert chat_sid
            assert f"chat_session={chat_sid}" in msg

            persisted = admin.get(f"/api/v1/chat/sessions/{chat_sid}")
            assert persisted.status_code == 200, persisted.text
            sess_body = persisted.json()
            assert sess_body["title"] == "文档评审 · close 抛错断连 · WHTEST-989"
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