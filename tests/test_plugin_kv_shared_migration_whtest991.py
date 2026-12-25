"""WHTEST-991 / WHTEST-992 回归：共享 KV 迁移窗口的删除权威性与按用户回落语义。

WHTEST-991 根因：共享分支 delete 只清共享池条目与「当前调用用户」的升级前副本，
其他用户的 per-user 旧副本够不着——B 的 get 仍借只读回落返回 found=true /
legacyFallback=true，B 按迁移提示 re-put 就把已删除的值写回共享池，删除被静默撤销。
修复：共享删除在共享池写入池级删除标记（复用私有分支 tombstone 机制），get/list
对池级标记一律视为已删除，租户内所有用户的回落链都停在标记处；显式 put 覆盖标记。

WHTEST-992 根因：迁移完成前只读回落按当前调用用户的 u2:/u: 位置取数，同一共享键
按用户返回不同值、list 键集因人而异，且契约文档未披露该过渡期语义。修复：在
docs/FRONTEND-PLUGIN-CONTRACT.md 显式声明迁移窗口语义与推荐迁移路径（读到
legacyFallback=true → 弹迁移确认 → re-put 一次，共享池随即对全租户生效并遮蔽
其余旧副本）；本文件把披露的语义逐条固化为正反例。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_server.plugin_bridge_routes import _scope_user_kv_namespace
from wharttest_services.plugin_kv_sharing import SHARED_OWNER_PLUGIN_ID

TOMBSTONE = {"__wharttest_kv_deleted__": True}
PLUGIN_ID = "custom.mig-991"
NS = "shared:mig"


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


_MANIFEST = f"""manifestVersion: 1
id: {PLUGIN_ID}
name: Migration 991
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
      label: Migration 991
      contract: page.route@1
      path: /mig-991
"""


def _install_plugin(admin: TestClient, rt: Any) -> None:
    assert admin.portal is not None
    draft = admin.portal.call(
        lambda: rt.plugin_studio.write_draft_files_async(
            draft_id=None,
            files={
                "wharttest.plugin.yaml": _MANIFEST,
                "ui/index.html": "<html><body>mig</body></html>",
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
            "name": "KV Member 991",
            "code": "kv_member_991",
            "dataScope": "本项目",
            "permissions": ["project.view"],
            "assignable": True,
        },
    ).json()["id"]
    assert (
        admin.post(
            "/api/v1/users/invite",
            json={
                "email": "member991@example.com",
                "displayName": "Member 991",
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


def _seed_user_copy(rt: Any, tenant_id: str, uid: str, key: str, value: dict[str, Any]) -> str:
    """Write a row at the exact per-user location a pre-WHTEST-772 put would have used."""
    _, scoped_ns = _scope_user_kv_namespace(uid, NS)
    rt.core.data_store.put(tenant_id, PLUGIN_ID, scoped_ns, key, value)
    return scoped_ns


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    return app


def test_whtest_991_shared_delete_tombstone_stops_other_users_legacy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _setup(tmp_path, monkeypatch)
    base = f"/api/v1/plugins/{PLUGIN_ID}/bridge/store"
    with TestClient(app) as admin, TestClient(app) as member:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime
        _install_plugin(admin, rt)
        _invite_member(admin)
        _login(member, "member991@example.com", "UserPass@12345")
        a_uid = str(admin.get("/api/v1/auth/me").json()["userId"])
        b_uid = str(member.get("/api/v1/auth/me").json()["userId"])
        tenant_id = str(admin.get("/api/v1/auth/me").json()["tenantId"])
        a_hdr, b_hdr = _bridge_headers(admin), _bridge_headers(member)

        # 两用户各持有同名共享键的不同升级前副本；另有一个正常的共享池键作对照。
        _seed_user_copy(rt, tenant_id, a_uid, "k-shared", {"v": "copy-a"})
        b_ns = _seed_user_copy(rt, tenant_id, b_uid, "k-shared", {"v": "copy-b"})
        assert (
            admin.put(
                f"{base}/item",
                json={"namespace": NS, "key": "k-pool", "value": {"v": "pool"}},
                headers=a_hdr,
            ).status_code
            == 200
        )
        got_b = member.get(
            f"{base}/item", params={"namespace": NS, "key": "k-shared"}, headers=b_hdr
        ).json()
        assert got_b["found"] is True and got_b["legacyFallback"] is True

        # 用户 A 删除共享键。
        assert (
            admin.delete(
                f"{base}/item", params={"namespace": NS, "key": "k-shared"}, headers=a_hdr
            ).json()["deleted"]
            is True
        )

        # 缺陷复现点 1：修复前 B 的 get 仍 found=true / legacyFallback=true（旧副本借回落复活）。
        got_b = member.get(
            f"{base}/item", params={"namespace": NS, "key": "k-shared"}, headers=b_hdr
        ).json()
        assert got_b["found"] is False and got_b["legacyFallback"] is False, got_b
        got_a = admin.get(
            f"{base}/item", params={"namespace": NS, "key": "k-shared"}, headers=a_hdr
        ).json()
        assert got_a["found"] is False and got_a["legacyFallback"] is False

        # 缺陷复现点 2：list 对两个用户都不再含已删除键；池级标记确实落在共享池。
        for client, hdr in ((admin, a_hdr), (member, b_hdr)):
            keys = client.get(f"{base}/keys", params={"namespace": NS}, headers=hdr).json()["keys"]
            assert keys == ["k-pool"], keys
        assert (
            rt.core.data_store.get(tenant_id, SHARED_OWNER_PLUGIN_ID, NS, "k-shared") == TOMBSTONE
        )
        # B 的旧副本仍在盘上（不物理清除他人数据），但对共享视图不可见。
        assert rt.core.data_store.get(tenant_id, PLUGIN_ID, b_ns, "k-shared") == {"v": "copy-b"}

        # 缺陷复现点 3：B 无从按迁移提示 re-put 已删值；显式 put 是合法的重新写入，覆盖标记。
        assert (
            member.put(
                f"{base}/item",
                json={"namespace": NS, "key": "k-shared", "value": {"v": "reborn-by-explicit-put"}},
                headers=b_hdr,
            ).status_code
            == 200
        )
        for client, hdr in ((admin, a_hdr), (member, b_hdr)):
            got = client.get(
                f"{base}/item", params={"namespace": NS, "key": "k-shared"}, headers=hdr
            ).json()
            assert got["found"] is True and got["legacyFallback"] is False
            assert got["value"] == {"v": "reborn-by-explicit-put"}


def test_whtest_991_delete_without_own_copies_still_stops_other_users_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """执行删除的用户自己没有任何副本（池也无条目）时，删除仍须对全租户权威。"""
    app = _setup(tmp_path, monkeypatch)
    base = f"/api/v1/plugins/{PLUGIN_ID}/bridge/store"
    with TestClient(app) as admin, TestClient(app) as member:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime
        _install_plugin(admin, rt)
        _invite_member(admin)
        _login(member, "member991@example.com", "UserPass@12345")
        b_uid = str(member.get("/api/v1/auth/me").json()["userId"])
        tenant_id = str(admin.get("/api/v1/auth/me").json()["tenantId"])
        a_hdr, b_hdr = _bridge_headers(admin), _bridge_headers(member)
        _seed_user_copy(rt, tenant_id, b_uid, "k-only-b", {"v": "copy-b"})

        # A 无副本、池无条目：deleted=False，但池级标记仍须写入。
        assert (
            admin.delete(
                f"{base}/item", params={"namespace": NS, "key": "k-only-b"}, headers=a_hdr
            ).json()["deleted"]
            is False
        )
        got_b = member.get(
            f"{base}/item", params={"namespace": NS, "key": "k-only-b"}, headers=b_hdr
        ).json()
        assert got_b["found"] is False and got_b["legacyFallback"] is False, got_b
        assert member.get(f"{base}/keys", params={"namespace": NS}, headers=b_hdr).json()["keys"] == []


def test_whtest_992_migration_window_per_user_views_converge_after_reput(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约披露的过渡期语义：re-put 前按用户各自回落，re-put 后全租户收敛到共享池。"""
    app = _setup(tmp_path, monkeypatch)
    base = f"/api/v1/plugins/{PLUGIN_ID}/bridge/store"
    with TestClient(app) as admin, TestClient(app) as member:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime
        _install_plugin(admin, rt)
        _invite_member(admin)
        _login(member, "member991@example.com", "UserPass@12345")
        a_uid = str(admin.get("/api/v1/auth/me").json()["userId"])
        b_uid = str(member.get("/api/v1/auth/me").json()["userId"])
        tenant_id = str(admin.get("/api/v1/auth/me").json()["tenantId"])
        a_hdr, b_hdr = _bridge_headers(admin), _bridge_headers(member)

        _seed_user_copy(rt, tenant_id, a_uid, "k-shared", {"v": "copy-a"})
        b_ns = _seed_user_copy(rt, tenant_id, b_uid, "k-shared", {"v": "copy-b"})
        _seed_user_copy(rt, tenant_id, a_uid, "k-a-only", {"v": "a-only"})
        rt.core.data_store.put(tenant_id, PLUGIN_ID, NS, "k-raw", {"v": "raw"})

        # 迁移窗口内（披露语义）：同一键按用户返回各自的升级前副本，均带 legacyFallback。
        got_a = admin.get(
            f"{base}/item", params={"namespace": NS, "key": "k-shared"}, headers=a_hdr
        ).json()
        got_b = member.get(
            f"{base}/item", params={"namespace": NS, "key": "k-shared"}, headers=b_hdr
        ).json()
        assert got_a["value"] == {"v": "copy-a"} and got_a["legacyFallback"] is True
        assert got_b["value"] == {"v": "copy-b"} and got_b["legacyFallback"] is True
        # list 键集也因人而异（A 多一个仅自己持有的旧键）；原始位置键对两人一致。
        keys_a = admin.get(f"{base}/keys", params={"namespace": NS}, headers=a_hdr).json()["keys"]
        keys_b = member.get(f"{base}/keys", params={"namespace": NS}, headers=b_hdr).json()["keys"]
        assert keys_a == ["k-a-only", "k-raw", "k-shared"]
        assert keys_b == ["k-raw", "k-shared"]

        # 推荐迁移路径：A 读到 legacyFallback 后 re-put 一次 → 共享池对全租户立即生效。
        assert (
            admin.put(
                f"{base}/item",
                json={"namespace": NS, "key": "k-shared", "value": {"v": "migrated"}},
                headers=a_hdr,
            ).status_code
            == 200
        )
        for client, hdr in ((admin, a_hdr), (member, b_hdr)):
            got = client.get(
                f"{base}/item", params={"namespace": NS, "key": "k-shared"}, headers=hdr
            ).json()
            assert got["value"] == {"v": "migrated"} and got["legacyFallback"] is False
        # B 的旧副本被遮蔽但仍在盘上（披露语义：不物理删除他人数据）。
        assert rt.core.data_store.get(tenant_id, PLUGIN_ID, b_ns, "k-shared") == {"v": "copy-b"}
