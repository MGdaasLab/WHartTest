from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server.app import create_app
from wharttest_services.chat import CoreChatService, format_token_count, parse_token_count

STUB_MODEL_CONFIG = {
    "provider": "OpenAI",
    "baseUrl": "https://api.example.com/v1",
    "apiKey": "test-key",
    "modelId": "stub-model",
    "name": "Stub 模型",
}


def _install_mock_llm(
    app: Any,
    handler: Any,
) -> httpx.AsyncClient:
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: async_client
    return async_client


def _seed_stub_model(app: Any) -> None:
    app.state.runtime.core.ai_gateway.save_model(
        {"id": "stub-model", **STUB_MODEL_CONFIG, "enabled": True, "isDefault": True}
    )


def _openai_completion(text: str, *, prompt_tokens: int, completion_tokens: int, model: str = "stub-model") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-stub",
            "object": "chat.completion",
            "created": 1,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        },
    )


def _openai_stream(
    chunks: list[str],
    *,
    prompt_tokens: int,
    completion_tokens: int,
    model: str = "stub-model",
) -> httpx.Response:
    sse_parts = [
        f"data: {json.dumps({'id': 'c1', 'object': 'chat.completion.chunk', 'created': 1, 'model': model, 'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': piece}}]})}\n\n"
        for piece in chunks
    ]
    final_usage: dict[str, Any] = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    if prompt_tokens or completion_tokens:
        final_usage["usage"] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
    sse_parts.append(f"data: {json.dumps(final_usage)}\n\n")
    sse_parts.append("data: [DONE]\n\n")
    return httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        content="".join(sse_parts).encode("utf-8"),
    )


@pytest.mark.parametrize(
    ("raw", "expected_total", "expected_label"),
    [
        (0, 0, "0"),
        ("0.0K", 0, "0"),
        (523, 523, "523"),
        ("999", 999, "999"),
        (1000, 1000, "1.0K"),
        (1200, 1200, "1.2K"),
        ("18.4K", 18400, "18.4K"),
        ("1.28M", 1280000, "1280.0K"),
        ("not-a-number", 0, "0"),
        (None, 0, "0"),
    ],
)
def test_token_count_parse_and_format(raw: object, expected_total: int, expected_label: str) -> None:
    assert parse_token_count(raw) == expected_total
    assert format_token_count(raw) == expected_label


@pytest.mark.asyncio
async def test_send_and_stream_accumulate_session_tokens() -> None:
    # 两次非流式与一次流式分别通过 AgentScope 返回 523 / 1200 / 1200 tokens。
    call_idx = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        body = json.loads(request.content.decode("utf-8"))
        if body.get("stream"):
            return _openai_stream(["打桩", "流式回复"], prompt_tokens=1100, completion_tokens=100)
        if call_idx == 1:
            return _openai_completion("打桩回复", prompt_tokens=500, completion_tokens=23)
        return _openai_completion("打桩回复", prompt_tokens=1100, completion_tokens=100)

    app = create_app()
    _seed_stub_model(app)
    mock_client = _install_mock_llm(app, _handler)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post("/api/v1/chat/sessions", json={"title": "Token 累计"})
            assert created.status_code == 200, created.text
            session_id = created.json()["id"]
            assert created.json()["stats"]["tokens"] == "0"
            assert created.json()["stats"]["tokenTotal"] == 0

            # 非流式发送：本次返回 523 tokens，会话累计从 0 -> 523（整数口径）。
            sent = await client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={"content": "统计这次 token", "modelConfig": STUB_MODEL_CONFIG},
            )
            assert sent.status_code == 200, sent.text
            assert sent.json()["session"]["stats"]["tokens"] == "523"
            assert sent.json()["session"]["stats"]["tokenTotal"] == 523

            # 再发一次：523 + 1200 = 1723 -> "1.7K"。
            sent2 = await client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={"content": "再统计一次", "modelConfig": STUB_MODEL_CONFIG},
            )
            assert sent2.status_code == 200, sent2.text
            assert sent2.json()["session"]["stats"]["tokens"] == "1.7K"
            assert sent2.json()["session"]["stats"]["tokenTotal"] == 1723

            # 会话 detail 与列表返回同一口径。
            detail = (await client.get(f"/api/v1/chat/sessions/{session_id}")).json()
            assert detail["stats"]["tokens"] == "1.7K"
            assert detail["stats"]["tokenTotal"] == 1723
            items = (await client.get("/api/v1/chat/sessions")).json()["items"]
            row = next(item for item in items if item["id"] == session_id)
            assert row["stats"]["tokens"] == "1.7K"
            assert row["stats"]["tokenTotal"] == 1723

            # 流式发送：1723 + 1200 = 2923 -> "2.9K"。
            streamed = await client.post(
                f"/api/v1/chat/sessions/{session_id}/messages/stream",
                json={"content": "流式统计 token", "modelConfig": STUB_MODEL_CONFIG},
            )
            assert streamed.status_code == 200
            events = [
                json.loads(line[6:])
                for line in streamed.text.splitlines()
                if line.startswith("data: ")
            ]
            done = events[-1]
            assert done["type"] == "done"
            assert done["session"]["stats"]["tokens"] == "2.9K"
            assert done["session"]["stats"]["tokenTotal"] == 2923
            # 消息底栏口径：token 数是独立数值字段，tag 不再拼接模型名与 token 文案。
            assert done["assistantMessage"]["tokens"] == 1200
            assert "tag" not in done["assistantMessage"]
            assert sent.json()["assistantMessage"]["tokens"] == 523
            assert "tag" not in sent.json()["assistantMessage"]
    finally:
        await mock_client.aclose()


@pytest.mark.asyncio
async def test_assistant_tag_keeps_only_semantic_status() -> None:
    """成功回复只给数值 tokens；拿不到用量时 tag 退化为「实时响应」，任何情况都不带模型名。"""

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body.get("stream"):
            return _openai_stream(["无用量"], prompt_tokens=0, completion_tokens=0)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-zero",
                "object": "chat.completion",
                "created": 1,
                "model": "stub-model",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "无用量回复"}, "finish_reason": "stop"}],
            },
        )

    app = create_app()
    _seed_stub_model(app)
    mock_client = _install_mock_llm(app, _handler)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post("/api/v1/chat/sessions", json={"title": "Tag 语义"})
            session_id = created.json()["id"]

            sent = await client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={"content": "无用量", "modelConfig": STUB_MODEL_CONFIG},
            )
            assert sent.status_code == 200, sent.text
            assistant = sent.json()["assistantMessage"]
            assert assistant["tokens"] == 0
            assert assistant["tag"] == "实时响应"
            assert "stub-model" not in assistant["tag"]

            streamed = await client.post(
                f"/api/v1/chat/sessions/{session_id}/messages/stream",
                json={"content": "流式无用量", "modelConfig": STUB_MODEL_CONFIG},
            )
            events = [
                json.loads(line[6:])
                for line in streamed.text.splitlines()
                if line.startswith("data: ")
            ]
            stream_assistant = events[-1]["assistantMessage"]
            assert stream_assistant["tokens"] == 0
            assert stream_assistant["tag"] == "实时响应"
            # 模型身份保留在 modelId / sender 字段里，底栏不再展示模型名。
            assert stream_assistant["modelId"] == "stub-model"
    finally:
        await mock_client.aclose()


def test_normalize_message_meta_splits_legacy_reply_tag() -> None:
    """旧数据的「模型 · N tokens」在读取时拆成 tokens 字段，tag 只留语义状态。"""
    service = CoreChatService()

    legacy_tokens = {"role": "assistant", "tag": "glm-5.3-flash · 523 tokens"}
    service._normalize_message_meta(legacy_tokens)
    assert legacy_tokens["tokens"] == 523
    assert "tag" not in legacy_tokens

    legacy_realtime = {"role": "assistant", "tag": "DeepSeek-V4 · 实时响应"}
    service._normalize_message_meta(legacy_realtime)
    assert legacy_realtime["tag"] == "实时响应"
    assert "tokens" not in legacy_realtime

    # 语义 tag 原样保留，不被误拆。
    for semantic in ("未配置 API Key", "调用异常", "已引用 2 个来源", "含代码"):
        msg = {"role": "assistant", "tag": semantic}
        service._normalize_message_meta(msg)
        assert msg["tag"] == semantic
        assert "tokens" not in msg


@pytest.mark.asyncio
async def test_seeded_semantic_tags_survive_read_path() -> None:
    """会话列表读接口不会把语义 tag 改成模型名或 token 文案。"""
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        items = (await client.get("/api/v1/chat/sessions")).json()["items"]
        tags = [
            msg["tag"]
            for sess in items
            for msg in sess["messages"]
            if msg.get("role") == "assistant" and msg.get("tag")
        ]
        assert tags, "种子数据里应包含带语义 tag 的 assistant 消息"
        assert all(" tokens" not in tag for tag in tags)
        assert all("DeepSeek" not in tag for tag in tags)


def test_accumulate_keeps_legacy_string_total() -> None:
    """旧会话只有字符串 stats.tokens 时，首次累加不丢历史额度。"""
    service = CoreChatService()
    sess = {"stats": {"tokens": "18.4K"}}
    assert service._accumulate_session_tokens(sess, 523) == "18.9K"
    assert sess["stats"]["tokenTotal"] == 18923
    assert service._accumulate_session_tokens(sess, 0) == "18.9K"

    # 老库里写死的 "0.0K" 在读接口上归一成 "0"。
    legacy_zero = {"stats": {"tokens": "0.0K"}}
    service._normalize_session_stats(legacy_zero)
    assert legacy_zero["stats"]["tokens"] == "0"
    assert legacy_zero["stats"]["tokenTotal"] == 0


@pytest.mark.asyncio
async def test_legacy_string_stats_are_normalized_by_api() -> None:
    """列表 / detail 对旧字符串 stats.tokens 也返回数值字段与统一口径。"""
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        detail = (await client.get("/api/v1/chat/sessions/sess-005")).json()
        assert detail["stats"]["tokens"] == "6.4K"
        assert detail["stats"]["tokenTotal"] == 6400
        items = (await client.get("/api/v1/chat/sessions")).json()["items"]
        row = next(item for item in items if item["id"] == "sess-005")
        assert row["stats"]["tokens"] == "6.4K"
        assert row["stats"]["tokenTotal"] == 6400


@pytest.mark.asyncio
async def test_session_tokens_survive_runtime_reload(postgres_test_dsn: str) -> None:
    """真实落盘：发送消息后重建 runtime，会话 token 累计仍然存在。"""

    async def _handler(request: httpx.Request) -> httpx.Response:
        return _openai_completion("打桩回复", prompt_tokens=500, completion_tokens=23)

    app1 = create_app(database_url=postgres_test_dsn)
    _seed_stub_model(app1)
    mock_client = _install_mock_llm(app1, _handler)
    try:
        async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client1:
            created = await client1.post("/api/v1/chat/sessions", json={"title": "Token 持久化"})
            assert created.status_code == 200, created.text
            session_id = created.json()["id"]
            sent = await client1.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={"content": "落盘统计", "modelConfig": STUB_MODEL_CONFIG},
            )
            assert sent.status_code == 200, sent.text
            assert sent.json()["session"]["stats"]["tokenTotal"] == 523
    finally:
        await mock_client.aclose()

    app2 = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client2:
        detail = await client2.get(f"/api/v1/chat/sessions/{session_id}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["stats"]["tokens"] == "523"
        assert detail.json()["stats"]["tokenTotal"] == 523
        items = (await client2.get("/api/v1/chat/sessions")).json()["items"]
        row = next(item for item in items if item["id"] == session_id)
        assert row["stats"]["tokens"] == "523"
