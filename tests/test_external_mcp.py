from __future__ import annotations

import json
import queue
from collections.abc import Iterator
from typing import Any

import httpx
import httpx2
import pytest
from wharttest_ai import DefaultAgentScopeRunner
from wharttest_contracts import ServiceError
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_services import mcp_client as mcp_client_module
from wharttest_services.ai_gateway import CoreAiGatewayService
from wharttest_services.chat import CoreChatService
from wharttest_services.mcp_client import RemoteMcpClient


class _QueuedSseStream(httpx.SyncByteStream):
    """支持测试里边 POST 边异步向 GET /sse 流推送 JSON-RPC 应答。"""

    def __init__(self, events: queue.Queue[bytes | None]) -> None:
        self._events = events

    def __iter__(self) -> Iterator[bytes]:
        while True:
            chunk = self._events.get(timeout=2.0)
            if chunk is None:
                break
            yield chunk


_ORIG_HTTPX_CLIENT = httpx.Client


def _make_mock_client_factory(transport: httpx.BaseTransport):
    # 自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输、只构造一次（WHTEST-1206）。
    class _MockClient(_ORIG_HTTPX_CLIENT):
        def __init__(self, *, timeout: Any = None, follow_redirects: bool = True) -> None:
            super().__init__(
                transport=transport, timeout=timeout, follow_redirects=follow_redirects
            )

    return _MockClient


def test_streamable_http_mcp_lifecycle_discovery_and_update(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_auth: list[str] = []
    seen_sessions: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL("https://mcp.example.com/mcp")
        seen_auth.append(request.headers.get("authorization", ""))
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "sess-http-1", "Content-Type": "application/json"},
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "serverInfo": {"name": "order-mcp", "version": "2.1.0"},
                    },
                },
            )
        if method == "notifications/initialized":
            seen_sessions.append(request.headers.get("mcp-session-id", ""))
            return httpx.Response(202)
        if method == "tools/list":
            seen_sessions.append(request.headers.get("mcp-session-id", ""))
            cursor = (body.get("params") or {}).get("cursor")
            if not cursor:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "tools": [
                                {
                                    "name": "get_order",
                                    "description": "按订单号查询状态",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {"orderId": {"type": "string"}},
                                        "required": ["orderId"],
                                    },
                                }
                            ],
                            "nextCursor": "page-2",
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "list_refunds",
                                "description": "查询退款单",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                    },
                },
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        mcp_client_module.httpx,
        "Client",
        _make_mock_client_factory(httpx.MockTransport(_handler)),
    )

    gw = CoreAiGatewayService()
    created = gw.add_external_mcp(
        {
            "name": "订单中心 MCP",
            "transport": "streamable-http",
            "command": "https://mcp.example.com/mcp",
            "authToken": "sk-secret-9988",
        }, user_id="u-admin", can_manage=True,
    )
    assert created["transport"] == "HTTP"
    assert created["status"] == "未测试"
    assert created["toolsCount"] == 0
    assert created["hasAuthToken"] is True
    assert created["authTokenMasked"] == "sk-••••9988"
    assert "authToken" not in created

    tested = gw.test_external_mcp(created["id"], user_id="u-admin", can_manage=True)
    assert tested["ok"] is True
    assert tested["status"] == "已连接"
    assert tested["toolsCount"] == 2
    assert [t["name"] for t in tested["tools"]] == ["get_order", "list_refunds"]
    assert tested["latencyMs"] >= 1
    assert tested["serverInfo"] == {"name": "order-mcp", "version": "2.1.0"}
    assert all(auth == "Bearer sk-secret-9988" for auth in seen_auth)
    assert seen_sessions == ["sess-http-1", "sess-http-1", "sess-http-1"]

    listed = gw.list_external_mcp(transport="streamable-http")
    assert listed["total"] == 1
    assert listed["summary"]["connectedCount"] == 1
    assert listed["summary"]["availableTools"] == 2

    # 仅改名称不改端点时不清空已发现工具；保留原有令牌
    renamed = gw.update_external_mcp(created["id"], {"name": "新订单 MCP"}, user_id="u-admin", can_manage=True)
    assert renamed["name"] == "新订单 MCP"
    assert renamed["status"] == "已连接"
    assert renamed["toolsCount"] == 2
    assert renamed["hasAuthToken"] is True

    # 改 URL 后重置为未测试并清空旧工具列表
    moved = gw.update_external_mcp(created["id"], {"command": "https://mcp.example.com/v2/mcp"}, user_id="u-admin", can_manage=True)
    assert moved["status"] == "未测试"
    assert moved["toolsCount"] == 0

    # 删除及二次删除 404
    assert gw.delete_external_mcp(created["id"], user_id="u-admin", can_manage=True) == {"deleted": created["id"], "removed": True}
    with pytest.raises(ServiceError) as exc_del:
        gw.delete_external_mcp(created["id"], user_id="u-admin", can_manage=True)
    assert exc_del.value.http_status == 404


def test_streamable_http_handles_sse_response_body() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            sse_body = (
                "event: message\n"
                f'data: {{"jsonrpc": "2.0", "id": {req_id}, "result": {{"protocolVersion": "2025-03-26"}}}}\n\n'
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=sse_body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            sse_body = (
                "event: message\n"
                f'data: {{"jsonrpc": "2.0", "id": {req_id}, "result": {{"tools": [{{"name": "ping", "description": "健康探测"}}]}}}}\n\n'
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=sse_body)
        return httpx.Response(404)

    client = RemoteMcpClient(
        url="https://mcp.example.com/stream",
        transport="HTTP",
        http_client_factory=_make_mock_client_factory(httpx.MockTransport(_handler)),
    )
    res = client.discover_tools()
    assert [t["name"] for t in res["tools"]] == ["ping"]


def test_legacy_sse_mcp_handshake_discover_and_call_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    events: queue.Queue[bytes | None] = queue.Queue()

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal events
        if request.method == "GET" and request.url.path == "/sse":
            events = queue.Queue()
            events.put(b"event: endpoint\ndata: /messages?sid=sse-9\n\n")
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=_QueuedSseStream(events),
            )
        if request.method == "POST" and str(request.url) == "https://mcp.example.com/messages?sid=sse-9":
            body = json.loads(request.content.decode("utf-8"))
            method = body.get("method")
            req_id = body.get("id")
            if method == "initialize":
                payload = {"jsonrpc": "2.0", "id": req_id, "result": {"serverInfo": {"name": "sse-srv"}}}
                events.put(f"event: message\ndata: {json.dumps(payload)}\n\n".encode())
            elif method == "tools/list":
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "search_case",
                                "description": "搜索用例",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"q": {"type": "string"}},
                                },
                            }
                        ]
                    },
                }
                events.put(f"event: message\ndata: {json.dumps(payload)}\n\n".encode())
            elif method == "tools/call":
                args = (body.get("params") or {}).get("arguments") or {}
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"命中用例：{args.get('q')}"}]},
                }
                events.put(f"event: message\ndata: {json.dumps(payload)}\n\n".encode())
                events.put(None)
            return httpx.Response(202)
        return httpx.Response(404)

    monkeypatch.setattr(
        mcp_client_module.httpx,
        "Client",
        _make_mock_client_factory(httpx.MockTransport(_handler)),
    )

    gw = CoreAiGatewayService()
    srv = gw.add_external_mcp({"name": "gitlab-sse", "transport": "SSE", "command": "https://mcp.example.com/sse"}, user_id="u-admin", can_manage=True)
    tested = gw.test_external_mcp(srv["id"], user_id="u-admin", can_manage=True)
    assert tested["ok"] is True
    assert tested["status"] == "已连接"
    assert [t["name"] for t in tested["tools"]] == ["search_case"]

    call_res = gw.invoke_external_mcp_tool(srv["id"], "search_case", {"q": "幂等"})
    assert call_res["ok"] is True
    assert call_res["output"] == "命中用例：幂等"
    assert gw._external_mcp[srv["id"]]["todayCalls"] == 1


def test_stdio_and_invalid_url_rejected_and_toggle_does_not_fake_connected() -> None:
    gw = CoreAiGatewayService()
    with pytest.raises(ServiceError) as exc_stdio:
        gw.add_external_mcp({"name": "local", "transport": "stdio", "command": "npx @mcp/demo"}, user_id="u-admin", can_manage=True)
    assert exc_stdio.value.http_status == 400
    assert exc_stdio.value.code == "unsupported_mcp_transport"

    with pytest.raises(ServiceError) as exc_url:
        gw.add_external_mcp({"name": "bad-url", "transport": "HTTP", "command": "ftp://bad.local/mcp"}, user_id="u-admin", can_manage=True)
    assert exc_url.value.http_status == 400
    assert exc_url.value.code == "invalid_mcp_url"

    srv = gw.add_external_mcp({"name": "broken", "transport": "HTTP", "command": "https://down.invalid/mcp"}, user_id="u-admin", can_manage=True)
    gw._external_mcp[srv["id"]]["status"] = "连接失败"
    gw._external_mcp[srv["id"]]["enabled"] = False
    toggled = gw.toggle_external_mcp(srv["id"], True, user_id="u-admin", can_manage=True)
    assert toggled["enabled"] is True
    assert toggled["status"] == "连接失败"


@pytest.mark.asyncio
async def test_chat_sync_and_stream_call_active_external_mcp_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    def _mcp_handler(request: httpx.Request) -> httpx.Response:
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
                                "name": "order_lookup",
                                "description": "查询订单支付状态",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"orderId": {"type": "string"}},
                                    "required": ["orderId"],
                                },
                            }
                        ]
                    },
                },
            )
        if method == "tools/call":
            args = (body.get("params") or {}).get("arguments") or {}
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"订单 {args.get('orderId')} 状态：已支付"}]},
                },
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        mcp_client_module.httpx,
        "Client",
        _make_mock_client_factory(httpx.MockTransport(_mcp_handler)),
    )

    gw = CoreAiGatewayService()
    chat = CoreChatService()
    gw.save_model(
        {
            "name": "ToolTestModel",
            "provider": "OpenAI",
            "modelId": "gpt-tool",
            "baseUrl": "https://llm.example.com/v1",
            "apiKey": "sk-llm-key",
            "isDefault": True,
        }
    )
    active_srv = gw.add_external_mcp({"id": "orders", "name": "订单服务", "transport": "HTTP", "command": "https://mcp.example.com/orders"}, user_id="u-admin", can_manage=True)
    disabled_srv = gw.add_external_mcp({"id": "hidden", "name": "停用服务", "transport": "HTTP", "command": "https://mcp.example.com/hidden", "enabled": False}, user_id="u-admin", can_manage=True)
    gw.test_external_mcp(active_srv["id"], user_id="u-admin", can_manage=True)
    gw.test_external_mcp(disabled_srv["id"], user_id="u-admin", can_manage=True)

    tools, dispatch = gw.collect_active_mcp_tools()
    assert len(tools) == 1
    alias = tools[0]["function"]["name"]
    assert dispatch[alias]["serverId"] == "orders"

    # 1. 非流式与流式均通过 AgentScopeRunner -> ReAct Agent 循环调用外部 MCP 工具
    sync_requests: list[dict[str, Any]] = []
    stream_requests: list[dict[str, Any]] = []

    async def _fake_llm_async(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content.decode("utf-8"))
        if sent.get("stream"):
            stream_requests.append(sent)
            if len(stream_requests) == 1:
                assert alias in [t["function"]["name"] for t in sent["tools"]]
                part1 = json.dumps(
                    {
                        "id": "c-s1",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": "gpt-tool",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_s1",
                                            "function": {"name": alias, "arguments": '{"orderId": '},
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                )
                part2 = json.dumps(
                    {
                        "id": "c-s1",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": "gpt-tool",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {"index": 0, "function": {"arguments": '"ORD-100"}'}}
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                    }
                )
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=(
                        f"data: {part1}\n\n"
                        f"data: {part2}\n\n"
                        "data: [DONE]\n\n"
                    ).encode(),
                )
            assert any(m.get("role") == "tool" and "ORD-100" in str(m.get("content")) for m in sent["messages"])
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=(
                    f'data: {json.dumps({"id": "c-s2", "object": "chat.completion.chunk", "created": 1, "model": "gpt-tool", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "流式确认："}}]})}\n\n'
                    f'data: {json.dumps({"id": "c-s2", "object": "chat.completion.chunk", "created": 1, "model": "gpt-tool", "choices": [{"index": 0, "delta": {"content": "ORD-100 已支付"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12}})}\n\n'
                    "data: [DONE]\n\n"
                ).encode(),
            )

        sync_requests.append(sent)
        if len(sync_requests) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "cmpl-1",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "gpt-tool",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {"name": alias, "arguments": '{"orderId": "ORD-99"}'},
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "cmpl-2",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-tool",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "订单 ORD-99 已完成支付。"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 15, "completion_tokens": 10, "total_tokens": 25},
            },
        )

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
                        "serverInfo": {"name": "mock-orders", "version": "1.0.0"},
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
                                "name": "order_lookup",
                                "description": "查询订单支付状态",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"orderId": {"type": "string"}},
                                    "required": ["orderId"],
                                },
                            }
                        ]
                    },
                },
            )
        if method == "tools/call":
            args = (body.get("params") or {}).get("arguments") or {}
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"订单 {args.get('orderId')} 状态：已支付"}]},
                },
            )
        return httpx2.Response(404)

    mock_async = httpx.AsyncClient(transport=httpx.MockTransport(_fake_llm_async))
    runner = DefaultAgentScopeRunner(
        ai_gateway=gw,
        http_client_factory=lambda: mock_async,
        mcp_http_client_factory=lambda headers, timeout: httpx2.AsyncClient(
            transport=httpx2.MockTransport(_mcp_async_handler),
            headers=headers or {},
        ),
    )
    try:
        res_sync = await chat.send_message("sess-mcp-sync", {"content": "帮我查 ORD-99"}, runner=runner, ai_gateway=gw)
        assert len(sync_requests) == 2
        assert alias in [t["function"]["name"] for t in sync_requests[0]["tools"]]
        assert any(m.get("role") == "tool" and "已支付" in str(m.get("content")) for m in sync_requests[1]["messages"])
        assert res_sync["assistantMessage"]["realLlm"] is True
        assert res_sync["assistantMessage"]["content"] == "订单 ORD-99 已完成支付。"
        # 结果卡恒带 toolCallId（t-1179）：前端按同一 id 把结果卡对回运行中的进度卡（tool.progress）。
        assert res_sync["assistantMessage"]["toolCalls"] == [
            {
                "name": "订单服务 · order_lookup",
                "badge": "已完成",
                "status": "done",
                "output": "订单 ORD-99 状态：已支付",
                "tool": alias,
                "toolCallId": "call_1",
            }
        ]
        assert res_sync["session"]["stats"]["toolCalls"] == 1
        assert gw._external_mcp["orders"]["todayCalls"] == 1
        assert gw.list_external_mcp()["summary"]["todayCalls"] == 1

        events = [
            evt
            async for evt in chat.stream_message("sess-mcp-stream", {"content": "查一下 ORD-100"}, runner=runner, ai_gateway=gw)
        ]
        event_types = [e["type"] for e in events]
        assert "tool_call" in event_types
        tool_evt = next(e for e in events if e["type"] == "tool_call")
        assert tool_evt["toolCall"]["name"] == "订单服务 · order_lookup"
        assert "ORD-100 状态：已支付" in tool_evt["toolCall"]["output"]
        done_evt = events[-1]
        assert done_evt["type"] == "done"
        assert done_evt["assistantMessage"]["content"] == "流式确认：ORD-100 已支付"
        assert len(done_evt["assistantMessage"]["toolCalls"]) == 1
        assert gw._external_mcp["orders"]["todayCalls"] == 2
    finally:
        await runner.close_all()
        await mock_async.aclose()


def test_external_mcp_http_routes_crud_and_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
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
                json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": "echo", "description": "回显"}]}},
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        mcp_client_module.httpx,
        "Client",
        _make_mock_client_factory(httpx.MockTransport(_handler)),
    )

    app = create_app()
    with AsgiTestClient(app) as client:
        r_stdio = client.post(
            "/api/v1/ai/mcp/external",
            json={"name": "bad", "transport": "stdio", "command": "npx foo"},
        )
        assert r_stdio.status_code == 400

        r_create = client.post(
            "/api/v1/ai/mcp/external",
            json={"id": "echo-mcp", "name": "回显服务", "transport": "HTTP", "command": "https://mcp.example.com/echo"},
        )
        assert r_create.status_code == 200
        assert r_create.json()["status"] == "未测试"
        assert r_create.json()["toolsCount"] == 0

        r_test = client.post("/api/v1/ai/mcp/external/echo-mcp/test")
        assert r_test.status_code == 200
        assert r_test.json()["ok"] is True
        assert r_test.json()["toolsCount"] == 1

        r_tools = client.get("/api/v1/ai/mcp/external/echo-mcp/tools")
        assert r_tools.status_code == 200
        assert r_tools.json()["total"] == 1
        assert r_tools.json()["tools"][0]["name"] == "echo"

        r_update = client.put(
            "/api/v1/ai/mcp/external/echo-mcp",
            json={"name": "新回显服务", "command": "https://mcp.example.com/echo-v2"},
        )
        assert r_update.status_code == 200
        assert r_update.json()["name"] == "新回显服务"
        assert r_update.json()["status"] == "未测试"

        r_del = client.delete("/api/v1/ai/mcp/external/echo-mcp")
        assert r_del.status_code == 200
        assert r_del.json() == {"deleted": "echo-mcp", "removed": True}
        assert client.delete("/api/v1/ai/mcp/external/echo-mcp").status_code == 404


def test_public_mcp_test_connection_requires_manage_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    """WHTEST-961：公共外部 MCP 的「测试连接」会真实外发并回写公共记录状态，必须按写路径判权——
    仅 project.view 的非管理者不得触发连接测试，也不得改写所有人看到的状态。"""
    calls = {"n": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "s-pub", "Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26", "serverInfo": {"name": "pub", "version": "1"}}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": "echo", "description": "回显", "inputSchema": {"type": "object", "properties": {}}}]}},
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        mcp_client_module.httpx, "Client", _make_mock_client_factory(httpx.MockTransport(_handler))
    )

    gw = CoreAiGatewayService()
    gw.add_external_mcp(
        {"id": "pub-mcp", "name": "公共 MCP", "transport": "HTTP", "command": "https://mcp.example.com/pub"},
        user_id="u-admin", can_manage=True,
    )
    assert gw._external_mcp["pub-mcp"]["scope"] == "public"

    # 非管理者（仅可见）触发测试连接 → 403，零外发，公共状态不被改写。
    before = gw._external_mcp["pub-mcp"]["status"]
    with pytest.raises(ServiceError) as ei:
        gw.test_external_mcp("pub-mcp", user_id="u-viewer", can_manage=False)
    assert ei.value.code == "public_item_forbidden"
    assert ei.value.http_status == 403
    assert calls["n"] == 0
    assert gw._external_mcp["pub-mcp"]["status"] == before

    # refresh 写路径同样拒绝非管理者（内部 test 调用继承 can_manage）。
    with pytest.raises(ServiceError) as ei2:
        gw.list_external_mcp_tools("pub-mcp", refresh=True, user_id="u-viewer", can_manage=False)
    assert ei2.value.code == "public_item_forbidden"
    assert calls["n"] == 0

    # 管理者可测试并回写状态。
    tested = gw.test_external_mcp("pub-mcp", user_id="u-admin", can_manage=True)
    assert tested["ok"] is True
    assert calls["n"] > 0
    assert gw._external_mcp["pub-mcp"]["status"] == "已连接"

    # 私有 MCP：owner 本人可测（无需管理权限）；他人（含管理员）一律 404，不泄露存在性。
    gw.add_external_mcp(
        {"id": "priv-mcp", "name": "私有 MCP", "transport": "HTTP", "command": "https://mcp.example.com/priv", "scope": "private"},
        user_id="u-owner", can_manage=False,
    )
    assert gw._external_mcp["priv-mcp"]["scope"] == "private"
    ok = gw.test_external_mcp("priv-mcp", user_id="u-owner", can_manage=False)
    assert ok["ok"] is True
    with pytest.raises(ServiceError) as ei3:
        gw.test_external_mcp("priv-mcp", user_id="u-admin", can_manage=True)
    assert ei3.value.code == "mcp_not_found"
    assert ei3.value.http_status == 404
