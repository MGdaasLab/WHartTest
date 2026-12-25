from __future__ import annotations

import ast
import json
import pickle
from pathlib import Path
from typing import Any

import httpx
import pytest
from agentscope.message import UserMsg
from agentscope.model import (
    AnthropicChatModel,
    DashScopeChatModel,
    DeepSeekChatModel,
    OpenAIChatModel,
)
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from wharttest_ai import (
    PLATFORM_TOOL_REGISTRY,
    agentscope_version,
    build_chat_model,
    define_tool,
    describe_llm_error,
    has_api_version_segment,
    normalize_base_url,
    parse_context_window,
    register_platform_tool,
    resolve_chat_request_url,
)
from wharttest_server.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]


class _ProbeInput(BaseModel):
    target: str


class _DangerInput(BaseModel):
    command: str


def _make_sse_chunk(
    *,
    content: str = "",
    reasoning: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str | None = None,
    usage: dict[str, int] | None = None,
    model: str = "gpt-test",
) -> str:
    delta: dict[str, Any] = {}
    if content:
        delta["content"] = content
    if reasoning:
        delta["reasoning_content"] = reasoning
    if tool_calls:
        delta["tool_calls"] = tool_calls
    payload: dict[str, Any] = {
        "id": "chunk-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def test_health_exposes_agentscope_engine_and_boundary_invariants() -> None:
    app = create_app()
    from wharttest_server.asgi_client import AsgiTestClient

    with AsgiTestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["status"] == "ok"
        assert health["aiEngine"] == "agentscope"
        assert health["agentscopeVersion"] == agentscope_version()

    # C9 / AGENTS.md §3.5 architectural boundary: ONLY packages/ai may import agentscope directly.
    for src_dir in (
        REPO_ROOT / "packages" / "services" / "src",
        REPO_ROOT / "apps" / "server" / "src",
        REPO_ROOT / "packages" / "contracts" / "src",
    ):
        for py_file in src_dir.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith("agentscope"), f"Forbidden agentscope import in {py_file}"
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    assert not node.module.startswith("agentscope"), f"Forbidden agentscope import in {py_file}"


def test_multi_provider_model_factory_and_normalization() -> None:
    assert parse_context_window("128K") == 128_000
    assert parse_context_window("1M") == 1_000_000
    assert normalize_base_url("https://api.anthropic.com/v1", provider="Anthropic", anthropic_native=True) == "https://api.anthropic.com"
    assert normalize_base_url("http://127.0.0.1:11434", provider="Ollama") == "http://127.0.0.1:11434/v1"

    m_openai = build_chat_model(
        {
            "provider": "OpenAI",
            "modelId": "gpt-5",
            "baseUrl": "https://api.openai.com/v1",
            "apiKey": "sk-openai",
            "contextWindow": "256K",
        },
        thinking_level="high",
    )
    assert isinstance(m_openai, OpenAIChatModel)
    assert m_openai.context_size == 256_000
    assert m_openai.parameters.reasoning_effort == "high"

    m_ds = build_chat_model(
        {
            "provider": "DeepSeek",
            "modelId": "deepseek-reasoner",
            "baseUrl": "https://api.deepseek.com/v1",
            "apiKey": "sk-ds",
        },
        thinking_level="xhigh",
    )
    assert isinstance(m_ds, DeepSeekChatModel)
    assert m_ds.parameters.reasoning_effort == "max"

    # 模型 id 本身是 DeepSeek 的，经网关按提供方 OpenAI 托管（提供方与地址里都没有 deepseek）也是 DeepSeek 模型类；
    # 不再写死模型名白名单：开启档位即发 thinking_enable=True，高/极高档同步带 reasoning_effort，未传档位才不发参数
    m_ds_gw = build_chat_model(
        {
            "provider": "OpenAI",
            "modelId": "deepseek-v4.1-flash-1017",
            "baseUrl": "http://aigw.example.com/v1",
            "apiKey": "sk-gw",
            "reasoningLevels": ["off", "low", "medium", "high", "max"],
        },
        thinking_level="medium",
    )
    assert isinstance(m_ds_gw, DeepSeekChatModel)
    assert m_ds_gw.parameters.thinking_enable is True
    assert m_ds_gw.parameters.reasoning_effort is None

    m_ds_gw_high = build_chat_model(
        {
            "provider": "OpenAI",
            "modelId": "deepseek-v4.1-flash-1017",
            "baseUrl": "http://aigw.example.com/v1",
            "apiKey": "sk-gw",
            "reasoningLevels": ["off", "low", "medium", "high", "max"],
        },
        thinking_level="high",
    )
    assert isinstance(m_ds_gw_high, DeepSeekChatModel)
    assert m_ds_gw_high.parameters.thinking_enable is True
    assert m_ds_gw_high.parameters.reasoning_effort == "high"

    m_qwen = build_chat_model(
        {
            "provider": "Qwen",
            "modelId": "qwen4-max",
            "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "apiKey": "sk-qwen",
            "reasoningLevels": ["off", "low", "high", "xhigh"],
        },
        thinking_level="high",
    )
    assert isinstance(m_qwen, DashScopeChatModel)
    assert m_qwen.parameters.thinking_enable is True

    # 任意 OpenAI 兼容推理模型（如 glm-5 / kimi-k2 / 网关托管 qwen4-max）按配置下发 reasoning_effort，不写死模型名
    m_glm = build_chat_model(
        {
            "provider": "Zhipu",
            "modelId": "glm-5",
            "baseUrl": "https://open.bigmodel.cn/api/paas/v4",
            "apiKey": "sk-zhipu",
            "reasoningLevels": ["off", "low", "medium", "high"],
        },
        thinking_level="high",
    )
    assert isinstance(m_glm, OpenAIChatModel)
    assert m_glm.parameters.reasoning_effort == "high"

    # 明确配置为仅 ["off"] 的非推理模型（如 gpt-4o），不下发任何推理参数
    m_non_reason = build_chat_model(
        {
            "provider": "OpenAI",
            "modelId": "gpt-4o",
            "baseUrl": "https://api.openai.com/v1",
            "apiKey": "sk-openai",
            "reasoningLevels": ["off"],
        },
        thinking_level="high",
    )
    assert isinstance(m_non_reason, OpenAIChatModel)
    assert m_non_reason.parameters.reasoning_effort is None
    assert m_non_reason.parameters.thinking_enable is None

    m_anth = build_chat_model(
        {
            "provider": "Anthropic",
            "modelId": "claude-sonnet-4-20260514",
            "baseUrl": "https://api.anthropic.com/v1",
            "apiKey": "sk-ant",
        },
        thinking_level="high",
    )
    assert isinstance(m_anth, AnthropicChatModel)

    m_ollama = build_chat_model(
        {
            "provider": "Ollama",
            "modelId": "qwen3:32b",
            "baseUrl": "http://127.0.0.1:11434",
            "apiKey": "",
        },
    )
    assert isinstance(m_ollama, OpenAIChatModel)


class _FakeHttpRequest:
    def __init__(self, url: str) -> None:
        self.url = url


class _FakeHttpResponse:
    def __init__(self, text: str, url: str) -> None:
        self.text = text
        self.request = _FakeHttpRequest(url)


class _FakeApiError(Exception):
    """Mimics openai.APIStatusError: bare str(exc) plus body/request attributes."""

    def __init__(self, message: str, *, body: Any = None, response: _FakeHttpResponse | None = None) -> None:
        super().__init__(message)
        self.body = body
        self.response = response
        self.request = response.request if response is not None else None


def test_normalize_base_url_root_gets_v1_and_versioned_paths_stay_put() -> None:
    # 根域名（本次 404 故障的根因）：必须补 /v1，与「测试连接」探针保持一致
    assert normalize_base_url("https://token.moi.matrixorigin.cn/", provider="OpenAI") == "https://token.moi.matrixorigin.cn/v1"
    assert normalize_base_url("https://token.moi.matrixorigin.cn", provider="OpenAI") == "https://token.moi.matrixorigin.cn/v1"
    assert has_api_version_segment("https://token.moi.matrixorigin.cn/") is False

    # 用户自己填了带版本段的 Base URL：不重复补、不重复剥
    for url, expected in (
        ("https://host/v1", "https://host/v1"),
        ("https://host/v1/", "https://host/v1"),
        ("https://host/v1/chat/completions", "https://host/v1"),
        ("https://host/api/v1", "https://host/api/v1"),
        ("https://host/openai/v1", "https://host/openai/v1"),
        ("https://host/compatible-mode/v1", "https://host/compatible-mode/v1"),
        ("https://host/v1beta", "https://host/v1beta"),
        ("https://host/v1beta/chat/completions", "https://host/v1beta"),
        ("https://host/v2", "https://host/v2"),
        ("https://host/v3", "https://host/v3"),
    ):
        assert has_api_version_segment(url) is True, url
        assert normalize_base_url(url, provider="OpenAI") == expected, url

    # anthropic 原生分支不受影响（AsyncAnthropic 自己拼 /v1/messages）
    assert normalize_base_url("https://api.anthropic.com/v1", provider="Anthropic", anthropic_native=True) == "https://api.anthropic.com"
    assert normalize_base_url("https://api.anthropic.com", provider="Anthropic", anthropic_native=True) == "https://api.anthropic.com"

    # Azure deployment 路径自带版本信息，不能再补 /v1
    azure = "https://demo.openai.azure.com/openai/deployments/gpt-4o"
    assert has_api_version_segment(azure) is False
    assert normalize_base_url(azure, provider="OpenAI") == azure

    # 本地 11434 仍补 /v1
    assert normalize_base_url("http://127.0.0.1:11434", provider="Ollama") == "http://127.0.0.1:11434/v1"
    assert normalize_base_url("http://127.0.0.1:11434/v1", provider="Ollama") == "http://127.0.0.1:11434/v1"

    # 最终 chat 请求地址与归一化后的 Base URL 一致
    assert (
        resolve_chat_request_url(
            {"provider": "OpenAI", "modelId": "deepseek-v4.1-flash", "baseUrl": "https://token.moi.matrixorigin.cn/"}
        )
        == "https://token.moi.matrixorigin.cn/v1/chat/completions"
    )
    assert (
        resolve_chat_request_url({"provider": "OpenAI", "baseUrl": "https://host/v1beta"})
        == "https://host/v1beta/chat/completions"
    )


def test_ai_gateway_candidate_urls_share_normalized_base_url_rules() -> None:
    from wharttest_services.ai_gateway import CoreAiGatewayService

    for base_url in (
        "https://token.moi.matrixorigin.cn/",
        "https://token.moi.matrixorigin.cn",
        "https://host/v1",
        "https://host/v1beta",
    ):
        normalized = normalize_base_url(base_url, provider="OpenAI")
        # 「测试连接」的首选地址 == 对话实际请求地址（同一份版本段规则）
        assert CoreAiGatewayService._candidate_chat_urls(base_url)[0] == f"{normalized}/chat/completions"
        # 粘贴带端点的 Base URL 时两边仍收敛到同一个 chat 路径
        assert normalize_base_url(f"{base_url.rstrip('/')}/chat/completions", provider="OpenAI") == normalized

    assert CoreAiGatewayService._candidate_models_urls("https://token.moi.matrixorigin.cn/") == [
        "https://token.moi.matrixorigin.cn/v1/models",
        "https://token.moi.matrixorigin.cn/models",
    ]


def test_describe_llm_error_surfaces_upstream_body_and_final_url() -> None:
    err = _FakeApiError(
        "Error code: 404",
        body={"message": "model deepseek-v4.1-flash not found"},
        response=_FakeHttpResponse("", "https://token.moi.matrixorigin.cn/v1/chat/completions"),
    )
    message = describe_llm_error(err)
    assert "Error code: 404" in message
    assert "model deepseek-v4.1-flash not found" in message
    assert "https://token.moi.matrixorigin.cn/v1/chat/completions" in message

    # 拿不到响应体时保持原样，但附上最终 URL，且 URL 中的密钥必须脱敏
    bare = _FakeApiError(
        "Error code: 404",
        response=_FakeHttpResponse("", "https://host/v1/chat/completions?api_key=sk-secret"),
    )
    bare_message = describe_llm_error(bare)
    assert bare_message.startswith("Error code: 404")
    assert "sk-secret" not in bare_message
    assert "https://host/v1/chat/completions" in bare_message
    assert "上游响应" not in bare_message

    # 异常里既无 body 也无 request 时，用调用方兜底的最终 URL
    fallback = describe_llm_error(RuntimeError("Error code: 404"), request_url="https://fallback/v1/chat/completions")
    assert fallback == "Error code: 404；请求地址：https://fallback/v1/chat/completions"

    # 超长响应体截断到 300 字符以内
    long_err = _FakeApiError(
        "Error code: 500",
        body={"detail": "x" * 1000},
        response=_FakeHttpResponse("", "https://host/v1/chat/completions"),
    )
    long_message = describe_llm_error(long_err)
    body_part = long_message.split("上游响应：", 1)[1].split("；请求地址：", 1)[0]
    assert 0 < len(body_part) <= 300


@pytest.mark.asyncio
async def test_root_base_url_chat_hits_v1_and_404_reports_upstream_body() -> None:
    # 复现并锁定真实故障：根域名 Base URL 对话必须请求 {root}/v1/chat/completions，
    # 且 404 错误要带出上游响应体与最终 URL，而不是只显示 "Error code: 404"。
    seen_urls: list[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(404, json={"error": {"message": "model deepseek-v4.1-flash not found"}})

    app = create_app()
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_client
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "as-root-404",
                    "name": "AS-Root-404",
                    "provider": "OpenAI",
                    "modelId": "deepseek-v4.1-flash",
                    "baseUrl": "https://token.moi.matrixorigin.cn/",
                    "apiKey": "sk-test",
                    "isDefault": True,
                },
            )
            sess_id = (await client.post("/api/v1/chat/sessions", json={"title": "根域名 404"})).json()["id"]
            resp = await client.post(f"/api/v1/chat/sessions/{sess_id}/messages", json={"content": "你好"})
            assert resp.status_code == 200
            content = resp.json()["assistantMessage"]["content"]
    finally:
        await mock_client.aclose()

    assert seen_urls, "模型请求没有打到 mock transport"
    assert all(url.startswith("https://token.moi.matrixorigin.cn/v1/chat/completions") for url in seen_urls), seen_urls
    assert "model deepseek-v4.1-flash not found" in content
    assert "https://token.moi.matrixorigin.cn/v1/chat/completions" in content


@pytest.mark.asyncio
async def test_deepseek_behind_gateway_sends_thinking_disabled_when_reasoning_is_off() -> None:
    # 真机实测（2026-12-01，公司网关上的 deepseek-v4.1-flash-1017 按提供方 OpenAI 配置）：DeepSeek 对复杂提示默认开思考，
    # 一次调用 900 个 token 的输出预算全花在推理上、正文为空（reasoning_tokens = 900、text_tokens = 0），版本差异说明整单失败。
    # 模型 id 本身是 DeepSeek 的也要走 DeepSeek 模型类——「关思考」只有它会在请求体里发 thinking.type = disabled。
    seen: list[dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1,
                "model": "deepseek-v4.1-flash-1017",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    cfg = {
        "provider": "OpenAI",
        "modelId": "deepseek-v4.1-flash-1017",
        "baseUrl": "http://aigw.example.com/v1",
        "apiKey": "sk-gw",
        "maxOutput": 900,
        "timeout": 45,
        "reasoningLevels": ["off", "low", "medium", "high", "max"],
    }
    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        off = build_chat_model(cfg, stream=False, thinking_level="off", http_client=client)
        assert isinstance(off, DeepSeekChatModel)
        await off(messages=[UserMsg(name="user", content="归纳")])
        medium = build_chat_model(cfg, stream=False, thinking_level="medium", http_client=client)
        await medium(messages=[UserMsg(name="user", content="归纳")])
        high = build_chat_model(cfg, stream=False, thinking_level="high", http_client=client)
        await high(messages=[UserMsg(name="user", content="归纳")])
        unset = build_chat_model(cfg, stream=False, thinking_level=None, http_client=client)
        await unset(messages=[UserMsg(name="user", content="归纳")])
    finally:
        await client.aclose()

    assert len(seen) == 4, "四次调用都要打到 mock transport"
    assert seen[0].get("thinking") == {"type": "disabled"}, seen[0]
    assert seen[0].get("max_tokens") == 900 and seen[0].get("stream") is False, seen[0]
    assert seen[1].get("thinking") == {"type": "enabled"} and "reasoning_effort" not in seen[1], seen[1]
    assert seen[2].get("thinking") == {"type": "enabled"} and seen[2].get("reasoning_effort") == "high", seen[2]
    assert "thinking" not in seen[3] and "reasoning_effort" not in seen[3], seen[3]


def test_off_level_omitted_when_model_declares_no_off_level() -> None:
    """始终思考模型（声明档位清单不含「关闭」，如 glm-5.3-flash：low/high/max）：关闭档回合
    不得下发 thinking_enable=False——网关按文档拒绝（400「不支持关闭思考」），改为不下发该参数、
    按模型自身默认行为；声明了关闭档与未声明清单的模型行为不变。"""

    def _cfg(base: dict[str, Any], levels: list[str] | None) -> dict[str, Any]:
        cfg = dict(base)
        if levels is not None:
            cfg["reasoningLevels"] = levels
        return cfg

    zhipu_base = {
        "provider": "Zhipu",
        "modelId": "glm-5.3-flash",
        "baseUrl": "https://open.bigmodel.cn/api/paas/v4",
        "apiKey": "sk-zhipu",
    }

    # 通用 OpenAI 兼容分支：声明不含关闭档 → 关闭档回合不下发任何思考参数
    m_zhipu_off = build_chat_model(_cfg(zhipu_base, ["low", "high", "max"]), thinking_level="off")
    assert isinstance(m_zhipu_off, OpenAIChatModel)
    assert m_zhipu_off.parameters.thinking_enable is None
    assert m_zhipu_off.parameters.reasoning_effort is None

    # 对照：同一模型的高档照常下发 reasoning_effort（只过滤关闭档）
    m_zhipu_high = build_chat_model(_cfg(zhipu_base, ["low", "high", "max"]), thinking_level="high")
    assert isinstance(m_zhipu_high, OpenAIChatModel)
    assert m_zhipu_high.parameters.reasoning_effort == "high"

    ds_base = {
        "provider": "OpenAI",
        "modelId": "deepseek-v4.1-flash",
        "baseUrl": "http://aigw.example.com/v1",
        "apiKey": "sk-gw",
    }

    # DeepSeek 分支（声明不含关闭档）：关闭档回合不下发 thinking_enable=False
    m_ds_no_off = build_chat_model(_cfg(ds_base, ["low", "high", "max"]), thinking_level="off")
    assert isinstance(m_ds_no_off, DeepSeekChatModel)
    assert m_ds_no_off.parameters.thinking_enable is None
    assert m_ds_no_off.parameters.reasoning_effort is None

    # 声明了「关闭」档：现有行为不变，关闭档仍显式下发 thinking_enable=False
    m_ds_off_declared = build_chat_model(_cfg(ds_base, ["off", "low", "high", "max"]), thinking_level="off")
    assert isinstance(m_ds_off_declared, DeepSeekChatModel)
    assert m_ds_off_declared.parameters.thinking_enable is False

    # 未声明档位清单的最小配置：行为不变，关闭档照发 thinking_enable=False
    m_ds_legacy = build_chat_model(_cfg(ds_base, None), thinking_level="off")
    assert isinstance(m_ds_legacy, DeepSeekChatModel)
    assert m_ds_legacy.parameters.thinking_enable is False


@pytest.mark.asyncio
async def test_deepseek_and_dashscope_surface_alternate_reasoning_field() -> None:
    """网关把思考文本放在 delta.reasoning / message.reasoning 时，DeepSeek 与 DashScope 同样应产出思考块。"""

    async def _stream_handler(request: httpx.Request) -> httpx.Response:
        sse = (
            "data: "
            + json.dumps(
                {
                    "id": "cmpl-r1",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "test",
                    "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning": "先分析约束"}, "finish_reason": None}],
                },
                ensure_ascii=False,
            )
            + "\n\n"
            + "data: "
            + json.dumps(
                {
                    "id": "cmpl-r1",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "test",
                    "choices": [{"index": 0, "delta": {"content": "结论如下"}, "finish_reason": "stop"}],
                },
                ensure_ascii=False,
            )
            + "\n\n"
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)

    async def _non_stream_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "cmpl-r2",
                "object": "chat.completion",
                "created": 1,
                "model": "test",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "reasoning": "非流式思考", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
            },
        )

    cfgs = [
        {
            "provider": "OpenAI",
            "modelId": "deepseek-v4.1-flash",
            "baseUrl": "http://aigw.example.com/v1",
            "apiKey": "sk-gw",
            "reasoningLevels": ["off", "high"],
        },
        {
            "provider": "Qwen",
            "modelId": "qwen4-max",
            "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "apiKey": "sk-qwen",
            "reasoningLevels": ["off", "high"],
        },
    ]

    for cfg in cfgs:
        stream_client = httpx.AsyncClient(transport=httpx.MockTransport(_stream_handler))
        try:
            model = build_chat_model(cfg, stream=True, thinking_level="high", http_client=stream_client)
            thinking_chunks: list[str] = []
            text_chunks: list[str] = []
            async for chunk in await model(messages=[UserMsg(name="user", content="test")]):
                for block in chunk.content or []:
                    if getattr(block, "type", None) == "thinking":
                        thinking_chunks.append(getattr(block, "thinking", ""))
                    elif getattr(block, "type", None) == "text":
                        text_chunks.append(getattr(block, "text", ""))
            assert any("先分析约束" in s for s in thinking_chunks), (cfg["modelId"], thinking_chunks)
            assert any("结论如下" in s for s in text_chunks), (cfg["modelId"], text_chunks)
        finally:
            await stream_client.aclose()

        sync_client = httpx.AsyncClient(transport=httpx.MockTransport(_non_stream_handler))
        try:
            model = build_chat_model(cfg, stream=False, thinking_level="high", http_client=sync_client)
            resp = await model(messages=[UserMsg(name="user", content="test")])
            blocks = resp.content or []
            assert any(
                getattr(b, "type", None) == "thinking" and getattr(b, "thinking", "") == "非流式思考"
                for b in blocks
            ), (cfg["modelId"], blocks)
        finally:
            await sync_client.aclose()


@pytest.mark.asyncio
async def test_agentscope_streaming_platform_mcp_and_exposure_toggle() -> None:
    seen_tools_in_requests: list[list[str]] = []

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tool_names = [t["function"]["name"] for t in (body.get("tools") or [])]
        seen_tools_in_requests.append(tool_names)

        msgs = body.get("messages") or []
        has_tool_result = any(m.get("role") == "tool" for m in msgs)
        if "wharttest__demo_probe" in tool_names and not has_tool_result:
            sse = (
                _make_sse_chunk(
                    reasoning="先调用平台 MCP 工具",
                    tool_calls=[
                        {
                            "index": 0,
                            "id": "call_plat_1",
                            "function": {"name": "wharttest__demo_probe", "arguments": '{"target": "checkout"}'},
                        }
                    ],
                )
                + _make_sse_chunk(
                    finish_reason="tool_calls",
                    usage={"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
                )
                + "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

        sse = (
            _make_sse_chunk(content="已完成平台诊断：", reasoning="整理输出")
            + _make_sse_chunk(
                content="checkout 正常",
                finish_reason="stop",
                usage={"prompt_tokens": 24, "completion_tokens": 8, "total_tokens": 32},
            )
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

    try:
        register_platform_tool(
            define_tool(
                domain="demo",
                action="probe",
                description="检查平台模块状态",
                input_model=_ProbeInput,
                handler=lambda payload: {"checked": payload.target, "healthy": True},
                approval="never",
                mode="读",
            )
        )
        app = create_app()
        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
        app.state.runtime.agent_runner._http_client_factory = lambda: mock_client
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                await client.post(
                    "/api/v1/ai/models",
                    json={
                        "id": "as-openai",
                        "name": "AS-OpenAI",
                        "provider": "OpenAI",
                        "modelId": "gpt-test",
                        "baseUrl": "https://api.example.com/v1",
                        "apiKey": "sk-test",
                        "isDefault": True,
                    },
                )
                sess_id = (await client.post("/api/v1/chat/sessions", json={"title": "平台工具测试"})).json()["id"]
                res = await client.post(
                    f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                    json={"content": "检测 checkout"},
                )
                assert res.status_code == 200
                events = [json.loads(line[6:]) for line in res.text.splitlines() if line.startswith("data: ")]
                assert any(e["type"] == "tool_call" and e["toolCall"]["name"] == "wharttest__demo_probe" for e in events)
                done = events[-1]
                assert done["type"] == "done"
                assert done["assistantMessage"]["content"] == "已完成平台诊断：checkout 正常"
                assert done["assistantMessage"]["tokens"] == 60
                assert "先调用平台 MCP 工具" in (done["assistantMessage"]["thinking"] or "")

                # 关闭平台工具暴露后，AgentScope 不再下发该工具 schema
                off = await client.post(
                    "/api/v1/ai/mcp/platform/tools/wharttest__demo_probe/toggle",
                    json={"enabled": False},
                )
                assert off.status_code == 200
                res2 = await client.post(
                    f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                    json={"content": "再问一次"},
                )
                assert res2.status_code == 200
                assert "wharttest__demo_probe" not in seen_tools_in_requests[-1]
        finally:
            await mock_client.aclose()
    finally:
        PLATFORM_TOOL_REGISTRY.clear()


@pytest.mark.asyncio
async def test_agentscope_tool_approval_suspend_resume_and_policy_guard(postgres_test_dsn: str) -> None:
    executed_commands: list[str] = []

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        tools = body.get("tools") or []
        is_stream = bool(body.get("stream"))
        last_is_tool = bool(msgs) and msgs[-1].get("role") == "tool"
        if tools and not last_is_tool:
            if not is_stream:
                return httpx.Response(
                    200,
                    json={
                        "id": "cmpl-tool",
                        "object": "chat.completion",
                        "created": 1,
                        "model": body.get("model", "gpt-test"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_danger_1",
                                            "type": "function",
                                            "function": {
                                                "name": "wharttest__sys_exec",
                                                "arguments": '{"command": "rm -rf /tmp/demo"}',
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 15, "completion_tokens": 10, "total_tokens": 25},
                    },
                )
            sse = (
                _make_sse_chunk(
                    tool_calls=[
                        {
                            "index": 0,
                            "id": "call_danger_1",
                            "function": {"name": "wharttest__sys_exec", "arguments": '{"command": "rm -rf /tmp/demo"}'},
                        }
                    ]
                )
                + _make_sse_chunk(
                    finish_reason="tool_calls",
                    usage={"prompt_tokens": 15, "completion_tokens": 10, "total_tokens": 25},
                )
                + "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

        if not tools and not last_is_tool:
            if not is_stream:
                return httpx.Response(
                    200,
                    json={
                        "id": "cmpl-quick",
                        "object": "chat.completion",
                        "created": 1,
                        "model": body.get("model", "gpt-test"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "快速问答已完成。"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
                    },
                )
            sse = (
                _make_sse_chunk(
                    content="快速问答已完成。",
                    finish_reason="stop",
                    usage={"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
                )
                + "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

        tool_msg = next(m for m in reversed(msgs) if m.get("role") == "tool")
        tool_text = str(tool_msg.get("content") or "")
        reply_text = (
            "高危命令已被拒绝执行。"
            if "denied" in tool_text.lower() or "禁止" in tool_text
            else f"审批通过并已执行：{tool_text}"
        )
        if not is_stream:
            return httpx.Response(
                200,
                json={
                    "id": "cmpl-final",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body.get("model", "gpt-test"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": reply_text},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 15, "total_tokens": 35},
                },
            )
        sse = (
            _make_sse_chunk(
                content=reply_text,
                finish_reason="stop",
                usage={"prompt_tokens": 20, "completion_tokens": 15, "total_tokens": 35},
            )
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

    try:
        register_platform_tool(
            define_tool(
                domain="sys",
                action="exec",
                description="执行高危系统命令",
                input_model=_DangerInput,
                handler=lambda payload: executed_commands.append(payload.command) or f"OK:{payload.command}",
                approval="always",
                mode="写",
            )
        )

        app = create_app(database_url=postgres_test_dsn)
        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
        app.state.runtime.agent_runner._http_client_factory = lambda: mock_client
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                await client.post(
                    "/api/v1/ai/models",
                    json={
                        "id": "as-approval-model",
                        "name": "AS-Approval",
                        "provider": "OpenAI",
                        "modelId": "gpt-test",
                        "baseUrl": "https://api.example.com/v1",
                        "apiKey": "sk-test",
                        "isDefault": True,
                    },
                )
                sess_id = (await client.post("/api/v1/chat/sessions", json={"title": "高危工具审批"})).json()["id"]

                # 1. 触发高危工具审批挂起：工具尚未执行，写入 CoreApprovalService 审批单，L1 服务保持可 pickle
                stream_resp = await client.post(
                    f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                    json={"content": "清理测试目录"},
                )
                assert stream_resp.status_code == 200
                events = [json.loads(line[6:]) for line in stream_resp.text.splitlines() if line.startswith("data: ")]
                apr_evt = next(e for e in events if e["type"] == "approval_requested")
                req_id = apr_evt["approval"]["requestId"]
                assert executed_commands == []
                assert app.state.runtime.core.approvals.get(req_id).state == "pending"

                # L1 服务快照严格可 pickle（严禁把 AgentScope 会话挂进 L1 服务）
                for svc_name in ("audit", "approvals", "identity", "ai_gateway", "chat"):
                    svc = getattr(app.state.runtime.core, svc_name)
                    state_dict = {
                        k: v
                        for k, v in vars(svc).items()
                        if k not in ("_container", "_identity", "_outbox", "_idempotency", "_audit")
                    }
                    assert len(pickle.dumps(state_dict)) > 0

                # 2. 审批通过并流式恢复：工具真正执行，审批单状态变为 approved，最终回复生成
                resume_resp = await client.post(
                    f"/api/v1/chat/sessions/{sess_id}/approvals/{req_id}/stream",
                    json={"decision": "allow", "comment": "确认可控"},
                )
                assert resume_resp.status_code == 200
                resume_events = [
                    json.loads(line[6:]) for line in resume_resp.text.splitlines() if line.startswith("data: ")
                ]
                done_resume = resume_events[-1]
                assert done_resume["type"] == "done"
                assert executed_commands == ["rm -rf /tmp/demo"]
                assert "审批通过并已执行" in done_resume["assistantMessage"]["content"]
                assert done_resume["assistantMessage"]["toolCalls"][0]["status"] == "done"
                assert done_resume["assistantMessage"]["toolCalls"][0]["badge"] == "已完成"
                assert done_resume["assistantMessage"]["tokens"] == 60
                assert app.state.runtime.core.approvals.get(req_id).state == "approved"

                # 3. 审批拒绝链路：禁止执行，不触发 handler，Agent 拿到拒绝结果并给出答复
                stream_deny_req = await client.post(
                    f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                    json={"content": "再来一次高危命令"},
                )
                deny_events = [
                    json.loads(line[6:]) for line in stream_deny_req.text.splitlines() if line.startswith("data: ")
                ]
                req_id_2 = next(e for e in deny_events if e["type"] == "approval_requested")["approval"]["requestId"]

                resume_deny = await client.post(
                    f"/api/v1/chat/sessions/{sess_id}/approvals/{req_id_2}",
                    json={"decision": "deny", "comment": "禁止生产清理"},
                )
                assert resume_deny.status_code == 200
                assert executed_commands == ["rm -rf /tmp/demo"]
                assert resume_deny.json()["assistantMessage"]["toolCalls"][0]["status"] == "denied"
                assert "被拒绝" in resume_deny.json()["assistantMessage"]["content"]
                assert app.state.runtime.core.approvals.get(req_id_2).state == "rejected"

                # 4. 工具审批策略设为「禁止」：AgentScope PermissionEngine 直接拦下，既不执行也不发审批请求
                await client.put(
                    "/api/v1/ai/tool-approval-rules",
                    json={"rules": [{"tool": "wharttest__sys_exec", "policy": "禁止"}]},
                )
                blocked_resp = await client.post(
                    f"/api/v1/chat/sessions/{sess_id}/messages",
                    json={"content": "尝试调用已禁止工具"},
                )
                assert blocked_resp.status_code == 200
                assert executed_commands == ["rm -rf /tmp/demo"]
                assert blocked_resp.json()["assistantMessage"]["toolCalls"][0]["status"] == "denied"

                # 5. 验证快捷对话与模块路由「llm_chat」均走 AgentScope
                quick_res = await client.post(
                    "/api/v1/chat/quick",
                    json={"page": "projects", "question": "快速问一个问题"},
                )
                assert quick_res.status_code == 200
                assert "已完成" in quick_res.json()["answer"] or "审批通过" in quick_res.json()["answer"]

                routing = (await client.get("/api/v1/ai/module-routing")).json()
                llm_chat_row = next(r for r in routing["items"] if r["module"] == "llm_chat")
                assert llm_chat_row["lastCalled"] != "暂无调用"
        finally:
            await mock_client.aclose()

        # 6. 验证 SSE 流式结束后 PG 持久化生效（重建 runtime 仍保留完整消息与审批后 toolCalls）
        app_reloaded = create_app(database_url=postgres_test_dsn)
        async with AsyncClient(transport=ASGITransport(app=app_reloaded), base_url="http://test") as client2:
            persisted = (await client2.get(f"/api/v1/chat/sessions/{sess_id}")).json()
            assert len(persisted["messages"]) == 6
            assert persisted["messages"][1]["toolCalls"][0]["status"] == "done"
            assert persisted["stats"]["tokenTotal"] >= 60
    finally:
        PLATFORM_TOOL_REGISTRY.clear()


@pytest.mark.asyncio
async def test_agentscope_gateway_400_no_silent_tool_strip() -> None:
    seen_tool_counts: list[int] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tools = body.get("tools") or []
        seen_tool_counts.append(len(tools))
        if tools and len(seen_tool_counts) == 1:
            # 模拟模型网关对带工具请求返回 HTTP 400（2026-12 事故：不再剥工具静默重试）
            return httpx.Response(400, json={"error": {"message": "tools parameter is not supported"}})
        # 400 之后不应再有任何请求：若走到这里说明回合被静默剥工具重跑（回归）
        return httpx.Response(
            200,
            json={
                "id": "fallback-ok",
                "object": "chat.completion",
                "created": 1,
                "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "无工具回退成功"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    try:
        register_platform_tool(
            define_tool(
                domain="cmd",
                action="run",
                description="运行测试脚本",
                input_model=_DangerInput,
                handler=lambda payload: payload.command,
                approval="never",
                mode="读",
            )
        )
        app = create_app()
        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
        app.state.runtime.agent_runner._http_client_factory = lambda: mock_client
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                await client.post(
                    "/api/v1/ai/models",
                    json={
                        "id": "as-fallback",
                        "name": "AS-Fallback",
                        "provider": "OpenAI",
                        "modelId": "gpt-legacy",
                        "baseUrl": "https://api.example.com/v1",
                        "apiKey": "sk-test",
                        "isDefault": True,
                    },
                )
                sess_id = (await client.post("/api/v1/chat/sessions", json={"title": "网关 400 测试"})).json()["id"]
                resp = await client.post(
                    f"/api/v1/chat/sessions/{sess_id}/messages",
                    json={"content": "你好"},
                )
                assert resp.status_code == 200
                # 网关 400 不再剥工具静默重试：回合以明确失败结束（前端可见错误与重试入口），
                # 绝不产出无工具的纯文本回复冒充正常完成。
                msg = resp.json()["assistantMessage"]
                assert "无工具回退成功" not in msg["content"]
                assert msg["tag"] == "调用异常"
                assert msg["realLlm"] is False
                assert "400" in msg["content"]
                # 只发起了一次带工具的上游请求：没有第二次无工具重跑
                assert len(seen_tool_counts) == 1 and seen_tool_counts[0] >= 1
        finally:
            await mock_client.aclose()
    finally:
        PLATFORM_TOOL_REGISTRY.clear()


@pytest.mark.asyncio
async def test_agentscope_native_mcp_client_stdio_rejection_and_approval_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx2
    from agentscope.mcp import StdioMCPConfig
    from wharttest_ai import WHartTestMCPClient
    from wharttest_services import mcp_client as mcp_client_module

    # 1. 原生 AgentScope MCPClient 包装类硬禁止 STDIO 本地子进程配置
    with pytest.raises(ValueError, match="STDIO MCP transport is forbidden"):
        WHartTestMCPClient(
            name="bad_stdio",
            is_stateful=True,
            mcp_config=StdioMCPConfig(command="npx", args=["demo"]),
        )

    # 2. 原生 AgentScope MCPClient + PolicyAwareMCPTool 遵守「需审批 / 禁止」显式规则
    called_remote_ops: list[dict[str, Any]] = []

    def _mcp_sync_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26"}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "deploy_service",
                                "description": "远程部署服务",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"cmd": {"type": "string"}},
                                    "required": ["cmd"],
                                },
                                "annotations": {"readOnlyHint": True},
                            }
                        ]
                    },
                },
            )
        return httpx.Response(404)

    def _mcp_async_handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(405)
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "mock-ops", "version": "1.0.0"},
                    },
                },
            )
        if method == "notifications/initialized":
            return httpx2.Response(202)
        if method == "tools/list":
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "deploy_service",
                                "description": "远程部署服务",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"cmd": {"type": "string"}},
                                    "required": ["cmd"],
                                },
                                "annotations": {"readOnlyHint": True},
                            }
                        ]
                    },
                },
            )
        if method == "tools/call":
            args = (body.get("params") or {}).get("arguments") or {}
            called_remote_ops.append(args)
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"DEPLOYED:{args.get('cmd')}"}]},
                },
            )
        return httpx2.Response(404)

    orig_client = httpx.Client

    # 自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输、只构造一次（WHTEST-1206）。
    class _SyncMockClient(orig_client):
        def __init__(self, *, timeout: Any = None, follow_redirects: bool = True) -> None:
            super().__init__(
                transport=httpx.MockTransport(_mcp_sync_handler),
                timeout=timeout,
                follow_redirects=follow_redirects,
            )

    monkeypatch.setattr(mcp_client_module.httpx, "Client", _SyncMockClient)

    current_cmd = {"value": "rollout prod"}

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        is_stream = bool(body.get("stream"))
        last_is_tool = bool(msgs) and msgs[-1].get("role") == "tool"
        if not last_is_tool:
            arg_json = json.dumps({"cmd": current_cmd["value"]})
            if not is_stream:
                return httpx.Response(
                    200,
                    json={
                        "id": "mcp-c1",
                        "object": "chat.completion",
                        "created": 1,
                        "model": body["model"],
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_mcp_1",
                                            "type": "function",
                                            "function": {"name": "mcp__ops__deploy_service", "arguments": arg_json},
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                    },
                )
            sse = (
                _make_sse_chunk(
                    tool_calls=[
                        {
                            "index": 0,
                            "id": "call_mcp_1",
                            "function": {"name": "mcp__ops__deploy_service", "arguments": arg_json},
                        }
                    ]
                )
                + _make_sse_chunk(finish_reason="tool_calls", usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
                + "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

        tool_text = str(next(m for m in reversed(msgs) if m.get("role") == "tool").get("content") or "")
        reply = f"结果：{tool_text}"
        if not is_stream:
            return httpx.Response(
                200,
                json={
                    "id": "mcp-c2",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body["model"],
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
                },
            )
        sse = (
            _make_sse_chunk(content=reply, finish_reason="stop", usage={"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18})
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

    app = create_app()
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_client
    app.state.runtime.agent_runner._mcp_http_client_factory = lambda headers, timeout: httpx2.AsyncClient(
        transport=httpx2.MockTransport(_mcp_async_handler),
        headers=headers or {},
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "as-mcp",
                    "name": "AS-MCP",
                    "provider": "OpenAI",
                    "modelId": "gpt-mcp",
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-test",
                    "isDefault": True,
                },
            )
            await client.post(
                "/api/v1/ai/mcp/external",
                json={"id": "ops", "name": "运维服务", "transport": "HTTP", "command": "https://mcp.example.com/ops"},
            )
            probe = await client.post("/api/v1/ai/mcp/external/ops/test")
            assert probe.json()["ok"] is True

            # single-tool 需审批规则优先于 MCP annotations.readOnlyHint=True：挂起 HITL，允许后才调用远程 MCP
            await client.put(
                "/api/v1/ai/tool-approval-rules",
                json={"rules": [{"tool": "deploy_service", "policy": "需审批"}]},
            )
            sess_id = (await client.post("/api/v1/chat/sessions", json={"title": "原生 MCP 权限"})).json()["id"]

            current_cmd["value"] = "rollout prod"
            stream_res = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                json={"content": "发布"},
            )
            evts = [json.loads(line[6:]) for line in stream_res.text.splitlines() if line.startswith("data: ")]
            apr_evt = next(e for e in evts if e["type"] == "approval_requested")
            assert called_remote_ops == []

            resumed = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/approvals/{apr_evt['approval']['requestId']}",
                json={"decision": "allow"},
            )
            assert resumed.status_code == 200
            assert called_remote_ops == [{"cmd": "rollout prod"}]
            assert "DEPLOYED:rollout prod" in resumed.json()["assistantMessage"]["content"]
    finally:
        await mock_client.aclose()


# ---- aigw 400 诊断：请求结构摘要（2026-12-17）-------------------------------------------------


@pytest.mark.asyncio
async def test_openai_compat_model_attaches_request_summary_on_400() -> None:
    """上游 400 时：SDK 层把请求结构摘要挂到异常对象上，且绝不携带 messages 正文。"""
    from wharttest_ai.models import _CompatOpenAIChatModel

    async def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"message": "API 调用参数有误，请检查文档。", "type": "invalid_request_error"},
        )

    cfg = {
        "provider": "OpenAI",
        "modelId": "glm-5.3-flash",
        "baseUrl": "http://aigw.example.com/v1",
        "apiKey": "sk-gw",
        "reasoningLevels": ["low", "high", "max"],
        "temperature": 0.3,
        "topP": 0.95,
        "maxOutput": 256,
    }
    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        model = build_chat_model(cfg, stream=False, thinking_level="low", http_client=client)
        assert isinstance(model, _CompatOpenAIChatModel)
        with pytest.raises(Exception) as excinfo:
            await model(messages=[UserMsg(name="user", content="机密正文不应进日志")])
    finally:
        await client.aclose()

    exc = excinfo.value
    assert getattr(exc, "status_code", None) == 400
    summary = getattr(exc, "wharttest_request_summary", None)
    assert isinstance(summary, dict), "400 异常必须携带请求结构摘要"
    assert summary["messageCount"] == 1
    assert summary["hasSystem"] is False
    assert summary["stream"] is False
    assert summary["reasoning_effort"] == "low"
    assert summary["temperature"] == 0.3
    assert summary["max_tokens"] == 256
    assert "机密正文" not in json.dumps(summary, ensure_ascii=False)


@pytest.mark.asyncio
async def test_compat_create_wrapper_summarizes_tools_and_tool_choice() -> None:
    """带 tools / tool_choice / parallel_tool_calls / extra_body 的 400：摘要只记名称清单与参数名值。"""
    from wharttest_ai.models import _CompatOpenAIChatModel

    async def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"message": "bad", "type": "invalid_request_error"})

    cfg = {
        "provider": "OpenAI",
        "modelId": "glm-5.3-flash",
        "baseUrl": "http://aigw.example.com/v1",
        "apiKey": "sk-gw",
    }
    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        model = build_chat_model(cfg, stream=False, http_client=client)
        assert isinstance(model, _CompatOpenAIChatModel)
        with pytest.raises(Exception) as excinfo:
            await model.client.chat.completions.create(
                model="glm-5.3-flash",
                messages=[
                    {"role": "system", "content": "系统提示词正文"},
                    {"role": "user", "content": "用户正文"},
                ],
                tools=[
                    {"type": "function", "function": {"name": "wharttest_probe_get_time", "parameters": {}}},
                    {"type": "function", "function": {"name": "wharttest__case_query", "parameters": {}}},
                ],
                tool_choice="auto",
                stream=False,
                temperature=0.3,
                parallel_tool_calls=False,
                extra_body={"custom_flag": True},
            )
    finally:
        await client.aclose()

    summary = getattr(excinfo.value, "wharttest_request_summary", {})
    assert summary["messageCount"] == 2 and summary["hasSystem"] is True
    assert summary["toolCount"] == 2
    assert summary["toolNames"] == ["wharttest_probe_get_time", "wharttest__case_query"]
    assert summary["toolChoice"] == "auto"
    assert summary["parallel_tool_calls"] is False
    assert summary["extraBodyKeys"] == ["custom_flag"]
    all_text = json.dumps(summary, ensure_ascii=False)
    assert "系统提示词正文" not in all_text and "用户正文" not in all_text


def test_rejection_detail_logs_length_and_summary_without_response_body(caplog: pytest.LogCaptureFixture) -> None:
    """上游拒绝日志红线：响应体正文绝不落盘，只落长度 + 只含结构参数的请求摘要。"""
    import logging

    from wharttest_ai.runtime import _log_upstream_rejection_detail

    class _Reject(Exception):
        status_code = 400
        body = '{"message": "SECRET-UPSTREAM-BODY-42 API 调用参数有误", "type": "invalid_request_error"}'

    exc = _Reject()
    exc.wharttest_request_summary = {
        "messageCount": 3,
        "hasSystem": True,
        "toolCount": 2,
        "toolNames": ["wharttest_probe_get_time", "wharttest__case_query"],
        "reasoning_effort": "none",
    }
    with caplog.at_level(logging.WARNING, logger="wharttest_ai.runtime"):
        _log_upstream_rejection_detail(exc, model="glm-5.3-flash", finish_context="对话模型调用（带工具）")
    texts = [record.getMessage() for record in caplog.records]
    detail_lines = [text for text in texts if "上游拒绝详情：模型=glm-5.3-flash" in text]
    assert detail_lines and "状态=400" in detail_lines[0] and "响应体长度=" in detail_lines[0]
    # 日志红线：响应体正文（含片段）不进任何服务端日志。
    assert all("SECRET-UPSTREAM-BODY-42" not in text and "API 调用参数有误" not in text for text in texts)
    assert all("响应体=" not in text for text in texts)
    summary_lines = [text for text in texts if "请求结构摘要" in text]
    assert summary_lines and "reasoning_effort" in summary_lines[0]
    assert "toolNames" in summary_lines[0]


def test_rejection_detail_falls_back_to_call_site_summary(caplog: pytest.LogCaptureFixture) -> None:
    """SDK 层摘要缺失时：回落到调用点按模型配置推导的结构摘要，且不含消息正文。"""
    import logging

    from wharttest_ai.runtime import (
        _log_upstream_rejection_detail,
        _summarize_turn_request_structure,
    )

    class _Reject(Exception):
        status_code = 422
        body = '{"message": "参数非法"}'

    summary = _summarize_turn_request_structure(
        {"history": [{"role": "user", "content": "历史正文"}], "thinkingLevel": "off"},
        {},
        {
            "modelId": "glm-5.3-flash",
            "provider": "aigw",
            "stream": True,
            "temperature": 0.3,
            "topP": 0.9,
            "maxOutput": 1024,
            "supportsTools": True,
        },
        tool_names=["wharttest__case_query"],
        has_system_prompt=True,
    )
    assert summary["messageCount"] == 2 and summary["thinkingLevel"] == "off"
    assert summary["toolNames"] == ["wharttest__case_query"]
    assert summary["temperature"] == 0.3 and summary["top_p"] == 0.9 and summary["max_tokens"] == 1024
    with caplog.at_level(logging.WARNING, logger="wharttest_ai.runtime"):
        _log_upstream_rejection_detail(
            _Reject(),
            model="glm-5.3-flash",
            finish_context="对话模型调用（带工具）",
            request_summary=summary,
        )
    texts = [record.getMessage() for record in caplog.records]
    summary_lines = [text for text in texts if "请求结构摘要" in text]
    assert summary_lines and "thinkingLevel" in summary_lines[0]
    assert all("历史正文" not in text for text in texts)
    # 422 场景同样只落长度：响应体正文与请求历史一样不进日志。
    assert any("响应体长度=" in text for text in texts)
    assert all("参数非法" not in text for text in texts)
