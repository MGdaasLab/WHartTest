"""WHTEST-772 regression: opt-in cross-plugin KV sharing (decision option a).

Covers:
- Declaration gate: only plugins whose manifest `capabilities` contain the exact
  `data:store:shared` bit may touch `shared:*` namespaces; undeclared plugins get
  403 `plugin_kv_sharing_denied` on get/list/put/delete (fail-closed, no fallback).
- Shared scope semantics: participants read/write/delete the same tenant-level
  block (no user isolation); private namespaces stay isolated even between
  participants; `shared:` is a reserved prefix, never a private namespace.
- Lifecycle: uninstalling a participant (retention=purge) does not remove shared
  entries; the shared owner scope has its own key quota; draft preview rejects
  `shared:` because drafts have no installed identity.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_server.plugin_studio_routes import _clean_draft_namespace
from wharttest_services.plugin_kv_sharing import (
    SHARED_OWNER_PLUGIN_ID,
    declares_data_sharing,
    resolve_shared_owner,
)
from wharttest_services.plugin_kv_store import PgPluginDataStore


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _sharing_manifest(pid: str, *, declares: bool) -> str:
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


def test_whtest_772_sharing_declaration_gate_is_exact_and_fail_closed() -> None:
    """Only the exact `data:store:shared` capability opts in; lookalikes never do."""
    assert declares_data_sharing(["data:store:shared"]) is True
    assert declares_data_sharing(["data:store:custom", "data:store:shared"]) is True
    assert declares_data_sharing(["data:store:custom"]) is False
    assert declares_data_sharing(["data:store:shared:extra"]) is False
    assert declares_data_sharing(["data:store:*"]) is False
    assert declares_data_sharing(None) is False

    # Private namespaces never enter the shared scope, declared or not.
    assert resolve_shared_owner(["data:store:custom"], "prefs") is None
    assert resolve_shared_owner(["data:store:shared"], "prefs") is None
    assert resolve_shared_owner(["data:store:shared"], "shared:results") == SHARED_OWNER_PLUGIN_ID

    with pytest.raises(ServiceError) as denied:
        resolve_shared_owner(["data:store:custom"], "shared:results")
    assert denied.value.code == "plugin_kv_sharing_denied"
    assert denied.value.http_status == 403

    with pytest.raises(ServiceError) as empty:
        resolve_shared_owner(["data:store:shared"], "shared:")
    assert empty.value.code == "plugin_kv_invalid_namespace"
    assert empty.value.http_status == 400


def test_whtest_772_shared_scope_tenant_isolation_quota_and_uninstall_survival() -> None:
    """Shared entries are tenant-scoped under `__shared__`, quota'd independently,
    and survive purging any single participant plugin."""
    store = PgPluginDataStore(max_keys_per_plugin=3, max_keys_shared_namespace=3)
    store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:results", "k1", {"v": 1})
    store.put("t-1", "custom.share-a", "u:u-admin:prefs", "p1", {"v": 2})

    # Cross-tenant and cross-owner reads never see the shared entry.
    assert store.get("t-2", SHARED_OWNER_PLUGIN_ID, "shared:results", "k1") is None
    assert store.get("t-1", "custom.share-b", "shared:results", "k1") is None

    # Purging a participant removes only its own scope; shared data survives.
    assert store.purge_plugin("custom.share-a", "t-1") == 1
    assert store.get("t-1", SHARED_OWNER_PLUGIN_ID, "shared:results", "k1") == {"v": 1}

    # The shared scope has its own quota (WHTEST-798: per shared namespace, 3 here),
    # and quota errors never leak the reserved owner id `__shared__`.
    store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:results", "k2", {"v": 1})
    store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:results", "k3", {"v": 1})
    with pytest.raises(ServiceError) as quota:
        store.put("t-1", SHARED_OWNER_PLUGIN_ID, "shared:results", "k4", {"v": 1})
    assert quota.value.code == "plugin_kv_quota_exceeded"
    assert "__shared__" not in quota.value.message


def test_whtest_772_draft_preview_rejects_shared_namespaces() -> None:
    """Drafts have no installed identity, so `shared:` is denied at the single
    namespace decision point shared by all four draft store routes."""
    assert _clean_draft_namespace("prefs") == "prefs"
    with pytest.raises(ServiceError) as denied:
        _clean_draft_namespace("shared:results")
    assert denied.value.code == "plugin_kv_sharing_denied"
    assert denied.value.http_status == 403


def test_whtest_772_cross_plugin_sharing_requires_both_declarations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end bridge regression: A/B declare sharing and interoperate on
    `shared:results` (even across users); C does not declare and is denied on
    every shared operation while keeping its own private store; participants'
    private namespaces stay mutually invisible; uninstalling A keeps shared data."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as admin, TestClient(app) as member:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime
        assert admin.portal is not None

        for pid, declares in (
            ("custom.share-a", True),
            ("custom.share-b", True),
            ("custom.plain-c", False),
        ):
            draft = admin.portal.call(
                lambda pid=pid, declares=declares: rt.plugin_studio.write_draft_files_async(
                    draft_id=None,
                    files={
                        "wharttest.plugin.yaml": _sharing_manifest(pid, declares=declares),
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

        role_id = admin.post(
            "/api/v1/roles",
            json={
                "name": "KV Member 772",
                "code": "kv_member_772",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        ).json()["id"]
        admin.post(
            "/api/v1/users/invite",
            json={
                "email": "member772@example.com",
                "displayName": "Member 772",
                "role": role_id,
                "initialPassword": "UserPass@12345",
            },
        )
        _login(member, "member772@example.com", "UserPass@12345")

        def bridge_headers(client: TestClient, pid: str) -> dict[str, str]:
            comp = client.get("/api/ui/composition").json()
            slot = next(s for s in comp["slots"]["page.route"] if s["id"] == f"{pid}.page")
            return {"X-Wharttest-T2-Bridge": slot["data"]["client"]["bridgeToken"]}

        a_hdr = bridge_headers(admin, "custom.share-a")
        b_hdr = bridge_headers(member, "custom.share-b")
        c_hdr = bridge_headers(member, "custom.plain-c")
        base = "/api/v1/plugins"

        # 1. A (admin) writes the shared block; B (member) reads/lists it —
        #    cross-plugin AND cross-user within the tenant.
        assert (
            admin.put(
                f"{base}/custom.share-a/bridge/store/item",
                json={"namespace": "shared:results", "key": "k1", "value": {"v": 1}},
                headers=a_hdr,
            ).status_code
            == 200
        )
        got = member.get(
            f"{base}/custom.share-b/bridge/store/item",
            params={"namespace": "shared:results", "key": "k1"},
            headers=b_hdr,
        ).json()
        assert got["found"] is True and got["value"] == {"v": 1}
        assert member.get(
            f"{base}/custom.share-b/bridge/store/keys",
            params={"namespace": "shared:results"},
            headers=b_hdr,
        ).json()["keys"] == ["k1"]

        # 2. B writes/updates; A sees the same block; B deletes and A sees it gone.
        assert (
            member.put(
                f"{base}/custom.share-b/bridge/store/item",
                json={"namespace": "shared:results", "key": "k2", "value": {"v": 2}},
                headers=b_hdr,
            ).status_code
            == 200
        )
        assert admin.get(
            f"{base}/custom.share-a/bridge/store/keys",
            params={"namespace": "shared:results"},
            headers=a_hdr,
        ).json()["keys"] == ["k1", "k2"]
        assert (
            member.delete(
                f"{base}/custom.share-b/bridge/store/item",
                params={"namespace": "shared:results", "key": "k1"},
                headers=b_hdr,
            ).json()["deleted"]
            is True
        )
        assert (
            admin.get(
                f"{base}/custom.share-a/bridge/store/item",
                params={"namespace": "shared:results", "key": "k1"},
                headers=a_hdr,
            ).json()["found"]
            is False
        )

        # 3. Declaring sharing does NOT open private namespaces: B cannot read
        #    A's private entry even though both participate in sharing.
        assert (
            admin.put(
                f"{base}/custom.share-a/bridge/store/item",
                json={"namespace": "prefs", "key": "secret", "value": {"v": 9}},
                headers=a_hdr,
            ).status_code
            == 200
        )
        assert (
            member.get(
                f"{base}/custom.share-b/bridge/store/item",
                params={"namespace": "prefs", "key": "secret"},
                headers=b_hdr,
            ).json()["found"]
            is False
        )

        # 4. Undeclared C is denied fail-closed on every shared operation.
        assert (
            member.get(
                f"{base}/custom.plain-c/bridge/store/item",
                params={"namespace": "shared:results", "key": "k2"},
                headers=c_hdr,
            ).status_code
            == 403
        )
        assert (
            member.get(
                f"{base}/custom.plain-c/bridge/store/item",
                params={"namespace": "shared:results", "key": "k2"},
                headers=c_hdr,
            ).json()["code"]
            == "plugin_kv_sharing_denied"
        )
        assert (
            member.put(
                f"{base}/custom.plain-c/bridge/store/item",
                json={"namespace": "shared:results", "key": "k3", "value": {"v": 3}},
                headers=c_hdr,
            ).status_code
            == 403
        )
        assert (
            member.get(
                f"{base}/custom.plain-c/bridge/store/keys",
                params={"namespace": "shared:results"},
                headers=c_hdr,
            ).status_code
            == 403
        )
        assert (
            member.delete(
                f"{base}/custom.plain-c/bridge/store/item",
                params={"namespace": "shared:results", "key": "k2"},
                headers=c_hdr,
            ).status_code
            == 403
        )
        # C's denial never touched the shared block.
        assert admin.get(
            f"{base}/custom.share-a/bridge/store/keys",
            params={"namespace": "shared:results"},
            headers=a_hdr,
        ).json()["keys"] == ["k2"]

        # 5. C keeps its own private store; `shared:` empty suffix is a 400.
        assert (
            member.put(
                f"{base}/custom.plain-c/bridge/store/item",
                json={"namespace": "prefs", "key": "ck", "value": {"v": 4}},
                headers=c_hdr,
            ).status_code
            == 200
        )
        assert (
            member.get(
                f"{base}/custom.plain-c/bridge/store/item",
                params={"namespace": "prefs", "key": "ck"},
                headers=c_hdr,
            ).json()["value"]
            == {"v": 4}
        )
        assert (
            member.put(
                f"{base}/custom.share-b/bridge/store/item",
                json={"namespace": "shared:", "key": "k", "value": {"v": 0}},
                headers=b_hdr,
            ).status_code
            == 400
        )

        # 6. Uninstalling participant A (retention=purge) keeps the shared block
        #    readable/writable by remaining participant B.
        removed = admin.post(
            "/api/v1/plugins/custom.share-a/uninstall", json={"retention": "purge"}
        )
        assert removed.status_code == 200 and removed.json()["uninstalled"] is True
        assert (
            member.get(
                f"{base}/custom.share-b/bridge/store/item",
                params={"namespace": "shared:results", "key": "k2"},
                headers=b_hdr,
            ).json()["value"]
            == {"v": 2}
        )
