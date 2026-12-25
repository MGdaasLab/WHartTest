#!/usr/bin/env python3
"""外部 MCP「写错误访问令牌也能通过测试」的回归（WHTEST-1294）。

根因：记录此前 OAuth 授权过之后，静态访问令牌按「OAuth 优先」永远不会被真正发出去——
用户显式写入一个错误令牌再点「测试连接」，握手仍带着旧 OAuth 令牌成功，错误凭据被静默掩盖。
修复口径（最近一次显式动作生效）：显式写入非空静态令牌即切换到静态凭据，OAuth 授权状态一并
作废，测试连接必须带新令牌真实外发；错误令牌必须以 401 失败（fail-closed）。反向不变量：
先配静态令牌、后完成 OAuth 授权的记录，授权令牌照常生效。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from wharttest_services import mcp_client as mcp_client_module
from wharttest_services.ai_gateway import CoreAiGatewayService

SERVER_ID = "ones"
RESOURCE_URL = "https://mcp.example.com/mcp"
RIGHT_TOKEN = "right-static-token"
WRONG_TOKEN = "123"
OAUTH_TOKEN = "oauth-access-token-secret"
TOOL_NAME = "create_issue"

_ORIG_HTTPX_CLIENT = httpx.Client


def _make_mock_client_factory(
    transport: httpx.BaseTransport,
) -> type[httpx.Client]:
    """自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输（WHTEST-1206）。"""

    class _MockClient(_ORIG_HTTPX_CLIENT):
        def __init__(self, *, timeout: Any = None, follow_redirects: bool = True) -> None:
            super().__init__(transport=transport, timeout=timeout, follow_redirects=follow_redirects)

    return _MockClient


def _protected_mcp_handler(
    expected_auth: str, seen_auth: list[str]
) -> Any:
    """只接受指定 Authorization 的 Streamable HTTP MCP 服务。"""

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(405)
        auth = request.headers.get("authorization", "")
        seen_auth.append(auth)
        if auth != expected_auth:
            return httpx.Response(401)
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
                        "serverInfo": {"name": "mock-ones", "version": "1.0.0"},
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
                                "name": TOOL_NAME,
                                "description": "创建工作项",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                    },
                },
            )
        return httpx.Response(404)

    return _handler


@pytest.fixture
def gw() -> CoreAiGatewayService:
    return CoreAiGatewayService()


def _add_server(gw: CoreAiGatewayService, **extra: Any) -> None:
    res = gw.add_external_mcp(
        {
            "id": SERVER_ID,
            "name": "ones",
            "transport": "HTTP",
            "command": RESOURCE_URL,
            **extra,
        },
        user_id="u-admin",
        can_manage=True,
    )
    assert res["status"] == "未测试", res


def _use_handler(monkeypatch: pytest.MonkeyPatch, expected_auth: str) -> list[str]:
    seen_auth: list[str] = []
    monkeypatch.setattr(
        mcp_client_module.httpx,
        "Client",
        _make_mock_client_factory(httpx.MockTransport(_protected_mcp_handler(expected_auth, seen_auth))),
    )
    return seen_auth


def test_wrong_static_token_after_oauth_must_fail_test_connection(
    gw: CoreAiGatewayService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """缺陷本体：OAuth 已授权的记录写入错误静态令牌后，测试连接必须失败而不是拿旧令牌蒙混过关。"""
    _add_server(gw)
    gw.save_oauth_token(
        SERVER_ID, {"accessToken": OAUTH_TOKEN, "expiresIn": 3600}, user_id="u-admin", can_manage=True
    )
    seen = _use_handler(monkeypatch, f"Bearer {OAUTH_TOKEN}")
    ok = gw.test_external_mcp(SERVER_ID, user_id="u-admin", can_manage=True)
    assert ok["ok"] is True, ok
    assert seen and all(auth == f"Bearer {OAUTH_TOKEN}" for auth in seen), seen

    seen2 = _use_handler(monkeypatch, f"Bearer {RIGHT_TOKEN}")
    res = gw.update_external_mcp(
        SERVER_ID, {"authToken": WRONG_TOKEN}, user_id="u-admin", can_manage=True
    )
    # 显式写入静态令牌即作废 OAuth 授权：不再有可用的旧令牌。
    assert res["oauth"]["authorized"] is False, res
    assert res["status"] == "未测试"

    probed = gw.test_external_mcp(SERVER_ID, user_id="u-admin", can_manage=True)
    assert probed["ok"] is False, "错误的访问令牌必须测试失败（fail-closed）"
    assert probed["status"] == "连接失败"
    assert "认证失败" in str(probed["message"]) or "401" in str(probed["message"]), probed
    # 握手真的把错误令牌带了出去（不是被旧 OAuth 令牌顶掉）。
    assert seen2 and all(auth == f"Bearer {WRONG_TOKEN}" for auth in seen2), seen2


def test_correct_static_token_after_oauth_connects(
    gw: CoreAiGatewayService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_server(gw)
    gw.save_oauth_token(
        SERVER_ID, {"accessToken": OAUTH_TOKEN, "expiresIn": 3600}, user_id="u-admin", can_manage=True
    )
    seen = _use_handler(monkeypatch, f"Bearer {RIGHT_TOKEN}")
    gw.update_external_mcp(SERVER_ID, {"authToken": RIGHT_TOKEN}, user_id="u-admin", can_manage=True)
    probed = gw.test_external_mcp(SERVER_ID, user_id="u-admin", can_manage=True)
    assert probed["ok"] is True, probed
    assert probed["toolsCount"] == 1
    assert probed["tools"][0]["name"] == TOOL_NAME
    assert seen and all(auth == f"Bearer {RIGHT_TOKEN}" for auth in seen), seen


def test_oauth_granted_after_static_token_still_takes_effect(
    gw: CoreAiGatewayService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """反向不变量：最近一次显式动作生效——先配静态令牌、后完成 OAuth 授权的记录走授权令牌。"""
    _add_server(gw, authToken="stale-static-token")
    seen = _use_handler(monkeypatch, f"Bearer {OAUTH_TOKEN}")
    gw.save_oauth_token(
        SERVER_ID, {"accessToken": OAUTH_TOKEN, "expiresIn": 3600}, user_id="u-admin", can_manage=True
    )
    probed = gw.test_external_mcp(SERVER_ID, user_id="u-admin", can_manage=True)
    assert probed["ok"] is True, probed
    assert seen and all(auth == f"Bearer {OAUTH_TOKEN}" for auth in seen), seen


def test_chat_runtime_forwards_the_same_wrong_token(
    gw: CoreAiGatewayService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对话链路与测试连接同一套凭证：显式写入的错误令牌同样被对话装配转发（远端拒绝）。"""
    _add_server(gw, authToken=WRONG_TOKEN)
    _use_handler(monkeypatch, f"Bearer {RIGHT_TOKEN}")
    # 「已连接」状态不是凭证正确性的前提：直接把记录标成已连接后装配，检查转发的凭据。
    srv = gw._external_mcp[SERVER_ID]
    srv["status"] = "已连接"
    srv["tools"] = [{"name": TOOL_NAME, "description": "创建工作项", "inputSchema": {"type": "object"}}]
    srv["toolsCount"] = 1
    configs = gw.list_active_external_mcp_configs(user_id="u-admin")
    assert [cfg["id"] for cfg in configs] == [SERVER_ID]
    assert configs[0]["headers"]["Authorization"] == f"Bearer {WRONG_TOKEN}", configs
