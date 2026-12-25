"""远程 MCP OAuth 授权（docs/MCP-OAUTH.md）回归测试。

覆盖：discovery 成功、DCR 失败降级 manual、state 过期、code 换 token、
凭据永不出现在序列化结果里、disconnect 清空、测试连接遇 401 的提示、
以及 mcp_client 的 60 秒提前刷新与刷新失败回写。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from wharttest_contracts import ServiceError
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_services import mcp_oauth as mcp_oauth_module
from wharttest_services.ai_gateway import CoreAiGatewayService
from wharttest_services.mcp_client import RemoteMcpClient
from wharttest_services.mcp_oauth import (
    discover_oauth_metadata,
    parse_www_authenticate,
    probe_www_authenticate,
    resolve_callback_base_url,
)

_ORIG_HTTPX_CLIENT = httpx.Client

RESOURCE_URL = "https://mcp.example.com/mcp"
RESOURCE_METADATA_URL = "https://mcp.example.com/.well-known/oauth-protected-resource"
ISSUER = "https://as.example.com"
AUTHORIZE_ENDPOINT = f"{ISSUER}/authorize"
TOKEN_ENDPOINT = f"{ISSUER}/token"
REGISTER_ENDPOINT = f"{ISSUER}/register"

ACCESS_TOKEN = "at-secret-123456"
REFRESH_TOKEN = "rt-secret-654321"
CLIENT_SECRET = "cs-secret-abcdef"
CALLBACK_CODE = "auth-code-xyz"


def _iso_after(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


class _OAuthWorld:
    """MockTransport 里的最小 OAuth 世界：401 挑战 + 资源/AS 元数据 + DCR + token 端点。"""

    def __init__(self) -> None:
        self.register_status = 201
        self.token_status = 200
        self.register_calls = 0
        self.token_calls: list[dict[str, str]] = []
        self.register_payloads: list[dict[str, Any]] = []
        self.challenge = (
            'Bearer error="invalid_token", resource_metadata="'
            f'{RESOURCE_METADATA_URL}"'
        )
        self.token_payload: dict[str, Any] = {
            "access_token": ACCESS_TOKEN,
            "refresh_token": REFRESH_TOKEN,
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url == RESOURCE_URL:
            return httpx.Response(401, headers={"WWW-Authenticate": self.challenge})
        if request.method == "GET" and url == RESOURCE_METADATA_URL:
            return httpx.Response(
                200,
                json={
                    "resource": RESOURCE_URL,
                    "authorization_servers": [ISSUER],
                    "bearer_methods_supported": ["header"],
                },
            )
        if request.method == "GET" and url == f"{ISSUER}/.well-known/oauth-authorization-server":
            # 故意 404：验证 openid-configuration 兜底
            return httpx.Response(404)
        if request.method == "GET" and url == f"{ISSUER}/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": AUTHORIZE_ENDPOINT,
                    "token_endpoint": TOKEN_ENDPOINT,
                    "registration_endpoint": REGISTER_ENDPOINT,
                    "scopes_supported": ["mcp.read"],
                },
            )
        if request.method == "POST" and url == REGISTER_ENDPOINT:
            self.register_calls += 1
            self.register_payloads.append(json.loads(request.content.decode("utf-8")))
            if self.register_status >= 400:
                return httpx.Response(self.register_status, json={"error": "invalid_redirect_uri"})
            return httpx.Response(
                self.register_status,
                json={
                    "client_id": "registered-client",
                    "client_secret": CLIENT_SECRET,
                    "redirect_uris": ["https://wharttest.example.com/api/v1/ai/mcp/oauth/callback"],
                },
            )
        if request.method == "POST" and url == TOKEN_ENDPOINT:
            form = dict(httpx.QueryParams(request.content.decode("utf-8")))
            self.token_calls.append(form)
            if self.token_status >= 400:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            return httpx.Response(self.token_status, json=self.token_payload)
        return httpx.Response(404)

    def factory(self) -> Any:
        transport = httpx.MockTransport(self.handler)

    # 自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输、只构造一次（WHTEST-1206）。
        def _factory(*, timeout: Any = None, follow_redirects: bool = True) -> httpx.Client:
            return _ORIG_HTTPX_CLIENT(
                transport=transport,
                timeout=timeout,
                follow_redirects=follow_redirects,
            )

        return _factory


def _add_server(gw: CoreAiGatewayService, **extra: Any) -> dict[str, Any]:
    payload = {
        "id": "remote-mcp",
        "name": "远程 MCP",
        "transport": "HTTP",
        "command": RESOURCE_URL,
    }
    payload.update(extra)
    return gw.add_external_mcp(payload, user_id="u-admin", can_manage=True)


def _oauth_rec(gw: CoreAiGatewayService) -> dict[str, Any]:
    return gw._external_mcp["remote-mcp"]["oauth"]


# ----------------------------------------------------------------------
# 1. 元数据发现
# ----------------------------------------------------------------------
def test_www_authenticate_and_discovery_use_openid_configuration_fallback() -> None:
    params = parse_www_authenticate(
        'Bearer error="invalid_token", resource_metadata="https://mcp.example.com/meta"'
    )
    assert params["resource_metadata"] == "https://mcp.example.com/meta"

    world = _OAuthWorld()
    challenge = probe_www_authenticate(
        resource_url=RESOURCE_URL, http_client_factory=world.factory()
    )
    assert "resource_metadata" in (challenge or "")
    metadata = discover_oauth_metadata(
        resource_url=RESOURCE_URL,
        www_authenticate=challenge,
        http_client_factory=world.factory(),
    )
    assert metadata is not None
    assert metadata.authorization_server == ISSUER
    assert metadata.authorization_endpoint == AUTHORIZE_ENDPOINT
    assert metadata.token_endpoint == TOKEN_ENDPOINT
    assert metadata.registration_endpoint == REGISTER_ENDPOINT
    assert metadata.scopes_supported == ("mcp.read",)


def test_discovery_returns_none_when_not_declared() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    # 自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输、只构造一次（WHTEST-1206）。
    def _factory(*, timeout: Any = None, follow_redirects: bool = True) -> httpx.Client:
        return _ORIG_HTTPX_CLIENT(
            transport=httpx.MockTransport(_handler),
            timeout=timeout,
            follow_redirects=follow_redirects,
        )

    assert (
        discover_oauth_metadata(resource_url=RESOURCE_URL, http_client_factory=_factory)
        is None
    )


def test_resolve_callback_base_url_priority() -> None:
    env = {"WHARTTEST_PUBLIC_BASE_URL": "https://wharttest.example.com/"}
    assert (
        resolve_callback_base_url({"host": "10.0.0.5:8080"}, environ=env)
        == "https://wharttest.example.com"
    )
    assert (
        resolve_callback_base_url(
            {
                "host": "internal:8080",
                "x-forwarded-proto": "https,http",
                "x-forwarded-host": "10.0.0.5:8080",
            },
            environ={},
        )
        == "https://10.0.0.5:8080"
    )
    assert resolve_callback_base_url({"host": "10.0.0.5:8080"}, environ={}) == "http://10.0.0.5:8080"
    # 本机地址浏览器不可达 → 降级 manual
    assert resolve_callback_base_url({"host": "127.0.0.1:8080"}, environ={}) is None
    assert resolve_callback_base_url({"host": "localhost:8080"}, environ={}) is None


# ----------------------------------------------------------------------
# 2. 发起授权 + DCR 降级
# ----------------------------------------------------------------------
def test_start_oauth_callback_mode_registers_client_and_builds_pkce_url() -> None:
    world = _OAuthWorld()
    gw = CoreAiGatewayService()
    _add_server(gw)

    started = gw.start_external_mcp_oauth(
        "remote-mcp",
        public_base_url="https://wharttest.example.com",
        http_client_factory=world.factory(), user_id="u-admin", can_manage=True,
    )
    assert started["mode"] == "callback"
    assert started["redirectUri"] == (
        "https://wharttest.example.com/api/v1/ai/mcp/oauth/callback"
    )
    assert started["reason"] is None
    assert started["authorizationServer"] == ISSUER
    assert started["resource"] == RESOURCE_URL
    assert started["authorizeUrl"].startswith(f"{AUTHORIZE_ENDPOINT}?")
    assert "code_challenge_method=S256" in started["authorizeUrl"]
    assert "client_id=registered-client" in started["authorizeUrl"]
    assert "state=" in started["authorizeUrl"]

    oauth = _oauth_rec(gw)
    assert oauth["mode"] == "callback"
    assert oauth["clientId"] == "registered-client"
    assert oauth["clientSecret"] == CLIENT_SECRET
    assert oauth["state"] == started["state"]
    assert len(oauth["codeVerifier"]) >= 43
    # 注册请求声明的回调地址与授权 URL 里的 redirect_uri 一致
    assert world.register_payloads[0]["redirect_uris"] == [started["redirectUri"]]


def test_start_oauth_degrades_to_manual_when_unreachable_or_registration_fails() -> None:
    world = _OAuthWorld()
    gw = CoreAiGatewayService()
    _add_server(gw)

    # 1) 拿不到回调地址 → manual（reason=callback_unreachable），授权地址仍可复制
    unreachable = gw.start_external_mcp_oauth(
        "remote-mcp", public_base_url=None, http_client_factory=world.factory(), user_id="u-admin", can_manage=True,
    )
    assert unreachable["mode"] == "manual"
    assert unreachable["redirectUri"] is None
    assert unreachable["reason"] == "callback_unreachable"
    assert unreachable["authorizeUrl"].startswith(f"{AUTHORIZE_ENDPOINT}?")
    assert "client_id=registered-client" in unreachable["authorizeUrl"]

    # 2) 已注册的 client_id 仍在，但回调地址变化导致重新注册失败 → manual + dynamic_registration_failed
    world.register_status = 500
    degraded = gw.start_external_mcp_oauth(
        "remote-mcp",
        public_base_url="https://other.example.com",
        http_client_factory=world.factory(), user_id="u-admin", can_manage=True,
    )
    assert degraded["mode"] == "manual"
    assert degraded["redirectUri"] is None
    assert degraded["reason"] == "dynamic_registration_failed"
    assert "client_id=registered-client" in degraded["authorizeUrl"]
    assert world.register_calls >= 2


def test_start_oauth_without_client_id_and_no_registration_is_unsupported() -> None:
    world = _OAuthWorld()
    world.register_status = 500
    gw = CoreAiGatewayService()
    _add_server(gw)
    with pytest.raises(ServiceError) as exc:
        gw.start_external_mcp_oauth(
            "remote-mcp",
            public_base_url="https://wharttest.example.com",
            http_client_factory=world.factory(), user_id="u-admin", can_manage=True,
        )
    assert exc.value.code == "mcp_oauth_unsupported"
    assert exc.value.http_status == 400


def test_start_oauth_unsupported_when_server_declares_no_oauth() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            # 不需要认证的 MCP 服务：直接 200
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})
        return httpx.Response(404)

    # 自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输、只构造一次（WHTEST-1206）。
    def _factory(*, timeout: Any = None, follow_redirects: bool = True) -> httpx.Client:
        return _ORIG_HTTPX_CLIENT(
            transport=httpx.MockTransport(_handler),
            timeout=timeout,
            follow_redirects=follow_redirects,
        )

    gw = CoreAiGatewayService()
    _add_server(gw)
    with pytest.raises(ServiceError) as exc:
        gw.start_external_mcp_oauth(
            "remote-mcp",
            public_base_url="https://wharttest.example.com",
            http_client_factory=_factory, user_id="u-admin", can_manage=True,
        )
    assert exc.value.code == "mcp_oauth_unsupported"


# ----------------------------------------------------------------------
# 3. state 过期 / 一次性
# ----------------------------------------------------------------------
def test_callback_state_expired_and_cleared() -> None:
    world = _OAuthWorld()
    gw = CoreAiGatewayService()
    _add_server(gw)
    started = gw.start_external_mcp_oauth(
        "remote-mcp",
        public_base_url="https://wharttest.example.com",
        http_client_factory=world.factory(), user_id="u-admin", can_manage=True,
    )
    oauth = _oauth_rec(gw)
    oauth["stateExpiresAt"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat(
        timespec="seconds"
    )

    with pytest.raises(ServiceError) as exc:
        gw.complete_oauth_callback(
            state=started["state"],
            code=CALLBACK_CODE,
            http_client_factory=world.factory(),
        )
    assert exc.value.code == "mcp_oauth_state_expired"
    assert exc.value.http_status == 409
    assert oauth["state"] is None
    assert oauth["codeVerifier"] is None
    # state 已一次性作废：再次回调不再匹配
    with pytest.raises(ServiceError) as again:
        gw.complete_oauth_callback(
            state=started["state"],
            code=CALLBACK_CODE,
            http_client_factory=world.factory(),
        )
    assert again.value.code == "mcp_oauth_invalid_state"


# ----------------------------------------------------------------------
# 4. code 换 token + 脱敏 + disconnect
# ----------------------------------------------------------------------
def test_callback_exchanges_code_and_never_leaks_credentials() -> None:
    world = _OAuthWorld()
    gw = CoreAiGatewayService()
    _add_server(gw)
    started = gw.start_external_mcp_oauth(
        "remote-mcp",
        public_base_url="https://wharttest.example.com",
        http_client_factory=world.factory(), user_id="u-admin", can_manage=True,
    )

    verifier_before = _oauth_rec(gw)["codeVerifier"]
    result = gw.complete_oauth_callback(
        state=started["state"],
        code=CALLBACK_CODE,
        http_client_factory=world.factory(),
    )
    assert result["oauth"]["authorized"] is True
    assert result["oauth"]["mode"] == "callback"
    assert result["oauth"]["hasRefreshToken"] is True
    assert result["oauth"]["expiresAt"]

    oauth = _oauth_rec(gw)
    assert oauth["accessToken"] == ACCESS_TOKEN
    assert oauth["refreshToken"] == REFRESH_TOKEN
    assert oauth["state"] is None and oauth["codeVerifier"] is None
    # code 换 token 时带上了 PKCE verifier，且只发往 token 端点
    assert world.token_calls[0]["grant_type"] == "authorization_code"
    assert world.token_calls[0]["code"] == CALLBACK_CODE
    assert world.token_calls[0]["code_verifier"] == verifier_before

    listed = gw.list_external_mcp()
    status = gw.oauth_status("remote-mcp")
    dumped = json.dumps([listed, status, result], ensure_ascii=False)
    for secret in (ACCESS_TOKEN, REFRESH_TOKEN, CLIENT_SECRET, verifier_before):
        assert secret not in dumped
    # oauth 对象只暴露契约 §3 的 6 个字段
    assert set(status["oauth"]) == {
        "authorized",
        "mode",
        "expiresAt",
        "hasRefreshToken",
        "authorizationServer",
        "lastError",
    }
    # 顶层序列化也不再带 oauth 原文（内部 oauth 字典整体被替换成脱敏对象）
    assert listed["items"][0]["oauth"]["authorized"] is True


def test_exchange_accepts_full_callback_url_and_disconnect_clears_tokens() -> None:
    world = _OAuthWorld()
    gw = CoreAiGatewayService()
    _add_server(gw)
    started = gw.start_external_mcp_oauth(
        "remote-mcp",
        public_base_url="https://wharttest.example.com",
        http_client_factory=world.factory(), user_id="u-admin", can_manage=True,
    )
    callback_url = (
        "https://wharttest.example.com/api/v1/ai/mcp/oauth/callback"
        f"?code={CALLBACK_CODE}&state={started['state']}"
    )
    exchanged = gw.exchange_oauth_code(
        "remote-mcp", {"code": callback_url}, http_client_factory=world.factory(), user_id="u-admin", can_manage=True,
    )
    assert exchanged["ok"] is True
    assert exchanged["oauth"]["authorized"] is True
    assert ACCESS_TOKEN not in json.dumps(exchanged, ensure_ascii=False)

    disconnected = gw.disconnect_external_mcp_oauth("remote-mcp", user_id="u-admin", can_manage=True)
    assert disconnected["ok"] is True
    assert disconnected["oauth"]["authorized"] is False
    assert disconnected["oauth"]["hasRefreshToken"] is False
    assert disconnected["oauth"]["authorizationServer"] == ISSUER
    oauth = _oauth_rec(gw)
    assert oauth["accessToken"] is None
    assert oauth["refreshToken"] is None
    assert oauth["expiresAt"] is None
    assert oauth["state"] is None and oauth["codeVerifier"] is None


def test_save_oauth_token_rejects_empty_and_hides_value() -> None:
    gw = CoreAiGatewayService()
    _add_server(gw)
    with pytest.raises(ServiceError) as exc:
        gw.save_oauth_token("remote-mcp", {"accessToken": "   "}, user_id="u-admin", can_manage=True)
    assert exc.value.code == "invalid_access_token"
    assert exc.value.http_status == 400

    saved = gw.save_oauth_token(
        "remote-mcp",
        {"accessToken": ACCESS_TOKEN, "refreshToken": REFRESH_TOKEN, "expiresIn": 120}, user_id="u-admin", can_manage=True,
    )
    assert saved["oauth"]["authorized"] is True
    assert saved["oauth"]["hasRefreshToken"] is True
    assert ACCESS_TOKEN not in json.dumps(saved, ensure_ascii=False)


# ----------------------------------------------------------------------
# 5. 测试连接遇 401 → 提示需要授权
# ----------------------------------------------------------------------
def test_test_connection_on_401_reports_oauth_required(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _OAuthWorld()

    # 自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输、只构造一次（WHTEST-1206）。
    def _factory(*, timeout: Any = None, follow_redirects: bool = True) -> httpx.Client:
        return _ORIG_HTTPX_CLIENT(
            transport=httpx.MockTransport(world.handler),
            timeout=timeout,
            follow_redirects=follow_redirects,
        )

    monkeypatch.setattr(mcp_oauth_module.httpx, "Client", _factory)

    gw = CoreAiGatewayService()
    _add_server(gw, authToken="stale-static-token")
    tested = gw.test_external_mcp("remote-mcp", user_id="u-admin", can_manage=True)
    assert tested["ok"] is False
    assert tested["status"] == "连接失败"
    assert "OAuth" in tested["message"]
    assert tested["oauth"]["authorized"] is False
    assert tested["oauth"]["authorizationServer"] == ISSUER
    assert gw._external_mcp["remote-mcp"]["lastError"] == tested["message"]
    # 静态令牌失败与 OAuth 无关的错误口径保持不变：其它错误文案不出现 OAuth 提示
    assert "访问令牌或请求头" not in tested["message"]


# ----------------------------------------------------------------------
# 6. mcp_client：OAuth 令牌优先 + 60 提前刷新 + 刷新失败回写
# ----------------------------------------------------------------------
def test_mcp_client_prefers_oauth_token_and_refreshes_before_expiry() -> None:
    seen_auth: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        seen_auth.append(request.headers.get("authorization", ""))
        if method == "initialize":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26"}}
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": "ping"}]}}
            )
        return httpx.Response(404)

    # 自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输、只构造一次（WHTEST-1206）。
    def _factory(*, timeout: Any = None, follow_redirects: bool = True) -> httpx.Client:
        return _ORIG_HTTPX_CLIENT(
            transport=httpx.MockTransport(_handler),
            timeout=timeout,
            follow_redirects=follow_redirects,
        )

    refreshed: list[int] = []

    def _refresh() -> dict[str, Any]:
        refreshed.append(1)
        return {"accessToken": "fresh-oauth-token", "expiresAt": _iso_after(3600)}

    client = RemoteMcpClient(
        url=RESOURCE_URL,
        transport="HTTP",
        auth_token="static-token",
        headers={"Authorization": "Bearer manual-header"},
        http_client_factory=_factory,
        oauth_access_token="old-oauth-token",
        oauth_expires_at=_iso_after(10),
        oauth_refresh=_refresh,
    )
    result = client.discover_tools()
    assert [t["name"] for t in result["tools"]] == ["ping"]
    assert refreshed == [1]
    assert seen_auth and all(auth == "Bearer fresh-oauth-token" for auth in seen_auth)


def test_mcp_client_refresh_failure_is_reported_not_silent() -> None:
    errors: list[str] = []

    def _boom() -> dict[str, Any]:
        raise RuntimeError("refresh endpoint down")

    client = RemoteMcpClient(
        url=RESOURCE_URL,
        transport="HTTP",
        oauth_access_token="expiring-token",
        oauth_expires_at=_iso_after(5),
        oauth_refresh=_boom,
        on_oauth_error=errors.append,
    )
    with pytest.raises(ServiceError) as exc:
        client.discover_tools()
    assert exc.value.code == "mcp_oauth_refresh_failed"
    assert errors and "刷新失败" in errors[0]
    assert "expiring-token" not in errors[0]


def test_mcp_client_expired_token_without_refresh_requires_reauthorization() -> None:
    errors: list[str] = []
    client = RemoteMcpClient(
        url=RESOURCE_URL,
        transport="HTTP",
        oauth_access_token="expired-token",
        oauth_expires_at=_iso_after(-5),
        on_oauth_error=errors.append,
    )
    with pytest.raises(ServiceError) as exc:
        client.discover_tools()
    assert exc.value.code == "mcp_oauth_token_expired"
    assert errors and "重新授权" in errors[0]


# ----------------------------------------------------------------------
# 7. HTTP 端点 + 回调结果页（免登录、一次性 state、不回显 token）
# ----------------------------------------------------------------------
def test_oauth_http_routes_and_callback_page(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _OAuthWorld()

    # 自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输、只构造一次（WHTEST-1206）。
    def _factory(*, timeout: Any = None, follow_redirects: bool = True) -> httpx.Client:
        return _ORIG_HTTPX_CLIENT(
            transport=httpx.MockTransport(world.handler),
            timeout=timeout,
            follow_redirects=follow_redirects,
        )

    monkeypatch.setattr(mcp_oauth_module.httpx, "Client", _factory)
    monkeypatch.setenv("WHARTTEST_PUBLIC_BASE_URL", "https://wharttest.example.com")

    app = create_app()
    with AsgiTestClient(app) as client:
        created = client.post(
            "/api/v1/ai/mcp/external",
            json={
                "id": "route-mcp",
                "name": "路由 MCP",
                "transport": "HTTP",
                "command": RESOURCE_URL,
            },
        )
        assert created.status_code == 200
        assert created.json()["oauth"] == {
            "authorized": False,
            "mode": None,
            "expiresAt": None,
            "hasRefreshToken": False,
            "authorizationServer": None,
            "lastError": None,
        }

        started = client.post("/api/v1/ai/mcp/external/route-mcp/oauth/start", json={})
        assert started.status_code == 200
        start_body = started.json()
        assert start_body["mode"] == "callback"
        state = start_body["state"]

        page = client.get(
            "/api/v1/ai/mcp/oauth/callback",
            params={"code": CALLBACK_CODE, "state": state},
        )
        # 免登录回调：不登录也能拿到结果页
        assert page.status_code == 200
        assert "text/html" in page.headers.get("content-type", "")
        assert "授权成功" in page.text
        assert ACCESS_TOKEN not in page.text

        # state 一次性：第二次回调必须失败
        replay = client.get(
            "/api/v1/ai/mcp/oauth/callback",
            params={"code": CALLBACK_CODE, "state": state},
        )
        assert replay.status_code == 400
        assert "授权失败" in replay.text

        status = client.get("/api/v1/ai/mcp/external/route-mcp/oauth/status")
        assert status.status_code == 200
        assert status.json()["oauth"]["authorized"] is True
        assert ACCESS_TOKEN not in status.text

        token_saved = client.post(
            "/api/v1/ai/mcp/external/route-mcp/oauth/token",
            json={"accessToken": ACCESS_TOKEN, "expiresIn": 60},
        )
        assert token_saved.status_code == 200
        assert ACCESS_TOKEN not in token_saved.text

        disconnected = client.post("/api/v1/ai/mcp/external/route-mcp/oauth/disconnect")
        assert disconnected.status_code == 200
        assert disconnected.json()["oauth"]["authorized"] is False

        missing = client.get("/api/v1/ai/mcp/external/unknown/oauth/status")
        assert missing.status_code == 404
