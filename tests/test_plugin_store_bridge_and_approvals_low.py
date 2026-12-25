"""Regression tests for plugin nav store backoff, bridge KV batching/namespaces, and approvals.

Covers:
- WHTEST-620: `PgPluginNavPlacementStore` re-checks `retry_after` inside `self._lock` under the
  fixed `_lock -> _cache_lock` lock hierarchy so queued concurrent callers fail fast (503) without
  storming PostgreSQL when an outage begins.
- WHTEST-617: `PgPluginDataStore.list_items` / `InMemoryDataStore.list_items` fetch `(key, value)`
  in a single batch query, eliminating per-key N+1 round-trips in `plugin_store_list_keys`.
- WHTEST-612: `CoreApprovalService._prune_items` never evicts `state == 'pending'` approvals even
  when more than `MAX_APPROVAL_ITEMS` (1000) pending requests accumulate, logging a warning instead.
- WHTEST-581: `_scope_user_kv_namespace` reversibly encodes `:`, `_`, `%`, and `~` under `u2:` so
  `'a:b'` and `'a_b'` never collide, while read/list/delete preserve fallback and tombstone
  semantics for legacy `u:<uid>:<ns.replace(':', '_')>` namespaces.
"""

from __future__ import annotations

import ast
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import wharttest_server
import wharttest_services.plugin_nav_store as nav_mod
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_server.plugin_bridge_routes import (
    _legacy_user_kv_namespace,
    _scope_user_kv_namespace,
)
from wharttest_services.governance import CoreApprovalService, InMemoryDataStore
from wharttest_services.persistence import DatabasePersistenceManager
from wharttest_services.pg_driver import PostgresWireConnection
from wharttest_services.plugin_kv_store import PgPluginDataStore
from wharttest_services.plugin_nav_store import PgPluginNavPlacementStore


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


_KV_BRIDGE_MANIFEST = """manifestVersion: 1
id: custom.kv-bridge-suite
name: KV Bridge Suite
version: 0.1.0
kind: module
tier: T2
distribution: source
capabilities:
  - data:store:custom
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
      id: custom.kv-bridge-suite.page
      label: KV Bridge Suite
      contract: page.route@1
      path: /kv-bridge-suite
"""


def test_whtest_620_nav_store_rechecks_backoff_inside_io_lock_and_preserves_lock_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Queued concurrent `list_for_tenant` and `upsert` callers waiting on `_lock` must immediately
    raise `plugin_nav_store_unavailable` once the first caller records `retry_after`, without making
    extra PostgreSQL connection attempts; lock order stays strictly `_lock -> _cache_lock`.
    """
    # 1. Static AST verification: `_cache_lock` blocks never nest `_lock` inside them.
    nav_src = Path(nav_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(nav_src)

    def _is_attr_lock(expr: ast.AST, attr_name: str) -> bool:
        return (
            isinstance(expr, ast.Attribute)
            and isinstance(expr.value, ast.Name)
            and expr.value.id == "self"
            and expr.attr == attr_name
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.With) and any(
            _is_attr_lock(item.context_expr, "_cache_lock") for item in node.items
        ):
            for inner in ast.walk(node):
                if inner is node:
                    continue
                if isinstance(inner, ast.With) and any(
                    _is_attr_lock(item.context_expr, "_lock") for item in inner.items
                ):
                    pytest.fail("Reverse lock nesting `_cache_lock -> _lock` detected")

    # 2. Concurrent read storm: 8 threads enter while retry_after == 0; only the leader may attempt PG IO.
    connect_calls = 0
    follower_prechecks = 0
    counter_lock = threading.Lock()
    first_entered = threading.Event()
    followers_past_precheck = threading.Event()
    allow_fail = threading.Event()
    real_monotonic = nav_mod.time.monotonic

    def _tracked_monotonic() -> float:
        nonlocal follower_prechecks
        if first_entered.is_set() and not allow_fail.is_set():
            with counter_lock:
                follower_prechecks += 1
                if follower_prechecks >= 7:
                    followers_past_precheck.set()
        return real_monotonic()

    def _failing_conn_factory(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls == 1:
            first_entered.set()
            assert followers_past_precheck.wait(timeout=3.0)
            assert allow_fail.wait(timeout=3.0)
        raise OSError("connection refused")

    monkeypatch.setattr(nav_mod.time, "monotonic", _tracked_monotonic)
    monkeypatch.setattr(nav_mod, "PostgresWireConnection", _failing_conn_factory)

    read_store = PgPluginNavPlacementStore()
    read_store._dsn = "postgresql://127.0.0.1:5432/unreachable_nav"

    def _call_read(idx: int) -> str:
        if idx > 0:
            assert first_entered.wait(timeout=3.0)
        try:
            read_store.list_for_tenant(f"t-{idx}")
            return "unexpected_ok"
        except ServiceError as exc:
            assert exc.http_status == 503
            return exc.code

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_call_read, i) for i in range(8)]
        assert followers_past_precheck.wait(timeout=3.0)
        allow_fail.set()
        results = [f.result(timeout=5.0) for f in futures]

    assert results == ["plugin_nav_store_unavailable"] * 8
    # Leader fails in `_connection()` (1 attempt); 7 queued followers make 0 attempts (not 8).
    assert connect_calls == 1

    # 3. Concurrent write (`upsert`) storm with query-phase disconnect (`retry=True` -> 2 leader attempts, 0 follower attempts).
    connect_calls = 0
    follower_prechecks = 0
    first_entered.clear()
    followers_past_precheck.clear()
    allow_fail.clear()

    class _QueryFailingConn:
        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            _ = params
            if sql.startswith("SET statement_timeout"):
                return []
            if connect_calls == 1:
                first_entered.set()
                assert followers_past_precheck.wait(timeout=3.0)
                assert allow_fail.wait(timeout=3.0)
            raise ConnectionError("server closed connection unexpectedly")

        def close(self) -> None:
            pass

    def _query_failing_factory(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal connect_calls
        connect_calls += 1
        return _QueryFailingConn()

    monkeypatch.setattr(nav_mod, "PostgresWireConnection", _query_failing_factory)

    write_store = PgPluginNavPlacementStore()
    write_store._dsn = "postgresql://127.0.0.1:5432/unreachable_nav"

    def _call_write(idx: int) -> str:
        if idx > 0:
            assert first_entered.wait(timeout=3.0)
        try:
            write_store.upsert("t-1", f"com.acme.p{idx}", {"scope": "platform", "mode": "standalone"})
            return "unexpected_ok"
        except ServiceError as exc:
            assert exc.http_status == 503
            return exc.code

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_call_write, i) for i in range(8)]
        assert followers_past_precheck.wait(timeout=3.0)
        allow_fail.set()
        write_results = [f.result(timeout=5.0) for f in futures]

    assert write_results == ["plugin_nav_store_unavailable"] * 8
    # Leader attempts query + 1 retry == 2 connections; 7 queued followers make 0 connections (not 16).
    assert connect_calls == 2

    # Subsequent read also fails fast from backoff without touching PG.
    with pytest.raises(ServiceError) as read_exc:
        write_store.list_for_tenant("t-1")
    assert read_exc.value.code == "plugin_nav_store_unavailable"
    assert connect_calls == 2

    # Rebinding persistence resets backoff cleanly under `_lock -> _cache_lock`.
    class _MemMgr:
        dsn = None
        memory_only = True

    write_store.bind_persistence(_MemMgr())
    assert write_store.memory_only is True
    assert write_store.list_for_tenant("t-1") == {}


@pytest.mark.asyncio
async def test_whtest_617_kv_list_items_eliminates_n_plus_1_queries_on_memory_and_postgres(
    postgres_test_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`list_items` / `list_items_async` batch-fetches `(key, value)` pairs in 1 SELECT query,
    and `GET /api/v1/plugins/{id}/bridge/store/keys` never issues per-key `get` queries even with
    100+ keys and tombstones.
    """
    # 1. Unit parity check on `InMemoryDataStore` & memory-mode `PgPluginDataStore`
    in_mem = InMemoryDataStore()
    in_mem.put("t-1", "plug.a", "ns", "b", {"n": 2})
    in_mem.put("t-1", "plug.a", "ns", "123", {"n": 1})
    assert list((await in_mem.list_items_async("t-1", "plug.a", "ns")).items()) == [
        ("123", {"n": 1}),
        ("b", {"n": 2}),
    ]

    mem_kv = PgPluginDataStore()
    mem_kv.put("t-1", "plug.a", "ns", "z", {"ok": True})
    mem_kv.put("t-1", "plug.a", "ns", "007", {"ok": False})
    assert list((await mem_kv.list_items_async("t-1", "plug.a", "ns")).items()) == [
        ("007", {"ok": False}),
        ("z", {"ok": True}),
    ]

    # 2. Direct PostgreSQL query-count check on `PgPluginDataStore.list_items`
    monkeypatch.delenv("WHARTTEST_MEMORY_ONLY", raising=False)
    mgr = DatabasePersistenceManager(database_url=postgres_test_dsn)
    pg_kv = PgPluginDataStore()
    pg_kv.bind_persistence(mgr)
    orig_execute = PostgresWireConnection.execute
    try:
        for i in range(60):
            pg_kv.put("t-1", "plug.pg", "prefs", f"{i:03d}", {"idx": i})

        executed_sql: list[str] = []

        def _spy_execute(
            self_conn: PostgresWireConnection,
            sql: str,
            params: tuple[Any, ...] | list[Any] = (),
        ) -> list[dict[str, Any]]:
            if "plugin_kv_store" in sql:
                executed_sql.append(sql)
            return orig_execute(self_conn, sql, params)

        monkeypatch.setattr(PostgresWireConnection, "execute", _spy_execute)
        batch = await pg_kv.list_items_async("t-1", "plug.pg", "prefs")
        assert len(batch) == 60
        assert batch["000"] == {"idx": 0}
        assert batch["059"] == {"idx": 59}
        assert len(executed_sql) == 1
    finally:
        monkeypatch.setattr(PostgresWireConnection, "execute", orig_execute)
        pg_kv.close()

    # 3. Full HTTP bridge test backed by PostgreSQL: 120 keys + legacy shared keys + tombstones = 2 SELECTs
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=postgres_test_dsn, require_auth=True)

    # 两个 TestClient 共用一个 app 会各跑一遍 lifespan（两个事件循环）：model_catalog 后台任务
    # 建在第一个循环上，teardown 却在第二个循环里 gather 它，必抛跨循环 RuntimeError。
    # 本用例 admin 与 member 先后使用（member 登录后不再用 admin），单 client 顺序登录即可，
    # 双身份的权限语义不变，也不靠关 MODEL_CATALOG_URL 掩盖并发问题。
    with TestClient(app) as client:
        _login(client, "admin@admin.com", "123456")
        rt = app.state.runtime
        assert client.portal is not None

        draft = client.portal.call(
            lambda: rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={
                    "wharttest.plugin.yaml": _KV_BRIDGE_MANIFEST,
                    "ui/index.html": "<html><body>kv</body></html>",
                },
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        inst = client.post(
            f"/api/v1/plugin-studio/drafts/{draft['draftId']}/install",
            json={"enable": True},
        )
        assert inst.status_code == 200, inst.text

        # Seed shared keys in `prefs`, then create a non-admin member who writes 120 keys & deletes 1 shared key
        client.portal.call(
            lambda: rt.core.data_store.put_async(
                "t-1", "custom.kv-bridge-suite", "prefs", "shared_keep", {"v": 1}
            )
        )
        client.portal.call(
            lambda: rt.core.data_store.put_async(
                "t-1", "custom.kv-bridge-suite", "prefs", "shared_gone", {"v": 2}
            )
        )

        role_id = client.post(
            "/api/v1/roles",
            json={
                "name": "KV Member",
                "code": "kv_member_617",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        ).json()["id"]
        client.post(
            "/api/v1/users/invite",
            json={
                "email": "member617@example.com",
                "displayName": "Member 617",
                "role": role_id,
                "initialPassword": "UserPass@12345",
            },
        )
        _login(client, "member617@example.com", "UserPass@12345")
        m_comp = client.get("/api/ui/composition").json()
        m_slot = next(
            s for s in m_comp["slots"]["page.route"] if s["id"] == "custom.kv-bridge-suite.page"
        )
        m_hdr = {"X-Wharttest-T2-Bridge": m_slot["data"]["client"]["bridgeToken"]}

        for idx in range(120):
            put_resp = client.put(
                "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
                json={"namespace": "prefs", "key": f"k-{idx:03d}", "value": {"i": idx}},
                headers=m_hdr,
            )
            assert put_resp.status_code == 200, put_resp.text

        # Non-admin deleting `shared_gone` writes a tombstone into scoped_ns
        del_resp = client.delete(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
            params={"namespace": "prefs", "key": "shared_gone"},
            headers=m_hdr,
        )
        assert del_resp.status_code == 200 and del_resp.json()["deleted"] is True

        kv_queries: list[str] = []
        orig_exec = PostgresWireConnection.execute

        def _count_kv_sql(
            self_conn: PostgresWireConnection,
            sql: str,
            params: tuple[Any, ...] | list[Any] = (),
        ) -> list[dict[str, Any]]:
            if "plugin_kv_store" in sql:
                kv_queries.append(sql)
            return orig_exec(self_conn, sql, params)

        monkeypatch.setattr(PostgresWireConnection, "execute", _count_kv_sql)
        list_resp = client.get(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/keys",
            params={"namespace": "prefs"},
            headers=m_hdr,
        )
        assert list_resp.status_code == 200, list_resp.text
        keys = list_resp.json()["keys"]
        assert len(keys) == 121  # 120 user keys + `shared_keep` (with `shared_gone` filtered out)
        assert "shared_keep" in keys
        assert "shared_gone" not in keys
        # Strictly 2 SQL queries (1 batch `list_items` on scoped_ns + 1 `list_keys` on shared `prefs`), never 121+!
        assert len(kv_queries) == 2, f"Expected 2 batch KV queries, got {len(kv_queries)}: {kv_queries}"


def test_whtest_612_approval_capacity_pruning_never_evicts_pending_requests(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Creating >1000 pending approval requests must retain every pending item and log a warning;
    once items reach terminal states (`approved`/`rejected`/`expired`), terminal items are pruned
    first while all remaining `pending` items stay intact.
    """
    svc = CoreApprovalService()
    created_ids: list[str] = []

    with caplog.at_level(logging.WARNING, logger="wharttest.governance"):
        for idx in range(1005):
            item = svc.create_request(
                tenant_id="t-1",
                approval_type="tool.exec",
                subject=f"bash.run #{idx}",
                requester="u-admin",
            )
            created_ids.append(item.id)

    # Earliest and latest pending requests must all survive capacity pruning
    assert len(created_ids) == 1005
    first_item = svc.get(created_ids[0])
    assert first_item.state == "pending"
    assert svc.get(created_ids[4]).state == "pending"
    assert svc.get(created_ids[-1]).state == "pending"
    assert len(svc.list_requests("t-1")) == 1005
    assert any("pending" in rec.message for rec in caplog.records)

    # Transition 10 items to terminal states (5 approved, 5 expired); next create_request prunes terminal ones
    for aid in created_ids[:5]:
        svc.decide(aid, decision="approved", actor="u-admin", reason="ok")
    for aid in created_ids[5:10]:
        assert svc.expire_request(aid) is True

    extra = svc.create_request(
        tenant_id="t-1",
        approval_type="tool.exec",
        subject="bash.run #1005",
        requester="u-admin",
    )
    # Total items capped back at 1000: oldest 6 terminal items evicted, 4 newest terminal + all 996 pending preserved
    all_items = svc.list_requests("t-1")
    assert len(all_items) == CoreApprovalService.MAX_APPROVAL_ITEMS
    pending_items = [it for it in all_items if it.state == "pending"]
    assert len(pending_items) == 996
    assert svc.get(extra.id).state == "pending"
    for aid in created_ids[10:]:
        assert svc.get(aid).state == "pending"
    for aid in created_ids[:6]:
        with pytest.raises(ServiceError) as exc_info:
            svc.get(aid)
        assert exc_info.value.code == "approval_not_found"


def test_whtest_581_kv_namespace_colon_underscore_isolation_and_legacy_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`'a:b'` and `'a_b'` (plus `'a%3Ab'`, `'a%5Fb'`, `'a~b'`, and `user_id` variants) map to
    distinct `<= 64`-char physical namespaces without mutual overwrite or cross-read, while
    preserving read/list/delete + tombstone compatibility with legacy `u:<uid>:a_b` entries.
    """
    # 1. Unit-level collision-freedom & 64-char length bound
    distinct_inputs = ["a:b", "a_b", "a%3Ab", "a%5Fb", "a~b", "a%7Eb", "a:b:c", "a_b_c"]
    scoped_outputs = {_scope_user_kv_namespace("u-1", ns)[1] for ns in distinct_inputs}
    assert len(scoped_outputs) == len(distinct_inputs)
    for out in scoped_outputs:
        assert len(out) <= 64

    assert _scope_user_kv_namespace("u:1", "cfg")[1] != _scope_user_kv_namespace("u_1", "cfg")[1]

    long_colon = ("ab:cd_" * 12)[:64]
    long_under = ("ab_cd_" * 12)[:64]
    _, scoped_long_colon = _scope_user_kv_namespace("u-1", long_colon)
    _, scoped_long_under = _scope_user_kv_namespace("u-1", long_under)
    assert scoped_long_colon != scoped_long_under
    assert len(scoped_long_colon) == 64
    assert len(scoped_long_under) == 64

    # Plain namespace without special delimiters keeps `u:<uid>:<ns>` unchanged
    assert _scope_user_kv_namespace("u-admin", "prefs") == (
        "prefs",
        _legacy_user_kv_namespace("u-admin", "prefs"),
    )

    # 2. Full HTTP bridge isolation (`a:b` vs `a_b`) + legacy `u:<uid>:...` fallback & tombstones
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as admin, TestClient(app) as member:
        _login(admin, "admin@admin.com", "123456")
        rt = app.state.runtime
        assert admin.portal is not None

        draft = admin.portal.call(
            lambda: rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={
                    "wharttest.plugin.yaml": _KV_BRIDGE_MANIFEST,
                    "ui/index.html": "<html><body>581</body></html>",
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
                "name": "KV Member 581",
                "code": "kv_member_581",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        ).json()["id"]
        invited = admin.post(
            "/api/v1/users/invite",
            json={
                "email": "member581@example.com",
                "displayName": "Member 581",
                "role": role_id,
                "initialPassword": "UserPass@12345",
            },
        ).json()
        member_uid = invited["id"]

        _login(member, "member581@example.com", "UserPass@12345")
        m_comp = member.get("/api/ui/composition").json()
        m_slot = next(
            s for s in m_comp["slots"]["page.route"] if s["id"] == "custom.kv-bridge-suite.page"
        )
        m_hdr = {"X-Wharttest-T2-Bridge": m_slot["data"]["client"]["bridgeToken"]}

        # (a) Writing to `a_b` first does NOT leak into `a:b`, and writing to `a:b` does NOT overwrite `a_b`
        assert (
            member.put(
                "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
                json={"namespace": "a_b", "key": "same_key", "value": {"ns": "underscore"}},
                headers=m_hdr,
            ).status_code
            == 200
        )
        assert (
            member.put(
                "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
                json={"namespace": "a_b", "key": "only_under", "value": {"v": 1}},
                headers=m_hdr,
            ).status_code
            == 200
        )
        # Before `a:b` has any writes, reading/listing `a:b` must NOT cross-read `a_b`'s post-upgrade writes
        assert (
            member.get(
                "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
                params={"namespace": "a:b", "key": "same_key"},
                headers=m_hdr,
            ).json()["found"]
            is False
        )
        assert (
            member.get(
                "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/keys",
                params={"namespace": "a:b"},
                headers=m_hdr,
            ).json()["keys"]
            == []
        )

        assert (
            member.put(
                "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
                json={"namespace": "a:b", "key": "same_key", "value": {"ns": "colon"}},
                headers=m_hdr,
            ).status_code
            == 200
        )
        assert member.get(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
            params={"namespace": "a:b", "key": "same_key"},
            headers=m_hdr,
        ).json()["value"] == {"ns": "colon"}
        assert member.get(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
            params={"namespace": "a_b", "key": "same_key"},
            headers=m_hdr,
        ).json()["value"] == {"ns": "underscore"}
        assert member.get(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/keys",
            params={"namespace": "a:b"},
            headers=m_hdr,
        ).json()["keys"] == ["same_key"]
        assert member.get(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/keys",
            params={"namespace": "a_b"},
            headers=m_hdr,
        ).json()["keys"] == ["only_under", "same_key"]

        # Deleting from `a:b` leaves `a_b` untouched
        del_colon = member.delete(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
            params={"namespace": "a:b", "key": "same_key"},
            headers=m_hdr,
        )
        assert del_colon.status_code == 200 and del_colon.json()["deleted"] is True
        assert member.get(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
            params={"namespace": "a_b", "key": "same_key"},
            headers=m_hdr,
        ).json()["value"] == {"ns": "underscore"}

        # (b) Pre-upgrade legacy `u:<uid>:legacy_ns` fallback for get / list / delete
        legacy_phys = _legacy_user_kv_namespace(member_uid, "legacy:ns")
        assert legacy_phys == f"u:{member_uid}:legacy_ns"
        rt.core.data_store.put(
            "t-1",
            "custom.kv-bridge-suite",
            legacy_phys,
            "old_pref",
            {"migrated": False},
        )
        get_leg = member.get(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
            params={"namespace": "legacy:ns", "key": "old_pref"},
            headers=m_hdr,
        ).json()
        assert get_leg["found"] is True and get_leg["value"] == {"migrated": False}
        assert member.get(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/keys",
            params={"namespace": "legacy:ns"},
            headers=m_hdr,
        ).json()["keys"] == ["old_pref"]

        del_leg = member.delete(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
            params={"namespace": "legacy:ns", "key": "old_pref"},
            headers=m_hdr,
        ).json()
        assert del_leg["deleted"] is True
        assert (
            member.get(
                "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
                params={"namespace": "legacy:ns", "key": "old_pref"},
                headers=m_hdr,
            ).json()["found"]
            is False
        )
        assert (
            member.delete(
                "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
                params={"namespace": "legacy:ns", "key": "old_pref"},
                headers=m_hdr,
            ).json()["deleted"]
            is False
        )

        # (c) Pre-upgrade tombstone in legacy `u:<uid>:tomb_ns` prevents shared `tomb:ns` resurrection
        tomb_legacy_phys = _legacy_user_kv_namespace(member_uid, "tomb:ns")
        rt.core.data_store.put("t-1", "custom.kv-bridge-suite", "tomb:ns", "s_key", {"shared": 1})
        rt.core.data_store.put("t-1", "custom.kv-bridge-suite", "tomb:ns", "keep_key", {"shared": 2})
        rt.core.data_store.put(
            "t-1",
            "custom.kv-bridge-suite",
            tomb_legacy_phys,
            "s_key",
            {"__wharttest_kv_deleted__": True},
        )
        assert (
            member.get(
                "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
                params={"namespace": "tomb:ns", "key": "s_key"},
                headers=m_hdr,
            ).json()["found"]
            is False
        )
        assert member.get(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/keys",
            params={"namespace": "tomb:ns"},
            headers=m_hdr,
        ).json()["keys"] == ["keep_key"]
        assert (
            member.delete(
                "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
                params={"namespace": "tomb:ns", "key": "s_key"},
                headers=m_hdr,
            ).json()["deleted"]
            is False
        )

        # Re-putting `s_key` writes to new `u2:` namespace, overriding the legacy tombstone cleanly
        member.put(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
            json={"namespace": "tomb:ns", "key": "s_key", "value": {"recreated": True}},
            headers=m_hdr,
        )
        assert member.get(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
            params={"namespace": "tomb:ns", "key": "s_key"},
            headers=m_hdr,
        ).json()["value"] == {"recreated": True}
        assert member.get(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/keys",
            params={"namespace": "tomb:ns"},
            headers=m_hdr,
        ).json()["keys"] == ["keep_key", "s_key"]

        # (d) `u2:` prefix spoofing from another user is blocked
        admin_comp = admin.get("/api/ui/composition").json()
        admin_slot = next(
            s for s in admin_comp["slots"]["page.route"] if s["id"] == "custom.kv-bridge-suite.page"
        )
        admin_hdr = {"X-Wharttest-T2-Bridge": admin_slot["data"]["client"]["bridgeToken"]}
        admin.put(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
            json={"namespace": "sec:ns", "key": "tok", "value": {"adminOnly": True}},
            headers=admin_hdr,
        )
        _, admin_v2_ns = _scope_user_kv_namespace("u-admin", "sec:ns")
        assert admin_v2_ns.startswith("u2:")
        spoof_v2 = member.get(
            "/api/v1/plugins/custom.kv-bridge-suite/bridge/store/item",
            params={"namespace": admin_v2_ns, "key": "tok"},
            headers=m_hdr,
        ).json()
        assert spoof_v2["found"] is False
