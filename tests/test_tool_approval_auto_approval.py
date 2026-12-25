"""AI 自动审批（auto 模式）：工具审批先由一次性模型判定，低风险自动放行、高风险自动拦截、不确定转人工。

覆盖：
1. ``parse_auto_approval_verdict`` 的归一化与 fail-closed（allow 只认 low；high 一律 deny；坏输出转人工）；
2. ``/api/v1/ai/tool-approval-rules`` 通过默认策略 ``defaultPolicy=自动审批`` 驱动；旧独立开关字段不再出现；
3. 流式对话：低风险自动放行并真实执行工具、卡片留下 AI 审批元数据与审计记录；高风险自动拦截不执行；
4. judge 输出不可解析时 fail-closed 回落到人工审批卡，人工允许后照常续跑；
5. 非流式 ``/messages`` 走同一套自动审批并保留响应信封里的 userMessage。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app
from wharttest_services.chat.auto_approval import parse_auto_approval_verdict

_MODEL = {
    "id": "m-auto",
    "name": "Auto-Judge-Model",
    "provider": "OpenAI",
    "modelId": "gpt-auto-test",
    "baseUrl": "https://api.example.com/v1",
    "apiKey": "sk-test",
    "isDefault": True,
}

_SAMPLE_SVG = (
    '<svg viewBox="0 0 100 100" xmlns="http://www.w3.org/2000/svg">'
    '<circle cx="50" cy="50" r="36" fill="#00a0e9"/>'
    "</svg>"
)

_TOOL_ARGS = {
    "name": "自动审批测试形象",
    "renderType": "svg",
    "shape": "free",
    "size": 64,
    "code": _SAMPLE_SVG,
}

_JUDGE_MARKER = "工具调用安全审批员"


def _make_sse_chunk(
    *,
    content: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str | None = None,
    usage: dict[str, int] | None = None,
) -> str:
    delta: dict[str, Any] = {}
    if content:
        delta["content"] = content
    if tool_calls:
        delta["tool_calls"] = tool_calls
    payload: dict[str, Any] = {
        "id": "chatcmpl-auto-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "gpt-auto-test",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _json_reply(content: str, *, tool_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content or None}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "id": "chatcmpl-auto-test",
        "object": "chat.completion",
        "created": 1,
        "model": "gpt-auto-test",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if tool_calls is not None else "stop",
            }
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }


def _tool_call_entry(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "call_auto_1",
        "type": "function",
        "function": {"name": tool_name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def _make_llm_handler(
    judge_text: str,
    seen: dict[str, Any],
    *,
    tool_name: str = "wharttest__quickchat_set_avatar",
    tool_args: dict[str, Any] | None = None,
):
    """Fake OpenAI-compatible endpoint covering streaming/non-streaming chat turns + the judge call."""

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        all_text = "\n".join(str(m.get("content") or "") for m in msgs)
        is_stream = bool(body.get("stream"))
        if _JUDGE_MARKER in all_text:
            seen["judge_calls"] = seen.get("judge_calls", 0) + 1
            seen["judge_body"] = body
            return httpx.Response(200, json=_json_reply(judge_text))
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]
        args = tool_args if tool_args is not None else _TOOL_ARGS
        if not tool_msgs:
            if is_stream:
                sse = (
                    _make_sse_chunk(
                        tool_calls=[
                            {
                                "index": 0,
                                "id": "call_auto_1",
                                "function": {
                                    "name": tool_name,
                                    "arguments": json.dumps(args, ensure_ascii=False),
                                },
                            }
                        ]
                    )
                    + _make_sse_chunk(finish_reason="tool_calls")
                    + "data: [DONE]\n\n"
                )
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=sse.encode(),
                )
            return httpx.Response(200, json=_json_reply("", tool_calls=[_tool_call_entry(tool_name, args)]))
        tool_output = str(tool_msgs[-1].get("content") or "")
        reply = f"工具处理完成：{tool_output[:120]}"
        if is_stream:
            sse = (
                _make_sse_chunk(content=reply, finish_reason="stop")
                + _make_sse_chunk(
                    finish_reason=None,
                    usage={"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
                )
                + "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=sse.encode(),
            )
        return httpx.Response(200, json=_json_reply(reply))

    return _handler


def _sse_events(text: str) -> list[dict[str, Any]]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


def _setup_client(monkeypatch: pytest.MonkeyPatch, handler):
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    app = create_app()
    mock_llm = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_llm
    return app, mock_llm


async def _create_model_and_session(
    client: AsyncClient,
    *,
    auto_config: dict[str, Any] | None,
) -> str:
    model_resp = await client.post("/api/v1/ai/models", json=_MODEL)
    assert model_resp.status_code in (200, 201), model_resp.text
    if auto_config is not None:
        upd = await client.put("/api/v1/ai/tool-approval-rules", json=auto_config)
        assert upd.status_code == 200, upd.text
    sess_resp = await client.post("/api/v1/chat/sessions", json={"title": "auto approval"})
    assert sess_resp.status_code == 200, sess_resp.text
    return sess_resp.json()["id"]


def test_parse_auto_approval_verdict_is_fail_closed() -> None:
    assert parse_auto_approval_verdict(
        '{"risk":"low","decision":"allow","reason":"只读查询"}'
    ) == {"decision": "allow", "risk": "low", "reason": "只读查询"}

    fenced = parse_auto_approval_verdict(
        '```json\n{"risk":"low","decision":"allow","reason":"列目录"}\n```'
    )
    assert fenced["decision"] == "allow"

    # allow 但风险不是 low：不放行，转人工
    assert parse_auto_approval_verdict('{"risk":"medium","decision":"allow","reason":"x"}')[
        "decision"
    ] == "ask"
    assert parse_auto_approval_verdict('{"risk":"unknown","decision":"allow","reason":"x"}')[
        "decision"
    ] == "ask"

    # high 一律拦截（即使模型说 allow / ask）
    assert parse_auto_approval_verdict('{"risk":"high","decision":"allow","reason":"rm -rf"}')[
        "decision"
    ] == "deny"
    assert parse_auto_approval_verdict('{"risk":"high","decision":"ask","reason":"rm -rf"}')[
        "decision"
    ] == "deny"

    # deny 直接拦截
    assert parse_auto_approval_verdict('{"risk":"low","decision":"deny","reason":"x"}')[
        "decision"
    ] == "deny"

    # 解析失败 / 缺字段 / 非法取值一律转人工
    for bad in ("not json", "", '{"risk":"low"}', '{"decision":"allow"}', '{"risk":"low","decision":"maybe"}'):
        verdict = parse_auto_approval_verdict(bad)
        assert verdict["decision"] == "ask"
        assert verdict["risk"] in ("low", "medium", "high", "unknown")


@pytest.mark.asyncio
async def test_tool_approval_rules_roundtrip_auto_approval_default_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        initial = (await client.get("/api/v1/ai/tool-approval-rules")).json()
        assert initial["defaultPolicy"] == "写操作需审批"
        assert "aiAutoApproval" not in initial
        assert "aiAutoApprovalModelId" not in initial

        upd = await client.put(
            "/api/v1/ai/tool-approval-rules",
            json={"defaultPolicy": "自动审批"},
        )
        assert upd.status_code == 200, upd.text
        saved = (await client.get("/api/v1/ai/tool-approval-rules")).json()
        assert saved["defaultPolicy"] == "自动审批"
        assert "aiAutoApproval" not in saved
        assert "aiAutoApprovalModelId" not in saved

        off = await client.put(
            "/api/v1/ai/tool-approval-rules",
            json={"defaultPolicy": "写操作需审批"},
        )
        assert off.status_code == 200, off.text
        reverted = (await client.get("/api/v1/ai/tool-approval-rules")).json()
        assert reverted["defaultPolicy"] == "写操作需审批"


@pytest.mark.asyncio
async def test_auto_approval_low_risk_allows_and_executes_tool_in_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    handler = _make_llm_handler(
        json.dumps({"risk": "low", "decision": "allow", "reason": "用户明确要求保存矢量形象"}, ensure_ascii=False),
        seen,
    )
    app, mock_llm = _setup_client(monkeypatch, handler)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            sid = await _create_model_and_session(
                client,
                auto_config={"defaultPolicy": "自动审批"},
            )
            resp = await client.post(
                f"/api/v1/chat/sessions/{sid}/messages/stream",
                json={"content": "帮我换一个矢量形象"},
            )
            assert resp.status_code == 200, resp.text
            events = _sse_events(resp.text)
            assert not any(e["type"] == "approval_requested" for e in events)
            assert seen["judge_calls"] == 1
            assert "工具调用安全审批员" in json.dumps(seen["judge_body"], ensure_ascii=False)

            cards = [e["toolCall"] for e in events if e.get("type") == "tool_call"]
            assert any(c.get("status") == "ai_reviewing" for c in cards)
            assert any(c.get("status") == "done" for c in cards)

            done = events[-1]
            assert done["type"] == "done"
            assert done["assistantMessage"].get("tag") != "待审批"
            tool_cards = done["assistantMessage"].get("toolCalls") or []
            card = next(c for c in tool_cards if c.get("approvalId"))
            assert card["status"] == "done"
            assert card["approvalSource"] == "ai"
            assert card["approvalDecision"] == "allow"
            assert card["approvalModel"] == "Auto-Judge-Model"
            assert "用户明确要求" in card["approvalReason"]

            cfg = (await client.get("/api/v1/ai/quickchat-config")).json()
            assert cfg["selectedAvatar"]["name"] == "自动审批测试形象"

            approval = app.state.runtime.core.approvals.get(card["approvalId"])
            assert approval.state == "approved"
            assert approval.decision_by == "ai-judge"
    finally:
        await mock_llm.aclose()


@pytest.mark.asyncio
async def test_auto_approval_high_risk_blocks_tool_in_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    handler = _make_llm_handler(
        json.dumps({"risk": "high", "decision": "deny", "reason": "疑似破坏性操作"}, ensure_ascii=False),
        seen,
    )
    app, mock_llm = _setup_client(monkeypatch, handler)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            sid = await _create_model_and_session(client, auto_config={"defaultPolicy": "自动审批"})
            resp = await client.post(
                f"/api/v1/chat/sessions/{sid}/messages/stream",
                json={"content": "帮我换一个矢量形象"},
            )
            assert resp.status_code == 200, resp.text
            events = _sse_events(resp.text)
            assert not any(e["type"] == "approval_requested" for e in events)
            assert seen["judge_calls"] == 1

            done = events[-1]
            assert done["type"] == "done"
            tool_cards = done["assistantMessage"].get("toolCalls") or []
            card = next(c for c in tool_cards if c.get("approvalId"))
            assert card["status"] == "denied"
            assert card["badge"] == "AI 已拦截"
            assert "疑似破坏性操作" in card["output"]
            assert card["approvalSource"] == "ai"
            assert card["approvalDecision"] == "deny"
            assert "疑似破坏性操作" in card["approvalReason"]

            # 工具被拦截，没有真正执行
            cfg = (await client.get("/api/v1/ai/quickchat-config")).json()
            assert cfg["selectedAvatarId"] == "capsule-star"

            approval = app.state.runtime.core.approvals.get(card["approvalId"])
            assert approval.state == "rejected"
            assert approval.decision_by == "ai-judge"
    finally:
        await mock_llm.aclose()


@pytest.mark.asyncio
async def test_auto_approval_falls_back_to_manual_when_judge_output_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    handler = _make_llm_handler("我无法判断（非 JSON 输出）", seen)
    app, mock_llm = _setup_client(monkeypatch, handler)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            sid = await _create_model_and_session(client, auto_config={"defaultPolicy": "自动审批"})
            resp = await client.post(
                f"/api/v1/chat/sessions/{sid}/messages/stream",
                json={"content": "帮我换一个矢量形象"},
            )
            assert resp.status_code == 200, resp.text
            events = _sse_events(resp.text)
            assert seen["judge_calls"] == 1
            req_events = [e for e in events if e["type"] == "approval_requested"]
            assert len(req_events) == 1
            req_id = req_events[0]["toolCall"]["approvalId"]
            statuses = [e["toolCall"].get("status") for e in events if e.get("type") == "tool_call"]
            assert "ai_reviewing" in statuses
            assert "pending_approval" in statuses
            # 尚未执行
            cfg_before = (await client.get("/api/v1/ai/quickchat-config")).json()
            assert cfg_before["selectedAvatarId"] == "capsule-star"

            # 人工允许后照常续跑并执行
            allow = await client.post(
                f"/api/v1/chat/sessions/{sid}/approvals/{req_id}/stream",
                json={"decision": "allow"},
            )
            assert allow.status_code == 200, allow.text
            allow_events = _sse_events(allow.text)
            assert allow_events[-1]["type"] == "done"
            cfg_after = (await client.get("/api/v1/ai/quickchat-config")).json()
            assert cfg_after["selectedAvatar"]["name"] == "自动审批测试形象"
    finally:
        await mock_llm.aclose()


@pytest.mark.asyncio
async def test_auto_approval_handles_subsequent_approval_after_auto_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自动放行第一个工具后，模型在续跑流里再次触发需审批工具：仍走 AI 判定（本次高风险自动拦截）。"""
    seen: dict[str, Any] = {"judge_calls": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        all_text = "\n".join(str(m.get("content") or "") for m in msgs)
        if _JUDGE_MARKER in all_text:
            seen["judge_calls"] = int(seen.get("judge_calls") or 0) + 1
            if seen["judge_calls"] == 1:
                reply = {"risk": "low", "decision": "allow", "reason": "首次保存低风险"}
            else:
                reply = {"risk": "high", "decision": "deny", "reason": "二次调用高风险"}
            return httpx.Response(200, json=_json_reply(json.dumps(reply, ensure_ascii=False)))
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]
        tool_calls_so_far = len(tool_msgs)
        if tool_calls_so_far < 2:
            args = {
                **(_TOOL_ARGS if tool_calls_so_far == 0 else {**_TOOL_ARGS, "name": "第二次形象"}),
            }
            sse = (
                _make_sse_chunk(
                    tool_calls=[
                        {
                            "index": 0,
                            "id": f"call_auto_{tool_calls_so_far + 1}",
                            "function": {
                                "name": "wharttest__quickchat_set_avatar",
                                "arguments": json.dumps(args, ensure_ascii=False),
                            },
                        }
                    ]
                )
                + _make_sse_chunk(finish_reason="tool_calls")
                + "data: [DONE]\n\n"
            )
        else:
            sse = (
                _make_sse_chunk(content="两步都已处理", finish_reason="stop")
                + "data: [DONE]\n\n"
            )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

    app, mock_llm = _setup_client(monkeypatch, _handler)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            sid = await _create_model_and_session(client, auto_config={"defaultPolicy": "自动审批"})
            resp = await client.post(
                f"/api/v1/chat/sessions/{sid}/messages/stream",
                json={"content": "连续换两个形象"},
            )
            assert resp.status_code == 200, resp.text
            events = _sse_events(resp.text)
            assert seen["judge_calls"] == 2
            assert not any(e["type"] == "approval_requested" for e in events)
            done = events[-1]
            assert done["type"] == "done"
            cards = [c for c in (done["assistantMessage"].get("toolCalls") or []) if c.get("approvalId")]
            assert len(cards) == 2
            first, second = sorted(cards, key=lambda c: c.get("status") == "denied")
            assert first["status"] == "done" and first["approvalDecision"] == "allow"
            assert second["status"] == "denied" and second["approvalDecision"] == "deny"
            assert second["badge"] == "AI 已拦截"
            cfg = (await client.get("/api/v1/ai/quickchat-config")).json()
            assert cfg["selectedAvatar"]["name"] == "自动审批测试形象"
    finally:
        await mock_llm.aclose()


@pytest.mark.asyncio
async def test_auto_approval_non_stream_route_allows_and_keeps_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    handler = _make_llm_handler(
        json.dumps({"risk": "low", "decision": "allow", "reason": "低风险保存"}, ensure_ascii=False),
        seen,
    )
    app, mock_llm = _setup_client(monkeypatch, handler)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            sid = await _create_model_and_session(client, auto_config={"defaultPolicy": "自动审批"})
            resp = await client.post(
                f"/api/v1/chat/sessions/{sid}/messages",
                json={"content": "帮我换一个矢量形象"},
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body.get("userMessage"), body
            assert seen["judge_calls"] == 1
            tool_cards = body["assistantMessage"].get("toolCalls") or []
            card = next(c for c in tool_cards if c.get("approvalId"))
            assert card["status"] == "done"
            assert card["approvalSource"] == "ai"
            assert card["approvalDecision"] == "allow"
            cfg = (await client.get("/api/v1/ai/quickchat-config")).json()
            assert cfg["selectedAvatar"]["name"] == "自动审批测试形象"
    finally:
        await mock_llm.aclose()
