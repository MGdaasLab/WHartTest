"""项目模型白名单与默认 mode=all 均不可被 modelConfig 覆盖身份/路由（切片 A 回归测试）。

缺陷：
1. 项目策略 models.mode=custom 下，网关已解析出模型时 _resolve_model_config 会把
   客户端 modelConfig 的任意非空字段（id / modelId / baseUrl / apiKey / provider / name）
   覆盖到解析结果上，导致白名单外模型可用、baseUrl 可指向任意端点。
2. 项目策略 models.mode=all 下，客户端 modelConfig 仍可覆盖 baseUrl / apiKey 或在无模型时透传。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server.app import create_app

ALLOWED_BASE_URL = "https://api.deepseek.com/v1"
BLOCKED_BASE_URL = "https://api.openai.com/v1"
EVIL_BASE_URL = "https://evil.example/v1"


def _seed_models(runtime: Any) -> None:
    gw = runtime.core.ai_gateway
    gw.save_model(
        {
            "id": "m-allowed",
            "name": "DeepSeek Allowed",
            "provider": "DeepSeek",
            "modelId": "deepseek-chat",
            "baseUrl": ALLOWED_BASE_URL,
            "apiKey": "sk-secret-allowed-1234",
            "enabled": True,
            "isDefault": False,
        }
    )
    gw.save_model(
        {
            "id": "m-blocked",
            "name": "GPT Blocked",
            "provider": "OpenAI",
            "modelId": "gpt-4o",
            "baseUrl": BLOCKED_BASE_URL,
            "apiKey": "sk-secret-blocked-5678",
            "enabled": True,
            "isDefault": True,
        }
    )


def _install_mock_llm(app: Any) -> tuple[list[httpx.Request], httpx.AsyncClient]:
    captured: list[httpx.Request] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-stub",
                "object": "chat.completion",
                "created": 1,
                "model": "stub-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "打桩回复"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: async_client
    return captured, async_client


async def _create_project(client: AsyncClient, key: str, policy: dict[str, Any] | None) -> None:
    body: dict[str, Any] = {"name": key, "key": key}
    if policy is not None:
        body["policy"] = policy
    created = await client.post("/api/v1/projects", json=body)
    assert created.status_code == 200, created.text
    selected = await client.post(f"/api/v1/projects/{key}/select")
    assert selected.status_code == 200, selected.text


async def _create_session(client: AsyncClient) -> str:
    created = await client.post("/api/v1/chat/sessions", json={"title": "Model Bypass"})
    assert created.status_code == 200, created.text
    return str(created.json()["id"])


def _custom_policy() -> dict[str, Any]:
    return {
        "models": {
            "mode": "custom",
            "allowedModelIds": ["m-allowed"],
            "defaultModelId": "m-allowed",
        }
    }


@pytest.mark.asyncio
async def test_model_config_cannot_switch_to_blocked_model() -> None:
    """用例 1：modelConfig 指定白名单外模型 → 403，且不落任何用户消息。"""
    app = create_app()
    _seed_models(app.state.runtime)
    captured, mock = _install_mock_llm(app)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await _create_project(client, "model-bypass-blocked", _custom_policy())
            session_id = await _create_session(client)
            resp = await client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={
                    "content": "hello",
                    "modelConfig": {"id": "m-blocked", "baseUrl": EVIL_BASE_URL, "apiKey": "k"},
                },
            )
            assert resp.status_code == 403, resp.text
            assert resp.json()["code"] == "model_not_allowed_in_project"
            detail = await client.get(f"/api/v1/chat/sessions/{session_id}")
            assert detail.json()["messageCount"] == 0
            assert captured == []
    finally:
        await mock.aclose()


@pytest.mark.asyncio
async def test_model_config_cannot_override_base_url_or_api_key() -> None:
    """用例 2：只带 baseUrl/apiKey（不带 id）→ 200，但实际路由仍是白名单模型的网关地址。"""
    app = create_app()
    _seed_models(app.state.runtime)
    captured, mock = _install_mock_llm(app)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await _create_project(client, "model-bypass-baseurl", _custom_policy())
            session_id = await _create_session(client)
            resp = await client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={
                    "content": "hello",
                    "modelConfig": {"baseUrl": EVIL_BASE_URL, "apiKey": "k"},
                },
            )
            assert resp.status_code == 200, resp.text
            assert captured, "应当真实发起一次模型调用"
            request_url = str(captured[0].url)
            assert request_url.startswith(ALLOWED_BASE_URL), request_url
            assert "evil.example" not in request_url
            body = json.loads(captured[0].content.decode("utf-8"))
            assert body["model"] == "deepseek-chat"
    finally:
        await mock.aclose()


@pytest.mark.asyncio
async def test_model_config_keeps_non_identity_overrides() -> None:
    """用例 3：白名单内模型 + systemPrompt → 200，且提示词覆盖仍然生效。"""
    app = create_app()
    _seed_models(app.state.runtime)
    captured, mock = _install_mock_llm(app)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await _create_project(client, "model-bypass-prompt", _custom_policy())
            session_id = await _create_session(client)
            resp = await client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={
                    "content": "hello",
                    "modelConfig": {"id": "m-allowed", "systemPrompt": "自定义提示"},
                },
            )
            assert resp.status_code == 200, resp.text
            assert captured, "应当真实发起一次模型调用"
            assert str(captured[0].url).startswith(ALLOWED_BASE_URL)
            raw_body = captured[0].content.decode("utf-8")
            assert "自定义提示" in raw_body
    finally:
        await mock.aclose()


@pytest.mark.asyncio
async def test_unrestricted_project_blocks_base_url_and_api_key_override() -> None:
    """用例 4：默认 mode=all 下，modelConfig 不能覆盖 baseUrl/apiKey，但保留提示词覆盖。"""
    app = create_app()
    _seed_models(app.state.runtime)
    captured, mock = _install_mock_llm(app)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await _create_project(client, "model-bypass-unrestricted", None)
            session_id = await _create_session(client)
            resp = await client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={
                    "content": "hello",
                    "modelConfig": {
                        "id": "m-blocked",
                        "baseUrl": EVIL_BASE_URL,
                        "apiKey": "k",
                        "systemPrompt": "自定义提示",
                    },
                },
            )
            assert resp.status_code == 200, resp.text
            assert captured, "应当真实发起一次模型调用"
            request_url = str(captured[0].url)
            assert request_url.startswith(BLOCKED_BASE_URL), request_url
            assert "evil.example" not in request_url
            assert captured[0].headers.get("authorization") == "Bearer sk-secret-blocked-5678"
            raw_body = captured[0].content.decode("utf-8")
            body = json.loads(raw_body)
            assert body["model"] == "gpt-4o"
            assert "自定义提示" in raw_body
    finally:
        await mock.aclose()


@pytest.mark.asyncio
async def test_unrestricted_project_blocks_baseurl_only_key_exfil() -> None:
    """用例 5：默认 mode=all 下，只带 baseUrl 不带 apiKey 不能把服务端密钥发往任意地址。"""
    app = create_app()
    _seed_models(app.state.runtime)
    captured, mock = _install_mock_llm(app)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await _create_project(client, "model-bypass-exfil", None)
            session_id = await _create_session(client)
            resp = await client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={
                    "content": "hello",
                    "modelConfig": {"baseUrl": EVIL_BASE_URL},
                },
            )
            assert resp.status_code == 200, resp.text
            assert captured, "应当真实发起一次模型调用"
            request_url = str(captured[0].url)
            assert request_url.startswith(BLOCKED_BASE_URL), request_url
            assert "evil.example" not in request_url
    finally:
        await mock.aclose()


@pytest.mark.asyncio
async def test_unrestricted_project_without_gateway_models_does_not_dial_client_model_config() -> None:
    """用例 6：网关未配置任何模型时，mode=all 也不应回落直连客户端 modelConfig。"""
    app = create_app()
    captured, mock = _install_mock_llm(app)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await _create_project(client, "model-bypass-empty-gw", None)
            session_id = await _create_session(client)
            resp = await client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={
                    "content": "hello",
                    "modelConfig": {"baseUrl": EVIL_BASE_URL, "apiKey": "k", "modelId": "gpt-4o"},
                },
            )
            assert resp.status_code == 200, resp.text
            assert captured == []
    finally:
        await mock.aclose()
