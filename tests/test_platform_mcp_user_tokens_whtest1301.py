#!/usr/bin/env python3
"""平台 MCP 访问令牌按用户隔离的回归（WHTEST-1301）。

缺陷：平台 MCP 只有一枚全局共享令牌——A 用户「重新生成」后，B 用户在页面上看到 / 复制到的是
A 的新令牌（秘钥串用）。修复口径：令牌按用户隔离，各自生成 / 轮换、各自展示；入站校验命中
个人令牌即绑定归属账号；旧共享令牌在迁移窗口内继续放行（存量客户端不断），但不再对任何人展示。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_services.ai_gateway import CoreAiGatewayService

PWD = "Wharttest#2026"
ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
ADMIN_ID = "u-admin"


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _identity(app: Any) -> Any:
    return app.state.runtime.core.identity


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    await app.state.runtime.start()
    yield app
    await app.state.runtime.stop()


async def _login(client: AsyncClient, email: str, password: str = PWD) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _invite_admin(app: Any, email: str) -> str:
    async with _new_client(app) as client:
        await _login(client, ADMIN_EMAIL, ADMIN_PWD)
        resp = await client.post(
            "/api/v1/users/invite",
            json={
                "email": email,
                "displayName": email.split("@")[0],
                "role": "admin",
                "initialPassword": PWD,
            },
        )
        assert resp.status_code == 200, resp.text
        return resp.json()


async def _platform_state(client: AsyncClient) -> dict[str, Any]:
    resp = await client.get("/api/v1/ai/mcp/platform")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _regenerate(client: AsyncClient) -> dict[str, Any]:
    resp = await client.post("/api/v1/ai/mcp/platform/regenerate-token")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _mcp_tools_list(app: Any, token: str) -> tuple[int, Any]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as aclient:
        resp = await aclient.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        try:
            body: Any = resp.json()
        except Exception:  # noqa: BLE001 - 非 JSON 响应只断言状态码
            body = None
        return resp.status_code, body


async def test_personal_tokens_isolated_and_rotated_independently(rig: Any) -> None:
    app = rig
    user_b = await _invite_admin(app, "t872-mcp-b@example.com")

    async with _new_client(app) as client_a:
        await _login(client_a, ADMIN_EMAIL, ADMIN_PWD)
        before_a = await _platform_state(client_a)
        # 升级后存量用户都还没有个人令牌：不再展示全局共享令牌。
        assert before_a["hasToken"] is False
        assert before_a["maskedToken"] == ""
        assert before_a["legacySharedTokenActive"] is True

        rotated_a = await _regenerate(client_a)
        state_a = await _platform_state(client_a)
        assert state_a["hasToken"] is True
        assert state_a["maskedToken"] == rotated_a["maskedToken"]
        assert rotated_a["rawToken"] not in __import__("json").dumps(state_a, ensure_ascii=False)

    async with _new_client(app) as client_b:
        await _login(client_b, user_b["email"])
        # A 重置之后，B 看到的仍是「未生成」，绝不是 A 的新令牌（缺陷本体）。
        before_b = await _platform_state(client_b)
        assert before_b["hasToken"] is False
        assert before_b["maskedToken"] == ""
        assert before_b["clientConfig"]["mcpServers"]["wharttest"].get("headers") is None

        rotated_b = await _regenerate(client_b)
        assert rotated_b["rawToken"] != rotated_a["rawToken"], "不同用户的个人令牌必须各自独立"
        state_b = await _platform_state(client_b)
        assert state_b["maskedToken"] == rotated_b["maskedToken"]

        # B 轮换只影响自己：A 的令牌与展示都不变。
        async with _new_client(app) as client_a2:
            await _login(client_a2, ADMIN_EMAIL, ADMIN_PWD)
            state_a_after = await _platform_state(client_a2)
            assert state_a_after["maskedToken"] == rotated_a["maskedToken"]

    # 两个人的令牌都能调 /mcp（各自绑定各自的身份），错误令牌 401。
    status, body = await _mcp_tools_list(app, rotated_a["rawToken"])
    assert (status, isinstance(body, dict)) == (200, True)
    status, body = await _mcp_tools_list(app, rotated_b["rawToken"])
    assert status == 200
    status, _ = await _mcp_tools_list(app, "wht_live_wrong")
    assert status == 401

    # 旧共享令牌在迁移窗口内继续放行（存量客户端不断链）。
    legacy_token = str(app.state.runtime.core.ai_gateway._platform_mcp.get("token") or "")
    assert legacy_token
    status, _ = await _mcp_tools_list(app, legacy_token)
    assert status == 200


def test_service_level_identity_resolution_and_legacy_fallback() -> None:
    gw = CoreAiGatewayService()
    legacy_token = str(gw._platform_mcp.get("token") or "")
    assert legacy_token
    # 旧共享令牌：legacy 语义，actor 维持 mcp:static-token。
    assert gw.verify_platform_mcp_access(f"Bearer {legacy_token}") == {"mode": "legacy", "userId": ""}
    # 未生成个人令牌：解析不到 → 401。
    with pytest.raises(ServiceError) as err:
        gw.verify_platform_mcp_access("Bearer wht_live_absent")
    assert err.value.http_status == 401

    rotated = gw.regenerate_platform_mcp_token(user_id="u-a")
    assert gw.verify_platform_mcp_access(f"Bearer {rotated['rawToken']}") == {
        "mode": "user",
        "userId": "u-a",
    }
    # 展示隔离：u-b 没有自己的令牌，看到的掩码为空；旧令牌的掩码不再出现。
    state_a = gw.get_platform_mcp(user_id="u-a")
    assert state_a["maskedToken"] == rotated["maskedToken"]
    assert state_a["hasToken"] is True
    state_b = gw.get_platform_mcp(user_id="u-b")
    assert state_b["hasToken"] is False and state_b["maskedToken"] == ""
    assert "token" not in state_b
    # 非空字符串掩码格式保持不变（前端替换逻辑依赖 maskedToken 出现在 clientConfig 里）。
    assert state_a["clientConfig"]["mcpServers"]["wharttest"]["headers"]["Authorization"].endswith(
        rotated["maskedToken"]
    )
    # 未带用户上下文的服务调用（无 user_id）不允许轮换令牌。
    with pytest.raises(ServiceError):
        gw.regenerate_platform_mcp_token()
