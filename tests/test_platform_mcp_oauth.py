"""End-to-end tests for Platform MCP OAuth 2.1 Server & Authorization List."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from wharttest_contracts import ServiceError
from wharttest_server import PlatformRuntime, create_app
from wharttest_services import mcp_oauth_server as oauth_server


def _pkce_pair(seed: str = "wharttest-pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz") -> tuple[str, str]:
    verifier = seed
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


_PURGE_CB = "http://127.0.0.1:55556/cb"
_PURGE_PAYLOAD = {"client_name": "Purge Client", "redirect_uris": [_PURGE_CB]}


def _issue_code(svc: oauth_server.CoreMcpOAuthServerService, client_id: str, challenge: str) -> str:
    """直接走服务层签发一个授权码（不经 HTTP），返回明文 code。"""
    issued = svc.issue_authorization_code(
        request_meta={
            "clientId": client_id,
            "clientName": "Purge Client",
            "redirectUri": _PURGE_CB,
            "scope": "mcp:tools",
            "state": "",
            "resource": "",
            "codeChallenge": challenge,
        },
        tenant_id="t-1",
        user_id="u-purge",
        user_name="清理测试",
        user_email="purge@example.com",
    )
    return parse_qs(urlparse(issued["redirectTo"]).query)["code"][0]


@pytest.mark.asyncio
async def test_mcp_oauth_discovery_dcr_pkce_scope_rotation_and_revocation() -> None:
    """完整 OAuth 2.1 流程：元数据发现、DCR、PKCE S256、scope 隔离、刷新轮换、旧 refresh 重用撤销、授权码重放撤销与授权列表。"""
    from wharttest_ai import PLATFORM_TOOL_REGISTRY, define_tool, register_platform_tool

    class ToolInput(BaseModel):
        value: str = "ok"

    rt = PlatformRuntime(database_url=":memory:")
    app = create_app(rt, require_auth=False)

    try:
        register_platform_tool(
            define_tool(
                domain="oauth_demo",
                action="read_info",
                description="只读查询工具",
                input_model=ToolInput,
                handler=lambda payload: {"read": payload.value},
                approval="never",
                mode="读",
            )
        )
        register_platform_tool(
            define_tool(
                domain="oauth_demo",
                action="mutate_info",
                description="写入变更工具",
                input_model=ToolInput,
                handler=lambda payload: {"written": payload.value},
                approval="never",
                mode="写",
            )
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
            # 1. 未认证访问 /mcp -> 401 + RFC 9728 WWW-Authenticate resource_metadata
            unauth = await client.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
            assert unauth.status_code == 401
            www_auth = unauth.headers.get("www-authenticate") or ""
            assert 'resource_metadata="http://127.0.0.1:8080/.well-known/oauth-protected-resource"' in www_auth

            # 2. 元数据发现（RFC 9728 + RFC 8414）
            prm = await client.get("/.well-known/oauth-protected-resource")
            assert prm.status_code == 200
            assert prm.json()["resource"] == "http://127.0.0.1:8080/mcp"
            assert prm.json()["authorization_servers"] == ["http://127.0.0.1:8080"]

            prm_mcp = await client.get("/.well-known/oauth-protected-resource/mcp")
            assert prm_mcp.status_code == 200
            assert prm_mcp.json()["resource"] == "http://127.0.0.1:8080/mcp"

            asm = await client.get("/.well-known/oauth-authorization-server")
            assert asm.status_code == 200
            meta = asm.json()
            assert meta["authorization_endpoint"] == "http://127.0.0.1:8080/oauth/authorize"
            assert meta["token_endpoint"] == "http://127.0.0.1:8080/oauth/token"
            assert meta["registration_endpoint"] == "http://127.0.0.1:8080/oauth/register"
            assert meta["code_challenge_methods_supported"] == ["S256"]

            # 3. DCR 校验：拒绝非法回调地址，接受 loopback 与桌面自定义协议
            bad_js = await client.post(
                "/oauth/register",
                json={"client_name": "Bad", "redirect_uris": ["javascript:alert(1)"]},
            )
            assert bad_js.status_code == 400
            bad_http = await client.post(
                "/oauth/register",
                json={"client_name": "BadHttp", "redirect_uris": ["http://evil.example.com/cb"]},
            )
            assert bad_http.status_code == 400

            reg = await client.post(
                "/oauth/register",
                json={
                    "client_name": "Cursor Desktop",
                    "redirect_uris": ["http://127.0.0.1:54321/callback", "cursor://oauth/cb"],
                    "token_endpoint_auth_method": "none",
                },
            )
            assert reg.status_code == 201
            client_id = reg.json()["client_id"]
            assert client_id.startswith("mcpc_")

            # 4. /oauth/authorize 防开放重定向：未注册 redirect_uri 返回 400 HTML，不 302
            verifier, challenge = _pkce_pair()
            bad_authz = await client.get(
                "/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "https://attacker.example/steal",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                },
                follow_redirects=False,
            )
            assert bad_authz.status_code == 400
            assert "location" not in bad_authz.headers

            # 4b. RFC 6749 §4.1.2.1：client 与回调地址可信时，response_type / PKCE 错误要带 error 回调
            bad_ctype = await client.get(
                "/oauth/authorize",
                params={
                    "response_type": "token",
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:54321/callback",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "st-err-1",
                },
                follow_redirects=False,
            )
            assert bad_ctype.status_code == 302
            assert bad_ctype.headers["cache-control"] == "no-store"
            err_url = urlparse(bad_ctype.headers["location"])
            assert err_url.netloc == "127.0.0.1:54321"
            err_qs = parse_qs(err_url.query)
            assert err_qs["error"] == ["unsupported_response_type"]
            assert err_qs["error_description"]
            assert err_qs["state"] == ["st-err-1"]

            no_pkce = await client.get(
                "/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:54321/callback",
                    "state": "st-err-2",
                },
                follow_redirects=False,
            )
            assert no_pkce.status_code == 302
            err_qs = parse_qs(urlparse(no_pkce.headers["location"]).query)
            assert err_qs["error"] == ["invalid_request"]
            assert err_qs["state"] == ["st-err-2"]

            # 不可信的 client / 回调地址即便同时带参数错误也绝不重定向（含 NUL 这类边缘输入）
            for untrusted_params in (
                {
                    "client_id": client_id,
                    "redirect_uri": "https://attacker.example/steal",
                },
                {"client_id": "mcpc_unknown", "redirect_uri": "http://127.0.0.1:54321/callback"},
                {"client_id": "\x00", "redirect_uri": "https://attacker.example/steal"},
            ):
                untrusted = await client.get(
                    "/oauth/authorize",
                    params={
                        "response_type": "token",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "state": "st-err-3",
                        **untrusted_params,
                    },
                    follow_redirects=False,
                )
                assert untrusted.status_code == 400, untrusted_params
                assert "location" not in untrusted.headers, untrusted_params

            # 正常请求 302 导向 React 授权确认页
            ok_authz = await client.get(
                "/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:54321/callback",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "scope": "mcp:read",
                    "state": "st-123",
                },
                follow_redirects=False,
            )
            assert ok_authz.status_code == 302
            assert ok_authz.headers["location"].startswith("/app/oauth/authorize?")

            # 5. 授权确认页拉取信息 + 拒绝路径
            req_info = await client.get(
                "/api/v1/ai/mcp/platform/oauth/request",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:54321/callback",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "scope": "mcp:read",
                    "state": "st-123",
                },
            )
            assert req_info.status_code == 200
            info_body = req_info.json()
            assert info_body["clientName"] == "Cursor Desktop"
            assert info_body["readOnlyToolsCount"] >= 1
            assert info_body["writeToolsCount"] >= 1

            deny_res = await client.post(
                "/api/v1/ai/mcp/platform/oauth/decision",
                json={
                    "responseType": "code",
                    "clientId": client_id,
                    "redirectUri": "http://127.0.0.1:54321/callback",
                    "codeChallenge": challenge,
                    "codeChallengeMethod": "S256",
                    "scope": "mcp:read",
                    "state": "st-123",
                    "decision": "deny",
                },
            )
            assert deny_res.status_code == 200
            assert deny_res.json()["approved"] is False
            assert "error=access_denied" in deny_res.json()["redirectTo"]

            # 6. 同意授权（mcp:read）-> 换取令牌 -> 校验 PKCE 失败与成功
            approve_res = await client.post(
                "/api/v1/ai/mcp/platform/oauth/decision",
                json={
                    "responseType": "code",
                    "clientId": client_id,
                    "redirectUri": "http://127.0.0.1:54321/callback",
                    "codeChallenge": challenge,
                    "codeChallengeMethod": "S256",
                    "scope": "mcp:read",
                    "state": "st-123",
                    "decision": "approve",
                    "ttlDays": 7,
                },
            )
            assert approve_res.status_code == 200
            redirect_to = approve_res.json()["redirectTo"]
            qs = parse_qs(urlparse(redirect_to).query)
            assert qs["state"] == ["st-123"]
            raw_code = qs["code"][0]

            # 正常 PKCE 换取令牌
            tok_res = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": raw_code,
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:54321/callback",
                    "code_verifier": verifier,
                },
            )
            assert tok_res.status_code == 200
            assert tok_res.headers.get("cache-control") == "no-store"
            tok = tok_res.json()
            access_token = tok["access_token"]
            refresh_token = tok["refresh_token"]
            assert access_token.startswith("wht_mcp_at_")
            assert refresh_token.startswith("wht_mcp_rt_")
            assert tok["scope"] == "mcp:read"

            # 7. mcp:read 范围隔离：tools/list 只含只读工具；调用写工具被 -32003 拦截
            listed = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {access_token}"},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            assert listed.status_code == 200
            names = {t["name"] for t in listed.json()["result"]["tools"]}
            assert "wharttest__oauth_demo_read_info" in names
            assert "wharttest__oauth_demo_mutate_info" not in names

            read_call = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {access_token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "wharttest__oauth_demo_read_info", "arguments": {"value": "hi"}},
                },
            )
            assert read_call.status_code == 200
            assert '"hi"' in read_call.json()["result"]["content"][0]["text"]

            write_call = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {access_token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "wharttest__oauth_demo_mutate_info", "arguments": {"value": "no"}},
                },
            )
            assert write_call.status_code == 200
            assert write_call.json()["error"]["code"] == -32003

            # 8. Refresh Token 轮换：旧 access 立即失效，新 access 可用
            refreshed = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                },
            )
            assert refreshed.status_code == 200
            new_access = refreshed.json()["access_token"]
            new_refresh = refreshed.json()["refresh_token"]
            assert new_access != access_token
            assert new_refresh != refresh_token

            old_access_check = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {access_token}"},
                json={"jsonrpc": "2.0", "id": 5, "method": "ping"},
            )
            assert old_access_check.status_code == 401

            new_access_check = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {new_access}"},
                json={"jsonrpc": "2.0", "id": 6, "method": "ping"},
            )
            assert new_access_check.status_code == 200

            # 8b. WHTEST-810：已被轮换掉的旧 refresh_token 再次使用 => 400，
            #     且整个授权被撤销（后一代 access / refresh 一并失效），与授权码重放处理一致。
            old_refresh_check = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                },
            )
            assert old_refresh_check.status_code == 400
            assert old_refresh_check.json()["error"] == "invalid_grant"

            reused_access_check = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {new_access}"},
                json={"jsonrpc": "2.0", "id": 7, "method": "ping"},
            )
            assert reused_access_check.status_code == 401

            new_refresh_check = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": new_refresh,
                    "client_id": client_id,
                },
            )
            assert new_refresh_check.status_code == 400

            reused_grants = (await client.get("/api/v1/ai/mcp/platform/grants?scope=all")).json()
            reused_grant = next(
                item
                for item in reused_grants["items"]
                if item["scope"] == "mcp:read" and item["clientName"] == "Cursor Desktop"
            )
            assert reused_grant["status"] == "revoked"
            assert reused_grant["revokedBy"] == "system:refresh_reuse"
            assert reused_grants["activeCount"] == 0

            # 9. 授权码重放保护：重复提交已使用的 code 必须自动撤销对应授权！
            #    （第一条授权已被 8b 撤销，这里新签一条授权单独验证 code_replay 的效果）
            v3, c3 = _pkce_pair("replay-pkce-verifier-0123456789abcdefghijklmnopqrstuvwx")
            app3 = await client.post(
                "/api/v1/ai/mcp/platform/oauth/decision",
                json={
                    "responseType": "code",
                    "clientId": client_id,
                    "redirectUri": "http://127.0.0.1:54321/callback",
                    "codeChallenge": c3,
                    "codeChallengeMethod": "S256",
                    "scope": "mcp:read",
                    "decision": "approve",
                },
            )
            code3 = parse_qs(urlparse(app3.json()["redirectTo"]).query)["code"][0]
            tok3 = (
                await client.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code3,
                        "client_id": client_id,
                        "redirect_uri": "http://127.0.0.1:54321/callback",
                        "code_verifier": v3,
                    },
                )
            ).json()
            replay = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code3,
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:54321/callback",
                    "code_verifier": v3,
                },
            )
            assert replay.status_code == 400
            after_replay = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {tok3['access_token']}"},
                json={"jsonrpc": "2.0", "id": 8, "method": "ping"},
            )
            assert after_replay.status_code == 401
            replayed_grant = next(
                item
                for item in (await client.get("/api/v1/ai/mcp/platform/grants?scope=all")).json()["items"]
                if item["revokedBy"] == "system:code_replay"
            )
            assert replayed_grant["status"] == "revoked"

            # 10. 再次授权 mcp:tools -> 写入工具可用 -> 授权列表展示 -> 单条撤销即刻失效
            v2, c2 = _pkce_pair("second-pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz")
            app2 = await client.post(
                "/api/v1/ai/mcp/platform/oauth/decision",
                json={
                    "responseType": "code",
                    "clientId": client_id,
                    "redirectUri": "http://127.0.0.1:54321/callback",
                    "codeChallenge": c2,
                    "codeChallengeMethod": "S256",
                    "scope": "mcp:tools",
                    "decision": "approve",
                    "ttlDays": 30,
                },
            )
            code2 = parse_qs(urlparse(app2.json()["redirectTo"]).query)["code"][0]
            tok2 = (
                await client.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code2,
                        "client_id": client_id,
                        "redirect_uri": "http://127.0.0.1:54321/callback",
                        "code_verifier": v2,
                    },
                )
            ).json()

            # WHTEST-1309: 外部 MCP 通道对写工具强制工具审批（无交互入口，默认策略要求写审批时
            # fail-closed 拒绝）；这里显式配「自动通过」工具级规则，验证轮换后的新令牌可继续调用。
            allow_write = await client.put(
                "/api/v1/ai/tool-approval-rules",
                json={
                    "rules": [
                        {"tool": "wharttest__oauth_demo_mutate_info", "policy": "自动通过"},
                    ],
                },
            )
            assert allow_write.status_code == 200, allow_write.text

            write_ok = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {tok2['access_token']}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "wharttest__oauth_demo_mutate_info", "arguments": {"value": "yes"}},
                },
            )
            assert write_ok.status_code == 200
            assert '"yes"' in write_ok.json()["result"]["content"][0]["text"]

            grants_res = await client.get("/api/v1/ai/mcp/platform/grants?scope=all")
            assert grants_res.status_code == 200
            grants_body = grants_res.json()
            assert grants_body["canManageAll"] is True
            assert grants_body["activeCount"] == 1
            active_grant = next(item for item in grants_body["items"] if item["status"] == "active")
            assert active_grant["clientName"] == "Cursor Desktop"
            assert active_grant["scope"] == "mcp:tools"
            assert "accessTokenHash" not in active_grant
            assert "refreshTokenHash" not in active_grant

            # 撤销该授权
            rev = await client.delete(f"/api/v1/ai/mcp/platform/grants/{active_grant['id']}")
            assert rev.status_code == 200
            assert rev.json()["item"]["status"] == "revoked"

            after_rev = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {tok2['access_token']}"},
                json={"jsonrpc": "2.0", "id": 10, "method": "ping"},
            )
            assert after_rev.status_code == 401

            # 11. 兼容原有静态 Bearer 令牌 + GET /platform 返回双模式接入示例
            plat = (await client.get("/api/v1/ai/mcp/platform")).json()
            assert plat["authType"] == "OAuth 2.1 / Bearer Token"
            assert "oauthClientConfig" in plat
            assert "headers" not in plat["oauthClientConfig"]["mcpServers"]["wharttest"]

            regen = (await client.post("/api/v1/ai/mcp/platform/regenerate-token")).json()
            static_ping = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {regen['rawToken']}"},
                json={"jsonrpc": "2.0", "id": 11, "method": "ping"},
            )
            assert static_ping.status_code == 200

            # 12. 操作日志中绝不能泄露明文 code / verifier / access_token / refresh_token
            oplog_res = await client.get("/api/v1/security/oplogs", params={"page": 1, "page_size": 100})
            assert oplog_res.status_code == 200
            oplog_dump = json.dumps(oplog_res.json()["items"], ensure_ascii=False)
            for secret_val in (
                raw_code,
                code3,
                verifier,
                v3,
                access_token,
                refresh_token,
                new_access,
                new_refresh,
                tok3["access_token"],
                tok3["refresh_token"],
                tok2["access_token"],
            ):
                assert secret_val not in oplog_dump
    finally:
        PLATFORM_TOOL_REGISTRY.clear()


@pytest.mark.asyncio
async def test_mcp_oauth_pkce_mismatch_and_rfc7009_revoke_and_rbac_isolation() -> None:
    """PKCE 不匹配拒绝、RFC 7009 撤销无存在性泄露、普通成员只能管理自己的授权。"""
    rt = PlatformRuntime(database_url=":memory:")
    app = create_app(rt, require_auth=True)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as admin_client, AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080"
    ) as member_client:
        login_admin = await admin_client.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        assert login_admin.status_code == 200
        # 创建一个仅拥有只读角色（project.view，无 ai.mcp.manage）的普通用户
        created_member = await admin_client.post(
            "/api/v1/users/invite",
            json={
                "name": "只读成员",
                "email": "viewer@example.com",
                "role": "viewer",
            },
        )
        assert created_member.status_code == 200, created_member.text
        member_payload = created_member.json()
        member = member_payload.get("user") or member_payload
        temp_password = member_payload["temporaryPassword"]
        assert member["id"]

        login_member = await member_client.post(
            "/api/v1/auth/login",
            json={"email": "viewer@example.com", "password": temp_password},
        )
        assert login_member.status_code == 200

        reg = await admin_client.post(
            "/oauth/register",
            json={"client_name": "Claude Code", "redirect_uris": ["http://localhost:9999/cb"]},
        )
        assert reg.status_code == 201
        cid = reg.json()["client_id"]

        # PKCE verifier 错误被拒绝
        _, ch_bad = _pkce_pair("good-verifier-0123456789abcdefghijklmnopqrstuvwxyz")
        app_bad = await admin_client.post(
            "/api/v1/ai/mcp/platform/oauth/decision",
            json={
                "responseType": "code",
                "clientId": cid,
                "redirectUri": "http://localhost:9999/cb",
                "codeChallenge": ch_bad,
                "codeChallengeMethod": "S256",
                "scope": "mcp:tools",
                "decision": "approve",
            },
        )
        bad_code = parse_qs(urlparse(app_bad.json()["redirectTo"]).query)["code"][0]
        bad_tok = await admin_client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": bad_code,
                "client_id": cid,
                "redirect_uri": "http://localhost:9999/cb",
                "code_verifier": "wrong-verifier-0123456789abcdefghijklmnopqrstuvwxyz",
            },
        )
        assert bad_tok.status_code == 400
        assert bad_tok.json()["error"] == "invalid_grant"

        # 管理员签发一条授权，普通成员签发一条授权
        va, ca = _pkce_pair("admin-verifier-0123456789abcdefghijklmnopqrstuvwxyz")
        admin_code = parse_qs(
            urlparse(
                (
                    await admin_client.post(
                        "/api/v1/ai/mcp/platform/oauth/decision",
                        json={
                            "responseType": "code",
                            "clientId": cid,
                            "redirectUri": "http://localhost:9999/cb",
                            "codeChallenge": ca,
                            "codeChallengeMethod": "S256",
                            "scope": "mcp:tools",
                            "decision": "approve",
                        },
                    )
                ).json()["redirectTo"]
            ).query
        )["code"][0]
        admin_tok = (
            await admin_client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": admin_code,
                    "client_id": cid,
                    "redirect_uri": "http://localhost:9999/cb",
                    "code_verifier": va,
                },
            )
        ).json()

        vm, cm = _pkce_pair("member-verifier-0123456789abcdefghijklmnopqrstuvwxyz")
        member_code = parse_qs(
            urlparse(
                (
                    await member_client.post(
                        "/api/v1/ai/mcp/platform/oauth/decision",
                        json={
                            "responseType": "code",
                            "clientId": cid,
                            "redirectUri": "http://localhost:9999/cb",
                            "codeChallenge": cm,
                            "codeChallengeMethod": "S256",
                            "scope": "mcp:read",
                            "decision": "approve",
                        },
                    )
                ).json()["redirectTo"]
            ).query
        )["code"][0]
        member_tok = (
            await member_client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": member_code,
                    "client_id": cid,
                    "redirect_uri": "http://localhost:9999/cb",
                    "code_verifier": vm,
                },
            )
        ).json()

        # 普通成员请求 scope=all 也只能看到自己的一条，且不能撤销管理员的授权
        m_list = (await member_client.get("/api/v1/ai/mcp/platform/grants?scope=all")).json()
        assert m_list["canManageAll"] is False
        assert m_list["scope"] == "mine"
        assert len(m_list["items"]) == 1
        assert m_list["items"][0]["userId"] == member["id"]

        a_list = (await admin_client.get("/api/v1/ai/mcp/platform/grants?scope=all")).json()
        assert a_list["canManageAll"] is True
        assert len(a_list["items"]) == 2
        admin_grant_id = next(item["id"] for item in a_list["items"] if item["userId"] != member["id"])

        forbid = await member_client.delete(f"/api/v1/ai/mcp/platform/grants/{admin_grant_id}")
        assert forbid.status_code == 403

        # RFC 7009：撤销成员令牌后立即失效；未知令牌依然返回 200
        rev_ok = await member_client.post("/oauth/revoke", data={"token": member_tok["access_token"]})
        assert rev_ok.status_code == 200
        rev_unknown = await member_client.post("/oauth/revoke", data={"token": "wht_mcp_at_nonexistent"})
        assert rev_unknown.status_code == 200

        m_after = await member_client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {member_tok['access_token']}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        assert m_after.status_code == 401
        a_still_ok = await admin_client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {admin_tok['access_token']}"},
            json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
        )
        assert a_still_ok.status_code == 200


@pytest.mark.asyncio
async def test_mcp_oauth_persists_to_postgres_and_survives_restart(postgres_test_dsn: str) -> None:
    """PG 16 规范化表直写验证：存量表幂等补列、重启后客户端/授权仍在、刷新轮换/旧 refresh 重用撤销落库、库中绝无明文令牌。"""
    from wharttest_services.pg_driver import PostgresWireConnection

    rt1 = PlatformRuntime(database_url=postgres_test_dsn)
    app1 = create_app(rt1, require_auth=False)
    try:
        async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://127.0.0.1:8080") as client1:
            reg = await client1.post(
                "/oauth/register",
                json={"client_name": "PG MCP Client", "redirect_uris": ["http://127.0.0.1:55555/cb"]},
            )
            assert reg.status_code == 201
            cid = reg.json()["client_id"]

            verifier, challenge = _pkce_pair("pg-pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz")
            dec = await client1.post(
                "/api/v1/ai/mcp/platform/oauth/decision",
                json={
                    "responseType": "code",
                    "clientId": cid,
                    "redirectUri": "http://127.0.0.1:55555/cb",
                    "codeChallenge": challenge,
                    "codeChallengeMethod": "S256",
                    "scope": "mcp:tools",
                    "decision": "approve",
                    "ttlDays": 30,
                },
            )
            assert dec.status_code == 200
            raw_code = parse_qs(urlparse(dec.json()["redirectTo"]).query)["code"][0]

            tok = (
                await client1.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": raw_code,
                        "client_id": cid,
                        "redirect_uri": "http://127.0.0.1:55555/cb",
                        "code_verifier": verifier,
                    },
                )
            ).json()
            access_token = tok["access_token"]
            refresh_token = tok["refresh_token"]

            # 验证 PG 表里没有明文 code / access_token / refresh_token
            with PostgresWireConnection(postgres_test_dsn) as conn:
                code_rows = conn.execute("SELECT code_hash, used_at FROM core_mcp_oauth_codes")
                grant_rows = conn.execute(
                    "SELECT id, access_token_hash, refresh_token_hash, status FROM core_mcp_oauth_grants"
                )
                # 模拟存量部署：表建好时还没有 previous_refresh_token_hash 列，
                # 下面的"重启"要靠 CORE_SCHEMA_DDL 的幂等 ALTER TABLE 把列补回来（WHTEST-810）
                conn.execute("ALTER TABLE core_mcp_oauth_grants DROP COLUMN previous_refresh_token_hash")
            dump = json.dumps({"codes": code_rows, "grants": grant_rows}, ensure_ascii=False)
            assert raw_code not in dump
            assert access_token not in dump
            assert refresh_token not in dump
            assert len(grant_rows) == 1
            grant_id = grant_rows[0]["id"]
    finally:
        rt1.core.mcp_oauth.close()

    # 模拟进程重启（新建 PlatformRuntime 连同一个 PG 库）
    rt2 = PlatformRuntime(database_url=postgres_test_dsn)
    app2 = create_app(rt2, require_auth=False)
    try:
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://127.0.0.1:8080") as client2:
            # 重启后原 access_token 依然可用
            ping = await client2.post(
                "/mcp",
                headers={"Authorization": f"Bearer {access_token}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert ping.status_code == 200

            # 重启后授权列表可查到
            listed = (await client2.get("/api/v1/ai/mcp/platform/grants?scope=all")).json()
            assert listed["activeCount"] == 1
            assert listed["items"][0]["id"] == grant_id

            # 重启后 refresh_token 轮换正常；存量表已被补上 previous_refresh_token_hash 列，
            # 轮换后库里只存哈希：前一代 = rt1 的哈希，当前 = rt2 的哈希
            refreshed = await client2.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": cid},
            )
            assert refreshed.status_code == 200
            new_access = refreshed.json()["access_token"]
            new_refresh = refreshed.json()["refresh_token"]
            with PostgresWireConnection(postgres_test_dsn) as conn:
                hashes = conn.execute(
                    "SELECT previous_refresh_token_hash, refresh_token_hash FROM core_mcp_oauth_grants WHERE id = ?",
                    (grant_id,),
                )[0]
            assert hashes["previous_refresh_token_hash"] == hashlib.sha256(refresh_token.encode()).hexdigest()
            assert hashes["refresh_token_hash"] == hashlib.sha256(new_refresh.encode()).hexdigest()

            # WHTEST-810：已被轮换掉的 rt1 再次使用 -> 400，且 PG 侧整个授权被撤销、rt2 一并失效
            reused = await client2.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": cid},
            )
            assert reused.status_code == 400
            assert reused.json()["error"] == "invalid_grant"
            successor_access = await client2.post(
                "/mcp",
                headers={"Authorization": f"Bearer {new_access}"},
                json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
            )
            assert successor_access.status_code == 401
            successor_refresh = await client2.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": new_refresh, "client_id": cid},
            )
            assert successor_refresh.status_code == 400
            with PostgresWireConnection(postgres_test_dsn) as conn:
                row = conn.execute(
                    "SELECT status, revoked_by, access_token_hash, refresh_token_hash "
                    "FROM core_mcp_oauth_grants WHERE id = ?",
                    (grant_id,),
                )[0]
            assert row["status"] == "revoked"
            assert row["revoked_by"] == "system:refresh_reuse"
            assert row["access_token_hash"] == ""
            assert row["refresh_token_hash"] == ""
            relisted = (await client2.get("/api/v1/ai/mcp/platform/grants?scope=all")).json()
            assert relisted["activeCount"] == 0
            assert relisted["items"][0]["status"] == "revoked"
            assert relisted["items"][0]["revokedBy"] == "system:refresh_reuse"

            # 手动撤销接口对已撤销记录幂等：仍 200 返回 revoked，访问保持 401
            rev = await client2.delete(f"/api/v1/ai/mcp/platform/grants/{grant_id}")
            assert rev.status_code == 200
            assert rev.json()["item"]["status"] == "revoked"
            after_rev = await client2.post(
                "/mcp",
                headers={"Authorization": f"Bearer {new_access}"},
                json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
            )
            assert after_rev.status_code == 401
    finally:
        rt2.core.mcp_oauth.close()


def test_mcp_oauth_dcr_window_dict_is_bounded_to_recent_ips() -> None:
    """DCR 限流字典不再只增不删：整窗过期的来源 IP 会被扫掉，窗口内的 IP 与限流语义不变。"""
    svc = oauth_server.CoreMcpOAuthServerService()
    now = time.monotonic()
    svc._dcr_windows["10.0.0.1"] = [now - oauth_server._DCR_WINDOW_SECONDS - 5.0]  # 早已静默
    svc._dcr_windows["10.0.0.2"] = [now - 1.0]  # 仍在窗口内
    svc._dcr_windows["10.0.0.3"] = []  # 空窗口

    svc.register_client(_PURGE_PAYLOAD, client_ip="10.0.0.9")

    assert set(svc._dcr_windows) == {"10.0.0.2", "10.0.0.9"}
    assert len(svc._dcr_windows["10.0.0.9"]) == 1

    # 节流：扫描间隔内不重复扫
    svc._dcr_windows["10.0.0.1"] = [now - oauth_server._DCR_WINDOW_SECONDS - 5.0]
    svc.register_client(_PURGE_PAYLOAD, client_ip="10.0.0.9")
    assert "10.0.0.1" in svc._dcr_windows
    # 间隔过后再来一次注册才扫掉
    svc._dcr_sweep_at -= oauth_server._DCR_SWEEP_INTERVAL_SECONDS + 1.0
    svc.register_client(_PURGE_PAYLOAD, client_ip="10.0.0.9")
    assert "10.0.0.1" not in svc._dcr_windows

    # 限流语义不变：同一 IP 窗口内第 31 次注册被 429
    for _ in range(oauth_server._DCR_MAX_PER_WINDOW):
        svc.register_client(_PURGE_PAYLOAD, client_ip="10.0.0.7")
    with pytest.raises(ServiceError) as limited:
        svc.register_client(_PURGE_PAYLOAD, client_ip="10.0.0.7")
    assert (limited.value.code, limited.value.http_status) == ("rate_limited", 429)


def test_mcp_oauth_expired_codes_are_purged_in_memory_mode() -> None:
    """内存模式同样清过期授权码：过期超过宽限的码被删；宽限内的已用码保留，重放仍能撤销关联授权。"""
    svc = oauth_server.CoreMcpOAuthServerService()
    client_id = svc.register_client(_PURGE_PAYLOAD)["client_id"]
    verifier, challenge = _pkce_pair("purge-verifier-0123456789abcdefghijklmnopqrstuvwxyz")

    def exchange(code: str) -> None:
        svc.exchange_authorization_code(
            code=code, client_id=client_id, redirect_uri=_PURGE_CB, code_verifier=verifier
        )

    old_code = _issue_code(svc, client_id, challenge)
    exchange(old_code)
    grace_code = _issue_code(svc, client_id, challenge)
    exchange(grace_code)
    fresh_code = _issue_code(svc, client_id, challenge)
    grant_id = svc._mem_codes[oauth_server._sha256_hex(grace_code)]["grant_id"]
    assert svc._mem_grants[grant_id]["status"] == "active"

    now = datetime.now(UTC)
    svc._mem_codes[oauth_server._sha256_hex(old_code)]["expires_at"] = (
        now - timedelta(seconds=oauth_server._CODE_PURGE_GRACE_SECONDS + 60)
    ).isoformat()
    svc._mem_codes[oauth_server._sha256_hex(grace_code)]["expires_at"] = (
        now - timedelta(seconds=30)
    ).isoformat()

    # 节流：间隔内签发不清理
    svc._last_code_purge_at = time.monotonic()
    _issue_code(svc, client_id, challenge)
    assert oauth_server._sha256_hex(old_code) in svc._mem_codes
    # 间隔过后签发即顺带清理：只删过期超过宽限的
    svc._last_code_purge_at -= oauth_server._CODE_PURGE_INTERVAL_SECONDS + 1.0
    _issue_code(svc, client_id, challenge)
    assert oauth_server._sha256_hex(old_code) not in svc._mem_codes
    assert oauth_server._sha256_hex(grace_code) in svc._mem_codes
    assert oauth_server._sha256_hex(fresh_code) in svc._mem_codes

    # 被清掉的旧码不能再兑换
    with pytest.raises(ServiceError) as gone:
        exchange(old_code)
    assert gone.value.code == "invalid_grant"
    # 宽限内的已用码重放：仍按 RFC 6749 §4.1.2 撤销其关联授权
    with pytest.raises(ServiceError) as replay:
        exchange(grace_code)
    assert replay.value.code == "invalid_grant"
    assert svc._mem_grants[grant_id]["status"] == "revoked"


def test_mcp_oauth_empty_scope_defaults_to_least_privilege_read() -> None:
    """WHTEST-813 回归：未传 scope 的客户端按最小权限默认 mcp:read，不再默认授予最宽的 mcp:tools。"""
    svc = oauth_server.CoreMcpOAuthServerService()

    # 归一化映射：空 / 未传 / 未知 scope 一律回落 mcp:read；显式请求的 scope 不被降级
    assert oauth_server.normalize_mcp_scope(None) == "mcp:read"
    assert oauth_server.normalize_mcp_scope("") == "mcp:read"
    assert oauth_server.normalize_mcp_scope("   ") == "mcp:read"
    assert oauth_server.normalize_mcp_scope("openid profile") == "mcp:read"
    assert oauth_server.normalize_mcp_scope("mcp:read") == "mcp:read"
    assert oauth_server.normalize_mcp_scope("mcp:tools mcp:read") == "mcp:tools"

    client_id = svc.register_client(_PURGE_PAYLOAD)["client_id"]
    verifier, challenge = _pkce_pair("whtest813-verifier-0123456789abcdefghijklmnopqrstuvwxyz")

    # 主流客户端不传 scope 的写法：校验后归一化为只读，供同意页默认预选
    meta = svc.validate_authorize_request(
        response_type="code",
        client_id=client_id,
        redirect_uri=_PURGE_CB,
        code_challenge=challenge,
        code_challenge_method="S256",
        scope="",
        state="st-813",
    )
    assert meta["scope"] == "mcp:read"

    # 同意页按默认只读提交（scope 为空也回落已归一化的只读）-> 签发的令牌只带 mcp:read
    issued = svc.issue_authorization_code(
        request_meta=meta,
        tenant_id="t-1",
        user_id="u-813",
        user_name="最小权限",
        user_email="least@example.com",
        approved_scope="",
    )
    code = parse_qs(urlparse(issued["redirectTo"]).query)["code"][0]
    token = svc.exchange_authorization_code(
        code=code, client_id=client_id, redirect_uri=_PURGE_CB, code_verifier=verifier
    )
    assert token["scope"] == "mcp:read"


@pytest.mark.asyncio
async def test_mcp_oauth_expired_codes_are_purged_from_postgres(postgres_test_dsn: str) -> None:
    """PG：start() 清历史存量、签发路径节流顺带清理；只删过期超过宽限的码，宽限内与新签发的保留。"""
    from wharttest_services.pg_driver import PostgresWireConnection

    rt = PlatformRuntime(database_url=postgres_test_dsn)
    svc = rt.core.mcp_oauth
    try:
        client_id = svc.register_client(_PURGE_PAYLOAD)["client_id"]
        _, challenge = _pkce_pair("pg-purge-verifier-0123456789abcdefghijklmnopqrstuvwxyz")
        fresh_hash = oauth_server._sha256_hex(_issue_code(svc, client_id, challenge))
        now = datetime.now(UTC)
        expired_hash = oauth_server._sha256_hex("wht_mcp_code_legacy_expired")
        grace_hash = oauth_server._sha256_hex("wht_mcp_code_expired_within_grace")
        beyond_grace = now - timedelta(seconds=oauth_server._CODE_PURGE_GRACE_SECONDS + 60)

        def insert_code(code_hash: str, expires_at: datetime) -> None:
            with PostgresWireConnection(postgres_test_dsn) as conn:
                conn.execute(
                    "INSERT INTO core_mcp_oauth_codes (code_hash, client_id, tenant_id, user_id, redirect_uri, "
                    "scope, code_challenge, expires_at, created_at) "
                    "VALUES (?, ?, 't-1', 'u-purge', ?, 'mcp:tools', ?, ?, ?)",
                    (code_hash, client_id, _PURGE_CB, challenge, expires_at.isoformat(), now.isoformat()),
                )

        def code_hashes() -> set[str]:
            with PostgresWireConnection(postgres_test_dsn) as conn:
                return {str(row["code_hash"]) for row in conn.execute("SELECT code_hash FROM core_mcp_oauth_codes")}

        # 历史存量：一条过期超过宽限、一条刚过期仍在宽限内
        insert_code(expired_hash, beyond_grace)
        insert_code(grace_hash, now - timedelta(seconds=30))
        assert code_hashes() == {fresh_hash, expired_hash, grace_hash}

        # start()：清掉历史存量，宽限内的保留
        await svc.start()
        assert code_hashes() == {fresh_hash, grace_hash}
        # 直接调用返回删除行数，再调一次为 0
        insert_code(expired_hash, beyond_grace)
        assert svc.purge_expired_codes() == 1
        assert svc.purge_expired_codes() == 0

        # 签发路径：节流间隔内不清理，间隔过后签发即顺带清理
        insert_code(expired_hash, beyond_grace)
        _issue_code(svc, client_id, challenge)
        assert expired_hash in code_hashes()
        svc._last_code_purge_at = float("-inf")
        _issue_code(svc, client_id, challenge)
        assert expired_hash not in code_hashes()
        assert grace_hash in code_hashes()
    finally:
        svc.close()


def test_mcp_oauth_invalid_token_negative_cache_skips_grant_lookup() -> None:
    """WHTEST-808 回归：无效令牌负向缓存——TTL 内重复校验同一伪造令牌不再逐次查库；
    有效令牌不进负向缓存（每次仍查库并返回元数据）；缓存有界，不会随伪造令牌变换无限增长。"""
    svc = oauth_server.CoreMcpOAuthServerService()
    svc._dsn = "postgresql://wharttest:wharttest@127.0.0.1:1/wharttest"  # 走 PG 分支，用计数桩代替真实查库
    pg_reads = {"count": 0}

    def _counting_read_pg(op):
        pg_reads["count"] += 1
        return []

    svc._read_pg = _counting_read_pg  # type: ignore[method-assign]

    forged = "wht_mcp_at_forged_invalid"
    assert svc.verify_access_token(forged) is None
    assert pg_reads["count"] == 1
    # TTL 内重复伪造同一令牌：命中负向缓存直接拒绝，不再持锁查 PG
    for _ in range(5):
        assert svc.verify_access_token(forged) is None
    assert pg_reads["count"] == 1

    # TTL 过后缓存失效：允许真实签发后立即生效，重新查库
    svc._invalid_token_cache[oauth_server._sha256_hex(forged)] = time.monotonic() - 1.0
    assert svc.verify_access_token(forged) is None
    assert pg_reads["count"] == 2

    # 有效令牌不进负向缓存：校验成功且后续重复校验仍走查库路径
    active_row = {
        "id": "g-valid",
        "status": "active",
        "access_expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        "refresh_expires_at": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
        "client_id": "mcpc_valid",
        "client_name": "Valid Client",
        "tenant_id": "t-1",
        "user_id": "u-valid",
        "user_name": "有效用户",
        "scope": "mcp:tools",
    }

    def _active_row_read_pg(op):
        pg_reads["count"] += 1
        return [dict(active_row)]

    svc._read_pg = _active_row_read_pg  # type: ignore[method-assign]
    valid_token = f"wht_mcp_at_{'a' * 48}"
    before = pg_reads["count"]
    meta = svc.verify_access_token(valid_token)
    assert meta is not None and meta["grantId"] == "g-valid"
    assert pg_reads["count"] == before + 1
    assert oauth_server._sha256_hex(valid_token) not in svc._invalid_token_cache

    # 缓存有界：条目达到上限后新写触发整体清空，不会随攻击者变换令牌无限增长
    now_mono = time.monotonic()
    for idx in range(oauth_server._INVALID_TOKEN_CACHE_MAX_ENTRIES):
        svc._invalid_token_cache[f"hash-{idx}"] = now_mono + 10.0
    svc._remember_invalid_token("hash-new", now_mono)
    assert dict(svc._invalid_token_cache) == {"hash-new": now_mono + oauth_server._INVALID_TOKEN_CACHE_TTL_SECONDS}

    # reset 后缓存一并清空
    svc.reset()
    assert svc._invalid_token_cache == {}


@pytest.mark.asyncio
async def test_mcp_unauthenticated_requests_ip_pre_limited_before_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-808 / WHTEST-1011 回归：伪造令牌请求在查库前按来源 IP 预限流（GET 也不例外），
    攻击风暴被 429 拦下、PG 查询频率按 IP 封顶；但未认证请求不再占用合法客户端共享的全局配额。"""
    from wharttest_services import ai_gateway as ai_gateway_module
    from wharttest_services.ai_gateway import platform_mcp_approvals as approvals

    rt = PlatformRuntime(database_url=":memory:")
    app = create_app(rt, require_auth=False)
    monkeypatch.setattr(approvals, "_UNAUTH_IP_MIN_PER_MIN", 3)
    rt.core.ai_gateway._platform_mcp["rateLimitPerMin"] = 1
    forged_headers = {"Authorization": "Bearer wht_mcp_at_forged_invalid"}
    lookups = {"n": 0}
    orig_verify = rt.core.mcp_oauth.verify_access_token_async

    async def counting_verify(token: str):
        lookups["n"] += 1
        return await orig_verify(token)

    monkeypatch.setattr(rt.core.mcp_oauth, "verify_access_token_async", counting_verify)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
            ai_gateway_module._PLATFORM_MCP_RATE_WINDOWS.clear()
            approvals._PLATFORM_MCP_UNAUTH_IP_WINDOWS.clear()
            for _ in range(3):
                unauth = await client.post(
                    "/mcp", headers=forged_headers, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}
                )
                assert unauth.status_code == 401
            flooded = await client.post(
                "/mcp", headers=forged_headers, json={"jsonrpc": "2.0", "id": 2, "method": "ping"}
            )
            assert flooded.status_code == 429
            assert flooded.json()["code"] == "mcp_rate_limited"
            # 超限请求在令牌查库前被拦下（WHTEST-808 边界保留）
            assert lookups["n"] == 3
            # 未认证请求不消耗共享全局配额（WHTEST-1011）
            assert not ai_gateway_module._PLATFORM_MCP_RATE_WINDOWS.get(rt.core.ai_gateway)

            # GET 携带伪造令牌同样按来源 IP 预限流
            approvals._PLATFORM_MCP_UNAUTH_IP_WINDOWS.clear()
            for _ in range(3):
                assert (await client.get("/mcp", headers=forged_headers)).status_code == 401
            assert (await client.get("/mcp", headers=forged_headers)).status_code == 429
    finally:
        ai_gateway_module._PLATFORM_MCP_RATE_WINDOWS.clear()
        approvals._PLATFORM_MCP_UNAUTH_IP_WINDOWS.clear()
        rt.core.ai_gateway._platform_mcp["rateLimitPerMin"] = 60


@pytest.mark.asyncio
async def test_mcp_oauth_authorize_entry_rate_limited_per_ip() -> None:
    """WHTEST-808 / WHTEST-1012 回归：`/oauth/authorize` 公开入口按来源 IP 限流，阈值独立于 DCR
    （浏览器授权流程 120/10 分钟，机器注册保持 30/10 分钟，key 前缀区分互不影响）；
    匿名刷 client_id 在进查库前就被 429 拦下，限流响应渲染友好 HTML 错误页而非裸 JSON。"""
    assert oauth_server._AUTHORIZE_MAX_PER_WINDOW > oauth_server._DCR_MAX_PER_WINDOW
    svc = oauth_server.CoreMcpOAuthServerService()
    # 共享出口 IP 的批量授权：第 31 次不再被 DCR 阈值误限，直到独立阈值才 429
    for _ in range(oauth_server._AUTHORIZE_MAX_PER_WINDOW):
        svc.enforce_authorize_rate_limit("10.0.9.9")
    with pytest.raises(ServiceError) as limited:
        svc.enforce_authorize_rate_limit("10.0.9.9")
    assert (limited.value.code, limited.value.http_status) == ("rate_limited", 429)
    # authorize 计数不占用 DCR 注册窗口：authorize 刷满后同一 IP 仍能正常注册
    svc.register_client(_PURGE_PAYLOAD, client_ip="10.0.9.9")
    # DCR 阈值不放宽：同一 IP 第 31 次注册仍被 429（反之 authorize 窗口也不受注册影响）
    for _ in range(oauth_server._DCR_MAX_PER_WINDOW - 1):
        svc.register_client(_PURGE_PAYLOAD, client_ip="10.0.9.9")
    with pytest.raises(ServiceError) as dcr_limited:
        svc.register_client(_PURGE_PAYLOAD, client_ip="10.0.9.9")
    assert (dcr_limited.value.code, dcr_limited.value.http_status) == ("rate_limited", 429)

    rt = PlatformRuntime(database_url=":memory:")
    app = create_app(rt, require_auth=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        params = {"client_id": "mcpc_unknown", "redirect_uri": "http://127.0.0.1:55556/cb"}
        for _ in range(oauth_server._AUTHORIZE_MAX_PER_WINDOW):
            # 未注册 client_id 走可信性失败的 400 错误页，但每一次都已计入来源 IP 的限流窗口
            assert (await client.get("/oauth/authorize", params=params)).status_code == 400
        flood = await client.get("/oauth/authorize", params=params)
        assert flood.status_code == 429
        # WHTEST-1012: 限流 429 渲染友好 HTML 错误页（与其它不可信参数错误体验一致），不是裸 JSON
        assert flood.headers["content-type"].startswith("text/html")
        assert "授权请求过于频繁" in flood.text

