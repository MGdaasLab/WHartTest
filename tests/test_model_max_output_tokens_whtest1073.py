"""WHTEST-1073 回归：模型配置的「最大输出 Token」必须在各协议的请求里真正生效。

根因：AgentScope 的 OpenAIChatModel 把 parameters.max_tokens 固定编成 ``max_completion_tokens``。
那是 OpenAI 官方推理模型（o 系列 / gpt-5）才要求的新参数名；OpenAI 兼容网关与第三方推理服务
（智谱 / Moonshot / vLLM / Ollama / one-api 等）普遍只认 ``max_tokens``，收到
``max_completion_tokens`` 直接忽略——模型记录里的 maxOutput 一路传到了请求边，却在上游被丢弃，
把它调成 1 也照样输出完整回复。

修复（wharttest_ai.models._CompatOpenAIChatModel）：非 OpenAI 官方域名发 ``max_tokens``；上游明确
回绝并点名要 ``max_completion_tokens`` 时同一次调用改用它重发并记住该上游；官方域名保持 SDK 行为。
Anthropic（max_tokens）与 OpenAI Responses（max_output_tokens）本来就是各自协议唯一的参数名，一并钉住。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import httpx2
import pytest
from agentscope.message import UserMsg
from agentscope.model import OpenAIChatModel
from wharttest_ai import build_chat_model, close_chat_model
from wharttest_ai import models as models_module

GATEWAY = "http://aigw.example.com/v1"
OFFICIAL = "https://api.openai.com/v1"
_REJECTION = (
    "Unsupported parameter: 'max_tokens' is not supported with this model. "
    "Use 'max_completion_tokens' instead."
)


@pytest.fixture(autouse=True)
def _forget_learned_upstreams():
    models_module._COMPLETION_TOKENS_ONLY_UPSTREAMS.clear()
    yield
    models_module._COMPLETION_TOKENS_ONLY_UPSTREAMS.clear()


def _limit_fields(body: dict[str, Any]) -> dict[str, Any]:
    return {
        key: body.get(key) for key in ("max_tokens", "max_completion_tokens", "max_output_tokens")
    }


def _chat_completion(body: dict[str, Any], *, stream: bool = False) -> httpx.Response:
    if not stream:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1,
                "model": body.get("model"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )
    chunks = [
        {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": body.get("model"),
            "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}],
        },
        {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": body.get("model"),
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        },
    ]
    sse = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())


def _cfg(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "provider": "GLM",
        "vendor": "openai-completions",
        "modelId": "glm-5.3-flash",
        "baseUrl": GATEWAY,
        "apiKey": "sk-test",
        "maxOutput": 1,
        "contextWindow": "128K",
    }
    body.update(overrides)
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_openai_compatible_gateway_receives_max_tokens(stream: bool) -> None:
    """原缺陷复现（对话里把最大输出 Token 调成 1 仍输出完整回复）：OpenAI 兼容网关只认 max_tokens。"""
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        return _chat_completion(body, stream=stream)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    model = build_chat_model(_cfg(), stream=stream, http_client=client)
    try:
        assert isinstance(model, OpenAIChatModel)
        if stream:
            async for _chunk in await model(messages=[UserMsg(name="user", content="你好")]):
                pass
        else:
            await model(messages=[UserMsg(name="user", content="你好")])
    finally:
        await close_chat_model(model)

    assert len(seen) == 1
    assert _limit_fields(seen[0]) == {
        "max_tokens": 1,
        "max_completion_tokens": None,
        "max_output_tokens": None,
    }


@pytest.mark.asyncio
async def test_official_openai_endpoint_keeps_max_completion_tokens() -> None:
    """OpenAI 官方域名行为不变：它的推理模型只认 max_completion_tokens。"""
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        return _chat_completion(body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    model = build_chat_model(
        _cfg(provider="OpenAI", modelId="gpt-5", baseUrl=OFFICIAL), stream=False, http_client=client
    )
    try:
        await model(messages=[UserMsg(name="user", content="hi")])
    finally:
        await close_chat_model(model)
    assert _limit_fields(seen[0]) == {
        "max_tokens": None,
        "max_completion_tokens": 1,
        "max_output_tokens": None,
    }


@pytest.mark.asyncio
async def test_explicit_rejection_of_max_tokens_falls_back_once_and_is_remembered() -> None:
    """网关后面是只认 max_completion_tokens 的模型：它点名回绝后同一次调用改发一次，
    并记住该上游——下一个模型实例直接用 max_completion_tokens，不再先吃一次 400。"""
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        if "max_tokens" in body:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": _REJECTION,
                        "type": "invalid_request_error",
                        "param": "max_tokens",
                        "code": "unsupported_parameter",
                    }
                },
            )
        return _chat_completion(body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    first = build_chat_model(_cfg(), stream=False, http_client=client)
    second = build_chat_model(_cfg(), stream=False, http_client=client)
    try:
        await first(messages=[UserMsg(name="user", content="hi")])
        await second(messages=[UserMsg(name="user", content="hi")])
    finally:
        await close_chat_model(first)
        await close_chat_model(second)

    assert [_limit_fields(body) for body in seen] == [
        {"max_tokens": 1, "max_completion_tokens": None, "max_output_tokens": None},
        {"max_tokens": None, "max_completion_tokens": 1, "max_output_tokens": None},
        {"max_tokens": None, "max_completion_tokens": 1, "max_output_tokens": None},
    ]
    assert (GATEWAY, "glm-5.3-flash") in models_module._COMPLETION_TOKENS_ONLY_UPSTREAMS


@pytest.mark.asyncio
async def test_unrelated_bad_request_is_not_retried() -> None:
    """只有点名 max_tokens 的 400 才换参数名重发；其余 400 原样上抛，不多发一次请求。"""
    import openai

    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(
            400,
            json={"error": {"message": "messages: 入参不合法", "type": "invalid_request_error"}},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    model = build_chat_model(_cfg(), stream=False, http_client=client)
    try:
        with pytest.raises(openai.BadRequestError):
            await model(messages=[UserMsg(name="user", content="hi")])
    finally:
        await close_chat_model(model)
    assert calls == [1]


@pytest.mark.asyncio
async def test_explicit_per_call_limit_wins_over_the_model_parameter() -> None:
    """调用方逐次显式给了上限（标题摘要等一次性调用）就用它，不同时发两份。"""
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        return _chat_completion(body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    model = build_chat_model(_cfg(), stream=False, http_client=client)
    try:
        await model(messages=[UserMsg(name="user", content="hi")], max_tokens=7)
    finally:
        await close_chat_model(model)
    assert _limit_fields(seen[0]) == {
        "max_tokens": 7,
        "max_completion_tokens": None,
        "max_output_tokens": None,
    }


@pytest.mark.asyncio
async def test_anthropic_and_responses_protocols_carry_the_clamped_limit() -> None:
    """Anthropic 走 max_tokens、Responses 走 max_output_tokens（各自协议唯一的参数名），
    且都受上下文窗口约束：1K 窗口下配置的 4096 被夹到 1024。"""
    anthropic_seen: list[dict[str, Any]] = []

    def anthropic_handler(request: httpx2.Request) -> httpx2.Response:
        anthropic_seen.append(json.loads(request.content.decode("utf-8")))
        return httpx2.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-x",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    anthropic_client = httpx2.AsyncClient(transport=httpx2.MockTransport(anthropic_handler))
    anthropic = build_chat_model(
        _cfg(
            provider="Anthropic",
            modelId="claude-x",
            baseUrl="https://api.anthropic.com",
            maxOutput=4096,
            contextWindow="1K",
        ),
        stream=False,
        http_client=anthropic_client,
    )
    try:
        await anthropic(messages=[UserMsg(name="user", content="hi")])
    finally:
        await close_chat_model(anthropic)
    assert _limit_fields(anthropic_seen[0]) == {
        "max_tokens": 1024,
        "max_completion_tokens": None,
        "max_output_tokens": None,
    }

    responses_seen: list[dict[str, Any]] = []

    def responses_handler(request: httpx.Request) -> httpx.Response:
        responses_seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "resp_1",
                "object": "response",
                "created_at": 1,
                "model": "gpt-x",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "id": "msg_1",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "ok", "annotations": []}],
                    }
                ],
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            },
        )

    responses_client = httpx.AsyncClient(transport=httpx.MockTransport(responses_handler))
    responses = build_chat_model(
        _cfg(vendor="openai-responses", modelId="gpt-x", maxOutput=4096, contextWindow="1K"),
        stream=False,
        http_client=responses_client,
    )
    try:
        await responses(messages=[UserMsg(name="user", content="hi")])
    finally:
        await close_chat_model(responses)
    assert _limit_fields(responses_seen[0]) == {
        "max_tokens": None,
        "max_completion_tokens": None,
        "max_output_tokens": 1024,
    }


@pytest.mark.asyncio
async def test_chat_turn_sends_the_configured_limit_for_a_gateway_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """整条链路：模型配置里保存的 maxOutput → 网关解析出的记录 → 对话请求体（OpenAI 兼容网关）。"""
    from httpx import ASGITransport, AsyncClient
    from wharttest_server import create_app

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_REQUIRE_AUTH", "0")
    seen: list[dict[str, Any]] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        return _chat_completion(body)

    app = create_app()
    mock_llm = httpx.AsyncClient(transport=httpx.MockTransport(llm_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_llm
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            saved = await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-glm",
                    "name": "GLM",
                    "provider": "GLM",
                    "modelId": "glm-5.3-flash",
                    "baseUrl": GATEWAY,
                    "apiKey": "sk-test",
                    "isDefault": True,
                    "maxOutput": 1,
                },
            )
            assert saved.status_code == 200, saved.text
            assert saved.json()["maxOutput"] == 1
            resolved = app.state.runtime.core.ai_gateway.resolve_module_model("llm_chat", None)
            assert resolved["maxOutput"] == 1

            session = (
                await client.post("/api/v1/chat/sessions", json={"title": "输出上限"})
            ).json()
            sent = await client.post(
                f"/api/v1/chat/sessions/{session['id']}/messages", json={"content": "你好"}
            )
            assert sent.status_code == 200, sent.text
    finally:
        await mock_llm.aclose()

    assert seen, "对话必须真的打到模型端点"
    assert all(_limit_fields(body)["max_tokens"] == 1 for body in seen), [
        _limit_fields(b) for b in seen
    ]
    assert all(body.get("max_completion_tokens") is None for body in seen)
