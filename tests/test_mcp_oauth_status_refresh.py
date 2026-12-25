"""WHTEST-1082 / WHTEST-1077 回归：外部 MCP 授权后连接状态即时刷新；状态筛选去掉「未测试」。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from wharttest_services import mcp_client as mcp_client_module
from wharttest_services.ai_gateway import CoreAiGatewayService

_ORIG_HTTPX_CLIENT = httpx.Client
_RESOURCE = "https://mcp.example.com/mcp"
_TOKEN = "fresh-oauth-token"


def _mock_client_factory(transport: httpx.BaseTransport):
    # 自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输、只构造一次（WHTEST-1206）。
    class _MockClient(_ORIG_HTTPX_CLIENT):
        def __init__(self, *, timeout: Any = None, follow_redirects: bool = True) -> None:
            super().__init__(
                transport=transport, timeout=timeout, follow_redirects=follow_redirects
            )

    return _MockClient


def _mcp_handler(expected_auth: str):
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(405)
        auth = request.headers.get("authorization", "")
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
                        "serverInfo": {"name": "mock-svc", "version": "1.0.0"},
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
                            {"name": "do_thing", "description": "做事", "inputSchema": {"type": "object", "properties": {}}}
                        ]
                    },
                },
            )
        return httpx.Response(404)

    return _handler


def _add_server(gw: CoreAiGatewayService) -> None:
    gw.add_external_mcp(
        {"id": "svc", "name": "Svc", "transport": "HTTP", "command": _RESOURCE},
        user_id="u-admin",
        can_manage=True,
    )


def test_save_oauth_token_refreshes_status_to_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    """授权前测试连接 401 → 连接失败；保存令牌后立即重测，状态应转「已连接」并带工具。"""
    monkeypatch.setattr(
        mcp_client_module.httpx, "Client", _mock_client_factory(httpx.MockTransport(_mcp_handler(f"Bearer {_TOKEN}")))
    )
    gw = CoreAiGatewayService()
    _add_server(gw)
    gw.test_external_mcp("svc", user_id="u-admin", can_manage=True)
    assert gw._external_mcp["svc"]["status"] == "连接失败"

    gw.save_oauth_token("svc", {"accessToken": _TOKEN, "expiresIn": 3600}, user_id="u-admin", can_manage=True)

    srv = gw._external_mcp["svc"]
    assert srv["status"] == "已连接"
    assert srv["toolsCount"] == 1
    assert srv["oauth"]["accessToken"] == _TOKEN


def test_exchange_code_refreshes_status_to_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    """降级路径二（code 换令牌）同样在授权后立即刷新连接状态。"""
    monkeypatch.setattr(
        mcp_client_module.httpx, "Client", _mock_client_factory(httpx.MockTransport(_mcp_handler(f"Bearer {_TOKEN}")))
    )
    gw = CoreAiGatewayService()
    _add_server(gw)
    srv = gw._external_mcp["svc"]
    srv["status"] = "连接失败"
    # 直接构造可换 token 的授权会话，绕过真实授权服务器网络。
    oauth = gw._ensure_oauth(srv)
    oauth.update(
        {
            "authorizationServer": "https://as.example.com",
            "clientId": "cid",
            "codeVerifier": "verifier",
            "state": "st",
            "stateExpiresAt": "2999-01-01T00:00:00+00:00",
            "redirectUri": "https://wharttest.example.com/callback",
        }
    )

    def _fake_exchange(self, srv, oauth, code, *, redirect_uri=None, http_client_factory=None):
        return {"accessToken": _TOKEN, "expiresIn": 3600}

    monkeypatch.setattr(CoreAiGatewayService, "_exchange_code_for_token", _fake_exchange)
    gw.exchange_oauth_code("svc", {"code": "abc"}, user_id="u-admin", can_manage=True)

    assert srv["status"] == "已连接"
    assert srv["toolsCount"] == 1


def test_failed_refresh_after_oauth_keeps_existing_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """授权后重测失败（离线 / 令牌暂未生效）不得把既有「已连接」状态打回连接失败，也不清空令牌。"""
    # 所有请求 404：握手必然失败。
    monkeypatch.setattr(
        mcp_client_module.httpx,
        "Client",
        _mock_client_factory(httpx.MockTransport(lambda request: httpx.Response(404))),
    )
    gw = CoreAiGatewayService()
    _add_server(gw)
    srv = gw._external_mcp["svc"]
    srv["status"] = "已连接"
    srv["tools"] = [{"name": "do_thing", "description": "做事"}]
    srv["toolsCount"] = 1

    gw.save_oauth_token("svc", {"accessToken": _TOKEN}, user_id="u-admin", can_manage=True)

    assert srv["status"] == "已连接"
    assert srv["toolsCount"] == 1
    assert srv["oauth"]["accessToken"] == _TOKEN


def test_status_filter_drops_untested_option() -> None:
    """WHTEST-1077：状态查询列表不再提供「未测试」筛选项。"""
    root = Path(__file__).resolve().parents[1]
    panel = (root / "apps/web/src/pages/settings/panes/mcp/McpServers.ExternalPanel.tsx").read_text(encoding="utf-8")
    api = (root / "apps/web/src/pages/settings/panes/mcp/McpServers.api.ts").read_text(encoding="utf-8")
    assert '<option value="未测试">' not in panel
    assert "'未测试'" not in api.split("ExternalStatusFilter")[1].split(";")[0]
