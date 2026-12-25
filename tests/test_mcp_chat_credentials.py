"""对话链路（AgentScope MCPClient）与「测试连接」共用远程 MCP 凭证的回归测试。

背景：远程 MCP 走 OAuth 授权时，「测试连接」带 OAuth 令牌所以显示「已连接」，
而对话链路只转发静态 authToken → 服务端 401 → AgentScope 静默跳过该服务，
模型侧表现为「没有 MCP 工具」。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from wharttest_ai import build_agent_toolkit
from wharttest_services.ai_gateway import CoreAiGatewayService

SERVER_ID = "ones"
RESOURCE_URL = "https://mcp.example.com/mcp"
ACCESS_TOKEN = "oauth-access-token-secret"
TOOL_NAME = "create_issue"


def _iso_after(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _connected_server(gw: CoreAiGatewayService, **extra: Any) -> dict[str, Any]:
    """直接构造一条「已启用 + 已连接 + 有工具」的外部 MCP 记录（不触网）。"""
    gw.add_external_mcp(
        {"id": SERVER_ID, "name": "ones", "transport": "HTTP", "command": RESOURCE_URL, **extra}, user_id="u-admin", can_manage=True,
    )
    srv = gw._external_mcp[SERVER_ID]
    srv["status"] = "已连接"
    srv["tools"] = [{"name": TOOL_NAME, "description": "创建工作项"}]
    srv["toolsCount"] = 1
    return srv


def _protected_mcp_handler(
    expected_auth: str, seen_auth: list[str]
) -> Callable[[httpx2.Request], httpx2.Response]:
    """只接受指定 Authorization 的 Streamable HTTP MCP 服务。"""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(405)
        auth = request.headers.get("authorization", "")
        seen_auth.append(auth)
        if auth != expected_auth:
            return httpx2.Response(401)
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
                        "serverInfo": {"name": "mock-ones", "version": "1.0.0"},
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
                                "name": TOOL_NAME,
                                "description": "创建工作项",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                    },
                },
            )
        return httpx2.Response(404)

    return _handler


def _mcp_client_factory(handler: Callable[[httpx2.Request], httpx2.Response]) -> Any:
    def _factory(headers: dict[str, str] | None, timeout: float | None) -> httpx2.AsyncClient:
        _ = timeout
        return httpx2.AsyncClient(transport=httpx2.MockTransport(handler), headers=headers or {})

    return _factory


async def _mcp_tool_names(toolkit: Any) -> list[str]:
    schemas = await toolkit.get_tool_schemas()
    return [s["function"]["name"] for s in schemas if s["function"]["name"].startswith("mcp__")]


# ----------------------------------------------------------------------
# 1. list_active_external_mcp_configs：凭证与「测试连接」一致
# ----------------------------------------------------------------------
def test_chat_config_forwards_oauth_access_token() -> None:
    gw = CoreAiGatewayService()
    srv = _connected_server(gw)
    gw.save_oauth_token(SERVER_ID, {"accessToken": ACCESS_TOKEN, "expiresIn": 3600}, user_id="u-admin", can_manage=True)

    configs = gw.list_active_external_mcp_configs()

    assert [cfg["id"] for cfg in configs] == [SERVER_ID]
    assert configs[0]["headers"]["Authorization"] == f"Bearer {ACCESS_TOKEN}"
    assert srv["status"] == "已连接"


def test_chat_config_keeps_static_token_fallback() -> None:
    gw = CoreAiGatewayService()
    _connected_server(gw, authToken="static-token")

    configs = gw.list_active_external_mcp_configs()

    assert configs[0]["headers"]["Authorization"] == "Bearer static-token"


def test_chat_config_refreshes_expiring_oauth_token(monkeypatch: pytest.MonkeyPatch) -> None:
    gw = CoreAiGatewayService()
    _connected_server(gw)
    # 30 秒后到期：落在 60 秒提前刷新窗口内
    gw.save_oauth_token(SERVER_ID, {"accessToken": "old-token", "refreshToken": "rt", "expiresIn": 30}, user_id="u-admin", can_manage=True)
    refreshed: list[str] = []

    def _fake_refresh(srv: dict[str, Any], *, http_client_factory: Any = None) -> dict[str, Any]:
        refreshed.append(srv["id"])
        gw._store_oauth_token(
            srv["oauth"], {"accessToken": "fresh-token", "expiresIn": 3600}, clear_pending=False
        )
        return {"accessToken": "fresh-token", "expiresAt": srv["oauth"]["expiresAt"]}

    monkeypatch.setattr(gw, "_refresh_oauth_token", _fake_refresh)

    configs = gw.list_active_external_mcp_configs()

    assert refreshed == [SERVER_ID]
    assert configs[0]["headers"]["Authorization"] == "Bearer fresh-token"


def test_chat_config_skips_server_when_oauth_token_is_unusable() -> None:
    gw = CoreAiGatewayService()
    srv = _connected_server(gw)
    gw.save_oauth_token(SERVER_ID, {"accessToken": ACCESS_TOKEN}, user_id="u-admin", can_manage=True)
    gw._external_mcp[SERVER_ID]["oauth"]["expiresAt"] = _iso_after(-5)

    assert gw.list_active_external_mcp_configs() == []

    # 原因落到记录上：MCP 页面的徽标转为「连接失败」并带悬停提示
    assert srv["status"] == "连接失败"
    assert "重新授权" in (srv["lastError"] or "")


# ----------------------------------------------------------------------
# 2. 对话链路端到端：模型能否看到受 OAuth 保护的服务
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_chat_path_loads_oauth_protected_mcp_tools() -> None:
    gw = CoreAiGatewayService()
    _connected_server(gw)
    gw.save_oauth_token(SERVER_ID, {"accessToken": ACCESS_TOKEN, "expiresIn": 3600}, user_id="u-admin", can_manage=True)
    seen_auth: list[str] = []
    built = build_agent_toolkit(
        ai_gateway=gw,
        mcp_http_client_factory=_mcp_client_factory(_protected_mcp_handler(f"Bearer {ACCESS_TOKEN}", seen_auth)),
    )

    assert await _mcp_tool_names(built.toolkit) == [f"mcp__{SERVER_ID}__{TOOL_NAME}"]
    assert seen_auth and all(auth == f"Bearer {ACCESS_TOKEN}" for auth in seen_auth)


@pytest.mark.asyncio
async def test_chat_path_marks_server_failed_when_listing_is_rejected() -> None:
    gw = CoreAiGatewayService()
    srv = _connected_server(gw, authToken="revoked-token")
    built = build_agent_toolkit(
        ai_gateway=gw,
        mcp_http_client_factory=_mcp_client_factory(_protected_mcp_handler("Bearer valid-token", [])),
    )

    # AgentScope 吞掉拉取异常：不抛，只是该服务的工具不在模型可见列表里
    assert await _mcp_tool_names(built.toolkit) == []

    # 不再静默：状态与原因写回记录，下一轮对话不再挂载
    assert srv["status"] == "连接失败"
    assert "对话加载 MCP 工具失败" in (srv["lastError"] or "")
    assert "revoked-token" not in (srv["lastError"] or "")
    assert gw.list_active_external_mcp_configs() == []
