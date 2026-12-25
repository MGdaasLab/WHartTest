from __future__ import annotations

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime


def test_password_login_session_lockout_and_mfa() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        # 1. Valid login returns session & sets HttpOnly cookie
        r_login = client.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456", "rememberMe": True},
        )
        assert r_login.status_code == 200
        body = r_login.json()
        assert body["ok"] is True
        assert body["session"]["email"] == "admin@admin.com"
        assert body["session"]["role"] == "admin"
        cookie_hdr = r_login.headers.get("set-cookie", "")
        assert "wharttest_session=" in cookie_hdr
        assert "HttpOnly" in cookie_hdr

        # 2. Check /api/v1/auth/me and forgot-password
        r_me = client.get("/api/v1/auth/me", params={"session_id": body["session"]["sessionId"]})
        assert r_me.status_code == 200
        assert r_me.json()["userId"] == "u-admin"

        r_forgot = client.post("/api/v1/auth/forgot-password", json={"email": "admin@admin.com"})
        assert r_forgot.status_code == 200
        assert r_forgot.json()["ok"] is True

        # 3. 5 consecutive wrong passwords lock the account (429 account_locked)
        for attempt in range(1, 5):
            r_bad = client.post(
                "/api/v1/auth/login",
                json={"email": "user2@example.com", "password": f"wrong-{attempt}"},
            )
            assert r_bad.status_code == 401
            assert r_bad.json()["code"] == "invalid_credentials"

        r_locked = client.post(
            "/api/v1/auth/login",
            json={"email": "user2@example.com", "password": "wrong-5"},
        )
        assert r_locked.status_code == 429
        assert r_locked.json()["code"] == "account_locked"

        # Even with valid password, locked account is rejected until unlocked
        r_still_locked = client.post(
            "/api/v1/auth/login",
            json={"email": "user2@example.com", "password": "WhartTest@2026"},
        )
        assert r_still_locked.status_code == 429

        # Admin unlocks the account -> login succeeds
        r_unlock = client.post("/api/v1/auth/unlock", json={"email": "user2@example.com"})
        assert r_unlock.status_code == 200
        r_tester_ok = client.post(
            "/api/v1/auth/login",
            json={"email": "user2@example.com", "password": "WhartTest@2026"},
        )
        assert r_tester_ok.status_code == 200
        assert r_tester_ok.json()["session"]["role"] == "tester"

        # Switch back to admin for MFA setup test
        client.post("/api/role", json={"role": "admin"})
        r_mfa = client.post("/api/v1/auth/mfa/setup", params={"user_id": "u-admin"})
        assert r_mfa.status_code == 200
        mfa_data = r_mfa.json()
        recovery_code = mfa_data["recoveryCodes"][0]

        # Login without mfaCode succeeds directly: MFA is no longer enforced at login
        r_no_code = client.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        assert r_no_code.status_code == 200
        assert r_no_code.json()["mfaRequired"] is False
        assert r_no_code.json()["session"]["userId"] == "u-admin"

        # A stale request body still carrying mfaCode is accepted; the code is ignored
        r_stale_code = client.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456", "mfaCode": "000000"},
        )
        assert r_stale_code.status_code == 200
        assert r_stale_code.json()["mfaRequired"] is False
        assert r_stale_code.json()["session"]["userId"] == "u-admin"

        # Recovery code works once, then is consumed
        r_rec_1 = client.post(
            "/api/v1/auth/mfa/verify",
            json={"userId": "u-admin", "code": recovery_code},
        )
        assert r_rec_1.status_code == 200
        assert r_rec_1.json()["method"] == "recovery_code"

        r_rec_2 = client.post(
            "/api/v1/auth/mfa/verify",
            json={"userId": "u-admin", "code": recovery_code},
        )
        assert r_rec_2.status_code == 401


def test_sso_plugin_gate_and_api_keys_lifecycle() -> None:
    import base64
    import time

    from wharttest_licensing import LicClaims, PluginLicenseClaim, build_lic_file

    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        # 1. In pack-default, SSO plugin is not active -> SSO login returns 404 plugin_not_active
        r_sso_off = client.post("/api/v1/auth/sso/oidc-corp/login")
        assert r_sso_off.status_code == 404
        assert r_sso_off.json()["code"] == "plugin_not_active"

        # 2. 导入含 SSO 声明的企业 .lic 并切到 pack-enterprise：SSO 插件已从基座删除，
        #    门禁必须永久关闭（t-331：不留「后端有实现、前端无页面」的占位插件）
        now = int(time.time())
        ent_lic = build_lic_file(
            LicClaims(
                v=1,
                id="LIC-ENT-2026",
                cust="cust-001",
                fingerprint=rt.deployment_fingerprint,
                issued_at=now - 86400,
                not_after=now + 365 * 86400,
                plugins=[
                    PluginLicenseClaim(
                        id="wharttest.integration.sso",
                        sku="wharttest.integration.sso",
                        seats=100,
                        seat_mode="named",
                        expires_at=now + 365 * 86400,
                        features=["sso.oidc", "sso.saml"],
                    ),
                ],
            )
        )
        r_imp = client.post(
            "/api/v1/licenses/import",
            json={"licBase64": base64.b64encode(ent_lic).decode("ascii")},
        )
        assert r_imp.status_code == 200

        r_prof = client.post("/api/profile", json={"name": "pack-enterprise"})
        assert r_prof.status_code == 200

        r_providers = client.get("/api/v1/auth/sso/providers")
        assert r_providers.status_code == 200
        assert r_providers.json()["ssoPluginActive"] is False
        assert r_providers.json()["enabledItems"] == []

        for provider in ("oidc-corp", "企业统一身份", "gitee"):
            r_login = client.post(f"/api/v1/auth/sso/{provider}/login", params={"email": "admin@admin.com"})
            assert r_login.status_code == 404, provider
            assert r_login.json()["code"] == "plugin_not_active", provider

        # 3. API Keys lifecycle (switch back to admin role)
        client.post("/api/role", json={"role": "admin"})
        r_create_key = client.post(
            "/api/v1/api-keys",
            json={"name": "Nightly Runner Token", "scopes": ["project.view", "project.write"], "expiresDays": 30},
        )
        assert r_create_key.status_code == 200
        created = r_create_key.json()
        raw_token = created["rawToken"]
        key_id = created["record"]["id"]
        assert raw_token.startswith("wtk_live_")
        assert "keyHash" not in created["record"]
        assert created["record"]["scopes"] == ["project.view", "project.write"]

        # Verify token with allowed scope
        r_ver_ok = client.post(
            "/api/v1/api-keys/verify",
            params={"required_scope": "project.write"},
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        assert r_ver_ok.status_code == 200
        assert r_ver_ok.json()["ok"] is True

        # Verify token with ungranted scope -> 403 permission_denied
        r_ver_deny = client.post(
            "/api/v1/api-keys/verify",
            params={"required_scope": "plugin.manage"},
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        assert r_ver_deny.status_code == 403
        assert r_ver_deny.json()["code"] == "permission_denied"

        # Revoke API key (= delete the row) -> subsequent verify fails with 401 invalid_api_key
        r_rev = client.delete(f"/api/v1/api-keys/{key_id}")
        assert r_rev.status_code == 200
        assert r_rev.json()["status"] == "revoked"

        r_ver_revoked = client.post(
            "/api/v1/api-keys/verify",
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        assert r_ver_revoked.status_code == 401
        assert r_ver_revoked.json()["code"] == "invalid_api_key"


def test_initial_account_flag_marks_only_builtin_admin() -> None:
    """引导弹窗只对系统初始化账号开放：会话需明确标记内置初始管理员，其他账号为否。"""
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        r_admin = client.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        assert r_admin.status_code == 200
        admin_session = r_admin.json()["session"]
        assert admin_session["userId"] == "u-admin"
        assert admin_session["isInitialAccount"] is True

        r_admin_me = client.get(
            "/api/v1/auth/me", params={"session_id": admin_session["sessionId"]}
        )
        assert r_admin_me.status_code == 200
        assert r_admin_me.json()["isInitialAccount"] is True

        r_tester = client.post(
            "/api/v1/auth/login",
            json={"email": "user2@example.com", "password": "WhartTest@2026"},
        )
        assert r_tester.status_code == 200
        tester_session = r_tester.json()["session"]
        assert tester_session["userId"] != "u-admin"
        assert tester_session["isInitialAccount"] is False

        r_tester_me = client.get(
            "/api/v1/auth/me", params={"session_id": tester_session["sessionId"]}
        )
        assert r_tester_me.status_code == 200
        assert r_tester_me.json()["isInitialAccount"] is False
