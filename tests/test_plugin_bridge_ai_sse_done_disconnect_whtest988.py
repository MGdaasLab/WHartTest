"""WHTEST-988 回归：插件 ai/complete SSE 在 done/error 事件收尾瞬间断连，token 不得重复/补记账。

根因：WHTEST-805 新增的 except (CancelledError, GeneratorExit) 断连分支里，
finish_plugin_ai_turn 有 not finalized 守卫，但其后的 record_ai_usage 没有——
done 路径已记账并置 finalized=True 后才 yield done，客户端恰在该 yield 上断连
（aclose 注入 GeneratorExit）时断连分支再记一次，用量虚增一倍；error 事件收尾
瞬间断连同理，给本不记账的失败回合补记 usage。修复：断连分支的 record_ai_usage
与 finish_plugin_ai_turn 一并受 not finalized 守卫。

时序与 WHTEST-805 测试一致：原始 ASGI 驱动真实路由，send 在 done/error 事件体上
阻塞 → 生成器停在对应 yield → aclose 注入 GeneratorExit，完全确定。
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

PLUGIN_ID = "custom.bridge-ai-988"

_MANIFEST = """manifestVersion: 1
id: custom.bridge-ai-988
name: Bridge AI 988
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
      id: custom.bridge-ai-988.card
      label: AI 988
      contract: dashboard.card@1
"""

_USAGE = {"inputTokens": 200, "outputTokens": 80, "totalTokens": 280}


class _FakeDoneSession:
    """正常产出两个增量与 usage 后结束：路由随后记账、落盘并 yield done。"""

    def __init__(self) -> None:
        self.closed = False

    async def run_turn(self, _ti: Any):
        yield SimpleNamespace(type="text.delta", data={"delta": "第一段落。"})
        yield SimpleNamespace(type="usage", data=dict(_USAGE))
        yield SimpleNamespace(type="text.delta", data={"delta": "第二段落。"})

    async def close(self) -> None:
        self.closed = True


class _FakeErrorSession:
    """产出增量与 usage 后以 error 事件收尾：失败回合落盘但不记 gateway usage。"""

    def __init__(self) -> None:
        self.closed = False

    async def run_turn(self, _ti: Any):
        yield SimpleNamespace(type="text.delta", data={"delta": "第一段落。"})
        yield SimpleNamespace(type="usage", data=dict(_USAGE))
        yield SimpleNamespace(type="error", data={"message": "模型超时"})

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


def _drive_disconnect_at_final_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_factory: Any,
    final_marker: bytes,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[Any], str]:
    """驱动真实 SSE 路由，在 final_marker 事件体阻塞于 send 时 aclose 注入断连。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    created: list[Any] = []

    async def _fake_create_session(_inp: Any) -> Any:
        sess = session_factory()
        created.append(sess)
        return sess

    monkeypatch.setattr(rt.agent_runner, "create_session", _fake_create_session)
    monkeypatch.setattr(
        rt.core.ai_gateway,
        "resolve_chat_model",
        lambda *_a, **_kw: {"id": "m-988", "name": "qwen-max", "modelId": "qwen-max"},
    )
    usage_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        rt.core.ai_gateway, "record_ai_usage", lambda **kw: usage_calls.append(kw), raising=False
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
            {"prompt": "review exception flows", "stream": True}
        ).encode("utf-8")
        path = f"/api/v1/plugins/{PLUGIN_ID}/bridge/ai/complete"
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
            if message.get("type") == "http.response.body" and final_marker in (message.get("body") or b""):
                gate_reached.set()
                await gate.wait()

        assert admin.portal is not None
        app_task = admin.portal.start_task_soon(app, scope, receive, send)
        chat_sid = ""
        try:
            assert gate_reached.wait(10), "断连前应已收到收尾事件"
            assert captured, "SSE 响应未被创建"
            generator = captured[0].body_iterator
            # 客户端在收尾事件消费前断连：Starlette 关闭生成器（注入 GeneratorExit）。
            admin.portal.call(generator.aclose)
            admin.portal.call(gate.set)
            app_task.result(timeout=10)

            start_body = next(
                m["body"] for m in sent_messages if b'"type": "start"' in (m.get("body") or b"")
            )
            chat_sid = str(json.loads(start_body.split(b"data: ", 1)[1].decode("utf-8"))["chatSessionId"])
            assert chat_sid
            persisted = admin.get(f"/api/v1/chat/sessions/{chat_sid}")
            assert persisted.status_code == 200, persisted.text
            reply = persisted.json()["messages"][1]
        finally:
            admin.portal.call(gate.set)
            admin.portal.call(release_receive.set)
        return sent_messages, usage_calls, created, reply


def test_whtest_988_disconnect_at_done_event_records_usage_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, usage_calls, created, reply = _drive_disconnect_at_final_event(
        tmp_path, monkeypatch, _FakeDoneSession, b'"type": "done"'
    )
    assert _sse_event_types(sent) == ["start", "delta", "delta", "done"]
    # 缺陷复现点：修复前 done 路径 + 断连分支各记一次（200/80/280 × 2）。
    assert usage_calls == [
        {
            "module": f"plugin:{PLUGIN_ID}",
            "model_id": "m-988",
            "model_name": "qwen-max",
            "input_tokens": 200,
            "output_tokens": 80,
            "total_tokens": 280,
        }
    ]
    assert len(created) == 1 and created[0].closed is True
    # 收尾不被断连改写：回复仍是完整的 done（无 status/tag 标记），而不是 stopped。
    assert reply["content"] == "第一段落。第二段落。"
    assert reply.get("status") is None
    assert reply.get("tag") is None
    assert reply["tokens"] == 280


def test_whtest_988_disconnect_at_error_event_does_not_record_usage_for_failed_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, usage_calls, created, reply = _drive_disconnect_at_final_event(
        tmp_path, monkeypatch, _FakeErrorSession, b'"type": "error"'
    )
    assert _sse_event_types(sent) == ["start", "delta", "error"]
    # 缺陷复现点：失败回合本不记 gateway usage，修复前断连分支会补记一次。
    assert usage_calls == []
    assert len(created) == 1 and created[0].closed is True
    # 已有输出的失败回合按主对话自动停止口径落「已停止 + error 原因」，不伪装成完整回复。
    assert reply["status"] == "stopped"
    assert reply["tag"] == "已停止"
    assert reply["stopReason"] == "error"
    assert "模型超时" in reply["stopDetail"]
    assert reply["content"] == "第一段落。"
