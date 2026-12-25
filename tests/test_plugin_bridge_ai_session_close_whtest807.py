"""WHTEST-807 插件 bridge/ai/complete 非流式路径：begin_plugin_ai_turn 抛错时 agent 会话必须关闭。

根因：非流式分支先 `agent_runner.create_session`，再 `begin_plugin_ai_turn` + `persist_state_async`，
而 `try/finally: await session.close()` 只从 run_turn 开始；若 begin 抛出 ServiceError
（如 sessions.py 新建 id 未命中时的 `session_not_found`），已创建的 agent 会话不会被 close()。
修复：把 begin/persist 块移入 try，使 finally 的 close() 覆盖建会话之后的所有步骤。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient

PLUGIN_ID = "custom.bridge-ai-807"

_MANIFEST = """manifestVersion: 1
id: custom.bridge-ai-807
name: Bridge AI 807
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
      id: custom.bridge-ai-807.card
      label: AI 807
      contract: dashboard.card@1
"""


class _RecordingSession:
    """最小 agent 会话桩：只关心 close() 是否被调用。"""

    def __init__(self) -> None:
        self.closed = False

    async def run_turn(self, _ti: Any):  # pragma: no cover - begin 抛错时不应到达这里
        raise AssertionError("begin_plugin_ai_turn 抛错后不应执行 run_turn")
        yield  # noqa: F401 - 使本函数成为异步生成器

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


def test_whtest_807_non_stream_closes_agent_session_when_begin_plugin_ai_turn_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    created: list[_RecordingSession] = []

    async def _fake_create_session(_inp: Any) -> _RecordingSession:
        sess = _RecordingSession()
        created.append(sess)
        return sess

    monkeypatch.setattr(rt.agent_runner, "create_session", _fake_create_session)
    monkeypatch.setattr(
        rt.core.ai_gateway,
        "resolve_chat_model",
        lambda *_a, **_kw: {"id": "m-807", "name": "gpt-4o-mini", "modelId": "gpt-4o-mini"},
    )

    # 走生产代码路径：真实 begin_plugin_ai_turn 在“新建 id 未命中 _sessions”时抛
    # ServiceError(session_not_found, 404)；只让 chat.create_session 返回幽灵 id。
    def _ghost_create(payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return {"id": "sess-ghost"}

    monkeypatch.setattr(rt.core.chat, "create_session", _ghost_create)

    with TestClient(app) as admin:
        _login(admin)
        token = _install_and_get_bridge_token(admin, rt)

        resp = admin.post(
            f"/api/v1/plugins/{PLUGIN_ID}/bridge/ai/complete",
            json={"prompt": "ping", "recordToChat": True},
            headers={"X-Wharttest-T2-Bridge": token},
        )

        # 业务错误原样回传，不被吞掉。
        assert resp.status_code == 404, resp.text
        assert resp.json()["code"] == "session_not_found"
        # 缺陷复现点：begin 抛错前已创建的 agent 会话必须被 close()。
        assert len(created) == 1
        assert created[0].closed is True
