"""WHTEST-993 回归：共享 KV re-put 必须对称清理调用方自己的升级前旧副本。

根因：共享分支 put 只写共享池，不清理调用方在 u2:/u:/raw 位置的旧副本（delete 路径
有清理）；插件按 legacyFallback 提示 re-put 迁移后，旧行仍留在 plugin_kv_store，
永久占用每插件键配额与存储，且插件随后移除 data:store:shared 声明后这批数据双重不可达。
修复：put 命中共享 scope 时复用 _shared_legacy_namespaces 顺带清理调用方该键的旧副本
（与 delete 路径对称）；只清调用方自己的行，其他用户的副本不物理删除（披露语义不变）。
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
PLUGIN_ID = "custom.reput-993"
NS = "shared:reput"


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


_MANIFEST = f"""manifestVersion: 1
id: {PLUGIN_ID}
name: Reput 993
version: 0.1.0
kind: module
tier: T2
distribution: source
capabilities:
  - data:store:shared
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
      id: {PLUGIN_ID}.page
      label: Reput 993
      contract: page.route@1
      path: /reput-993
"""


def _install_plugin(admin: TestClient, rt: Any) -> None:
    assert admin.portal is not None
    draft = admin.portal.call(
        lambda: rt.plugin_studio.write_draft_files_async(
            draft_id=None,
            files={
                "wharttest.plugin.yaml": _MANIFEST,
                "ui/index.html": "<html><body>reput</body></html>",
            },
            delete_files=None,
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
    )
    assert (
        admin.post(
            f"/api/v1/plugin-studio/drafts/{draft['draftId']}/install", json={"enable": True}
        ).status_code
        == 200
    )


def _invite_member(admin: TestClient) -> None:
    role_id = admin.post(
        "/api/v1/roles",
        json={
            "name": "KV Member 993",
            "code": "kv_member_993",
            "dataScope": "本项目",
            "permissions": ["project.view"],
            "assignable": True,
        },
    ).json()["id"]
    assert (
        admin.post(
            "/api/v1/users/invite",
            json={
                "email": "member993@example.com",
                "displayName": "Member 993",
                "role": role_id,
                "initialPassword": "UserPass@12345",
            },
        ).status_code
        == 200
    )


def _bridge_headers(client: TestClient) -> dict[str, str]:
    comp = client.get("/api/ui/composition").json()
    slot = next(s for s in comp["slots"]["page.route"] if s["id"] == f"{PLUGIN_ID}.page")
    return {"X-Wharttest-T2-Bridge": slot["data"]["client"]["bridgeToken"]}


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    return wharttest_server.create_app(database_url=":memory:", require_auth=True)


def test_whtest_993_reput_purges_callers_own_legacy_copies_at_all_locations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """re-put 迁移后，调用方在 u2:/u:/raw 三处旧位置的该键副本全部清除，其余键不受影响。"""
    app = _setup(tmp_path, monkeypatch)
    base = f"/api/v1/plugins/{PLUGIN_ID}/bridge/store"
    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime
        _install_plugin(admin, rt)
        me = admin.get("/api/v1/auth/me").json()
        uid, tenant_id = str(me["userId"]), str(me["tenantId"])
        hdr = _bridge_headers(admin)
        store = rt.core.data_store

        # 同一键在三处升级前位置都有旧副本；另有一个仅自己持有的对照键。
        _, scoped_ns = _scope_user_kv_namespace(uid, NS)
        legacy_ns = _legacy_user_kv_namespace(uid, NS)
        store.put(tenant_id, PLUGIN_ID, scoped_ns, "k-mig", {"v": "user-scoped"})
        store.put(tenant_id, PLUGIN_ID, legacy_ns, "k-mig", {"v": "old-scoped"})
        store.put(tenant_id, PLUGIN_ID, NS, "k-mig", {"v": "raw"})
        store.put(tenant_id, PLUGIN_ID, scoped_ns, "k-other", {"v": "keep"})

        got = admin.get(f"{base}/item", params={"namespace": NS, "key": "k-mig"}, headers=hdr).json()
        assert got["found"] is True and got["legacyFallback"] is True

        # 按迁移提示 re-put 一次。
        assert (
            admin.put(
                f"{base}/item",
                json={"namespace": NS, "key": "k-mig", "value": {"v": "migrated"}},
                headers=hdr,
            ).status_code
            == 200
        )
        assert store.get(tenant_id, SHARED_OWNER_PLUGIN_ID, NS, "k-mig") == {"v": "migrated"}

        # 缺陷复现点：修复前三处旧位置的行仍在，持续占用每插件键配额与存储。
        assert store.get(tenant_id, PLUGIN_ID, scoped_ns, "k-mig") is None, "u2: 旧副本未清理"
        assert store.get(tenant_id, PLUGIN_ID, legacy_ns, "k-mig") is None, "u: 旧副本未清理"
        assert store.get(tenant_id, PLUGIN_ID, NS, "k-mig") is None, "raw 旧副本未清理"
        # 只清理被 put 的键：对照键原样保留。
        assert store.get(tenant_id, PLUGIN_ID, scoped_ns, "k-other") == {"v": "keep"}

        got = admin.get(f"{base}/item", params={"namespace": NS, "key": "k-mig"}, headers=hdr).json()
        assert got["value"] == {"v": "migrated"} and got["legacyFallback"] is False
        keys = admin.get(f"{base}/keys", params={"namespace": NS}, headers=hdr).json()["keys"]
        assert keys == ["k-mig", "k-other"]


def test_whtest_993_reput_keeps_other_users_copies_and_converges_tenant_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清理只针对调用方自己的行：其他用户的旧副本不物理删除，但共享视图全租户收敛到池值。"""
    app = _setup(tmp_path, monkeypatch)
    base = f"/api/v1/plugins/{PLUGIN_ID}/bridge/store"
    with TestClient(app) as admin, TestClient(app) as member:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime
        _install_plugin(admin, rt)
        _invite_member(admin)
        _login(member, "member993@example.com", "UserPass@12345")
        a_uid = str(admin.get("/api/v1/auth/me").json()["userId"])
        b_uid = str(member.get("/api/v1/auth/me").json()["userId"])
        tenant_id = str(admin.get("/api/v1/auth/me").json()["tenantId"])
        a_hdr, b_hdr = _bridge_headers(admin), _bridge_headers(member)
        store = rt.core.data_store

        _, a_ns = _scope_user_kv_namespace(a_uid, NS)
        _, b_ns = _scope_user_kv_namespace(b_uid, NS)
        store.put(tenant_id, PLUGIN_ID, a_ns, "k-shared", {"v": "copy-a"})
        store.put(tenant_id, PLUGIN_ID, b_ns, "k-shared", {"v": "copy-b"})

        assert (
            admin.put(
                f"{base}/item",
                json={"namespace": NS, "key": "k-shared", "value": {"v": "migrated"}},
                headers=a_hdr,
            ).status_code
            == 200
        )
        # 调用方 A 的旧副本被清理；B 的旧副本不物理删除（披露语义：不动他人数据）。
        assert store.get(tenant_id, PLUGIN_ID, a_ns, "k-shared") is None
        assert store.get(tenant_id, PLUGIN_ID, b_ns, "k-shared") == {"v": "copy-b"}
        for client, hdr in ((admin, a_hdr), (member, b_hdr)):
            got = client.get(
                f"{base}/item", params={"namespace": NS, "key": "k-shared"}, headers=hdr
            ).json()
            assert got["value"] == {"v": "migrated"} and got["legacyFallback"] is False


def test_whtest_993_reput_over_tombstone_purges_callers_deleted_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """升级前删除留下的 tombstone 也算旧副本：显式 re-put 复活键后调用方的标记行一并清理。"""
    app = _setup(tmp_path, monkeypatch)
    base = f"/api/v1/plugins/{PLUGIN_ID}/bridge/store"
    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime
        _install_plugin(admin, rt)
        me = admin.get("/api/v1/auth/me").json()
        uid, tenant_id = str(me["userId"]), str(me["tenantId"])
        hdr = _bridge_headers(admin)
        store = rt.core.data_store

        _, scoped_ns = _scope_user_kv_namespace(uid, NS)
        store.put(tenant_id, PLUGIN_ID, scoped_ns, "k-tomb", TOMBSTONE)
        store.put(tenant_id, PLUGIN_ID, NS, "k-tomb", {"v": "stale"})
        got = admin.get(f"{base}/item", params={"namespace": NS, "key": "k-tomb"}, headers=hdr).json()
        assert got["found"] is False and got["legacyFallback"] is False

        assert (
            admin.put(
                f"{base}/item",
                json={"namespace": NS, "key": "k-tomb", "value": {"v": "reborn"}},
                headers=hdr,
            ).status_code
            == 200
        )
        assert store.get(tenant_id, PLUGIN_ID, scoped_ns, "k-tomb") is None
        assert store.get(tenant_id, PLUGIN_ID, NS, "k-tomb") is None
        got = admin.get(f"{base}/item", params={"namespace": NS, "key": "k-tomb"}, headers=hdr).json()
        assert got["found"] is True and got["value"] == {"v": "reborn"}
        assert got["legacyFallback"] is False
