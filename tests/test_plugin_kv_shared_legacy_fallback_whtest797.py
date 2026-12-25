"""WHTEST-797 regression: pre-upgrade `shared:*` data stays reachable after WHTEST-772.

Before WHTEST-772, a plugin could use `shared:<name>` as an ordinary private namespace:
writes landed in its per-user scoped namespace (`u2:`/`u:`) and reads fell back to the
raw namespace `(tenant, plugin, shared:<name>)`. WHTEST-772 reserved the prefix without
migrating that data. Covers:

- Declared participants read their own pre-upgrade copies through a read-only fallback
  when the `__shared__` pool misses; hits are flagged `legacyFallback: true` so the
  plugin can re-put and migrate. `list` merges the old keys, a pre-upgrade tombstone
  keeps shadowing older copies, and `delete` purges the legacy copies (no resurrection).
- Undeclared plugins stay denied fail-closed (403) on every `shared:*` operation —
  plugins must ship the `data:store:shared` declaration to regain access (product
  decision kept as-is; the 403 message now carries the migration guidance).
- The fallback only reads the calling plugin's own rows: participant B never sees
  participant A's legacy per-user copies, and the shared pool is never exposed to
  undeclared plugins.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_server.plugin_bridge_routes import (
    _legacy_user_kv_namespace,
    _scope_user_kv_namespace,
)
from wharttest_services.plugin_kv_sharing import SHARED_OWNER_PLUGIN_ID

TOMBSTONE = {"__wharttest_kv_deleted__": True}


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _manifest(pid: str, *, declares: bool) -> str:
    cap = "data:store:shared" if declares else "data:store:custom"
    return f"""manifestVersion: 1
id: {pid}
name: {pid}
version: 0.1.0
kind: module
tier: T2
distribution: source
capabilities:
  - {cap}
data:
  class: none
client:
  runtime: iframe
  entry: ui/index.html
  scope: platform
  apiAllowlist:
    - store:read
    - store:write
  slots:
    - slot: page.route
      id: {pid}.page
      label: {pid}
      contract: page.route@1
      path: /{pid.replace('.', '-')}
"""


def _install_plugin(admin: TestClient, rt: Any, pid: str, *, declares: bool) -> None:
    draft = admin.portal.call(
        lambda pid=pid, declares=declares: rt.plugin_studio.write_draft_files_async(
            draft_id=None,
            files={
                "wharttest.plugin.yaml": _manifest(pid, declares=declares),
                "ui/index.html": f"<html><body>{pid}</body></html>",
            },
            delete_files=None,
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
    )
    assert (
        admin.post(
            f"/api/v1/plugin-studio/drafts/{draft['draftId']}/install",
            json={"enable": True},
        ).status_code
        == 200
    )


def _bridge_headers(admin: TestClient, pid: str) -> dict[str, str]:
    comp = admin.get("/api/ui/composition").json()
    slot = next(s for s in comp["slots"]["page.route"] if s["id"] == f"{pid}.page")
    return {"X-Wharttest-T2-Bridge": slot["data"]["client"]["bridgeToken"]}


def _seed_pre_upgrade_rows(rt: Any, tenant_id: str, pid: str, uid: str) -> dict[str, str]:
    """Write rows at the exact physical locations a pre-WHTEST-772 put would have used."""
    _, scoped_ns = _scope_user_kv_namespace(uid, "shared:legacy")
    legacy_ns = _legacy_user_kv_namespace(uid, "shared:legacy")
    store = rt.core.data_store
    store.put(tenant_id, pid, scoped_ns, "k-user", {"v": "user-scoped"})
    store.put(tenant_id, pid, legacy_ns, "k-old", {"v": "old-scoped"})
    store.put(tenant_id, pid, "shared:legacy", "k-raw", {"v": "raw"})
    # A pre-upgrade delete left a tombstone that must keep shadowing the raw copy.
    store.put(tenant_id, pid, scoped_ns, "k-deleted", TOMBSTONE)
    store.put(tenant_id, pid, "shared:legacy", "k-deleted", {"v": "stale"})
    return {"scoped": scoped_ns, "legacy": legacy_ns}


def test_whtest_797_declared_plugin_reads_and_migrates_pre_upgrade_shared_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Declared plugin: pool miss → read-only legacy fallback with hint; put/delete settle."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime
        assert admin.portal is not None
        me = admin.get("/api/v1/auth/me").json()
        uid, tenant_id = str(me["userId"]), str(me["tenantId"])
        pid = "custom.legacy-a"
        _install_plugin(admin, rt, pid, declares=True)

        hdr = _bridge_headers(admin, pid)
        base = f"/api/v1/plugins/{pid}/bridge/store"
        ns_locs = _seed_pre_upgrade_rows(rt, tenant_id, pid, uid)
        store = rt.core.data_store

        # 1. get: pool miss falls back to each pre-upgrade location, flagged for migration.
        for key, expected in (
            ("k-user", {"v": "user-scoped"}),
            ("k-old", {"v": "old-scoped"}),
            ("k-raw", {"v": "raw"}),
        ):
            got = admin.get(
                f"{base}/item",
                params={"namespace": "shared:legacy", "key": key},
                headers=hdr,
            ).json()
            assert got["found"] is True, (key, got)
            assert got["value"] == expected, (key, got)
            assert got["legacyFallback"] is True, (key, got)

        # 2. Missing key and pre-upgrade tombstones report found=False without the hint.
        got = admin.get(
            f"{base}/item",
            params={"namespace": "shared:legacy", "key": "k-missing"},
            headers=hdr,
        ).json()
        assert got["found"] is False and got["legacyFallback"] is False
        got = admin.get(
            f"{base}/item",
            params={"namespace": "shared:legacy", "key": "k-deleted"},
            headers=hdr,
        ).json()
        assert got["found"] is False and got["legacyFallback"] is False

        # 3. list merges the legacy keys; the tombstoned key stays hidden.
        keys = admin.get(
            f"{base}/keys", params={"namespace": "shared:legacy"}, headers=hdr
        ).json()["keys"]
        assert keys == ["k-old", "k-raw", "k-user"]

        # 4. put goes to the shared pool; from then on the pool wins with no fallback hint.
        assert (
            admin.put(
                f"{base}/item",
                json={"namespace": "shared:legacy", "key": "k-user", "value": {"v": "migrated"}},
                headers=hdr,
            ).status_code
            == 200
        )
        assert (
            store.get(tenant_id, SHARED_OWNER_PLUGIN_ID, "shared:legacy", "k-user")
            == {"v": "migrated"}
        )
        got = admin.get(
            f"{base}/item",
            params={"namespace": "shared:legacy", "key": "k-user"},
            headers=hdr,
        ).json()
        assert got["value"] == {"v": "migrated"} and got["legacyFallback"] is False

        # 5. delete purges the pool entry AND the plugin's own legacy copies of that key,
        #    so the read-only fallback cannot resurrect a deleted entry.
        assert (
            admin.delete(
                f"{base}/item",
                params={"namespace": "shared:legacy", "key": "k-raw"},
                headers=hdr,
            ).json()["deleted"]
            is True
        )
        got = admin.get(
            f"{base}/item",
            params={"namespace": "shared:legacy", "key": "k-raw"},
            headers=hdr,
        ).json()
        assert got["found"] is False and got["legacyFallback"] is False
        assert store.get(tenant_id, pid, "shared:legacy", "k-raw") is None
        assert store.get(tenant_id, pid, ns_locs["scoped"], "k-raw") is None
        # Other legacy keys (and the migrated pool entry) are untouched.
        keys = admin.get(
            f"{base}/keys", params={"namespace": "shared:legacy"}, headers=hdr
        ).json()["keys"]
        assert keys == ["k-old", "k-user"]


def test_whtest_797_undeclared_stays_denied_and_fallback_never_leaks_between_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Undeclared plugins keep the 403 on every shared operation (plugins must update);
    a second declared participant never sees the first one's legacy private copies."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime
        assert admin.portal is not None
        me = admin.get("/api/v1/auth/me").json()
        uid, tenant_id = str(me["userId"]), str(me["tenantId"])

        for pid, declares in (
            ("custom.legacy-a", True),
            ("custom.legacy-b", True),
            ("custom.plain-c", False),
        ):
            _install_plugin(admin, rt, pid, declares=declares)

        a_hdr = _bridge_headers(admin, "custom.legacy-a")
        b_hdr = _bridge_headers(admin, "custom.legacy-b")
        c_hdr = _bridge_headers(admin, "custom.plain-c")
        plugins_base = "/api/v1/plugins"
        _seed_pre_upgrade_rows(rt, tenant_id, "custom.legacy-a", uid)

        # A writes one fresh entry into the shared pool.
        assert (
            admin.put(
                f"{plugins_base}/custom.legacy-a/bridge/store/item",
                json={"namespace": "shared:legacy", "key": "pool-key", "value": {"v": 1}},
                headers=a_hdr,
            ).status_code
            == 200
        )

        # 1. Undeclared C is still denied fail-closed on every shared operation.
        for method, url, kwargs in (
            ("get", "item", {"params": {"namespace": "shared:legacy", "key": "k-user"}}),
            ("put", "item", {"json": {"namespace": "shared:legacy", "key": "k-c", "value": {"v": 3}}}),
            ("get", "keys", {"params": {"namespace": "shared:legacy"}}),
            ("delete", "item", {"params": {"namespace": "shared:legacy", "key": "pool-key"}}),
        ):
            resp = getattr(admin, method)(
                f"{plugins_base}/custom.plain-c/bridge/store/{url}", headers=c_hdr, **kwargs
            )
            assert resp.status_code == 403, (method, url, resp.text)
            if method != "get" or url == "item":
                body = resp.json()
                assert body.get("code") == "plugin_kv_sharing_denied", (method, url, body)

        # C's denials never touched the pool or A's legacy rows.
        assert admin.get(
            f"{plugins_base}/custom.legacy-a/bridge/store/keys",
            params={"namespace": "shared:legacy"},
            headers=a_hdr,
        ).json()["keys"] == ["k-old", "k-raw", "k-user", "pool-key"]

        # 2. Participant B (different plugin) gets the pool entry but never A's legacy
        #    per-user/raw copies: the fallback reads only the caller's own rows.
        got = admin.get(
            f"{plugins_base}/custom.legacy-b/bridge/store/item",
            params={"namespace": "shared:legacy", "key": "pool-key"},
            headers=b_hdr,
        ).json()
        assert got["found"] is True and got["value"] == {"v": 1}
        assert got["legacyFallback"] is False
        for key in ("k-user", "k-old", "k-raw"):
            got = admin.get(
                f"{plugins_base}/custom.legacy-b/bridge/store/item",
                params={"namespace": "shared:legacy", "key": key},
                headers=b_hdr,
            ).json()
            assert got["found"] is False and got.get("legacyFallback") is False, (key, got)
        assert admin.get(
            f"{plugins_base}/custom.legacy-b/bridge/store/keys",
            params={"namespace": "shared:legacy"},
            headers=b_hdr,
        ).json()["keys"] == ["pool-key"]
