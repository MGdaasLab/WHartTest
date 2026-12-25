"""WHTEST-1261 LLM 对话 10 个会话并发卡顿回归（服务端侧）。

测量口径：10 个会话各自带足量历史，并发发起流式回合（桩模型按真实延迟产流）：
- 10 条流全部完整收敛、每条会话的回复完整落库（并发正确性）；
- 回合的产流等待在并发下重叠：并发总时长显著低于「单会话基线 × 会话数」的串行上界
  （至少一半时间在重叠），即服务端没有把回合串成一条长队；
- 每条流的事件次序完整：start → delta×N → done。

前端侧的渲染风暴治理（流式增量合并通知）见 apps/web/tests/chatDeltaCoalescer.test.ts。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_server import create_app

N_SESSIONS = 10
HISTORY_MESSAGES = 400
HISTORY_TEXT = "x" * 2048
DELTAS = 20
# 桩模型的产流延迟（秒）：等待本身就是被测行为——并发下这些等待应当重叠而非排队。
STUB_DELTA_DELAY_SECONDS = 0.01
NATIVE = "native-1261"

STUB_MODEL = {
    "id": "m-1261",
    "name": "Stub 1261",
    "provider": "OpenAI",
    "vendor": "openai-completions",
    "modelId": "stub-model",
    "modelType": "chat",
    "baseUrl": "https://api.example.test/v1",
    "apiKey": "sk-test-1261",
    "enabled": True,
    "isDefault": True,
}


def _evt(kind: str, **data: Any) -> RuntimeEvent:
    return RuntimeEvent(type=kind, session_id=NATIVE, at="now", data=data)


class _StreamingSession:
    """按 token 产流的桩回合：turn.started → N 个 delta（带真实延迟）→ 终态。"""

    native_session_id = NATIVE

    async def run_turn(self, _turn: TurnInput):
        yield _evt('turn.started', engine='agentscope', sopMode=False, prompt='hi')
        for i in range(DELTAS):
            yield _evt('text.delta', delta=f'片段{i} ')
            await asyncio.sleep(STUB_DELTA_DELAY_SECONDS)
        yield _evt('turn.finished', status='completed', finishedReason='completed', totalTokens=10, text='done')

    async def close(self) -> None:
        return None


class _Runner:
    async def create_session(self, _spec: CreateSessionInput) -> _StreamingSession:
        return _StreamingSession()

    async def close_all(self) -> None:
        return None


async def _login(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": "admin@admin.com", "password": "123456"},
    )
    assert resp.status_code == 200, resp.text


async def _drain_stream(client: AsyncClient, sid: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    async with client.stream(
        "POST",
        f"/api/v1/chat/sessions/{sid}/messages/stream",
        json={"content": "并发回归"},
    ) as resp:
        assert resp.status_code == 200, await resp.aread()
        async for line in resp.aiter_lines():
            if line.startswith("data:"):
                text = line[5:].strip()
                if text and text != "[DONE]":
                    events.append(json.loads(text))
    return events


@pytest.mark.asyncio
async def test_ten_concurrent_streams_overlap_instead_of_queueing() -> None:
    app = create_app(require_auth=True)
    await app.state.runtime.start()
    app.state.runtime.agent_runner = _Runner()
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test", timeout=120.0) as client:
            await _login(client)
            res = await client.post("/api/v1/ai/models", json=STUB_MODEL)
            assert res.status_code == 200, res.text

            chat = app.state.runtime.core.chat
            sids: list[str] = []
            for i in range(N_SESSIONS):
                res = await client.post("/api/v1/chat/sessions", json={"title": f"并发-1261-{i}"})
                assert res.status_code == 200, res.text
                sid = res.json()["id"]
                sids.append(sid)
                raw = next(s for s in chat._sessions if s["id"] == sid)
                for j in range(HISTORY_MESSAGES):
                    raw["messages"].append(
                        {
                            "id": f"m-{i}-{j}",
                            "role": "assistant",
                            "content": HISTORY_TEXT,
                            "time": "12:00",
                        },
                    )
                raw["messageCount"] = len(raw["messages"])

            # 单会话基线（同一份历史体量）
            t0 = time.perf_counter()
            base_events = await _drain_stream(client, sids[0])
            base_ms = (time.perf_counter() - t0) * 1000
            assert base_events[-1]["type"] == "done"

            # 10 个会话并发流式
            t0 = time.perf_counter()
            streams = await asyncio.gather(*[_drain_stream(client, sid) for sid in sids])
            wall_ms = (time.perf_counter() - t0) * 1000

            # 并发没有把回合串成一条队：回合的产流等待要重叠。
            serial_bound_ms = base_ms * N_SESSIONS
            assert wall_ms < serial_bound_ms * 0.6, (
                f"并发 10 回合总时长 {wall_ms:.0f}ms 未显著低于串行上界 {serial_bound_ms:.0f}ms，"
                "回合的产流等待被逐条排队（WHTEST-1261 回归）",
            )

            # 每条流完整收敛：start → delta×N → 终态 done，且内容完整落库
            for events in streams:
                kinds = [e["type"] for e in events]
                assert kinds[0] == 'start'
                assert kinds[-1] == 'done'
                assert kinds.count('delta') == DELTAS
            for sid in sids:
                detail = (await client.get(f"/api/v1/chat/sessions/{sid}")).json()
                last = detail["messages"][-1]
                assert last["role"] == "assistant"
                assert len(last["content"]) >= DELTAS
    finally:
        await app.state.runtime.stop()