"""WHTEST-1157 回归：``WHARTTEST_TURN_TIMEOUT_SECONDS=nan`` 不得静默关闭回合 wall-clock 兜底。

根因：两处镜像解析（``packages/ai`` 的 `runtime.turn_timeout_seconds` 与 `wharttest_services.chat.common`
的 `turn_timeout_seconds`）只拦 `ValueError` 与 `<= 0`。`float("nan")` 通过 `<= 0`，
`min(nan, 86400)` 仍是 `nan`，`asyncio.timeout(nan)` 永不触发——回合失去总时长兜底且没有任何报错；
`-inf` 则被当成「≤ 0 显式关闭」。非有限值一律回退缺省，两处口径必须同改。
WHTEST-1265 起缺省为 0（不限制）：回退到缺省即「不限制」，显式设 >0（或把缺省调成有限值）预算仍按值生效。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest
from wharttest_ai import DefaultAgentScopeRunner
from wharttest_ai import runtime as ai_runtime
from wharttest_ai.runtime import turn_timeout_seconds
from wharttest_contracts import CreateSessionInput, TurnInput
from wharttest_services.ai_gateway import CoreAiGatewayService
from wharttest_services.chat import turn_timeout_seconds as services_turn_timeout_seconds

_RESOLVERS = (turn_timeout_seconds, services_turn_timeout_seconds)
_NON_FINITE_RAW_VALUES = ("nan", "NaN", " nan ", "inf", "+inf", "infinity", "-inf", "1e999")


@pytest.mark.parametrize("resolve", _RESOLVERS)
@pytest.mark.parametrize("raw", _NON_FINITE_RAW_VALUES)
def test_non_finite_value_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch, resolve: Any, raw: str
) -> None:
    """原缺陷：nan → 返回 nan（预算永不触发）；-inf → 被当成显式关闭。

    修复口径不变：非有限值一律回退缺省。WHTEST-1265 起缺省是 0（不限制），
    回退结果必须是 0.0，而不是把 nan / inf 原样透传给 asyncio.timeout。
    """
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", raw)
    budget = resolve()
    assert budget == 0.0
    # 兜底断言：绝不能把非有限值透传（nan 不等于自身，+inf 不小于 inf）
    assert budget == budget and budget < float("inf")


@pytest.mark.parametrize("resolve", _RESOLVERS)
def test_finite_values_keep_their_meaning(monkeypatch: pytest.MonkeyPatch, resolve: Any) -> None:
    """有限值语义不变：空 / 非数字回退缺省（0 = 不限制，WHTEST-1265），≤ 0 显式关闭；

    显式 >0 仍按值生效（机制正例：0.25 原样生效、999999 夹到 86400 上限）。
    """
    monkeypatch.delenv("WHARTTEST_TURN_TIMEOUT_SECONDS", raising=False)
    assert resolve() == 0.0
    for raw, expected in (
        ("abc", 0.0),
        ("0", 0.0),
        ("-5", 0.0),
        ("0.25", 0.25),
        ("999999", 86400.0),
    ):
        monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", raw)
        assert resolve() == expected, raw


@pytest.mark.asyncio
async def test_nan_env_keeps_wall_clock_budget_effective(monkeypatch: pytest.MonkeyPatch) -> None:
    """端到端（机制保留正例）：误配 nan 时回合仍受「回退后的缺省」预算约束，挂起的模型调用按超时收敛。

    WHTEST-1265 起内置缺省是 0（不限制），「nan → 回退缺省」会得到「不限制」；这里把缺省调成 0.3s，
    使回退路径产生有限预算：nan 必须落到「回退缺省」这条路上；原缺陷下 budget=nan，
    回合会一直等到模型调用自己返回。
    """

    async def _hanging_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)  # 原缺陷下等满这 5s 才「正常」结束
        return httpx.Response(
            200,
            json={
                "id": "cmp-nan",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-nan-test",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "太迟了"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    monkeypatch.setattr(ai_runtime, "DEFAULT_TURN_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setenv("WHARTTEST_TURN_TIMEOUT_SECONDS", "nan")
    runner = DefaultAgentScopeRunner(
        ai_gateway=CoreAiGatewayService(),
        http_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_hanging_handler)
        ),
    )
    session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="",
            preset_id="platform-assistant",
            model_profile="gpt-nan-test",
            metadata={
                "modelConfig": {
                    "id": "nan-model",
                    "name": "NanTestModel",
                    "provider": "OpenAI",
                    "modelId": "gpt-nan-test",
                    "baseUrl": "https://mock-llm.local/v1",
                    "apiKey": "sk-nan-test",
                    "isDefault": True,
                    "stream": False,
                },
                "stream": False,
                "requester": "u-admin",
            },
        )
    )
    started = time.monotonic()
    try:
        events = [evt async for evt in session.run_turn(TurnInput(prompt="你好"))]
    finally:
        await session.close()
    elapsed = time.monotonic() - started

    assert elapsed < 4, f"回合没有在（回退后的）总时长预算内收敛：{elapsed:.1f}s"
    finished = events[-1]
    assert finished.type == "turn.finished"
    assert finished.data["status"] == "timeout"
    assert "nan" not in str(finished.data.get("message") or "")
