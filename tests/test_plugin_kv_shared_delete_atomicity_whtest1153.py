"""WHTEST-1153 回归：共享 KV 删除的池级删除标记必须先落，写失败不得留下半删状态。

根因：共享分支 delete 先删池条目与执行者自己的升级前副本，再写池级删除标记
（WHTEST-991）。标记写入抛错（PG 瞬断 → 503）时，执行者的副本已经删了、标记却没落——
接口报失败，但其他用户的旧副本在窗口内仍可借只读回落读到已删除的值。
修复：标记先落（它是全租户删除权威的唯一点，同一次写入原地覆盖池条目），再清执行者
自己的副本；标记写失败时尚未改动任何数据，直接报错、重试幂等。

标记无条件写入（deleted=False 也写）是 WHTEST-991 的既定契约——他人的 per-user 旧副本
无法枚举，不写标记就挡不住复活——由 tests/test_plugin_kv_shared_migration_whtest991.py
固化，不在本缺陷的修改范围内。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_server.plugin_bridge_routes import _scope_user_kv_namespace
from wharttest_services.plugin_kv_sharing import SHARED_OWNER_PLUGIN_ID

TOMBSTONE = {"__wharttest_kv_deleted__": True}
PLUGIN_ID = "custom.delete-1153"
NS = "shared:del"
PG_BLIP = ServiceError("persistence_unavailable", "模拟 PG 瞬断", http_status=503)


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


_MANIFEST = f"""manifestVersion: 1
id: {PLUGIN_ID}
name: Delete 1153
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
      label: Delete 1153
      contract: page.route@1
      path: /del-1153
"""


def _install_plugin(admin: TestClient, rt: Any) -> None:
    assert admin.portal is not None
    draft = admin.portal.call(
        lambda: rt.plugin_studio.write_draft_files_async(
            draft_id=None,
            files={
                "wharttest.plugin.yaml": _MANIFEST,
                "ui/index.html": "<html><body>del</body></html>",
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
            "name": "KV Member 1153",
            "code": "kv_member_1153",
            "dataScope": "本项目",
            "permissions": ["project.view"],
            "assignable": True,
        },
    ).json()["id"]
    assert (
        admin.post(
            "/api/v1/users/invite",
            json={
                "email": "member1153@example.com",
                "displayName": "Member 1153",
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
    return wharttest_server.create_app(database_url=":memory:", require_auth=True)


class _World:
    """两名用户 + 已声明共享的插件；fault 开关控制「PG 瞬断」是否生效。"""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        app = _setup(tmp_path, monkeypatch)
        self.base = f"/api/v1/plugins/{PLUGIN_ID}/bridge/store"
        self.admin = TestClient(app)
        self.member = TestClient(app)
        self.admin.__enter__()
        self.member.__enter__()
        _login(self.admin, "admin@admin.com", "123456")
        self.rt = app.state.runtime
        _install_plugin(self.admin, self.rt)
        _invite_member(self.admin)
        _login(self.member, "member1153@example.com", "UserPass@12345")
        me_admin = self.admin.get("/api/v1/auth/me").json()
        me_member = self.member.get("/api/v1/auth/me").json()
        self.a_uid, self.b_uid = str(me_admin["userId"]), str(me_member["userId"])
        self.tenant_id = str(me_admin["tenantId"])
        self.a_hdr, self.b_hdr = _bridge_headers(self.admin), _bridge_headers(self.member)
        self.fault: dict[str, bool] = {"marker": False, "purge": False}
        store = self.rt.core.data_store
        real_put_async, real_delete_async = store.put_async, store.delete_async

        async def flaky_put_async(tenant_id, plugin_id, namespace, key, value):
            if self.fault["marker"] and plugin_id == SHARED_OWNER_PLUGIN_ID and value == TOMBSTONE:
                raise PG_BLIP
            return await real_put_async(tenant_id, plugin_id, namespace, key, value)

        async def flaky_delete_async(tenant_id, plugin_id, namespace, key):
            if self.fault["purge"] and plugin_id == PLUGIN_ID:
                raise PG_BLIP
            return await real_delete_async(tenant_id, plugin_id, namespace, key)

        monkeypatch.setattr(store, "put_async", flaky_put_async)
        monkeypatch.setattr(store, "delete_async", flaky_delete_async)

    def close(self) -> None:
        self.admin.__exit__(None, None, None)
        self.member.__exit__(None, None, None)

    def delete(self, key: str) -> Any:
        return self.admin.delete(
            f"{self.base}/item", params={"namespace": NS, "key": key}, headers=self.a_hdr
        )

    def get(self, client: TestClient, headers: dict[str, str], key: str) -> dict[str, Any]:
        return client.get(f"{self.base}/item", params={"namespace": NS, "key": key}, headers=headers).json()

    def pool(self, key: str) -> dict[str, Any] | None:
        return self.rt.core.data_store.get(self.tenant_id, SHARED_OWNER_PLUGIN_ID, NS, key)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    w = _World(tmp_path, monkeypatch)
    try:
        yield w
    finally:
        w.close()


def test_whtest_1153_marker_write_failure_leaves_no_half_deleted_state(world: _World) -> None:
    """原缺陷复现：标记写失败（503）时，池条目与执行者自己的旧副本都必须原样保留。"""
    # 池里有活条目，A / B 另各持同名键的升级前副本；另有一个只有旧副本、池无条目的键。
    assert (
        world.admin.put(
            f"{world.base}/item",
            json={"namespace": NS, "key": "k-live", "value": {"v": "pool"}},
            headers=world.a_hdr,
        ).status_code
        == 200
    )
    a_live_ns = _seed_user_copy(world.rt, world.tenant_id, world.a_uid, "k-live", {"v": "copy-a"})
    b_live_ns = _seed_user_copy(world.rt, world.tenant_id, world.b_uid, "k-live", {"v": "copy-b"})
    a_only_ns = _seed_user_copy(world.rt, world.tenant_id, world.a_uid, "k-legacy", {"v": "a-only"})
    _seed_user_copy(world.rt, world.tenant_id, world.b_uid, "k-legacy", {"v": "copy-b"})
    store = world.rt.core.data_store

    world.fault["marker"] = True
    for key in ("k-live", "k-legacy"):
        resp = world.delete(key)
        assert resp.status_code == 503, resp.text
        assert resp.json()["code"] == "persistence_unavailable"

    # 修复前：池条目已被删、A 的副本已被清、标记没落——B 的回落照旧读出旧值（复活窗口）。
    assert world.pool("k-live") == {"v": "pool"}
    assert store.get(world.tenant_id, PLUGIN_ID, a_live_ns, "k-live") == {"v": "copy-a"}
    assert store.get(world.tenant_id, PLUGIN_ID, a_only_ns, "k-legacy") == {"v": "a-only"}
    for client, hdr in ((world.admin, world.a_hdr), (world.member, world.b_hdr)):
        got = world.get(client, hdr, "k-live")
        assert got["found"] is True and got["value"] == {"v": "pool"}
        got = world.get(client, hdr, "k-legacy")
        assert got["found"] is True and got["legacyFallback"] is True
    # A / B 的旧副本视图按用户各自（WHTEST-992 过渡期语义），删除失败不改变任何视图。
    assert world.get(world.admin, world.a_hdr, "k-legacy")["value"] == {"v": "a-only"}
    assert world.get(world.member, world.b_hdr, "k-legacy")["value"] == {"v": "copy-b"}

    # PG 恢复后重试：幂等完成删除，全租户回落链停在标记处。
    world.fault["marker"] = False
    assert world.delete("k-live").json()["deleted"] is True
    assert world.delete("k-legacy").json()["deleted"] is True
    for key in ("k-live", "k-legacy"):
        assert world.pool(key) == TOMBSTONE
        for client, hdr in ((world.admin, world.a_hdr), (world.member, world.b_hdr)):
            got = world.get(client, hdr, key)
            assert got["found"] is False and got["legacyFallback"] is False, got
    assert store.get(world.tenant_id, PLUGIN_ID, a_live_ns, "k-live") is None
    assert store.get(world.tenant_id, PLUGIN_ID, a_only_ns, "k-legacy") is None
    # 他人副本不物理删除，只被标记遮蔽（披露语义不变）。
    assert store.get(world.tenant_id, PLUGIN_ID, b_live_ns, "k-live") == {"v": "copy-b"}


def test_whtest_1153_purge_failure_after_marker_keeps_delete_authoritative(world: _World) -> None:
    """执行者自己的副本清理失败时标记已在池里：删除对全租户已经生效，报错重试即可收敛。"""
    a_ns = _seed_user_copy(world.rt, world.tenant_id, world.a_uid, "k", {"v": "copy-a"})
    b_ns = _seed_user_copy(world.rt, world.tenant_id, world.b_uid, "k", {"v": "copy-b"})
    store = world.rt.core.data_store

    world.fault["purge"] = True
    resp = world.delete("k")
    assert resp.status_code == 503, resp.text
    # 修复前：先清副本再写标记 → 清理失败即无标记，A / B 仍读到旧值。
    assert world.pool("k") == TOMBSTONE
    for client, hdr in ((world.admin, world.a_hdr), (world.member, world.b_hdr)):
        got = world.get(client, hdr, "k")
        assert got["found"] is False and got["legacyFallback"] is False, got
    # 清理失败的副本仍在盘上，但被标记遮蔽。
    assert store.get(world.tenant_id, PLUGIN_ID, a_ns, "k") == {"v": "copy-a"}

    world.fault["purge"] = False
    assert world.delete("k").json()["deleted"] is True
    assert store.get(world.tenant_id, PLUGIN_ID, a_ns, "k") is None
    assert world.pool("k") == TOMBSTONE
    assert store.get(world.tenant_id, PLUGIN_ID, b_ns, "k") == {"v": "copy-b"}


def test_whtest_1153_deleted_flag_reports_only_live_removals(world: _World) -> None:
    """标记改写而不是「删行再写行」后，deleted 与私有分支同口径：只换掉已有标记不算删除生效。"""
    assert (
        world.admin.put(
            f"{world.base}/item",
            json={"namespace": NS, "key": "k", "value": {"v": "pool"}},
            headers=world.a_hdr,
        ).status_code
        == 200
    )
    assert world.delete("k").json()["deleted"] is True

    # 重复删除：池里只剩标记，没有活条目被移除。
    resp = world.delete("k")
    assert resp.status_code == 200 and resp.json()["deleted"] is False
    assert world.pool("k") == TOMBSTONE
    for client, hdr in ((world.admin, world.a_hdr), (world.member, world.b_hdr)):
        assert world.get(client, hdr, "k")["found"] is False

    # 只删掉执行者自己的旧副本时仍如实报 True。
    _seed_user_copy(world.rt, world.tenant_id, world.a_uid, "k-own", {"v": "copy-a"})
    assert world.delete("k-own").json()["deleted"] is True
    assert world.pool("k-own") == TOMBSTONE
