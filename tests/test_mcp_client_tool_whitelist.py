from __future__ import annotations

import base64
import hashlib
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from wharttest_server import PlatformRuntime, create_app


def _pkce_pair() -> tuple[str, str]:
    verifier = 'wharttest-whitelist-verifier-0123456789abcdefghijklmnopqrstuvwxyz'
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
    return verifier, challenge


@pytest.mark.asyncio
async def test_mcp_oauth_allowed_tools_whitelist_narrows_client_access() -> None:
    from wharttest_ai import PLATFORM_TOOL_REGISTRY, define_tool, register_platform_tool

    class ToolInput(BaseModel):
        value: str = 'ok'

    rt = PlatformRuntime(database_url=':memory:')
    app = create_app(rt, require_auth=False)
    try:
        register_platform_tool(
            define_tool(domain='whitelist_demo', action='read_info', description='read', input_model=ToolInput, handler=lambda p: {'read': p.value}, approval='never', mode='读')
        )
        register_platform_tool(
            define_tool(domain='whitelist_demo', action='write_info', description='write', input_model=ToolInput, handler=lambda p: {'written': p.value}, approval='never', mode='写')
        )
        read_name = 'wharttest__whitelist_demo_read_info'
        write_name = 'wharttest__whitelist_demo_write_info'
        callback = 'http://127.0.0.1:54321/callback'
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1:8080') as client:
            reg = await client.post('/oauth/register', json={'client_name': 'Whitelist Client', 'redirect_uris': [callback], 'token_endpoint_auth_method': 'none'})
            client_id = reg.json()['client_id']
            verifier, challenge = _pkce_pair()
            base_decision = {
                'responseType': 'code',
                'clientId': client_id,
                'redirectUri': callback,
                'codeChallenge': challenge,
                'codeChallengeMethod': 'S256',
                'scope': 'mcp:tools',
                'state': 'st-whitelist',
                'decision': 'approve',
                'ttlDays': 30,
            }
            info = await client.get(
                '/api/v1/ai/mcp/platform/oauth/request',
                params={
                    'response_type': 'code',
                    'client_id': client_id,
                    'redirect_uri': callback,
                    'code_challenge': challenge,
                    'code_challenge_method': 'S256',
                    'scope': 'mcp:tools',
                    'state': 'st-whitelist',
                },
            )
            assert info.status_code == 200
            available = {item['name'] for item in info.json()['availableTools']}
            assert {read_name, write_name} <= available

            bad_unknown = await client.post(
                '/api/v1/ai/mcp/platform/oauth/decision',
                json={**base_decision, 'allowedTools': ['wharttest__missing_tool']},
            )
            assert bad_unknown.status_code == 400
            bad_empty = await client.post(
                '/api/v1/ai/mcp/platform/oauth/decision',
                json={**base_decision, 'allowedTools': []},
            )
            assert bad_empty.status_code == 400
            bad_read_scope = await client.post(
                '/api/v1/ai/mcp/platform/oauth/decision',
                json={**base_decision, 'scope': 'mcp:read', 'allowedTools': [write_name]},
            )
            assert bad_read_scope.status_code == 400

            approved = await client.post(
                '/api/v1/ai/mcp/platform/oauth/decision',
                json={**base_decision, 'allowedTools': [read_name]},
            )
            assert approved.status_code == 200
            raw_code = parse_qs(urlparse(approved.json()['redirectTo']).query)['code'][0]
            token_res = await client.post('/oauth/token', data={'grant_type': 'authorization_code', 'code': raw_code, 'client_id': client_id, 'redirect_uri': callback, 'code_verifier': verifier})
            assert token_res.status_code == 200
            token = token_res.json()
            assert token['allowedTools'] == [read_name]
            headers = {'Authorization': f"Bearer {token['access_token']}"}
            listed = await client.post('/mcp', headers=headers, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
            names = {item['name'] for item in listed.json()['result']['tools']}
            assert read_name in names
            assert write_name not in names
            denied = await client.post('/mcp', headers=headers, json={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': write_name, 'arguments': {'value': 'x'}}})
            assert denied.json()['error']['code'] == -32003
            grants = await client.get('/api/v1/ai/mcp/platform/grants')
            assert grants.json()['items'][0]['allowedTools'] == [read_name]

            # 用户授权时勾选写工具（即授予该客户端写权限），即使默认策略仍是「写操作需审批」也放行。
            approved_write = await client.post(
                '/api/v1/ai/mcp/platform/oauth/decision',
                json={**base_decision, 'allowedTools': [write_name]},
            )
            assert approved_write.status_code == 200
            raw_code2 = parse_qs(urlparse(approved_write.json()['redirectTo']).query)['code'][0]
            token_res2 = await client.post('/oauth/token', data={'grant_type': 'authorization_code', 'code': raw_code2, 'client_id': client_id, 'redirect_uri': callback, 'code_verifier': verifier})
            assert token_res2.status_code == 200
            headers2 = {'Authorization': f"Bearer {token_res2.json()['access_token']}"}
            write_call = await client.post(
                '/mcp',
                headers=headers2,
                json={'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': write_name, 'arguments': {'value': 'ok'}}},
            )
            assert write_call.status_code == 200
            assert write_call.json()['result']['isError'] is False
            # 在已授权客户端上修改工具权限：收窄后原令牌立即按新权限生效；非法/空/只读写工具被 400 拒绝。
            grants_now = (await client.get('/api/v1/ai/mcp/platform/grants')).json()['items']
            write_grant = next(item for item in grants_now if item['allowedTools'] == [write_name])
            patched = await client.patch(
                f"/api/v1/ai/mcp/platform/grants/{write_grant['id']}",
                json={'scope': 'mcp:tools', 'allowedTools': [read_name]},
            )
            assert patched.status_code == 200
            assert patched.json()['item']['allowedTools'] == [read_name]
            narrowed = await client.post('/mcp', headers=headers2, json={'jsonrpc': '2.0', 'id': 4, 'method': 'tools/list'})
            narrowed_names = {item['name'] for item in narrowed.json()['result']['tools']}
            assert read_name in narrowed_names
            assert write_name not in narrowed_names
            bad_patch = await client.patch(
                f"/api/v1/ai/mcp/platform/grants/{write_grant['id']}",
                json={'scope': 'mcp:read', 'allowedTools': [write_name]},
            )
            assert bad_patch.status_code == 400
            empty_patch = await client.patch(
                f"/api/v1/ai/mcp/platform/grants/{write_grant['id']}",
                json={'scope': 'mcp:tools', 'allowedTools': []},
            )
            assert empty_patch.status_code == 400

            # 撤销后记录仍在列表，提供永久删除接口；删除后从列表消失。
            grant_items = (await client.get('/api/v1/ai/mcp/platform/grants')).json()['items']
            target_grant = next(item for item in grant_items if item['allowedTools'] == [read_name])
            revoked = await client.delete(f"/api/v1/ai/mcp/platform/grants/{target_grant['id']}")
            assert revoked.status_code == 200
            assert revoked.json()['item']['status'] == 'revoked'
            deleted = await client.delete(f"/api/v1/ai/mcp/platform/grants/{target_grant['id']}/permanent")
            assert deleted.status_code == 200
            assert deleted.json()['deleted'] == target_grant['id']
            remaining = (await client.get('/api/v1/ai/mcp/platform/grants')).json()['items']
            assert all(item['id'] != target_grant['id'] for item in remaining)
            missing = await client.delete('/api/v1/ai/mcp/platform/grants/not-exist/permanent')
            assert missing.status_code == 404

    finally:
        PLATFORM_TOOL_REGISTRY.clear()
        rt.core.mcp_oauth.close()
