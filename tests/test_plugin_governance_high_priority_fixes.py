"""Regression tests for high-priority plugin governance & bridge security fixes:
- WHTEST-508: Bridge endpoints enforce `X-Wharttest-T2-Bridge`, `apiAllowlist`, `data:store:*` capability,
  and per-user KV isolation.
- WHTEST-507: Draft installation respects `enable=False` default disabled state, uses official market enable
  transaction on `enable=True` (keeping `meta.json` & `installed_packages` consistent), and audits unsigned enable.
- WHTEST-535: `PgPluginNavPlacementStore.delete` uses valid PostgreSQL `WITH deleted AS (DELETE ...)` CTE
  instead of wrapping `DELETE ... RETURNING` in a `FROM (...)` subquery (no 503 on reset placement).
- WHTEST-536: `nav.item` without explicit `path` stays `None` in platform scope (instead of `/<id>.nav`)
  and inherits sibling `page.route` slug in project scope.
- WHTEST-537: Legacy `plugins.mode='custom'` projects expose both platform & project plugins in `/projects/options`
  and recover platform plugin access when switched back to `mode='all'` or explicitly enabled.
- WHTEST-543: `get_draft_detail_async` and `validate_and_test_draft_async` prefetch nav placement asynchronously
  and never run synchronous PG `plugin_nav_store.get` on the ASGI event loop thread.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_server.plugin_packages import load_local_package_meta
from wharttest_services.plugin_nav_store import PgPluginNavPlacementStore


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _extract_bridge_token(comp: dict[str, Any], slot_name: str, slot_id: str) -> str:
    slot = next(s for s in comp.get("slots", {}).get(slot_name, []) if s.get("id") == slot_id)
    data = slot.get("data") or {}
    tok = data.get("bridgeToken") or (data.get("client") or {}).get("bridgeToken") or ""
    assert isinstance(tok, str) and tok
    return tok


def test_whtest_508_bridge_requires_token_allowlist_capability_and_user_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as admin, TestClient(app) as member:
        _login(admin, "admin@admin.com", "123456")
        proj = admin.post("/api/v1/projects", json={"name": "Bridge Proj", "key": "bridge-proj"}).json()

        role_id = admin.post(
            "/api/v1/roles",
            json={
                "name": "普通项目成员",
                "code": "bridge_viewer",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        ).json()["id"]
        invited = admin.post(
            "/api/v1/users/invite",
            json={
                "email": "member@example.com",
                "displayName": "Member B",
                "role": role_id,
                "initialPassword": "UserPass@12345",
            },
        ).json()
        admin.post(
            f"/api/v1/projects/{proj['id']}/members",
            json={"name": invited["displayName"], "userId": invited["id"], "owner": False},
        )
        _login(member, "member@example.com", "UserPass@12345")
        assert admin.post(f"/api/v1/projects/{proj['id']}/select").status_code == 200
        assert member.post(f"/api/v1/projects/{proj['id']}/select").status_code == 200

        # 1. Plugin WITH store allowlist + capability, WITHOUT host.ai.complete
        manifest_store = """manifestVersion: 1
id: custom.bridge-kv
name: Bridge KV
version: 0.1.0
kind: ui
tier: T2
distribution: source
capabilities:
  - data:store:kv
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  apiAllowlist:
    - plugin.store.get
    - plugin.store.put
    - plugin.store.list
    - plugin.store.delete
  slots:
    - slot: dashboard.card
      id: custom.bridge-kv.card
      label: KV Card
      contract: dashboard.card@1
"""
        # 2. Plugin declaring plugin.store.put in apiAllowlist but MISSING data:store:* capability
        manifest_no_cap = """manifestVersion: 1
id: custom.bridge-nocap
name: Bridge NoCap
version: 0.1.0
kind: ui
tier: T2
distribution: source
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  apiAllowlist:
    - plugin.store.put
  slots:
    - slot: dashboard.card
      id: custom.bridge-nocap.card
      label: NoCap Card
      contract: dashboard.card@1
"""
        rt = app.state.runtime
        assert admin.portal is not None
        for m_yaml in (manifest_store, manifest_no_cap):
            draft = admin.portal.call(
                lambda m=m_yaml: rt.plugin_studio.write_draft_files_async(
                    draft_id=None,
                    files={"wharttest.plugin.yaml": m, "index.html": "<html><body>ok</body></html>"},
                    delete_files=None,
                    tenant_id="t-1",
                    owner_user_id="u-admin",
                )
            )
            assert admin.post(f"/api/v1/plugin-studio/drafts/{draft['draftId']}/install", json={"enable": True}).status_code == 200

        admin_comp = admin.get("/api/ui/composition").json()
        member_comp = member.get("/api/ui/composition").json()
        admin_tok = _extract_bridge_token(admin_comp, "dashboard.card", "custom.bridge-kv.card")
        member_tok = _extract_bridge_token(member_comp, "dashboard.card", "custom.bridge-kv.card")
        nocap_tok = _extract_bridge_token(member_comp, "dashboard.card", "custom.bridge-nocap.card")

        # Cookie-only calls without X-Wharttest-T2-Bridge MUST fail 403
        no_hdr = member.put(
            "/api/v1/plugins/custom.bridge-kv/bridge/store/item",
            json={"namespace": "shared", "key": "k1", "value": "tamper"},
        )
        assert no_hdr.status_code == 403
        assert no_hdr.json()["code"] == "missing_t2_bridge_token"

        # Undeclared apiAllowlist method (`host.ai.complete`) MUST fail 403 even with valid bridge token
        ai_denied = member.post(
            "/api/v1/plugins/custom.bridge-kv/bridge/ai/complete",
            json={"prompt": "hi"},
            headers={"X-Wharttest-T2-Bridge": member_tok},
        )
        assert ai_denied.status_code == 403
        assert ai_denied.json()["code"] == "plugin_bridge_method_denied"

        # Missing `data:store:*` capability MUST fail 403 even if client.apiAllowlist listed `plugin.store.put`
        cap_denied = member.put(
            "/api/v1/plugins/custom.bridge-nocap/bridge/store/item",
            json={"namespace": "default", "key": "k1", "value": "x"},
            headers={"X-Wharttest-T2-Bridge": nocap_tok},
        )
        assert cap_denied.status_code == 403
        assert cap_denied.json()["code"] == "plugin_store_capability_denied"

        # Per-user KV isolation: admin's data is invisible and untouchable by member
        assert (
            admin.put(
                "/api/v1/plugins/custom.bridge-kv/bridge/store/item",
                json={"namespace": "prefs", "key": "secret", "value": {"owner": "admin"}},
                headers={"X-Wharttest-T2-Bridge": admin_tok},
            ).status_code
            == 200
        )
        member_get = member.get(
            "/api/v1/plugins/custom.bridge-kv/bridge/store/item",
            params={"namespace": "prefs", "key": "secret"},
            headers={"X-Wharttest-T2-Bridge": member_tok},
        )
        assert member_get.status_code == 200
        assert member_get.json()["found"] is False
        assert member_get.json()["value"] is None
        member_keys = member.get(
            "/api/v1/plugins/custom.bridge-kv/bridge/store/keys",
            params={"namespace": "prefs"},
            headers={"X-Wharttest-T2-Bridge": member_tok},
        )
        assert member_keys.json()["keys"] == []


def test_whtest_507_and_543_draft_install_consistency_and_async_nav_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        manifest = """manifestVersion: 1
id: custom.async-probe
name: Async Probe
version: 0.1.0
kind: ui
tier: T2
distribution: source
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  slots:
    - slot: nav.item
      id: custom.async-probe.nav
      label: Probe
      contract: nav.item@1
    - slot: page.route
      id: custom.async-probe.page
      label: Probe
      path: /async-probe
      contract: page.route@1
"""
        assert admin.portal is not None
        draft = admin.portal.call(
            lambda: rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={"wharttest.plugin.yaml": manifest, "index.html": "<html><body>probe</body></html>"},
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        draft_id = draft["draftId"]

        # 1. enable=False keeps unsigned source package disabled across runtime & meta.json
        inst_disabled = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/install",
            json={"enable": False},
        )
        assert inst_disabled.status_code == 200, inst_disabled.text
        body_dis = inst_disabled.json()
        assert body_dis["enabled"] is False
        assert body_dis["installed"]["enabled"] is False
        assert rt.market_state["custom.async-probe"]["enabled"] is False
        assert rt.installed_packages["custom.async-probe"]["enabled"] is False
        assert rt.plugins_dir is not None
        disk_meta_dis = load_local_package_meta(rt.plugins_dir, "custom.async-probe") or {}
        assert disk_meta_dis.get("enabled") is False

        # 2. enable=True runs official market enable transaction & syncs meta.json + audit
        inst_enabled = admin.post(
            f"/api/v1/plugin-studio/drafts/{draft_id}/install",
            json={"enable": True},
        )
        assert inst_enabled.status_code == 200, inst_enabled.text
        body_en = inst_enabled.json()
        assert body_en["enabled"] is True
        assert body_en["installed"]["enabled"] is True
        assert rt.market_state["custom.async-probe"]["enabled"] is True
        assert rt.installed_packages["custom.async-probe"]["enabled"] is True
        disk_meta_en = load_local_package_meta(rt.plugins_dir, "custom.async-probe") or {}
        assert disk_meta_en.get("enabled") is True
        audit_actions = [e.action for e in rt.core.audit.list_events(tenant_id="t-1")]
        assert any("plugin.draft.enable_unsigned custom.async-probe" in a for a in audit_actions)

        # 3. WHTEST-543: get_draft_detail_async & validate_and_test_draft_async never call sync
        #    plugin_nav_store.get on the event loop thread!
        orig_get = rt.plugin_nav_store.get
        loop_thread_ids: set[int] = set()

        async def _capture_loop_tid() -> None:
            loop_thread_ids.add(threading.get_ident())

        admin.portal.call(_capture_loop_tid)

        def _guarded_sync_get(tenant_id: str, plugin_id: str) -> dict[str, Any] | None:
            assert threading.get_ident() not in loop_thread_ids, (
                "Synchronous plugin_nav_store.get called directly on ASGI event loop thread!"
            )
            return orig_get(tenant_id, plugin_id)

        monkeypatch.setattr(rt.plugin_nav_store, "get", _guarded_sync_get)
        assert admin.get(f"/api/v1/plugin-studio/drafts/{draft_id}").status_code == 200
        assert admin.post(f"/api/v1/plugin-studio/drafts/{draft_id}/validate", json={}).status_code == 200


def test_whtest_536_and_537_nav_item_without_path_and_custom_project_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        manifest = """manifestVersion: 1
id: custom.api-testing
name: API Testing
version: 0.1.0
kind: ui
tier: T2
distribution: source
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  slots:
    - slot: nav.item
      id: api-testing.nav
      label: API 测试
      order: 20
      contract: nav.item@1
    - slot: page.route
      id: api-testing.page
      label: API 测试
      path: /api-testing
      order: 20
      contract: page.route@1
"""
        assert admin.portal is not None
        draft = admin.portal.call(
            lambda: rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={"wharttest.plugin.yaml": manifest, "index.html": "<html><body>api</body></html>"},
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        assert admin.post(f"/api/v1/plugin-studio/drafts/{draft['draftId']}/install", json={"enable": True}).status_code == 200

        # WHTEST-536 (platform scope): nav.item without path must NOT be rewritten to `/api-testing.nav`
        comp_plat = admin.get("/api/ui/composition").json()
        nav_item = next(s for s in comp_plat["slots"]["nav.item"] if s["id"] == "api-testing.nav")
        assert nav_item.get("path") is None
        assert "path" not in (nav_item.get("data") or {})
        page_item = next(s for s in comp_plat["slots"]["page.route"] if s["id"] == "api-testing.page")
        assert page_item["path"] == "/api-testing"

        # WHTEST-537: legacy custom project hides unlisted platform plugin until switched to `all`
        # or explicitly enabled, and `/api/v1/projects/options` returns platform plugins too
        legacy = admin.post(
            "/api/v1/projects",
            json={
                "name": "Legacy Custom",
                "key": "legacy-custom",
                "policy": {"plugins": {"mode": "custom", "pluginRules": {}}},
            },
        ).json()
        assert admin.post(f"/api/v1/projects/{legacy['id']}/select").status_code == 200
        opts = admin.get("/api/v1/projects/options").json()
        opt_by_id = {p["id"]: p for p in opts["plugins"]}
        assert opt_by_id["custom.api-testing"]["scope"] == "platform"

        comp_hidden = admin.get("/api/ui/composition").json()
        assert not any(s["id"] == "api-testing.page" for s in comp_hidden["slots"].get("page.route", []))

        assert (
            admin.put(
                f"/api/v1/projects/{legacy['id']}/policy",
                json={"plugins": {"mode": "all", "pluginRules": {}}},
            ).status_code
            == 200
        )
        comp_restored = admin.get("/api/ui/composition").json()
        assert any(s["id"] == "api-testing.page" for s in comp_restored["slots"].get("page.route", []))

        # WHTEST-536 (project scope override): nav.item without path inherits `/api-testing` slug
        put_place = admin.put(
            "/api/v1/plugins/custom.api-testing/placement",
            json={"scope": "project", "mode": "standalone"},
        )
        assert put_place.status_code == 200, put_place.text
        admin.put(
            f"/api/v1/projects/{legacy['id']}/policy",
            json={
                "plugins": {
                    "mode": "all",
                    "pluginRules": {"custom.api-testing": {"enabled": True, "access": "full"}},
                }
            },
        )
        comp_proj = admin.get(f"/api/ui/composition?projectId={legacy['id']}").json()
        p_nav = next(s for s in comp_proj["slots"]["project.nav.item"] if s["id"] == "api-testing.nav")
        p_page = next(s for s in comp_proj["slots"]["project.page.route"] if s["id"] == "api-testing.page")
        assert p_nav["path"] == "/api-testing"
        assert p_page["path"] == "/api-testing"
        assert p_nav["data"]["slug"] == "api-testing"
        assert p_page["data"]["slug"] == "api-testing"


def test_whtest_535_pg_nav_store_delete_uses_cte_and_succeeds_on_postgres(
    postgres_test_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WHARTTEST_MEMORY_ONLY", raising=False)
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=postgres_test_dsn, require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        manifest = """manifestVersion: 1
id: custom.pg-nav
name: PG Nav
version: 0.1.0
kind: ui
tier: T2
distribution: source
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  slots:
    - slot: nav.item
      id: custom.pg-nav.nav
      label: PG Nav
      contract: nav.item@1
    - slot: page.route
      id: custom.pg-nav.page
      label: PG Nav
      path: /pg-nav
      contract: page.route@1
"""
        assert admin.portal is not None
        draft = admin.portal.call(
            lambda: rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={"wharttest.plugin.yaml": manifest, "index.html": "<html><body>pg</body></html>"},
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        assert admin.post(f"/api/v1/plugin-studio/drafts/{draft['draftId']}/install", json={"enable": True}).status_code == 200

        put_resp = admin.put(
            "/api/v1/plugins/custom.pg-nav/placement",
            json={"scope": "platform", "mode": "standalone", "label": "自定义名"},
        )
        assert put_resp.status_code == 200, put_resp.text
        assert put_resp.json()["override"] is not None

        del_resp = admin.delete("/api/v1/plugins/custom.pg-nav/placement")
        assert del_resp.status_code == 200, del_resp.text
        assert del_resp.json()["override"] is None

        get_resp = admin.get("/api/v1/plugins/custom.pg-nav/placement")
        assert get_resp.status_code == 200
        assert get_resp.json()["override"] is None


def test_whtest_535_pg_nav_store_delete_sql_never_wraps_delete_in_from_subquery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deterministic unit check even when local PostgreSQL container is stopped."""
    import wharttest_services.plugin_nav_store as nav_mod

    executed_sql: list[str] = []

    class _FakeConn:
        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            _ = params
            executed_sql.append(sql)
            if "SELECT row_to_json" in sql and "DELETE FROM" in sql:
                raise RuntimeError("42601: syntax error at or near FROM")
            if sql.startswith("WITH deleted AS"):
                return [{"cnt": 1}]
            return []

        def close(self) -> None:
            pass

    monkeypatch.setattr(nav_mod, "PostgresWireConnection", lambda *_a, **_kw: _FakeConn())
    store = PgPluginNavPlacementStore()
    store._dsn = "postgresql://stub/test"
    assert store.delete("t-1", "custom.sql-check") is True
    assert any(sql.startswith("WITH deleted AS (DELETE FROM") for sql in executed_sql)
