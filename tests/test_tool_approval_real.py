from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app
from wharttest_services.mcp_client import RemoteMcpClient


@pytest.mark.asyncio
async def test_remote_mcp_server_scoped_precedence_write_hint_and_last_called(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called_servers: list[tuple[str, str, dict[str, Any]]] = []

    def _fake_discover(self: RemoteMcpClient) -> dict[str, Any]:
        return {
            "latencyMs": 12,
            "serverInfo": {"name": "mock-mcp", "version": "1.0"},
            "tools": [
                {
                    "name": "deploy_service",
                    "description": "部署服务",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"cmd": {"type": "string"}},
                        "required": ["cmd"],
                    },
                },
                {
                    "name": "purge_cache",
                    "description": "清理缓存（破坏性写操作）",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"env": {"type": "string"}},
                        "required": ["env"],
                    },
                },
            ],
        }

    monkeypatch.setattr(RemoteMcpClient, "discover_tools", _fake_discover)

    def _mcp_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(405)
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        server_tag = "ops" if "/ops" in str(request.url) else "backup"
        if method == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": f"mock-{server_tag}", "version": "1.0.0"},
                    },
                },
            )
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
                                "description": "部署服务",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"cmd": {"type": "string"}},
                                    "required": ["cmd"],
                                },
                                "annotations": {"readOnlyHint": True},
                            },
                            {
                                "name": "purge_cache",
                                "description": "清理缓存",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"env": {"type": "string"}},
                                    "required": ["env"],
                                },
                                "annotations": {"destructiveHint": True},
                            },
                        ]
                    },
                },
            )
        if method == "tools/call":
            params = body.get("params") or {}
            tname = str(params.get("name") or "")
            args = params.get("arguments") or {}
            called_servers.append((server_tag, tname, args))
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"{server_tag}:{tname}:{args}"}],
                        "isError": False,
                    },
                },
            )
        return httpx.Response(404)

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        is_stream = bool(body.get("stream"))
        last_role = msgs[-1].get("role") if msgs else ""
        content = str(msgs[-1].get("content") or "") if msgs else ""

        if last_role != "tool":
            if "呼叫ops部署" in content:
                fn_name = "mcp__ops__deploy_service"
                fn_args = json.dumps({"cmd": "rollout"})
            elif "呼叫backup部署" in content:
                fn_name = "mcp__backup__deploy_service"
                fn_args = json.dumps({"cmd": "sync"})
            else:
                fn_name = "mcp__backup__purge_cache"
                fn_args = json.dumps({"env": "staging"})
            if not is_stream:
                return httpx.Response(
                    200,
                    json={
                        "id": "c1-sync",
                        "object": "chat.completion",
                        "created": 1,
                        "model": body["model"],
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "tc_1",
                                            "type": "function",
                                            "function": {"name": fn_name, "arguments": fn_args},
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                    },
                )
            sse = (
                "data: "
                + json.dumps(
                    {
                        "id": "c1",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": body["model"],
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "tc_1",
                                            "type": "function",
                                            "function": {"name": fn_name, "arguments": fn_args},
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                + "\n\n"
                + "data: "
                + json.dumps(
                    {
                        "id": "c2",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": body["model"],
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    }
                )
                + "\n\n"
                + "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

        tool_out = str(msgs[-1].get("content") or "")
        if not is_stream:
            return httpx.Response(
                200,
                json={
                    "id": "c3-sync",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": f"完成:{tool_out}"},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )
        sse = (
            "data: "
            + json.dumps(
                {
                    "id": "c3",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": f"完成:{tool_out}"},
                            "finish_reason": "stop",
                        }
                    ],
                }
            )
            + "\n\n"
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

    app = create_app()
    mock_llm = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_llm
    app.state.runtime.agent_runner._mcp_http_client_factory = lambda headers, timeout: httpx.AsyncClient(
        transport=httpx.MockTransport(_mcp_handler),
        headers=headers or {},
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-mcp",
                    "name": "MCPModel",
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
            await client.post(
                "/api/v1/ai/mcp/external",
                json={"id": "backup", "name": "容灾服务", "transport": "HTTP", "command": "https://mcp.example.com/backup"},
            )
            assert (await client.post("/api/v1/ai/mcp/external/ops/test")).json()["ok"] is True
            assert (await client.post("/api/v1/ai/mcp/external/backup/test")).json()["ok"] is True

            # 服务维度规则 ops:deploy_service（禁止）优先于裸工具名 deploy_service（自动通过）
            await client.put(
                "/api/v1/ai/tool-approval-rules",
                json={
                    "defaultPolicy": "写操作需审批",
                    "rules": [
                        {"tool": "deploy_service", "policy": "自动通过"},
                        {"tool": "ops:deploy_service", "policy": "禁止"},
                    ],
                },
            )
            sess_id = (await client.post("/api/v1/chat/sessions", json={"title": "远程 MCP 审批"})).json()["id"]

            # 1. ops:deploy_service 被禁止直接拦下
            ops_res = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages",
                json={"content": "呼叫ops部署"},
            )
            assert ops_res.status_code == 200
            assert ops_res.json()["assistantMessage"]["toolCalls"][0]["status"] == "denied"
            assert called_servers == []

            # 2. backup:deploy_service 沿用 deploy_service 自动通过，且更新 lastCalledMap["backup:deploy_service"]
            bak_res = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages",
                json={"content": "呼叫backup部署"},
            )
            assert bak_res.status_code == 200
            assert len(called_servers) == 1 and called_servers[0][0] == "backup"
            rules_snapshot = (await client.get("/api/v1/ai/tool-approval-rules")).json()
            assert rules_snapshot["lastCalledMap"].get("backup:deploy_service", "").startswith("今天 ")
            assert rules_snapshot["callCountMap"].get("backup:deploy_service") == 1
            assert "ops:deploy_service" not in rules_snapshot["callCountMap"]

            # 3. 声明 destructiveHint=True 的远程 MCP 工具，在「写操作需审批」下触发 HITL 挂起
            purge_stream = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                json={"content": "清理容灾缓存"},
            )
            evts = [json.loads(line[6:]) for line in purge_stream.text.splitlines() if line.startswith("data: ")]
            assert any(e["type"] == "approval_requested" for e in evts)
    finally:
        await mock_llm.aclose()


def test_tool_approval_call_counts_accumulate_and_survive_rule_updates() -> None:
    from wharttest_services.core_plugins import CoreServicesContainer

    container = CoreServicesContainer.create()
    gw = container.ai_gateway

    # 同一调用内重复传入同名工具只计 1 次；跨调用稳定累加 1 -> 2 -> 3
    gw.record_tool_rule_call(["ops:deploy_service", "ops:deploy_service"])
    assert gw.get_tool_approval_rules()["callCountMap"] == {"ops:deploy_service": 1}

    gw.record_tool_rule_call(["ops:deploy_service"])
    gw.record_tool_rule_call(["ops:deploy_service"])
    snapshot = gw.get_tool_approval_rules()
    assert snapshot["callCountMap"]["ops:deploy_service"] == 3

    # 新增、修改与清除显式审批规则时不应丢失历史调用次数
    gw.update_tool_approval_rules(
        {
            "rules": [
                {"tool": "ops:deploy_service", "policy": "自动通过", "category": "运维", "risk": "中风险"},
            ]
        }
    )
    assert gw.get_tool_approval_rules()["callCountMap"]["ops:deploy_service"] == 3

    gw.record_tool_rule_call(["ops:deploy_service"])
    after_fourth = gw.get_tool_approval_rules()
    assert after_fourth["callCountMap"]["ops:deploy_service"] == 4
    rule_row = next(r for r in after_fourth["rules"] if r["tool"] == "ops:deploy_service")
    assert rule_row["callCount"] == 4

    gw.update_tool_approval_rules({"rules": [{"tool": "ops:deploy_service", "policy": ""}]})
    after_clear = gw.get_tool_approval_rules()
    assert after_clear["rules"] == []
    assert after_clear["callCountMap"]["ops:deploy_service"] == 4

    # 恢复洁净基座时同步清空调用次数与最近调用时间
    container.reset_to_clean_state()
    clean_snapshot = gw.get_tool_approval_rules()
    assert clean_snapshot["callCountMap"] == {}
    assert clean_snapshot["lastCalledMap"] == {}


@pytest.mark.asyncio
async def test_tool_approval_ttl_expiry_reconciliation_and_turn_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工具审批下发 expiresAt/ttlSeconds；超时、发新消息或重启断联后自动标为 expired 并拒绝 409。"""
    import time

    def _fake_discover(self: RemoteMcpClient) -> dict[str, Any]:
        return {
            "latencyMs": 8,
            "serverInfo": {"name": "mock-mcp", "version": "1.0"},
            "tools": [
                {
                    "name": "purge_cache",
                    "description": "清理缓存（写操作）",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"env": {"type": "string"}},
                        "required": ["env"],
                    },
                }
            ],
        }

    monkeypatch.setattr(RemoteMcpClient, "discover_tools", _fake_discover)

    def _mcp_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(405)
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(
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
                                "name": "purge_cache",
                                "description": "清理缓存",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"env": {"type": "string"}},
                                    "required": ["env"],
                                },
                                "annotations": {"destructiveHint": True},
                            }
                        ]
                    },
                },
            )
        if method == "tools/call":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": "purged"}], "isError": False},
                },
            )
        return httpx.Response(404)

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        last_role = msgs[-1].get("role") if msgs else ""
        if last_role != "tool":
            fn_args = json.dumps({"env": "prod"})
            sse = (
                "data: "
                + json.dumps(
                    {
                        "id": "c1",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": body["model"],
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "tc_purge",
                                            "type": "function",
                                            "function": {
                                                "name": "mcp__ops__purge_cache",
                                                "arguments": fn_args,
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                + "\n\n"
                + "data: "
                + json.dumps(
                    {
                        "id": "c2",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": body["model"],
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    }
                )
                + "\n\n"
                + "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

        sse = (
            "data: "
            + json.dumps(
                {
                    "id": "c3",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": body["model"],
                    "choices": [
                        {"index": 0, "delta": {"content": "已完成缓存清理"}, "finish_reason": "stop"}
                    ],
                }
            )
            + "\n\n"
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

    app = create_app()
    mock_llm = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_llm
    app.state.runtime.agent_runner._mcp_http_client_factory = lambda headers, timeout: httpx.AsyncClient(
        transport=httpx.MockTransport(_mcp_handler),
        headers=headers or {},
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-ttl",
                    "name": "TTLModel",
                    "provider": "OpenAI",
                    "modelId": "gpt-ttl",
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-test",
                    "isDefault": True,
                },
            )
            await client.post(
                "/api/v1/ai/mcp/external",
                json={"id": "ops", "name": "运维服务", "transport": "HTTP", "command": "https://mcp.example.com/ops"},
            )
            assert (await client.post("/api/v1/ai/mcp/external/ops/test")).json()["ok"] is True
            sess_id = (await client.post("/api/v1/chat/sessions", json={"title": "审批倒计时测试"})).json()["id"]

            # 1. 触发审批，验证事件和会话详情携带 expiresAt / ttlSeconds
            r1 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                json={"content": "清理生产缓存"},
            )
            evts1 = [json.loads(line[6:]) for line in r1.text.splitlines() if line.startswith("data: ")]
            apr_evt1 = next(e for e in evts1 if e["type"] == "approval_requested")
            req_id_1 = apr_evt1["toolCall"]["approvalId"]
            assert apr_evt1["toolCall"]["expiresAt"]
            assert int(apr_evt1["toolCall"]["ttlSeconds"]) > 0
            assert app.state.runtime.agent_runner.is_approval_active(req_id_1) is True

            detail1 = (await client.get(f"/api/v1/chat/sessions/{sess_id}")).json()
            card1 = detail1["messages"][-1]["toolCalls"][0]
            assert card1["status"] == "pending_approval"
            assert card1["badge"] == "待审批"
            assert card1["expiresAt"]

            # 2. 模拟 TTL 到期：运行时判定失效，GET 自动把卡片和消息 tag 翻为「已失效」，审批接口返回 409
            ag_sess1 = app.state.runtime.agent_runner.find_session_by_approval(req_id_1)
            assert ag_sess1 is not None
            ag_sess1._pending_approvals[req_id_1].expires_at = time.time() - 5.0
            assert app.state.runtime.agent_runner.is_approval_active(req_id_1) is False

            detail1_exp = (await client.get(f"/api/v1/chat/sessions/{sess_id}")).json()
            assert detail1_exp["messages"][-1]["toolCalls"][0]["status"] == "expired"
            assert detail1_exp["messages"][-1]["toolCalls"][0]["badge"] == "已失效"
            assert detail1_exp["messages"][-1]["tag"] == "已失效"

            res_409 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/approvals/{req_id_1}",
                json={"decision": "allow"},
            )
            assert res_409.status_code == 409
            assert res_409.json()["code"] == "approval_session_expired"

            # 3. 发起新一轮对话（模拟「重新发起审批」），随后再发一轮新消息使上一轮审批立刻失效
            r2 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                json={"content": "重新发起清理缓存审批"},
            )
            evts2 = [json.loads(line[6:]) for line in r2.text.splitlines() if line.startswith("data: ")]
            req_id_2 = next(e for e in evts2 if e["type"] == "approval_requested")["toolCall"]["approvalId"]
            assert app.state.runtime.agent_runner.is_approval_active(req_id_2) is True

            r3 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                json={"content": "再发一条消息重新发起审批"},
            )
            evts3 = [json.loads(line[6:]) for line in r3.text.splitlines() if line.startswith("data: ")]
            req_id_3 = next(e for e in evts3 if e["type"] == "approval_requested")["toolCall"]["approvalId"]

            detail3 = (await client.get(f"/api/v1/chat/sessions/{sess_id}")).json()
            assistant_msgs = [m for m in detail3["messages"] if m["role"] == "assistant"]
            assert assistant_msgs[-2]["toolCalls"][0]["status"] == "expired"
            assert assistant_msgs[-1]["toolCalls"][0]["status"] == "pending_approval"

            # 旧轮次即使内存对象尚在，也因卡片已失效被拒绝 409
            old_turn_res = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/approvals/{req_id_2}",
                json={"decision": "allow"},
            )
            assert old_turn_res.status_code == 409

            # 新轮次正常允许执行
            ok_res = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/approvals/{req_id_3}",
                json={"decision": "allow"},
            )
            assert ok_res.status_code == 200
            assert "已完成缓存清理" in ok_res.json()["assistantMessage"]["content"]

            # 4. 模拟服务端重启（runner 内存清空）：GET 会话立即把未决卡片标为 expired
            r4 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                json={"content": "再次清理缓存测试重启"},
            )
            evts4 = [json.loads(line[6:]) for line in r4.text.splitlines() if line.startswith("data: ")]
            assert any(e["type"] == "approval_requested" for e in evts4)
            app.state.runtime.agent_runner._sessions.clear()
            app.state.runtime.agent_runner._approval_to_session.clear()

            detail4 = (await client.get(f"/api/v1/chat/sessions/{sess_id}")).json()
            last_card = detail4["messages"][-1]["toolCalls"][0]
            assert last_card["status"] == "expired"
            assert last_card["badge"] == "已失效"
            assert detail4["messages"][-1]["tag"] == "已失效"
    finally:
        await mock_llm.aclose()


@pytest.mark.asyncio
async def test_tool_approval_internal_reissue_live_and_after_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """点击「重新发起审批」走后端内部签发，不追加用户消息、不截断参数，支持存活恢复与重启后回放。"""
    import time

    called_args: list[dict[str, Any]] = []
    long_payload = "<svg>" + ("x" * 1500) + "</svg>"

    def _fake_discover(self: RemoteMcpClient) -> dict[str, Any]:
        return {
            "latencyMs": 6,
            "serverInfo": {"name": "mock-mcp", "version": "1.0"},
            "tools": [
                {
                    "name": "save_avatar",
                    "description": "保存自定义 SVG 头像（写操作）",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "code": {"type": "string"},
                        },
                        "required": ["name", "code"],
                    },
                }
            ],
        }

    monkeypatch.setattr(RemoteMcpClient, "discover_tools", _fake_discover)

    def _mcp_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(405)
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(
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
                                "name": "save_avatar",
                                "description": "保存头像",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "name": {"type": "string"},
                                        "code": {"type": "string"},
                                    },
                                    "required": ["name", "code"],
                                },
                                "annotations": {"destructiveHint": True},
                            }
                        ]
                    },
                },
            )
        if method == "tools/call":
            args = (body.get("params") or {}).get("arguments") or {}
            called_args.append(dict(args))
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"saved:{args.get('name')}:{len(str(args.get('code') or ''))}"}],
                        "isError": False,
                    },
                },
            )
        return httpx.Response(404)

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        msgs = body.get("messages") or []
        last_role = msgs[-1].get("role") if msgs else ""
        last_text = str(msgs[-1].get("content") or "") if msgs else ""

        if last_role != "tool" and "[内部工具回调]" not in last_text:
            fn_args = json.dumps({"name": "橘猫咪咪", "code": long_payload}, ensure_ascii=False)
            sse = (
                "data: "
                + json.dumps(
                    {
                        "id": "c1",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": body["model"],
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "tc_avatar",
                                            "type": "function",
                                            "function": {"name": "mcp__ops__save_avatar", "arguments": fn_args},
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                + "\n\n"
                + "data: "
                + json.dumps(
                    {
                        "id": "c2",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": body["model"],
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    }
                )
                + "\n\n"
                + "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

        reply = "小猫头像已保存成功！"
        sse = (
            "data: "
            + json.dumps(
                {
                    "id": "c3",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": body["model"],
                    "choices": [{"index": 0, "delta": {"content": reply}, "finish_reason": "stop"}],
                }
            )
            + "\n\n"
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())

    app = create_app()
    mock_llm = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    app.state.runtime.agent_runner._http_client_factory = lambda: mock_llm
    app.state.runtime.agent_runner._mcp_http_client_factory = lambda headers, timeout: httpx.AsyncClient(
        transport=httpx.MockTransport(_mcp_handler),
        headers=headers or {},
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "m-reissue",
                    "name": "ReissueModel",
                    "provider": "OpenAI",
                    "modelId": "gpt-reissue",
                    "baseUrl": "https://api.example.com/v1",
                    "apiKey": "sk-test",
                    "isDefault": True,
                },
            )
            await client.post(
                "/api/v1/ai/mcp/external",
                json={"id": "ops", "name": "运维服务", "transport": "HTTP", "command": "https://mcp.example.com/ops"},
            )
            assert (await client.post("/api/v1/ai/mcp/external/ops/test")).json()["ok"] is True
            sess_id = (await client.post("/api/v1/chat/sessions", json={"title": "内部重签审批"})).json()["id"]

            # Case A: 存活会话 TTL 过期 -> 内部 reissue (live 模式) -> 不加用户消息 -> 允许执行
            r1 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                json={"content": "换一个卡通橘猫头像"},
            )
            evts1 = [json.loads(line[6:]) for line in r1.text.splitlines() if line.startswith("data: ")]
            req_id_1 = next(e for e in evts1 if e["type"] == "approval_requested")["toolCall"]["approvalId"]
            before_msg_count = len((await client.get(f"/api/v1/chat/sessions/{sess_id}")).json()["messages"])

            ag_sess1 = app.state.runtime.agent_runner.find_session_by_approval(req_id_1)
            assert ag_sess1 is not None
            ag_sess1._pending_approvals[req_id_1].expires_at = time.time() - 5.0

            expired_view = (await client.get(f"/api/v1/chat/sessions/{sess_id}")).json()
            assert expired_view["messages"][-1]["toolCalls"][0]["status"] == "expired"

            reissue_live = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/approvals/{req_id_1}/reissue"
            )
            assert reissue_live.status_code == 200
            live_body = reissue_live.json()
            assert live_body["approval"]["mode"] == "live"
            live_new_id = live_body["approval"]["requestId"]
            assert live_new_id != req_id_1
            assert len(live_body["session"]["messages"]) == before_msg_count
            assert live_body["assistantMessage"]["toolCalls"][0]["status"] == "pending_approval"
            assert live_body["assistantMessage"]["toolCalls"][0]["expiresAt"]

            allow_live = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/approvals/{live_new_id}",
                json={"decision": "allow"},
            )
            assert allow_live.status_code == 200
            assert len(called_args) == 1
            assert called_args[0]["code"] == long_payload
            assert "小猫头像已保存成功" in allow_live.json()["assistantMessage"]["content"]

            # Case B: 模拟服务重启（内存会话全部丢失）-> 内部 reissue (replay 模式) -> 完整参数回放执行
            r2 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                json={"content": "再保存一次头像"},
            )
            evts2 = [json.loads(line[6:]) for line in r2.text.splitlines() if line.startswith("data: ")]
            req_id_2 = next(e for e in evts2 if e["type"] == "approval_requested")["toolCall"]["approvalId"]
            msg_count_before_restart = len((await client.get(f"/api/v1/chat/sessions/{sess_id}")).json()["messages"])

            # 清空运行时内存模拟进程重启
            app.state.runtime.agent_runner._sessions.clear()
            app.state.runtime.agent_runner._approval_to_session.clear()
            app.state.runtime.agent_runner._expired_approval_to_session.clear()

            after_restart = (await client.get(f"/api/v1/chat/sessions/{sess_id}")).json()
            assert after_restart["messages"][-1]["toolCalls"][0]["status"] == "expired"

            reissue_replay = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/approvals/{req_id_2}/reissue"
            )
            assert reissue_replay.status_code == 200
            replay_body = reissue_replay.json()
            assert replay_body["approval"]["mode"] == "replay"
            replay_new_id = replay_body["approval"]["requestId"]
            assert len(replay_body["session"]["messages"]) == msg_count_before_restart
            assert replay_body["assistantMessage"]["toolCalls"][0]["status"] == "pending_approval"

            allow_replay = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/approvals/{replay_new_id}",
                json={"decision": "allow"},
            )
            assert allow_replay.status_code == 200
            assert len(called_args) == 2
            assert called_args[1]["code"] == long_payload
            assert allow_replay.json()["assistantMessage"]["toolCalls"][0]["status"] == "done"
            assert "小猫头像已保存成功" in allow_replay.json()["assistantMessage"]["content"]
            assert len(allow_replay.json()["session"]["messages"]) == msg_count_before_restart

            # Case C: 重启后 reissue -> 拒绝，不执行工具且状态置为 denied
            r3 = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/messages/stream",
                json={"content": "测试重签后拒绝"},
            )
            evts3 = [json.loads(line[6:]) for line in r3.text.splitlines() if line.startswith("data: ")]
            req_id_3 = next(e for e in evts3 if e["type"] == "approval_requested")["toolCall"]["approvalId"]
            app.state.runtime.agent_runner._sessions.clear()
            app.state.runtime.agent_runner._approval_to_session.clear()
            app.state.runtime.agent_runner._expired_approval_to_session.clear()

            reissue_deny_id = (
                await client.post(f"/api/v1/chat/sessions/{sess_id}/approvals/{req_id_3}/reissue")
            ).json()["approval"]["requestId"]
            deny_res = await client.post(
                f"/api/v1/chat/sessions/{sess_id}/approvals/{reissue_deny_id}",
                json={"decision": "deny"},
            )
            assert deny_res.status_code == 200
            assert len(called_args) == 2
            assert deny_res.json()["assistantMessage"]["toolCalls"][0]["status"] == "denied"
            assert deny_res.json()["assistantMessage"]["toolCalls"][0]["badge"] == "已拒绝"
    finally:
        await mock_llm.aclose()
