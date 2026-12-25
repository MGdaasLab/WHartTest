from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app

PWD = 'GrantView#2026'


async def _login(client: AsyncClient, email: str, password: str = '123456') -> None:
    resp = await client.post('/api/v1/auth/login', json={'email': email, 'password': password})
    assert resp.status_code == 200, resp.text


async def _provision(admin: AsyncClient, role_code: str, permissions: list[str], email: str) -> None:
    created = await admin.post(
        '/api/v1/roles',
        json={'name': role_code, 'code': role_code, 'permissions': permissions, 'assignable': True},
    )
    assert created.status_code == 200, created.text
    invited = await admin.post(
        '/api/v1/users/invite',
        json={
            'email': email,
            'displayName': email.split('@')[0],
            'role': role_code,
            'initialPassword': PWD,
        },
    )
    assert invited.status_code == 200, invited.text


@pytest.mark.asyncio
async def test_viewing_all_mcp_grants_requires_dedicated_permission() -> None:
    app = create_app(require_auth=True)
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as admin,
        AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as mcp_viewer,
        AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as grant_viewer,
    ):
        await _login(admin, 'admin@admin.com')
        await _provision(admin, 'mcp_viewer', ['project.view', 'ai.mcp.view'], 'mcp-viewer@example.com')
        await _provision(admin, 'grant_viewer', ['project.view', 'ai.mcp.grant.view'], 'grant-viewer@example.com')
        await _login(mcp_viewer, 'mcp-viewer@example.com', PWD)
        await _login(grant_viewer, 'grant-viewer@example.com', PWD)

        only_mcp_view = (await mcp_viewer.get('/api/v1/ai/mcp/platform/grants?scope=all')).json()
        assert only_mcp_view['canManageAll'] is False
        assert only_mcp_view['scope'] == 'mine'

        with_grant_view = (await grant_viewer.get('/api/v1/ai/mcp/platform/grants?scope=all')).json()
        assert with_grant_view['canManageAll'] is True
        assert with_grant_view['scope'] == 'all'

        admin_all = (await admin.get('/api/v1/ai/mcp/platform/grants?scope=all')).json()
        assert admin_all['canManageAll'] is True
