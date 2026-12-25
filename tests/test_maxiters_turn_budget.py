"""WHTEST-1050 回归（口径经 WHTEST-1218 调整）：maxIters 全局缺省运维可调 + 回合 wall-clock 总时长兜底。

覆盖：
1. 内置缺省 10000 是显式产品决策（WHTEST-1218 取代 1050 的「缺省 80、范围 1–200」；前端 ModelConfigLimits
   镜像）；WHARTTEST_MAX_AGENT_ITERS 可全局回退到 8（或 1–100000 任意值），模型级显式 maxIters 始终优先；
   services / packages/ai / 前端常量与文案 / 契约文档各处镜像一致；
2. resolve_turn_max_iters 未配置 / 老数据 / 非法值回退运维可调缺省；Plugin Builder 至少 12 步；
3. turn_timeout_seconds：缺省 0（不限制，WHTEST-1265）、环境变量 >0 才生效、非法回退、上限 86400；runtime 与 services 镜像一致；
4. run_turn 总时长兜底：挂起的模型调用按超时自动停止（turn.finished status=timeout），
   已流式输出的部分内容保留；预算关闭 / 充足时回合正常完成；runtime 兜底步数跟随环境变量；
5. 聊天非流式回合超时按「已停止」持久化（status=stopped / tag=已停止），不再无限跑。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_ai import DefaultAgentScopeRunner
from wharttest_ai import runtime as ai_runtime
from wharttest_ai.runtime import default_max_agent_iters, turn_timeout_seconds
from wharttest_contracts import CreateSessionInput, TurnInput
from wharttest_server import create_app
from wharttest_services.ai_gateway import CoreAiGatewayService
from wharttest_services.chat.common import (
    MAX_AGENT_ITERS,
    MAX_AGENT_ITERS_ENV,
    MAX_MODEL_MAX_ITERS,
    MIN_MODEL_MAX_ITERS,
    default_agent_iters,
    resolve_turn_max_iters,
)
from wharttest_services.chat.common import turn_timeout_seconds as services_turn_timeout_seconds


def _model_cfg(**overrides: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "id": "budget-model",
        "name": "BudgetTestModel",
        "provider": "OpenAI",
        "modelId": "gpt-budget-test",
        "baseUrl": "https://mock-llm.local/v1",
        "apiKey": "sk-budget-test",
        "isDefault": True,
        "stream": False,
    }
    cfg.update(overrides)
    return cfg


def _completion(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "cmp-budget",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-budget-test",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )


def _sse_chunk(content: str) -> bytes:
    payload = {
        "id": "cmp-budget",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "gpt-budget-test",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}],
    }
    return ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")


async def _run_turn_events(
    handler: Any, *, metadata_extra: dict[str, Any] | None = None, stream: bool = False
) -> tuple[list[Any], Any]:
    runner = DefaultAgentScopeRunner(
        ai_gateway=CoreAiGatewayService(),
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    metadata: dict[str, Any] = {"modelConfig": _model_cfg(stream=stream), "stream": stream, "requester": "u-admin"}
    metadata.update(metadata_extra or {})
    session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="",
            preset_id="platform-assistant",
            model_profile="gpt-budget-test",
            metadata=metadata,
        )
    )
    try:
        events = [evt async for evt in session.run_turn(TurnInput(prompt="你好"))]
    finally:
        await session.close()
    return events, session


# ----------------------------------------------------------------------
# 1. 缺省步数：显式产品决策 + 运维级全局开关
# ----------------------------------------------------------------------
def test_default_max_iters_is_documented_product_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WHARTTEST_MAX_AGENT_ITERS", raising=False)
    assert MAX_AGENT_ITERS == 10000
    assert default_agent_iters() == 10000
    assert default_max_agent_iters() == 10000
    assert resolve_turn_max_iters(None) == 10000
    assert resolve_turn_max_iters({}) == 10000
    # 老快照没有该字段 / 非法值 → 回退缺省；显式配置优先并夹到 1–100000
    assert resolve_turn_max_iters({"maxIters": None}) == 10000
    assert resolve_turn_max_iters({"maxIters": "abc"}) == 10000
    assert resolve_turn_max_iters({"maxIters": True}) == 10000
    assert resolve_turn_max_iters({"maxIters": 20}) == 20
    # WHTEST-1218：1050 的旧缺省 80 与旧上限 200 仍是合法的显式配置；上限放大到 100000
    assert resolve_turn_max_iters({"maxIters": 80}) == 80
    assert resolve_turn_max_iters({"maxIters": 200}) == 200
    assert resolve_turn_max_iters({"maxIters": 100000}) == 100000
    assert resolve_turn_max_iters({"maxIters": 100001}) == 100000
    assert resolve_turn_max_iters({"maxIters": 0}) == 1


def test_env_override_restores_conservative_global_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """运维可经环境变量全局回退到历史的 8（或 1050 口径的 80），无需逐个模型配置；模型级显式值仍然优先。"""
    monkeypatch.setenv("WHARTTEST_MAX_AGENT_ITERS", "8")
    assert default_agent_iters() == 8
    assert default_max_agent_iters() == 8
    assert resolve_turn_max_iters({}) == 8
    assert resolve_turn_max_iters({"maxIters": 20}) == 20
    # Plugin Builder 至少 12 步的既有口径不变
    assert resolve_turn_max_iters({}, plugin_builder_mode=True) == 12
    assert resolve_turn_max_iters({"maxIters": 30}, plugin_builder_mode=True) == 30
    # WHTEST-1218：上限放大到 100000——1050 时期会被夹到 200 的 500 现在原样生效
    monkeypatch.setenv("WHARTTEST_MAX_AGENT_ITERS", "500")
    assert default_agent_iters() == 500
    assert default_max_agent_iters() == 500
    assert resolve_turn_max_iters({}) == 500
    # 想回到 1050 的 80 也只需要这一个环境变量
    monkeypatch.setenv("WHARTTEST_MAX_AGENT_ITERS", "80")
    assert default_agent_iters() == 80
    assert default_max_agent_iters() == 80
    # 夹到合法范围；非法值回退内置缺省
    monkeypatch.setenv("WHARTTEST_MAX_AGENT_ITERS", "1000000")
    assert default_agent_iters() == 100000
    assert default_max_agent_iters() == 100000
    monkeypatch.setenv("WHARTTEST_MAX_AGENT_ITERS", "0")
    assert default_agent_iters() == 1
    monkeypatch.setenv("WHARTTEST_MAX_AGENT_ITERS", "abc")
    assert default_agent_iters() == 10000
    assert default_max_agent_iters() == 10000


def test_max_iters_mirrors_agree_across_services_runtime_web_and_docs() -> None:
    """WHTEST-1218：步数口径在 services / packages/ai / 前端常量与文案 / 契约文档多处镜像，改一处须同步其余。"""
    repo_root = Path(__file__).resolve().parents[1]
    # packages/ai 不 import services：两处常量只能靠这条守卫对齐
    assert ai_runtime.MAX_AGENT_ITERS_ENV == MAX_AGENT_ITERS_ENV
    assert ai_runtime.DEFAULT_MAX_AGENT_ITERS == MAX_AGENT_ITERS == 10000
    assert ai_runtime.MIN_MODEL_MAX_ITERS == MIN_MODEL_MAX_ITERS == 1
    assert ai_runtime.MAX_MODEL_MAX_ITERS == MAX_MODEL_MAX_ITERS == 100000

    limits_source = (repo_root / "apps/web/src/pages/settings/panes/models/ModelConfigLimits.ts").read_text(
        encoding="utf-8"
    )

    def ts_const(name: str) -> int:
        match = re.search(rf"export const {name} = ([\d_]+);", limits_source)
        assert match, f"ModelConfigLimits.ts 缺少常量 {name}"
        return int(match.group(1).replace("_", ""))

    assert ts_const("DEFAULT_MODEL_MAX_ITERS") == MAX_AGENT_ITERS
    assert ts_const("MIN_MODEL_MAX_ITERS") == MIN_MODEL_MAX_ITERS
    assert ts_const("MAX_MODEL_MAX_ITERS") == MAX_MODEL_MAX_ITERS

    # 报错文案（中英、模型编辑器与服务商两份）写的是同一个范围，不再残留 1050 的「1 – 200」
    max_text = f"{MAX_MODEL_MAX_ITERS:,}"
    for name in ("ModelConfigEditorCopy.ts", "ProviderCopy.ts"):
        copy_source = (repo_root / "apps/web/src/pages/settings/panes/models" / name).read_text(encoding="utf-8")
        assert copy_source.count(f"须为 {MIN_MODEL_MAX_ITERS} – {max_text} 的整数") == 1, name
        assert copy_source.count(f"between {MIN_MODEL_MAX_ITERS} and {max_text};") == 1, name
        assert "1 – 200 的整数" not in copy_source and "between 1 and 200" not in copy_source, name

    # 契约文档「回合预算」小节：缺省、范围与环境变量夹取口径与常量一致，且注明是 WHTEST-1218 对 1050 的调整
    contracts = (repo_root / "docs/核心契约规范.md").read_text(encoding="utf-8")
    marker = "回合预算（WHTEST-1050"
    assert marker in contracts, "CONTRACTS-v1.md 找不到「回合预算」小节"
    budget = contracts.split(marker, 1)[1].split("\n---", 1)[0]
    assert f"每轮最大步数缺省 **{MAX_AGENT_ITERS}**" in budget
    assert f"合法范围 {MIN_MODEL_MAX_ITERS}–{MAX_MODEL_MAX_ITERS}" in budget
    assert f"夹到 {MIN_MODEL_MAX_ITERS}–{MAX_MODEL_MAX_ITERS}" in budget
    assert "WHTEST-1218" in budget
    # 回合计时兜底缺省已放开为不限制（WHTEST-1265）：文档写「缺省 **0（不限制）**」
    assert "缺省 **0（不限制）**" in budget


def test_turn_timeout_resolver_defaults_and_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WHARTTEST_TURN_TIMEOUT_SECONDS", raising=False)
    # WHTEST-1265：缺省不限制（0）；运维显式设 >0 才有预算。
    assert services_turn_timeout_seconds() == 0.0
    assert turn_timeout_seconds() == 0.0
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "0")
    assert services_turn_timeout_seconds() == 0.0
    assert turn_timeout_seconds() == 0.0
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "-5")
    assert turn_timeout_seconds() == 0.0
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "0.25")
    assert services_turn_timeout_seconds() == 0.25
    assert turn_timeout_seconds() == 0.25
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "abc")
    assert turn_timeout_seconds() == 0.0
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "999999")
    assert turn_timeout_seconds() == 86400.0


# ----------------------------------------------------------------------
# 2. run_turn 总时长兜底（原缺陷：挂起回合只能等 步数×单步超时）
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_run_turn_wall_clock_budget_stops_hanging_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "0.3")

    async def _hanging_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)  # 模拟挂起的模型调用：无总时长兜底时回合会一直等单步超时
        return _completion("太迟了")

    started = time.monotonic()
    events, _ = await _run_turn_events(_hanging_handler)
    elapsed = time.monotonic() - started
    assert elapsed < 10, f"回合未在总时长预算内收敛：{elapsed:.1f}s"
    assert events[0].type == "turn.started"
    finished = events[-1]
    assert finished.type == "turn.finished"
    assert finished.data["status"] == "timeout"
    assert finished.data["finishedReason"] == "timeout"
    assert "最长时限" in str(finished.data.get("message") or "")


@pytest.mark.asyncio
async def test_run_turn_timeout_preserves_partial_streamed_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "0.5")

    async def _half_stream_handler(request: httpx.Request) -> httpx.Response:
        async def _stream() -> Any:
            yield _sse_chunk("部分结论：接口可用。")
            await asyncio.sleep(30)
            yield b"data: [DONE]\n\n"

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_stream())

    events, _ = await _run_turn_events(_half_stream_handler, stream=True)
    streamed = "".join(str(e.data.get("delta") or "") for e in events if e.type == "text.delta")
    assert "部分结论：接口可用。" in streamed
    finished = events[-1]
    assert finished.type == "turn.finished"
    assert finished.data["status"] == "timeout"
    assert "部分结论：接口可用。" in str(finished.data.get("text") or "")


@pytest.mark.asyncio
async def test_budget_disabled_lets_turn_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "0")

    async def _fast_handler(request: httpx.Request) -> httpx.Response:
        return _completion("正常完成")

    events, _ = await _run_turn_events(_fast_handler)
    finished = events[-1]
    assert finished.type == "turn.finished"
    assert finished.data.get("status") != "timeout"
    assert "正常完成" in str(finished.data.get("text") or "")


@pytest.mark.asyncio
async def test_runtime_fallback_max_iters_follows_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """metadata 未携带 maxIters 时，runtime 兜底与对话侧同一环境变量口径（WHTEST-1218 后内置缺省 10000）。"""
    monkeypatch.delenv("WHARTTEST_TURN_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv("WHARTTEST_MAX_AGENT_ITERS", "8")

    async def _fast_handler(request: httpx.Request) -> httpx.Response:
        return _completion("好的")

    _, session = await _run_turn_events(_fast_handler)
    assert session._agent is not None
    assert session._agent.react_config.max_iters == 8

    monkeypatch.delenv("WHARTTEST_MAX_AGENT_ITERS", raising=False)
    _, session2 = await _run_turn_events(_fast_handler)
    assert session2._agent is not None
    assert session2._agent.react_config.max_iters == 10000


# ----------------------------------------------------------------------
# 3. 聊天回合超时按「已停止」持久化
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_chat_turn_timeout_persists_stopped_reply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "0.3")
    app = create_app(require_auth=False)
    rt = app.state.runtime

    async def _hanging_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return _completion("太迟了")

    rt.agent_runner = DefaultAgentScopeRunner(
        ai_gateway=rt.core.ai_gateway,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_hanging_handler)),
        current_user_resolver=lambda: "u-admin",
    )
    rt.core.ai_gateway.save_model(
        {
            "name": "Budget Model",
            "provider": "OpenAI",
            "modelId": "gpt-budget-test",
            "baseUrl": "https://mock-llm.local/v1",
            "apiKey": "sk-budget-test",
            "enabled": True,
            "isDefault": True,
        }
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        sid = (await client.post("/api/v1/chat/sessions", json={"title": "时长兜底"})).json()["id"]
        started = time.monotonic()
        res = await client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            json={"content": "你好", "model": "gpt-budget-test"},
        )
        elapsed = time.monotonic() - started
    assert res.status_code == 200, res.text
    assert elapsed < 15, f"聊天回合未在总时长预算内收敛：{elapsed:.1f}s"
    msg = res.json()["assistantMessage"]
    assert msg["tag"] == "已停止"
    assert msg["status"] == "stopped"
    assert "最长时限" in str(msg.get("content") or "")


@pytest.mark.asyncio
async def test_chat_stream_turn_timeout_persists_stopped_reply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """流式回合超时：已输出的部分内容保留，按「已停止」持久化，不再触发标题总结。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "0.4")
    app = create_app(require_auth=False)
    rt = app.state.runtime

    async def _half_stream_handler(request: httpx.Request) -> httpx.Response:
        async def _stream() -> Any:
            yield _sse_chunk("部分结论：先检查网关。")
            await asyncio.sleep(30)
            yield b"data: [DONE]\n\n"

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_stream())

    rt.agent_runner = DefaultAgentScopeRunner(
        ai_gateway=rt.core.ai_gateway,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_half_stream_handler)),
        current_user_resolver=lambda: "u-admin",
    )
    rt.core.ai_gateway.save_model(
        {
            "name": "Budget Model",
            "provider": "OpenAI",
            "modelId": "gpt-budget-test",
            "baseUrl": "https://mock-llm.local/v1",
            "apiKey": "sk-budget-test",
            "enabled": True,
            "isDefault": True,
        }
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        sid = (await client.post("/api/v1/chat/sessions", json={"title": "流式兜底"})).json()["id"]
        started = time.monotonic()
        res = await asyncio.wait_for(
            client.post(
                f"/api/v1/chat/sessions/{sid}/messages/stream",
                json={"content": "你好", "model": "gpt-budget-test"},
            ),
            timeout=15,
        )
        elapsed = time.monotonic() - started
    assert res.status_code == 200, res.text
    assert elapsed < 12, f"流式回合未在总时长预算内收敛：{elapsed:.1f}s"
    events = [json.loads(line[6:]) for line in res.text.splitlines() if line.startswith("data: ")]
    done = events[-1]
    assert done["type"] == "done"
    msg = done["assistantMessage"]
    assert msg["tag"] == "已停止"
    assert msg["status"] == "stopped"
    assert "部分结论：先检查网关。" in str(msg.get("content") or "")
    assert done["needsTitleSummary"] is False
