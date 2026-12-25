from __future__ import annotations

import base64
import hashlib
from urllib.parse import parse_qs, urlparse

import pytest
from wharttest_contracts import ServiceError
from wharttest_server import PlatformRuntime


def _pkce_pair() -> tuple[str, str]:
    verifier = 'wharttest-delete-pg-verifier-0123456789abcdefghijklmnopqrstuvwxyz'
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
    return verifier, challenge


def test_mcp_oauth_delete_grant_pg(postgres_test_dsn: str) -> None:
    rt = PlatformRuntime(database_url=postgres_test_dsn)
    try:
        svc = rt.core.mcp_oauth
        callback = 'http://127.0.0.1:54321/callback'
        reg = svc.register_client({'client_name': 'Delete PG', 'redirect_uris': [callback]})
        client_id = reg['client_id']
        verifier, challenge = _pkce_pair()
        issued = svc.issue_authorization_code(
            request_meta={
                'clientId': client_id,
                'clientName': 'Delete PG',
                'redirectUri': callback,
                'scope': 'mcp:tools',
                'state': '',
                'resource': '',
                'codeChallenge': challenge,
            },
            tenant_id='t-1',
            user_id='u-delete-pg',
            user_name='Delete PG',
            user_email='delete-pg@example.com',
            allowed_tools=['wharttest__demo_read'],
        )
        code = parse_qs(urlparse(issued['redirectTo']).query)['code'][0]
        svc.exchange_authorization_code(
            code=code,
            client_id=client_id,
            redirect_uri=callback,
            code_verifier=verifier,
        )
        grants = svc.list_grants(tenant_id='t-1', user_id='u-delete-pg')
        assert len(grants) == 1
        grant_id = grants[0]['id']
        assert grants[0]['allowedTools'] == ['wharttest__demo_read']
        updated = svc.update_grant_permissions(
            grant_id=grant_id,
            tenant_id='t-1',
            actor_user_id='u-delete-pg',
            can_manage_all=False,
            scope='mcp:tools',
            allowed_tools=['wharttest__demo_write'],
        )
        assert updated['allowedTools'] == ['wharttest__demo_write']
        svc.revoke_grant(
            grant_id=grant_id,
            tenant_id='t-1',
            actor_user_id='u-delete-pg',
            can_manage_all=False,
        )
        deleted = svc.delete_grant(
            grant_id=grant_id,
            tenant_id='t-1',
            actor_user_id='u-delete-pg',
            can_manage_all=False,
        )
        assert deleted['deleted'] == grant_id
        assert svc.list_grants(tenant_id='t-1', user_id='u-delete-pg') == []
        with pytest.raises(ServiceError) as exc:
            svc.delete_grant(
                grant_id=grant_id,
                tenant_id='t-1',
                actor_user_id='u-delete-pg',
                can_manage_all=False,
            )
        assert exc.value.http_status == 404
    finally:
        rt.core.mcp_oauth.close()
