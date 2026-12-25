"""WHTEST-1001 回归：插件 ai/complete SSE 正常收尾时 PG 瞬断，finally 落盘失败不得打断流收尾。

根因：MR !323 把落盘失败语义从静默改为抛错，并给 chat_routes.py 的同类 finally 点加了
try/except 降级 warning，但 plugin_bridge_routes.py 的 SSE finally 未同步防护——
`await rt.persist_state_async()` 抛 ServiceError(503) 时异常在生成器 finally 里向上传播，
流以错误结束且掩盖原始收尾逻辑。修复：finally 内 close()/persist 各自 try/except，
失败只记 warning（对齐 chat_routes）。

测试让模型流正常走完（start → delta → done），并令生成器 finally 的那次整份落盘
（无 only 参数的第一次调用）抛 ServiceError 503：修复前异常穿透 ASGI 栈、请求以异常
告终；修复后流正常收尾、done 事件完整送达、会话回复按 done 落盘。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError

PLUGIN_ID = "custom.bridge-ai-1001"

_MANIFEST = """manifestVersion: 1
id: custom.bridge-ai-1001
name: Bridge AI 1001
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
      id: custom.bridge-ai-1001.card
      label: AI 1001
      contract: dashboard.card@1
"""


class _FakeCompletedSession:
    """最小 agent 会话桩：正常产出增量与 usage 后结束。"""

    def __init__(self) -> None:
        self.closed = False

    async def run_turn(self, _ti: Any):
        yield SimpleNamespace(type="text.delta", data={"delta": "结论段落。"})
        yield SimpleNamespace(
            type="usage", data={"inputTokens": 200, "outputTokens": 80, "totalTokens": 280}
        )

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


def test_whtest_1001_sse_finally_persist_failure_does_not_break_stream_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    created: list[_FakeCompletedSession] = []

    async def _fake_create_session(_inp: Any) -> _FakeCompletedSession:
        sess = _FakeCompletedSession()
        created.append(sess)
        return sess

    monkeypatch.setattr(rt.agent_runner, "create_session", _fake_create_session)
    monkeypatch.setattr(
        rt.core.ai_gateway,
        "resolve_chat_model",
        lambda *_a, **_kw: {"id": "m-1001", "name": "qwen-max", "modelId": "qwen-max"},
    )

    with TestClient(app) as admin:
        _login(admin)
        token = _install_and_get_bridge_token(admin, rt)

        # PG 瞬断：生成器 finally 的整份落盘（第一次无 only 调用）抛 503；
        # 流起始的 only="chat" 落盘与其后中间件的整份落盘照常成功。
        persist_calls: list[str | None] = []

        async def _flaky_persist(*, only: str | None = None) -> None:
            persist_calls.append(only)
            if only is None and persist_calls.count(None) == 1:
                raise ServiceError("persistence_unavailable", "PG 瞬断", http_status=503)

        monkeypatch.setattr(rt, "persist_state_async", _flaky_persist)

        with caplog.at_level(logging.WARNING, logger="wharttest_server.plugin_bridge"):
            resp = admin.post(
                f"/api/v1/plugins/{PLUGIN_ID}/bridge/ai/complete",
                json={"prompt": "review exception flows", "stream": True},
                headers={"X-Wharttest-T2-Bridge": token, "Accept": "text/event-stream"},
            )

        # 缺陷复现点 1：修复前 finally 抛错穿透 ASGI 栈，这里直接异常；修复后正常 200。
        assert resp.status_code == 200, resp.text
        assert '"type": "done"' in resp.text
        assert '"type": "error"' not in resp.text
        assert '"ok": true' in resp.text

        # 缺陷复现点 2：agent 会话仍被关闭，落盘失败降级为 warning 而非向上传播。
        assert len(created) == 1 and created[0].closed is True
        assert None in persist_calls  # finally 的整份落盘确实发生并失败
        assert any("持久化状态失败" in r.getMessage() for r in caplog.records)

        # 缺陷复现点 3：原始收尾逻辑不被掩盖——会话回复按 done 完整落盘。
        done_line = next(
            line for line in resp.text.splitlines()
            if line.startswith("data: ") and '"type": "done"' in line
        )
        done_payload = json.loads(done_line[len("data: "):])
        chat_sid = done_payload["chatSessionId"]
        assert chat_sid
        persisted = admin.get(f"/api/v1/chat/sessions/{chat_sid}")
        assert persisted.status_code == 200, persisted.text
        reply = persisted.json()["messages"][1]
        assert reply["role"] == "assistant"
        assert reply["content"] == "结论段落。"
        # done 回复不带 status/tag 标记（只有 error/stopped 才加）——收尾未被落盘失败改写。
        assert reply.get("status") is None
        assert reply.get("tag") is None
        assert reply["tokens"] == 280
