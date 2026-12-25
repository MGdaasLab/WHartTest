"""WHTEST-1011 回归：/mcp 伪造令牌洪泛不得占满合法 OAuth 客户端的共享限流配额。"""

from __future__ import annotations

import base64
import hashlib
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import PlatformRuntime, create_app
from wharttest_services.ai_gateway import platform_mcp_approvals as approvals

_CB = "http://127.0.0.1:55556/cb"
_PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


@pytest.fixture(autouse=True)
def _clear_rate_windows():
    approvals._PLATFORM_MCP_RATE_WINDOWS.clear()
    approvals._PLATFORM_MCP_UNAUTH_IP_WINDOWS.clear()
    yield
    approvals._PLATFORM_MCP_RATE_WINDOWS.clear()
    approvals._PLATFORM_MCP_UNAUTH_IP_WINDOWS.clear()


def _pkce_pair() -> tuple[str, str]:
    verifier = "wharttest-quota-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


async def _issue_oauth_token(client: AsyncClient) -> str:
    """走真实 DCR + 授权确认 + PKCE 换 token，拿到合法 wht_mcp_at_ 访问令牌。"""
    reg = await client.post(
        "/oauth/register", json={"client_name": "Quota Client", "redirect_uris": [_CB]}
    )
    assert reg.status_code in (200, 201), reg.text
    client_id = reg.json()["client_id"]
    verifier, challenge = _pkce_pair()
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": _CB,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": "mcp:tools",
        "state": "st-quota",
    }
    authz = await client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert authz.status_code == 302
    approve = await client.post(
        "/api/v1/ai/mcp/platform/oauth/decision",
        json={
            "responseType": "code",
            "clientId": client_id,
            "redirectUri": _CB,
            "codeChallenge": challenge,
            "codeChallengeMethod": "S256",
            "scope": "mcp:tools",
            "state": "st-quota",
            "decision": "approve",
            "ttlDays": 7,
        },
    )
    assert approve.status_code == 200, approve.text
    code = parse_qs(urlparse(approve.json()["redirectTo"]).query)["code"][0]
    tok = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": _CB,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200, tok.text
    token = tok.json()["access_token"]
    assert token.startswith("wht_mcp_at_")
    return token


def _client_for(app: Any, ip: str) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, client=(ip, 12345)),
        base_url="http://127.0.0.1:8080",
    )


@pytest.mark.asyncio
async def test_forged_token_flood_does_not_starve_legit_oauth_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原缺陷复现：攻击者以伪造 wht_mcp_at_ 令牌洪泛 /mcp。

    旧实现把未认证请求计入全局单键配额，合法 OAuth 客户端被 429 拒绝服务；
    修复后洪泛只压满攻击者自己 IP 的预限流窗口（且在查库前被拦下），
    合法客户端的 POST 配额不受影响。
    """
    rt = PlatformRuntime(database_url=":memory:")
    app = create_app(rt, require_auth=False)
    monkeypatch.setattr(approvals, "_UNAUTH_IP_MIN_PER_MIN", 4)
    rt.core.ai_gateway._platform_mcp["rateLimitPerMin"] = 2
    lookups = {"n": 0}
    orig_verify = rt.core.mcp_oauth.verify_access_token_async

    async def counting_verify(token: str) -> Any:
        lookups["n"] += 1
        return await orig_verify(token)

    monkeypatch.setattr(rt.core.mcp_oauth, "verify_access_token_async", counting_verify)
    forged = {"Authorization": "Bearer wht_mcp_at_forged"}
    try:
        async with _client_for(app, "10.0.9.10") as victim:
            token = await _issue_oauth_token(victim)
            async with _client_for(app, "10.0.9.9") as attacker:
                for _ in range(4):
                    r = await attacker.post("/mcp", headers=forged, json=_PING)
                    assert r.status_code == 401
                flood = await attacker.post("/mcp", headers=forged, json=_PING)
                assert flood.status_code == 429
                assert flood.json()["code"] == "mcp_rate_limited"
                # WHTEST-808 边界保留：超限请求在令牌查库前被拦下
                assert lookups["n"] == 4
            # 合法客户端不受洪泛影响：全局配额仍然完整可用
            headers = {"Authorization": f"Bearer {token}"}
            ok1 = await victim.post(
                "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
            )
            assert ok1.status_code == 200, ok1.text
            ok2 = await victim.post("/mcp", headers=headers, json=_PING)
            assert ok2.status_code == 200
            # 认证成功的 POST 不再受全局配额限流（已移除 60 次/分钟限制）
            extra = await victim.post("/mcp", headers=headers, json=_PING)
            assert extra.status_code == 200
    finally:
        rt.core.ai_gateway._platform_mcp["rateLimitPerMin"] = 60


@pytest.mark.asyncio
async def test_oauth_get_delete_do_not_consume_shared_quota() -> None:
    """OAuth 分支与静态令牌分支计费口径统一：仅 POST 消耗共享配额，GET/DELETE 不扣。"""
    rt = PlatformRuntime(database_url=":memory:")
    app = create_app(rt, require_auth=False)
    rt.core.ai_gateway._platform_mcp["rateLimitPerMin"] = 2
    try:
        async with _client_for(app, "10.0.9.10") as client:
            token = await _issue_oauth_token(client)
            headers = {"Authorization": f"Bearer {token}"}
            for _ in range(2):
                assert (await client.post("/mcp", headers=headers, json=_PING)).status_code == 200
            # 配额已满：GET/DELETE 是会话管理操作，不扣配额也不被 429
            got = await client.get("/mcp", headers=headers)
            assert got.status_code == 405
            deleted = await client.delete("/mcp", headers=headers)
            assert deleted.status_code == 204
            # 静态令牌分支同口径
            approvals._PLATFORM_MCP_RATE_WINDOWS.clear()
            static = {"Authorization": f"Bearer {rt.core.ai_gateway._platform_mcp['token']}"}
            assert (await client.get("/mcp", headers=static)).status_code == 405
            assert (await client.delete("/mcp", headers=static)).status_code == 204
            for _ in range(3):
                assert (await client.post("/mcp", headers=static, json=_PING)).status_code == 200
    finally:
        rt.core.ai_gateway._platform_mcp["rateLimitPerMin"] = 60


@pytest.mark.asyncio
async def test_unauth_ip_window_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """预限流窗口按 IP 有界：大量不同来源 IP 不会无限撑内存（清扫 + 上限清空）。"""
    rt = PlatformRuntime(database_url=":memory:")
    gw = rt.core.ai_gateway
    monkeypatch.setattr(approvals, "_UNAUTH_IP_MAX_ENTRIES", 8)
    for idx in range(8):
        gw.enforce_platform_mcp_unauth_ip_limit(f"10.10.0.{idx}")
    state = approvals._PLATFORM_MCP_UNAUTH_IP_WINDOWS[gw]
    assert len(state["ips"]) == 8
    gw.enforce_platform_mcp_unauth_ip_limit("10.10.0.99")
    assert len(state["ips"]) == 1
    # 同一 IP 超阈值 → 429；阈值下限不低于 2×rateLimitPerMin
    monkeypatch.setattr(approvals, "_UNAUTH_IP_MIN_PER_MIN", 3)
    gw._platform_mcp["rateLimitPerMin"] = 1
    for _ in range(3):
        gw.enforce_platform_mcp_unauth_ip_limit("10.20.0.1")
    with pytest.raises(Exception) as err:
        gw.enforce_platform_mcp_unauth_ip_limit("10.20.0.1")
    assert getattr(err.value, "code", "") == "mcp_rate_limited"
    assert getattr(err.value, "http_status", 0) == 429
