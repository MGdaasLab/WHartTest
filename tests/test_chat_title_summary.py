from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app


def _openai_json(content: str, *, model: str, prompt_tokens: int = 12, completion_tokens: int = 8) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": f"cmpl-{model}",
            "object": "chat.completion",
            "created": 1,
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        },
    )


def _openai_sse(content: str, *, model: str, prompt_tokens: int = 12, completion_tokens: int = 8) -> httpx.Response:
    chunk1 = json.dumps(
        {
            "id": "stream-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": model,
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}}],
        }
    )
    chunk2 = json.dumps(
        {
            "id": "stream-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }
    )
    body = f"data: {chunk1}\n\ndata: {chunk2}\n\ndata: [DONE]\n\n"
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body.encode("utf-8"))


@pytest.mark.asyncio
async def test_chat_title_summary_decoupled_from_main_turn_and_deduplicated() -> None:
    calls: list[dict[str, Any]] = []
    summary_started = asyncio.Event()
    summary_gate = asyncio.Event()

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append({"model": body.get("model"), "stream": body.get("stream"), "tools": body.get("tools")})
        if body.get("model") == "gpt-mini":
            summary_started.set()
            await summary_gate.wait()
            return _openai_json("标题：「支付网关 502 排查。」", model="gpt-mini", prompt_tokens=30, completion_tokens=6)
        if body.get("stream"):
            return _openai_sse("建议先检查上游超时与连接池耗尽日志。", model="gpt-chat", prompt_tokens=20, completion_tokens=15)
        return _openai_json("第二轮普通回复", model="gpt-chat", prompt_tokens=18, completion_tokens=6)

    app = create_app()
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_client
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "chat-main",
                    "name": "ChatMain",
                    "provider": "OpenAI",
                    "modelId": "gpt-chat",
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-chat",
                    "isDefault": True,
                },
            )
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "summary-mini",
                    "name": "SummaryMini",
                    "provider": "OpenAI",
                    "modelId": "gpt-mini",
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-mini",
                    "isDefault": False,
                },
            )
            route_res = await client.put(
                "/api/v1/ai/module-routing",
                json={"chat_title_summary": "SummaryMini"},
            )
            assert route_res.status_code == 200

            created = await client.post("/api/v1/chat/sessions", json={"title": "新对话"})
            assert created.status_code == 200
            sess_id = created.json()["id"]

            # 1. 首轮流式对话在总结闸门未放行时也立即结束，不等待 chat_title_summary
            stream_res = await asyncio.wait_for(
                client.post(
                    f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                    json={"content": "支付网关频繁报 502，该从哪几步排查？"},
                ),
                timeout=3.0,
            )
            assert stream_res.status_code == 200
            events = [json.loads(line[6:]) for line in stream_res.text.splitlines() if line.startswith("data: ")]
            done = events[-1]
            assert done["type"] == "done"
            assert done["needsTitleSummary"] is True
            assert done["session"]["autoTitle"] is True
            assert done["session"]["title"] == "支付网关频繁报 502，该从哪几步排查？"[:20]
            assert done["session"]["stats"]["tokenTotal"] == 35
            assert [c["model"] for c in calls] == ["gpt-chat"]

            # 2. 主回复结束后，独立接口并发调用也会按会话去重，只请求一次 gpt-mini
            t1 = asyncio.create_task(client.post(f"/api/v1/chat/sessions/{sess_id}/summarize-title", json={"onlyIfPending": True}))
            t2 = asyncio.create_task(client.post(f"/api/v1/chat/sessions/{sess_id}/summarize-title", json={"onlyIfPending": True}))
            await asyncio.wait_for(summary_started.wait(), timeout=2.0)
            await asyncio.sleep(0.05)
            assert [c["model"] for c in calls] == ["gpt-chat", "gpt-mini"]

            summary_gate.set()
            r1, r2 = await asyncio.gather(t1, t2)
            assert r1.status_code == 200 and r2.status_code == 200
            assert r1.json()["title"] == "支付网关 502 排查"
            assert r2.json()["title"] == "支付网关 502 排查"
            assert "autoTitle" not in r1.json()
            assert [c["model"] for c in calls] == ["gpt-chat", "gpt-mini"]
            assert calls[1]["stream"] is False
            assert not calls[1]["tools"]

            detail = (await client.get(f"/api/v1/chat/sessions/{sess_id}")).json()
            assert detail["title"] == "支付网关 502 排查"
            assert detail["stats"]["tokenTotal"] == 35  # 不混入标题总结 token

            routing = (await client.get("/api/v1/ai/module-routing")).json()
            rows = {r["module"]: r for r in routing["items"]}
            assert rows["llm_chat"]["lastCalled"] != "暂无调用"
            assert rows["chat_title_summary"]["lastCalled"] != "暂无调用"

            # 3. 第二轮主对话直接完成且不再标记 needsTitleSummary
            second = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages",
                json={"content": "继续说说连接池参数"},
            )
            assert second.status_code == 200
            assert second.json()["needsTitleSummary"] is False
            assert second.json()["session"]["title"] == "支付网关 502 排查"
            assert [c["model"] for c in calls] == ["gpt-chat", "gpt-mini", "gpt-chat"]
    finally:
        await mock_client.aclose()


@pytest.mark.asyncio
async def test_auto_title_flag_persists_through_postgres_reload(postgres_test_dsn: str) -> None:
    seen_models: list[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model = str(body.get("model") or "")
        seen_models.append(model)
        if model == "gpt-summary":
            return _openai_json("生产支付接口偶发超时分析", model=model)
        return _openai_json("建议核对慢查询和下游超时设置。", model=model)

    app1 = create_app(database_url=postgres_test_dsn)
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    app1.state.runtime.agent_runner._http_client_factory = lambda: mock_client
    try:
        async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as client1:
            await client1.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-summary",
                    "name": "SummaryModel",
                    "provider": "OpenAI",
                    "modelId": "gpt-summary",
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-s",
                    "isDefault": False,
                },
            )
            await client1.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-default",
                    "name": "DefaultModel",
                    "provider": "OpenAI",
                    "modelId": "gpt-default",
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-d",
                    "isDefault": True,
                },
            )
            await client1.put("/api/v1/ai/module-routing", json={"chat_title_summary": "SummaryModel"})

            # 模拟前端直接发送时先传截断临时标题 + autoTitle=True
            created = await client1.post(
                "/api/v1/chat/sessions",
                json={"title": "帮我分析一下为什么生产环境支付接口偶尔出", "autoTitle": True},
            )
            sess_id = created.json()["id"]

            sent = await client1.post(
                f"/api/v1/chat/sessions/{sess_id}/messages",
                json={"content": "帮我分析一下为什么生产环境支付接口偶尔出现 504 超时？"},
            )
            assert sent.status_code == 200
            assert sent.json()["needsTitleSummary"] is True
            assert sent.json()["session"]["autoTitle"] is True
            assert seen_models == ["gpt-default"]

            summarized = await client1.post(
                f"/api/v1/chat/sessions/{sess_id}/summarize-title",
                json={"onlyIfPending": True},
            )
            assert summarized.status_code == 200
            assert summarized.json()["title"] == "生产支付接口偶发超时分析"
            assert "autoTitle" not in summarized.json()
            assert seen_models == ["gpt-default", "gpt-summary"]
    finally:
        await mock_client.aclose()

    app2 = create_app(database_url=postgres_test_dsn)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client2:
        persisted = (await client2.get(f"/api/v1/chat/sessions/{sess_id}")).json()
        assert persisted["title"] == "生产支付接口偶发超时分析"
        assert "autoTitle" not in persisted
        routing = (await client2.get("/api/v1/ai/module-routing")).json()
        summary_row = next(r for r in routing["items"] if r["module"] == "chat_title_summary")
        assert summary_row["lastCalled"] != "暂无调用"


@pytest.mark.asyncio
async def test_title_summary_graceful_fallback_manual_rename_and_race_protection() -> None:
    fail_summary = {"value": True}
    slow_started = asyncio.Event()
    slow_gate = asyncio.Event()
    gate_enabled = {"value": False}

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model = str(body.get("model") or "")
        if model == "gpt-summary":
            if fail_summary["value"]:
                return httpx.Response(500, json={"error": {"message": "summary upstream down"}})
            if gate_enabled["value"]:
                slow_started.set()
                await slow_gate.wait()
                return _openai_json("迟到的自动总结标题", model=model)
            return _openai_json("订单状态机幂等设计", model=model)
        return _openai_json("可以通过状态流转校验 + 唯一幂等键防重。", model=model)

    app = create_app()
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_client
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "chat-m",
                    "name": "ChatM",
                    "provider": "OpenAI",
                    "modelId": "gpt-chat",
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-1",
                    "isDefault": True,
                },
            )
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "sum-m",
                    "name": "SumM",
                    "provider": "OpenAI",
                    "modelId": "gpt-summary",
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-2",
                    "isDefault": False,
                },
            )
            await client.put("/api/v1/ai/module-routing", json={"chat_title_summary": "SumM"})

            # 1. 总结模型异常：主对话立即可用，onlyIfPending 自动总结优雅保留兜底标题并清除 autoTitle
            s1 = (await client.post("/api/v1/chat/sessions", json={"title": "新对话"})).json()["id"]
            res1 = await client.post(
                f"/api/v1/chat/sessions/{s1}/messages",
                json={"content": "订单状态机怎么保证并发下的幂等性"},
            )
            assert res1.status_code == 200
            assert res1.json()["assistantMessage"]["realLlm"] is True
            assert res1.json()["needsTitleSummary"] is True
            assert res1.json()["session"]["title"] == "订单状态机怎么保证并发下的幂等性"

            auto_fail_safe = await client.post(
                f"/api/v1/chat/sessions/{s1}/summarize-title",
                json={"onlyIfPending": True},
            )
            assert auto_fail_safe.status_code == 200
            assert auto_fail_safe.json()["title"] == "订单状态机怎么保证并发下的幂等性"
            assert "autoTitle" not in auto_fail_safe.json()

            # 显式手动触发（不传 onlyIfPending）：异常仍返回 502；恢复后可成功总结
            explicit_err = await client.post(f"/api/v1/chat/sessions/{s1}/summarize-title")
            assert explicit_err.status_code == 502

            fail_summary["value"] = False
            summarized = await client.post(f"/api/v1/chat/sessions/{s1}/summarize-title")
            assert summarized.status_code == 200
            assert summarized.json()["title"] == "订单状态机幂等设计"

            # 2. 提前手动重命名：onlyIfPending 不调用模型、不覆盖人工标题
            s2 = (await client.post("/api/v1/chat/sessions", json={"title": "新对话"})).json()["id"]
            await client.patch(f"/api/v1/chat/sessions/{s2}", json={"title": "人工固定标题"})
            res2 = await client.post(f"/api/v1/chat/sessions/{s2}/messages", json={"content": "随便问一句"})
            assert res2.status_code == 200
            assert res2.json()["needsTitleSummary"] is False
            assert res2.json()["session"]["title"] == "人工固定标题"

            # 3. 后台总结飞行期间被用户手动重命名：总结返回后不覆盖人工标题
            gate_enabled["value"] = True
            s3 = (await client.post("/api/v1/chat/sessions", json={"title": "新对话"})).json()["id"]
            res3 = await client.post(f"/api/v1/chat/sessions/{s3}/messages", json={"content": "并发重命名测试问题"})
            assert res3.status_code == 200
            assert res3.json()["needsTitleSummary"] is True

            summary_task = asyncio.create_task(
                client.post(f"/api/v1/chat/sessions/{s3}/summarize-title", json={"onlyIfPending": True})
            )
            await asyncio.wait_for(slow_started.wait(), timeout=2.0)

            renamed = await client.patch(f"/api/v1/chat/sessions/{s3}", json={"title": "用户手动覆盖标题"})
            assert renamed.status_code == 200
            assert renamed.json()["title"] == "用户手动覆盖标题"

            slow_gate.set()
            late_resp = await summary_task
            assert late_resp.status_code == 200
            assert late_resp.json()["title"] == "用户手动覆盖标题"
            assert (await client.get(f"/api/v1/chat/sessions/{s3}")).json()["title"] == "用户手动覆盖标题"
    finally:
        await mock_client.aclose()
