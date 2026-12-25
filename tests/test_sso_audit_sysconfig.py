"""SSO 插件删除后的门禁回归 + 审计/系统配置回归（t-331）。

SSO 集成插件已从后端删除（用户口径：不留「后端有实现、前端无页面」的占位插件）。
本回归固定：即便导入了含 SSO 声明的企业 .lic、并切到 pack-enterprise，
SSO 相关接口也一律保持 `plugin_not_active`，市场里不再出现 SSO 条目；
需要 SSO 时，由插件市场安装并启用真实插件。
"""

from __future__ import annotations

import base64
import time

from wharttest_licensing import LicClaims, PluginLicenseClaim, build_lic_file
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime


def test_sso_integration_removed_stays_gated_in_every_pack() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        sso_off = client.post("/api/v1/auth/sso/oidc-corp/login")
        assert sso_off.status_code == 404
        assert sso_off.json()["code"] == "plugin_not_active"

        # 1. 四个方案包下 SSO 都不可用（不再有 pack-enterprise 专属启用）
        for pack in ("pack-base", "pack-default", "pack-security", "pack-enterprise"):
            assert client.post("/api/profile", json={"name": pack}).status_code == 200, pack

            r_list = client.get("/api/v1/sso/providers")
            assert r_list.status_code == 200, pack
            assert r_list.json()["ssoPluginActive"] is False, pack
            assert r_list.json()["items"] == [], pack

            r_test = client.post(
                "/api/v1/sso/providers/test",
                json={"protocol": "OIDC", "issuerUrl": "https://idp.example.com", "clientId": "c1"},
            )
            assert r_test.status_code == 404, pack
            assert r_test.json()["code"] == "plugin_not_active", pack

            r_save = client.post(
                "/api/v1/sso/providers",
                json={
                    "id": "keycloak-qa",
                    "name": "Keycloak QA",
                    "protocol": "OIDC",
                    "enabled": True,
                    "isDefault": True,
                    "issuerUrl": "https://keycloak.example.com/realms/qa",
                    "clientId": "wharttest-qa",
                    "allowedDomains": ["example.com"],
                },
            )
            assert r_save.status_code == 404, pack
            assert r_save.json()["code"] == "plugin_not_active", pack

        # 2. 导入含 SSO 声明的企业 .lic 也不会复活插件
        now = int(time.time())
        ent_lic = build_lic_file(
            LicClaims(
                v=1,
                id="LIC-ENT-SSO",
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
        imported = client.post(
            "/api/v1/licenses/import",
            json={"licBase64": base64.b64encode(ent_lic).decode("ascii")},
        )
        assert imported.status_code == 200
        assert client.post("/api/profile", json={"name": "pack-enterprise"}).status_code == 200

        assert client.get("/api/v1/sso/providers").json()["ssoPluginActive"] is False
        assert client.post("/api/v1/auth/sso/oidc-corp/login").status_code == 404
        # 市场与清单里都不该再有 SSO 条目
        assert client.get("/api/v1/market/plugins", params={"keyword": "sso"}).json()["items"] == []
        inventory = client.get("/api/v1/plugins").json()["items"]
        assert "wharttest.integration.sso" not in {entry["id"] for entry in inventory}


def test_audit_log_filtering_export_and_system_config() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        # Trigger a few audited actions
        client.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        client.put("/api/v1/system/config", json={"theme": "dark", "density": "紧凑"})

        # 1. Query audit logs with filter & summary
        r_audit = client.get("/api/v1/audit", params={"action": "auth.login"})
        assert r_audit.status_code == 200
        audit_data = r_audit.json()
        assert audit_data["total"] >= 1
        assert audit_data["summary"]["todayOperations"] >= 2
        assert audit_data["summary"]["loginCount"] >= 1

        # 2. Export audit CSV & verify audit.exported is itself logged
        r_csv = client.get("/api/v1/audit/export")
        assert r_csv.status_code == 200
        assert "audit.exported" in r_csv.text

        r_after = client.get("/api/v1/audit", params={"action": "audit.exported"})
        assert r_after.status_code == 200
        assert r_after.json()["total"] >= 1

        # 3. System configuration get / update / reset / check-update
        r_cfg = client.get("/api/v1/system/config")
        assert r_cfg.status_code == 200
        assert r_cfg.json()["theme"] == "dark"
        assert r_cfg.json()["density"] == "紧凑"
        assert r_cfg.json()["artifactRetentionDays"] == 30
        assert r_cfg.json()["auditRetentionDays"] == 180

        r_reset = client.post("/api/v1/system/config/reset")
        assert r_reset.status_code == 200
        assert r_reset.json()["theme"] == "light"
        assert r_reset.json()["density"] == "舒适"

        r_upd = client.post("/api/v1/system/check-update")
        assert r_upd.status_code == 200
        assert r_upd.json()["upToDate"] is True
        assert r_upd.json()["currentVersion"] == "3.0.0"