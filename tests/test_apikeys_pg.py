"""平台 API Key 的 PostgreSQL 直写（片 K-be）：往返存活、旧快照一次性导入、运行期并发。

无本机 PostgreSQL 16 时整文件 skip（``postgres_test_dsn``）；每个用例在一次性库上执行
``CORE_SCHEMA_DDL``，用例结束确认库上没有残留连接，一次性库才能被 DROP。
PG 不可用即 503 的 fail-closed 用例在 ``tests/test_apikeys_management.py``（store 级，不需要 PG）。

PG 模式下表是唯一运行期事实源（按哈希查表、列表 / 撤销直接走表，撤销即删行；进程内不留第二份索引）；
下面的并发用例用闸门控制交错，不靠 sleep。

一致性补强：创建落库后响应丢失的重试、记账式 expired 回写与撤销交错、旧快照里的坏行只跳过自己、
畸形 id / 名称不碰连接、绑定 PG 后重做首次使用准备。
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import pickle
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import (
    ApiKeyCreateRequest,
    ApiKeyCreateResponse,
    ApiKeyRecord,
    ServiceError,
)
from wharttest_server import PlatformRuntime, create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_services.identity import CoreIdentityService
from wharttest_services.persistence import CORE_SCHEMA_DDL
from wharttest_services.pg_driver import PostgresWireConnection


def _admin_dsn(dsn: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, "/postgres", "", ""))


def _database_name(dsn: str) -> str:
    return urlsplit(dsn).path.lstrip("/")


def _rows(dsn: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with PostgresWireConnection(dsn) as conn:
        raw = conn.execute(f"SELECT row_to_json(x) AS payload FROM ({sql}) x", params)
    return [json.loads(row["payload"]) for row in raw]


def _assert_no_open_sessions(dsn: str) -> None:
    """用例结束时库里不能有残留连接：``postgres_test_dsn`` 的 DROP DATABASE 失败会被夹具吞掉。"""
    deadline = time.monotonic() + 5.0
    while True:
        rows = _rows(
            _admin_dsn(dsn),
            "SELECT count(*) AS n FROM pg_stat_activity "
            "WHERE datname = ? AND backend_type = 'client backend'",
            (_database_name(dsn),),
        )
        if int(rows[0]["n"]) == 0:
            return
        if time.monotonic() >= deadline:
            pytest.fail(f"一次性库 {_database_name(dsn)} 上仍有 {rows[0]['n']} 个客户端连接")
        time.sleep(0.05)


@pytest.fixture
def pg_dsn(postgres_test_dsn: str) -> Iterator[str]:
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.executescript(CORE_SCHEMA_DDL)  # 这本身就是「core_api_keys 建成」的第一道检查
    yield postgres_test_dsn
    _assert_no_open_sessions(postgres_test_dsn)


def _storage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # PG 模式下运行时会解析插件目录：指到临时目录，绝不碰开发目录的 data/。
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_api_keys_land_in_postgres_and_survive_restart(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _storage(monkeypatch, tmp_path)
    with AsgiTestClient(create_app(PlatformRuntime(database_url=pg_dsn))) as client:
        assert client.app.state.runtime.core.identity.api_keys_need_io is True
        created = client.post(
            "/api/v1/api-keys",
            json={"name": "ci", "scopes": ["project.view", "project.write"], "expiresDays": 30},
        ).json()
        token, key_id = created["rawToken"], created["record"]["id"]
        row = _rows(pg_dsn, "SELECT * FROM core_api_keys WHERE id = ?", (key_id,))[0]
        assert row["key_hash"] == hashlib.sha256(token.encode("utf-8")).hexdigest()
        assert json.loads(row["scopes_json"]) == ["project.view", "project.write"]
        assert (row["created_by"], row["status"], row["token_prefix"]) == (
            "u-admin",
            "active",
            token[:14] + "...",
        )
        assert all(token not in str(value) for value in row.values())  # 明文不入库
        # 夹具直接塞进字典的 ak-001 同样被导入（保留原哈希）
        seeded = _rows(pg_dsn, "SELECT key_hash FROM core_api_keys WHERE id = 'ak-001'")
        assert (
            seeded
            and seeded[0]["key_hash"]
            == hashlib.sha256(b"wtk_live_ci_default_runner_key_2026").hexdigest()
        )
    _assert_no_open_sessions(pg_dsn)

    # 模拟重启：全新运行时从表里读回，令牌照常可用；撤销即删行、落库
    with AsgiTestClient(create_app(PlatformRuntime(database_url=pg_dsn))) as client:
        listed = {item["id"]: item for item in client.get("/api/v1/api-keys").json()["items"]}
        assert set(listed) >= {key_id, "ak-001"}
        assert listed[key_id]["scopes"] == ["project.view", "project.write"]
        headers = _bearer(token)
        assert client.get("/api/v1/projects", headers=headers).status_code == 200
        assert client.delete(f"/api/v1/api-keys/{key_id}").json()["status"] == "revoked"
        # 这一行没了，别的行（夹具 ak-001）不受影响
        assert _rows(pg_dsn, "SELECT status FROM core_api_keys WHERE id = ?", (key_id,)) == []
        assert _rows(pg_dsn, "SELECT id FROM core_api_keys WHERE id = 'ak-001'")
        # 重复撤销按不存在处理
        assert client.delete(f"/api/v1/api-keys/{key_id}").status_code == 404
    _assert_no_open_sessions(pg_dsn)

    # 模拟重启：删除是持久的，令牌按「不存在」失败（不是「已失效」）
    with AsgiTestClient(create_app(PlatformRuntime(database_url=pg_dsn))) as client:
        listed = {item["id"] for item in client.get("/api/v1/api-keys").json()["items"]}
        assert key_id not in listed and "ak-001" in listed
        revoked = client.post("/api/v1/api-keys/verify", headers=_bearer(token))
        assert (revoked.status_code, revoked.json()["code"]) == (401, "invalid_api_key")
    _assert_no_open_sessions(pg_dsn)


def test_legacy_revoked_rows_stay_in_the_table_but_are_never_listed(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧快照里的 revoked 墓碑行照样导入（不丢数据），但列表不下发；按 id 撤销它就是把这条墓碑清掉。"""
    _storage(monkeypatch, tmp_path)
    legacy_raw = "wtk_live_legacy_revoked_token"
    revoked = ApiKeyRecord(
        id="ak-041",
        tenant_id="t-1",
        name="legacy revoked",
        prefix="wtk_live_leg...",
        key_hash=hashlib.sha256(legacy_raw.encode("utf-8")).hexdigest(),
        scopes=["project.view"],
        created_by="u-admin",
        created_at="2026-10-01T00:00:00+00:00",
        expires_at="2099-01-01T00:00:00+00:00",
        status="revoked",
    )
    blob = pickle.dumps({"_api_keys": {"ak-041": revoked}, "_api_key_seq": 41})
    with PostgresWireConnection(pg_dsn) as conn:
        conn.execute(
            "INSERT INTO core_domain_snapshots (namespace, tenant_id, version, state_blob, "
            "state_summary_json, updated_at) VALUES (?, ?, 1, ?, ?, ?)",
            (
                "identity",
                "t-1",
                blob,
                json.dumps({"keys": ["_api_keys", "_api_key_seq"]}),
                "2026-10-01T00:00:00+00:00",
            ),
        )

    with AsgiTestClient(create_app(PlatformRuntime(database_url=pg_dsn))) as client:
        assert client.get("/api/v1/api-keys").json()["items"] == []
        verify = client.post("/api/v1/api-keys/verify", headers=_bearer(legacy_raw))
        assert (verify.status_code, verify.json()["code"]) == (401, "api_key_revoked")
        assert _rows(pg_dsn, "SELECT status FROM core_api_keys WHERE id = 'ak-041'") == [
            {"status": "revoked"}
        ]
        # 撤销它 = 清掉这条墓碑；再撤销按不存在处理
        assert client.delete("/api/v1/api-keys/ak-041").json()["status"] == "revoked"
        assert _rows(pg_dsn, "SELECT id FROM core_api_keys WHERE id = 'ak-041'") == []
        assert client.delete("/api/v1/api-keys/ak-041").status_code == 404
    _assert_no_open_sessions(pg_dsn)


def test_legacy_snapshot_api_keys_are_imported_once_with_original_id_and_hash(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _storage(monkeypatch, tmp_path)
    legacy_raw = "wtk_live_legacy_snapshot_token"
    legacy = ApiKeyRecord(
        id="ak-042",
        tenant_id="t-1",
        name="legacy",
        prefix="wtk_live_leg...",
        key_hash=hashlib.sha256(legacy_raw.encode("utf-8")).hexdigest(),
        scopes=["project.view"],
        created_by="u-admin",
        created_at="2026-10-01T00:00:00+00:00",
        expires_at="2099-01-01T00:00:00+00:00",
    )
    # 旧版本把密钥放进 identity 的 pickle 快照（现在的 _save_all 已剔除这两个键）
    blob = pickle.dumps({"_api_keys": {"ak-042": legacy}, "_api_key_seq": 42})
    with PostgresWireConnection(pg_dsn) as conn:
        conn.execute(
            "INSERT INTO core_domain_snapshots (namespace, tenant_id, version, state_blob, "
            "state_summary_json, updated_at) VALUES (?, ?, 1, ?, ?, ?)",
            (
                "identity",
                "t-1",
                blob,
                json.dumps({"keys": ["_api_keys", "_api_key_seq"]}),
                "2026-10-01T00:00:00+00:00",
            ),
        )

    with AsgiTestClient(create_app(PlatformRuntime(database_url=pg_dsn))) as client:
        # 首次使用：旧快照里的密钥一次性导入新表，保留原 id 与哈希（快照是权威，夹具字典被它替换）
        listed = {item["id"] for item in client.get("/api/v1/api-keys").json()["items"]}
        assert listed == {"ak-042"}
        row = _rows(pg_dsn, "SELECT * FROM core_api_keys WHERE id = ?", ("ak-042",))[0]
        assert (row["key_hash"], json.loads(row["scopes_json"])) == (
            legacy.key_hash,
            ["project.view"],
        )
        # 旧令牌照常可用；新 id 与导入的 ak-042 / 旧序号 42 不撞车
        assert client.get("/api/v1/projects", headers=_bearer(legacy_raw)).status_code == 200
        created = client.post("/api/v1/api-keys", json={"name": "new"})
        assert created.status_code == 200, created.text
        assert created.json()["record"]["id"] == "ak-043"
        # 写操作触发落盘后，identity 快照里不再有 API Key
        summary = _rows(
            pg_dsn,
            "SELECT state_summary_json FROM core_domain_snapshots WHERE namespace = 'identity'",
        )[0]["state_summary_json"]
        assert "_api_keys" not in json.loads(summary)["keys"]
    _assert_no_open_sessions(pg_dsn)

    # 再起一次：幂等，不重复插入、不覆盖
    with AsgiTestClient(create_app(PlatformRuntime(database_url=pg_dsn))) as client:
        assert "ak-042" in {item["id"] for item in client.get("/api/v1/api-keys").json()["items"]}
    _assert_no_open_sessions(pg_dsn)
    assert _rows(pg_dsn, "SELECT count(*) AS n FROM core_api_keys WHERE id = 'ak-042'")[0]["n"] == 1


# ----------------------------------------------------------------------
# 运行期并发：首次使用途中撤销、并发创建 / 撤销、id 唯一性由表保证
# ----------------------------------------------------------------------


def _record(key_id: str, raw_token: str, *, name: str) -> ApiKeyRecord:
    return ApiKeyRecord(
        id=key_id,
        tenant_id="t-1",
        name=name,
        prefix=raw_token[:14] + "...",
        key_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
        scopes=["project.view"],
        created_by="u-admin",
        created_at="2026-11-29T00:00:00+00:00",
        expires_at="2099-01-01T00:00:00+00:00",
    )


async def test_revoke_landing_during_first_use_is_not_overwritten_and_token_fails(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首次使用的读表进行中发生撤销：撤销直接删行，不会被首次使用冲掉，令牌必须立刻失效。"""
    _storage(monkeypatch, tmp_path)
    # 第一个运行时签发一把密钥后关掉，第二个运行时对表来说就是「首次使用」。
    rt0 = PlatformRuntime(database_url=pg_dsn)
    try:
        seeded = await rt0.core.identity.create_api_key_async(ApiKeyCreateRequest(name="raced"))
    finally:
        await rt0.stop()
    token, key_id = seeded.raw_token, seeded.record.id
    _assert_no_open_sessions(pg_dsn)

    rt = PlatformRuntime(database_url=pg_dsn)
    identity = rt.core.identity
    store = identity._api_key_store
    try:
        assert identity.api_keys_need_io is True and identity._api_keys_loaded is False
        # 闸门：首次使用的那次读表（list_ids）真正执行完、结果还没交回去时停住线程 A。
        entered, release = threading.Event(), threading.Event()
        original = store.list_ids
        calls = 0

        def gated_list_ids() -> list[str]:
            nonlocal calls
            result = original()
            calls += 1
            if calls == 1:
                entered.set()
                assert release.wait(10)
            return result

        monkeypatch.setattr(store, "list_ids", gated_list_ids)
        listing = asyncio.ensure_future(identity.list_api_keys_async())
        assert await asyncio.to_thread(entered.wait, 10)
        # 线程 B 同样首次使用：自己完成准备后撤销——落库即生效，不等线程 A。
        assert (await identity.revoke_api_key_async(key_id)).status == "revoked"
        release.set()
        assert key_id not in {item.id for item in await listing}
        with pytest.raises(ServiceError) as rejected:
            await identity.verify_api_key_async(token)
        assert (rejected.value.code, rejected.value.http_status) == ("invalid_api_key", 401)
        # 真实入口（认证中间件）同样拒绝
        async with AsyncClient(
            transport=ASGITransport(app=create_app(rt)), base_url="http://test"
        ) as client:
            resp = await client.get("/api/v1/projects", headers=_bearer(token))
            assert (resp.status_code, resp.json()["code"]) == (401, "invalid_api_key")
        assert _rows(pg_dsn, "SELECT status FROM core_api_keys WHERE id = ?", (key_id,)) == []
    finally:
        await rt.stop()  # 不经 start() 也能完整关停：不留任何存储连接，一次性库才能被 DROP
    _assert_no_open_sessions(pg_dsn)


async def test_concurrent_creates_and_revokes_stay_consistent_in_list_and_auth(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """并发创建拿到互不相同的 id、每一把都落表可用；并发撤销后列表、认证与表三方一致。"""
    _storage(monkeypatch, tmp_path)
    rt = PlatformRuntime(database_url=pg_dsn)
    identity = rt.core.identity
    store = identity._api_key_store
    try:
        await identity.list_api_keys_async()  # 先完成首次使用，下面每个线程只走创建路径
        created_count = 8
        # 闸门：所有并发创建一起出发，在互斥区（计数 + 插入，同一把存储锁）的入口挤成一团再串行落库。
        # 闸门不能放在落库那一步：第一个线程持锁等其余线程，其余在锁外永远到不了。
        barrier = threading.Barrier(created_count)
        original_create = identity.create_api_key

        def barrier_create(req: ApiKeyCreateRequest) -> ApiKeyCreateResponse:
            barrier.wait(timeout=10)
            return original_create(req)

        monkeypatch.setattr(identity, "create_api_key", barrier_create)
        created = await asyncio.gather(
            *(
                identity.create_api_key_async(ApiKeyCreateRequest(name=f"parallel-{i}"))
                for i in range(created_count)
            )
        )

        ids = [item.record.id for item in created]
        assert len(set(ids)) == created_count
        assert set(ids) <= set(store.list_ids())
        for item in created:
            assert (await identity.verify_api_key_async(item.raw_token)).id == item.record.id

        revoked_ids = set(ids[: created_count // 2])
        await asyncio.gather(*(identity.revoke_api_key_async(key_id) for key_id in revoked_ids))
        listed = {item.id: item.status for item in await identity.list_api_keys_async()}
        for item in created:
            if item.record.id in revoked_ids:
                assert item.record.id not in listed
                with pytest.raises(ServiceError) as rejected:
                    await identity.verify_api_key_async(item.raw_token)
                assert rejected.value.code == "invalid_api_key"
            else:
                assert listed[item.record.id] == "active"
                assert (await identity.verify_api_key_async(item.raw_token)).status == "active"
        rows = {
            row["id"]: row["status"]
            for row in _rows(pg_dsn, "SELECT id, status FROM core_api_keys")
        }
        # 撤销过的行在表里也没了；其余的表、列表、认证三方一致
        assert all(key_id not in rows for key_id in revoked_ids)
        assert all(rows[key_id] == listed[key_id] for key_id in ids if key_id not in revoked_ids)
    finally:
        await rt.stop()  # 不经 start() 也能完整关停：不留任何存储连接，一次性库才能被 DROP
    _assert_no_open_sessions(pg_dsn)


async def test_concurrent_creates_never_exceed_the_per_user_limit(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """并发创建不能一起越过每用户 20 把的限额：有效计数与插入必须在同一个互斥区里。

    计数（list_for）与插入（insert）是两次存储调用、各自持锁中间松开，并发创建会各自读到「还差一把」
    再各自插入。闸门放在落库那一步：都数完才一起放行——修复前 3 把全部落表（22 把 > 20）。
    修复后计数与插入在同一把存储锁内，第一个线程进来时其余都在锁外等、到不了闸门；闸门等不齐就按
    超时照常放行，最终只有一把创建成功、其余 api_key_limit_reached，表里恰好 20 把。
    """
    _storage(monkeypatch, tmp_path)
    rt = PlatformRuntime(database_url=pg_dsn)
    identity = rt.core.identity
    store = identity._api_key_store
    try:
        await identity.list_api_keys_async()  # 先完成首次使用
        limit = identity.API_KEY_MAX_ACTIVE_PER_USER
        now = datetime.now(UTC)
        tenant_id, user_id = identity.current_tenant_id, identity.current_user_id
        # 直接往表里种到「只差一把」，不走创建路径的限额检查
        for index in range(limit - 1 - identity._active_api_key_count(tenant_id, user_id, now)):
            assert store.insert(
                _record(f"ak-9{index:02d}", f"wtk_live_seed_{index}", name=f"seed-{index}")
            )
        assert identity._active_api_key_count(tenant_id, user_id, now) == limit - 1

        attempts = 3
        arrivals = itertools.count(1)
        all_counted = threading.Event()
        original_insert = store.insert

        def gated_insert(record: ApiKeyRecord) -> bool:
            if next(arrivals) == attempts:
                all_counted.set()
            all_counted.wait(timeout=2.0)
            return original_insert(record)

        monkeypatch.setattr(store, "insert", gated_insert)
        results = await asyncio.gather(
            *(
                identity.create_api_key_async(ApiKeyCreateRequest(name=f"race-{i}"))
                for i in range(attempts)
            ),
            return_exceptions=True,
        )
        created = [item for item in results if isinstance(item, ApiKeyCreateResponse)]
        rejected = [item for item in results if isinstance(item, ServiceError)]
        assert len(created) + len(rejected) == attempts, results
        assert len(created) == 1, [item.record.id for item in created]
        assert [item.code for item in rejected] == ["api_key_limit_reached"] * (attempts - 1)
        assert identity._active_api_key_count(tenant_id, user_id, now) == limit
        assert (await identity.verify_api_key_async(created[0].raw_token)).id == created[0].record.id
    finally:
        await rt.stop()  # 不经 start() 也能完整关停：不留任何存储连接，一次性库才能被 DROP
    _assert_no_open_sessions(pg_dsn)


async def test_create_skips_an_id_taken_behind_the_sequence(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """id 的唯一性最终由表的主键保证：有写入绕过了 SEQUENCE（升级前的进程还按老办法发号、手工导入的行），
    占了 SEQUENCE 接下来要发的编号时，插入撞上就换下一个，已有的行不被覆盖。"""
    _storage(monkeypatch, tmp_path)
    rt = PlatformRuntime(database_url=pg_dsn)
    identity = rt.core.identity
    store = identity._api_key_store
    try:
        first = await identity.create_api_key_async(ApiKeyCreateRequest(name="first"))
        foreign_id = f"ak-{int(first.record.id[3:]) + 1:03d}"  # SEQUENCE 接下来会发的那个编号
        foreign = _record(foreign_id, "wtk_live_foreign_token", name="foreign")
        assert store.insert(foreign) is True
        assert store.insert(foreign) is False  # 已有的行不覆盖

        second = await identity.create_api_key_async(ApiKeyCreateRequest(name="second"))
        assert second.record.id not in (first.record.id, foreign_id)
        assert int(second.record.id[3:]) == int(foreign_id[3:]) + 1
        assert (await identity.verify_api_key_async(second.raw_token)).id == second.record.id
        kept = store.get(foreign_id)
        assert kept is not None and kept.name == "foreign"
    finally:
        await rt.stop()  # 不经 start() 也能完整关停：不留任何存储连接，一次性库才能被 DROP
    _assert_no_open_sessions(pg_dsn)


def test_revoked_key_ids_are_never_handed_out_again_after_a_restart(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤销即删行：被删掉的编号不会因为重启而重新发放。

    序号由库里的 SEQUENCE 只增不减地发放，不按表里现存的最大 id 回退——否则撤销编号最大的那把、重启后
    新建的密钥会拿到它的 id，按 id 留痕的操作日志就分不清新旧两把，拿着旧 id 的自动化还可能撤销错对象。
    """
    _storage(monkeypatch, tmp_path)

    def create(client: AsgiTestClient, name: str) -> str:
        resp = client.post("/api/v1/api-keys", json={"name": name})
        assert resp.status_code == 200, resp.text
        return str(resp.json()["record"]["id"])

    with AsgiTestClient(create_app(PlatformRuntime(database_url=pg_dsn))) as client:
        first = create(client, "first")
        top = create(client, "top")
        assert int(top[3:]) == int(first[3:]) + 1
        assert client.delete(f"/api/v1/api-keys/{top}").json()["status"] == "revoked"
    _assert_no_open_sessions(pg_dsn)

    # 重启：表里最大的编号退回了 first，新密钥仍拿到比被撤销者更大的编号
    with AsgiTestClient(create_app(PlatformRuntime(database_url=pg_dsn))) as client:
        after = create(client, "after-restart")
        assert int(after[3:]) == int(top[3:]) + 1
    _assert_no_open_sessions(pg_dsn)

    # 再删掉编号最大的那把、再重启一次，仍然不复用
    with AsgiTestClient(create_app(PlatformRuntime(database_url=pg_dsn))) as client:
        assert client.delete(f"/api/v1/api-keys/{after}").status_code == 200
    _assert_no_open_sessions(pg_dsn)
    with AsgiTestClient(create_app(PlatformRuntime(database_url=pg_dsn))) as client:
        again = create(client, "again")
        assert int(again[3:]) == int(after[3:]) + 1
        listed = {item["id"] for item in client.get("/api/v1/api-keys").json()["items"]}
        assert {first, again} <= listed and {top, after}.isdisjoint(listed)
    _assert_no_open_sessions(pg_dsn)


# ----------------------------------------------------------------------
# 一致性补强：丢响应后的重试、记账写与撤销交错、坏行 / 畸形值不拖垮别的请求
# ----------------------------------------------------------------------


async def test_create_api_key_returns_the_existing_row_when_the_insert_response_is_lost(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """创建落库成功但响应丢失：存储层重连重试撞上的是自己那行，必须原样交回这一把，不能无限换 id 重插。"""
    _storage(monkeypatch, tmp_path)
    rt = PlatformRuntime(database_url=pg_dsn)
    identity = rt.core.identity
    try:
        await identity.list_api_keys_async()  # 先完成首次使用，下面只走创建路径
        real_execute = PostgresWireConnection.execute
        inserts: list[str] = []
        lost = False

        def execute_losing_first_insert_response(
            self: PostgresWireConnection, sql: str, params: Any = ()
        ) -> list[dict[str, Any]]:
            nonlocal lost
            if sql.startswith("INSERT INTO core_api_keys"):
                inserts.append(params[0])
                assert len(inserts) <= 2, f"同一个令牌被换了 {len(inserts)} 个 id 重插：{inserts}"
                if not lost:
                    lost = True
                    real_execute(self, sql, params)  # 服务端已提交
                    sock = self._sock
                    assert sock is not None
                    sock.close()  # 响应没读回来
                    raise ConnectionError("simulated lost response")
            return real_execute(self, sql, params)

        monkeypatch.setattr(PostgresWireConnection, "execute", execute_losing_first_insert_response)
        created = await identity.create_api_key_async(ApiKeyCreateRequest(name="lost"))
        assert inserts == [created.record.id] * 2  # 第一次丢响应，重试撞上自己，到此为止
        rows = _rows(pg_dsn, "SELECT id FROM core_api_keys WHERE name = 'lost'")
        assert [row["id"] for row in rows] == [created.record.id]
        assert (await identity.verify_api_key_async(created.raw_token)).id == created.record.id
    finally:
        await rt.stop()  # 不经 start() 也能完整关停：不留任何存储连接，一次性库才能被 DROP
    _assert_no_open_sessions(pg_dsn)


async def test_revoke_landing_during_the_expired_check_does_not_resurrect_the_row(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """认证读到「active 但已过期」之后、回写 expired 之前发生撤销：行必须已被删掉，记账回写不能让它复活。"""
    _storage(monkeypatch, tmp_path)
    rt = PlatformRuntime(database_url=pg_dsn)
    identity = rt.core.identity
    store = identity._api_key_store
    try:
        created = await identity.create_api_key_async(ApiKeyCreateRequest(name="expiring"))
        with PostgresWireConnection(pg_dsn) as conn:
            conn.execute(
                "UPDATE core_api_keys SET expires_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00+00:00", created.record.id),
            )
        # 闸门：认证那次读表真正执行完、结果还没交回去时停住；撤销在此期间落库。
        entered, release = threading.Event(), threading.Event()
        original = store.find_by_hash

        def gated_find_by_hash(key_hash: str) -> ApiKeyRecord | None:
            result = original(key_hash)
            entered.set()
            assert release.wait(10)
            return result

        monkeypatch.setattr(store, "find_by_hash", gated_find_by_hash)
        verifying = asyncio.ensure_future(identity.verify_api_key_async(created.raw_token))
        assert await asyncio.to_thread(entered.wait, 10)
        assert (await identity.revoke_api_key_async(created.record.id)).status == "revoked"
        release.set()
        with pytest.raises(ServiceError) as rejected:
            await verifying
        assert rejected.value.code == "api_key_expired"
        assert store.get(created.record.id) is None
        assert _rows(pg_dsn, "SELECT id FROM core_api_keys WHERE id = ?", (created.record.id,)) == []
    finally:
        await rt.stop()  # 不经 start() 也能完整关停：不留任何存储连接，一次性库才能被 DROP
    _assert_no_open_sessions(pg_dsn)


async def test_one_rejected_legacy_row_only_skips_itself(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """旧快照里有一行被 PG 按数据拒收（名称含 NUL）：只跳过那一行并告警，其它密钥照常导入、列表、认证。"""
    _storage(monkeypatch, tmp_path)
    rt = PlatformRuntime(database_url=pg_dsn)
    identity = rt.core.identity
    store = identity._api_key_store
    try:
        good_raw, bad_raw = "wtk_live_good_legacy_token", "wtk_live_bad_legacy_token"
        identity._api_keys["ak-900"] = _record("ak-900", good_raw, name="good")
        identity._api_keys["ak-901"] = _record("ak-901", bad_raw, name="bad\x00name")
        with caplog.at_level(logging.WARNING, logger="wharttest.identity.apikeys"):
            listed = {item.id for item in await identity.list_api_keys_async()}
        assert listed == {"ak-001", "ak-900"}  # 夹具 ak-001 与好行都导入，坏行不进表
        assert (await identity.verify_api_key_async(good_raw)).id == "ak-900"
        with pytest.raises(ServiceError) as rejected:
            await identity.verify_api_key_async(bad_raw)
        assert rejected.value.code == "invalid_api_key"
        assert store.get("ak-901") is None
        assert any("ak-901" in record.getMessage() for record in caplog.records)
        assert identity._api_keys_loaded is True
    finally:
        await rt.stop()  # 不经 start() 也能完整关停：不留任何存储连接，一次性库才能被 DROP
    _assert_no_open_sessions(pg_dsn)


async def test_store_outage_during_legacy_import_still_fails_closed(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """反例：导入途中库不可用不是「这一行的问题」——照常 503、不标记已加载，退避窗口内也不放行。"""
    _storage(monkeypatch, tmp_path)
    rt = PlatformRuntime(database_url=pg_dsn)
    identity = rt.core.identity
    good_raw = "wtk_live_outage_legacy_token"
    identity._api_keys["ak-910"] = _record("ak-910", good_raw, name="outage")
    real_execute = PostgresWireConnection.execute

    def execute_refusing_writes(
        self: PostgresWireConnection, sql: str, params: Any = ()
    ) -> list[dict[str, Any]]:
        if sql.startswith("INSERT INTO core_api_keys"):
            sock = self._sock
            assert sock is not None
            sock.close()
            raise ConnectionError("simulated outage")
        return real_execute(self, sql, params)

    monkeypatch.setattr(PostgresWireConnection, "execute", execute_refusing_writes)
    try:
        with pytest.raises(ServiceError) as unavailable:
            await identity.list_api_keys_async()
        assert (unavailable.value.code, unavailable.value.http_status) == (
            "api_key_store_unavailable",
            503,
        )
        assert identity._api_keys_loaded is False
        with pytest.raises(ServiceError) as backed_off:
            await identity.verify_api_key_async(good_raw)
        assert backed_off.value.code == "api_key_store_unavailable"
    finally:
        await rt.stop()  # 不经 start() 也能完整关停：不留任何存储连接，一次性库才能被 DROP
    _assert_no_open_sessions(pg_dsn)


@pytest.mark.parametrize(
    ("error_fields", "sqlstate"),
    [
        pytest.param("57014 | canceling statement due to statement timeout", "57014", id="statement-timeout"),
        pytest.param(
            "40P01 | deadlock detected | Process 123 waits for ShareLock on transaction 456; "
            "blocked by process 789. | See server log for query details.",
            "40P01",
            id="deadlock",
        ),
        pytest.param("40001 | could not serialize access due to concurrent update", "40001", id="serialization"),
    ],
)
async def test_transient_query_error_during_legacy_import_aborts_and_is_retried(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error_fields: str,
    sqlstate: str,
) -> None:
    """导入途中某一行撞上瞬态查询错误（语句超时 57014 / 死锁 40P01 / 序列化失败 40001）：那是这一次没写完、
    不是这一行的问题——整体中止、503、不标记已加载，下次使用重试时这把密钥照常进表可用；绝不能当成
    坏行跳过（有效密钥会永久丢失）。"""
    _storage(monkeypatch, tmp_path)
    rt = PlatformRuntime(database_url=pg_dsn)
    identity = rt.core.identity
    slow_raw, later_raw = "wtk_live_slow_legacy_token", "wtk_live_later_legacy_token"
    identity._api_keys["ak-920"] = _record("ak-920", slow_raw, name="slow")
    identity._api_keys["ak-921"] = _record("ak-921", later_raw, name="later")
    real_execute = PostgresWireConnection.execute
    failed_rows: list[str] = []

    def execute_failing_on_the_slow_row(
        self: PostgresWireConnection, sql: str, params: Any = ()
    ) -> list[dict[str, Any]]:
        if sql.startswith("INSERT INTO core_api_keys") and params[0] == "ak-920":
            failed_rows.append(params[0])
            raise RuntimeError(f"PostgreSQL query error: ERROR | ERROR | {error_fields} | postgres.c")
        return real_execute(self, sql, params)

    monkeypatch.setattr(PostgresWireConnection, "execute", execute_failing_on_the_slow_row)
    try:
        with caplog.at_level(logging.WARNING, logger="wharttest.identity.apikeys"):
            with pytest.raises(ServiceError) as unavailable:
                await identity.list_api_keys_async()
        assert (unavailable.value.code, unavailable.value.http_status) == (
            "api_key_store_unavailable",
            503,
        )
        assert sqlstate in str(unavailable.value.__cause__)
        assert identity._api_keys_loaded is False
        # 排在前面的夹具行已落表；失败的那一行与其后的行都没写，也没有被继续尝试
        assert {row["id"] for row in _rows(pg_dsn, "SELECT id FROM core_api_keys")} == {"ak-001"}
        assert failed_rows == ["ak-920"]
        assert not any("ak-920" in r.getMessage() for r in caplog.records)  # 没被当成坏行告警

        # 下次再试（不再失败）：密钥进表、可认证，导入这才算完成
        monkeypatch.setattr(PostgresWireConnection, "execute", real_execute)
        listed = {item.id for item in await identity.list_api_keys_async()}
        assert listed == {"ak-001", "ak-920", "ak-921"}
        assert (await identity.verify_api_key_async(slow_raw)).id == "ak-920"
        assert identity._api_keys_loaded is True
    finally:
        await rt.stop()  # 不经 start() 也能完整关停：不留任何存储连接，一次性库才能被 DROP
    _assert_no_open_sessions(pg_dsn)


def test_malformed_key_id_and_name_never_reach_the_store(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """含 NUL 的 id / 名称在入口就被拒（404 / 400）且不碰连接：不会把 08P01 当成库故障让别的请求跟着 503。"""
    _storage(monkeypatch, tmp_path)
    with AsgiTestClient(create_app(PlatformRuntime(database_url=pg_dsn))) as client:
        resp = client.delete("/api/v1/api-keys/ak-001%00")
        assert (resp.status_code, resp.json()["code"]) == (404, "api_key_not_found")
        created = client.post("/api/v1/api-keys", json={"name": "bad\x00name"})
        assert (created.status_code, created.json()["code"]) == (400, "invalid_api_key_name")
        # 紧接着的请求照常：没有被拖进退避
        assert client.get("/api/v1/api-keys").status_code == 200
        assert client.post("/api/v1/api-keys", json={"name": "after"}).status_code == 200
    _assert_no_open_sessions(pg_dsn)


async def test_binding_postgres_after_memory_use_imports_the_in_memory_keys(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """先在内存模式建过密钥再绑定 PG：首次使用准备要针对新存储重做，内存里的密钥作为旧数据导入。"""
    _storage(monkeypatch, tmp_path)
    identity = CoreIdentityService()
    created = identity.create_api_key(ApiKeyCreateRequest(name="before-bind"))
    assert identity.api_keys_need_io is False
    identity.bind_api_key_persistence(SimpleNamespace(dsn=pg_dsn, memory_only=False))
    try:
        listed = {item.id: item.status for item in await identity.list_api_keys_async()}
        assert listed[created.record.id] == "active"
        assert (await identity.verify_api_key_async(created.raw_token)).id == created.record.id
        after = await identity.create_api_key_async(ApiKeyCreateRequest(name="after-bind"))
        assert int(after.record.id[3:]) == int(created.record.id[3:]) + 1  # 序号已对齐到导入的 id
    finally:
        identity.close_api_key_store()
    _assert_no_open_sessions(pg_dsn)

