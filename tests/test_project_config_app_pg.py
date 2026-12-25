"""项目配置三模块的 PostgreSQL 集成用例：经 app（``AsgiTestClient``，进出各起停一次）与服务层。

- PG 用例用 ``postgres_test_dsn`` 一次性库（无 PG 自动 skip），不改 ``conftest.py``：每个用例结束确认库上没有残留
  连接，一次性库才能被 DROP。
- 主密钥：除「密钥文件丢失」那个用例外，一律用 ``WHARTTEST_SECRET_KEY`` 指定固定密钥，不碰仓库的 ``data/``。
- 出站不联网：``httpx.MockTransport`` 假 Git 服务端。
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest
from wharttest_contracts import ServiceError
from wharttest_server import AsgiTestClient, create_app
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.git_refs import OutboundPolicy
from wharttest_services.persistence import CORE_SCHEMA_DDL, DatabasePersistenceManager
from wharttest_services.pg_driver import PostgresWireConnection
from wharttest_services.project_config import CoreProjectConfigService, remote, secretbox
from wharttest_services.project_config.secretbox import KEY_FILE_NAME, kid_of_key
from wharttest_services.project_config.store import (
    PgConfigStore,
    StoreDataError,
    StoreUnavailable,
    UniqueConflict,
)

from tests.test_project_config_contracts import (
    Clock,
    FakeGit,
    create_project,
    fixed_now,
    new_client,
    repo_url,
    running,
    sha,
)
from tests.test_project_config_delete_race import (
    BASE,
    ENTITIES,
    PROJECT,
    Gate,
    GatedGit,
    IoGate,
    _gate_io,
)
from tests.test_project_config_write_race import (
    LIMIT,
    OPERATIONS,
    SCENARIOS,
    Harness,
    flood_the_limit,
    seed,
)
from tests.test_project_version_webhooks import _drain

T, P = "t-1", "p-1"
ACTOR = ("u-admin", "管理员")
TABLES = ("core_project_secrets", "core_project_secret_kvs", "core_project_repos", "core_project_versions")
KEY = base64.b64encode(bytes([7]) * 32).decode("ascii")  # 固定的 32 字节主密钥（base64）


# ----------------------------------------------------------------------
# 夹具
# ----------------------------------------------------------------------


def _admin_dsn(dsn: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, "/postgres", "", ""))


def _database_name(dsn: str) -> str:
    return urlsplit(dsn).path.lstrip("/")


def _rows(dsn: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with PostgresWireConnection(dsn) as conn:
        raw = conn.execute(f"SELECT row_to_json(x) AS payload FROM ({sql}) x", list(params))
    return [json.loads(row["payload"]) for row in raw]


def _counts(dsn: str, project_id: str) -> dict[str, int]:
    return {
        table: int(
            _rows(dsn, f"SELECT count(*) AS n FROM {table} WHERE tenant_id = ? AND project_id = ?", (T, project_id))[0]["n"]
        )
        for table in TABLES
    }


def _assert_no_open_sessions(dsn: str) -> None:
    """用例结束时库里不能有残留连接：``postgres_test_dsn`` 的 DROP DATABASE 失败会被夹具吞掉。"""
    deadline = time.monotonic() + 5.0
    while True:
        sessions = _rows(
            _admin_dsn(dsn),
            "SELECT count(*) AS n FROM pg_stat_activity WHERE datname = ? AND backend_type = 'client backend'",
            (_database_name(dsn),),
        )[0]["n"]
        if int(sessions) == 0:
            return
        if time.monotonic() >= deadline:
            pytest.fail(f"一次性库 {_database_name(dsn)} 上仍有 {sessions} 个客户端连接，无法被 DROP")
        time.sleep(0.05)


@pytest.fixture
def pg_dsn(postgres_test_dsn: str) -> Iterator[str]:
    """空库上执行基座 DDL（含三张 ``core_project_*`` 表）；用例结束不得残留连接。"""
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
    yield postgres_test_dsn
    _assert_no_open_sessions(postgres_test_dsn)


@pytest.fixture
def fixed_key(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("WHARTTEST_SECRET_KEY", KEY)
    return KEY


@pytest.fixture(params=["memory", "pg"])
def service(request: pytest.FixtureRequest, fixed_key: str, monkeypatch: pytest.MonkeyPatch) -> CoreProjectConfigService:
    """同一组服务层断言跑内存 / PG 两种 store（出站都走假 Git 服务端；带闸门，交错用例按仓库名把出站解析停住）。"""
    fake = GatedGit()
    fake.stub("api", branches={"main": sha("a")})
    fake.stub("web", branches={"main": sha("a"), "feature": sha("b")})
    clock = Clock()
    options: dict[str, Any] = {
        "transport": httpx.MockTransport(fake),
        "policy": OutboundPolicy(),
        "now": fixed_now(),
        "clock": clock,
    }
    if request.param == "memory":
        instance = CoreProjectConfigService(**options)
        # 未绑定的 SecretBox 拒绝加解密（M2 守护修复）：像启动期那样绑定内存持久化管理器。
        instance.bind_persistence(SimpleNamespace(dsn=None, memory_only=True))
    else:
        dsn = request.getfixturevalue("pg_dsn")
        monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(request.getfixturevalue("tmp_path") / "storage"))
        instance = CoreProjectConfigService(store=PgConfigStore(dsn), **options)
        instance.bind_persistence(SimpleNamespace(dsn=dsn, memory_only=False))
    instance.fake, instance.clock = fake, clock  # type: ignore[attr-defined]
    return instance


def _postgres_app(dsn: str, fake: FakeGit | None = None) -> Any:
    """绑定 PG 的运行时；给了假 Git 服务端就把它注入出站传输（经公开构造参数 + bind_persistence）。"""
    runtime = PlatformRuntime(database_url=dsn)
    if fake is not None:
        injected = CoreProjectConfigService(
            transport=httpx.MockTransport(fake), policy=OutboundPolicy(), now=fixed_now()
        )
        runtime.core.project_config = injected
        injected.bind_persistence(runtime.persistence)
    return create_app(runtime)


# ----------------------------------------------------------------------
# 经 app：落库、重启存活、删项目连带清理
# ----------------------------------------------------------------------
def test_full_flow_lands_in_postgres_and_survives_restart(pg_dsn: str, fixed_key: str) -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": sha("a")})
    with AsgiTestClient(_postgres_app(pg_dsn, fake)) as client:
        health = client.get("/api/health").json()["projectConfig"]
        assert health == {"backend": "postgresql", "secretKeySource": "pending", "secretKeyId": None}
        assert client.post("/api/v1/projects", json={"name": "PG", "key": "pg-flow"}).status_code == 200
        base = "/api/v1/projects/pg-flow"
        secret = client.post(f"{base}/secrets", json={"name": "tok", "origin": "https://10.0.8.7", "secret": "plain-token-value"})
        assert secret.status_code == 201
        kv = client.post(f"{base}/secrets", json={"name": "db", "kind": "kv", "items": [{"key": "password", "value": "kv-plain-value"}]})
        assert kv.status_code == 201, kv.text
        repo = client.post(f"{base}/repos", json={"url": repo_url("api"), "secretId": secret.json()["id"]})
        assert repo.status_code == 201
        version = client.post(
            f"{base}/versions", json={"name": "v1", "anchors": [{"repoId": repo.json()["id"], "ref": "main"}]}
        )
        assert version.status_code == 201
        fake.repos["api"].advance("main", sha("c"))
        synced = client.post(f"{base}/versions/{version.json()['id']}/sync")
        assert (synced.status_code, synced.json()["results"][0]["sha"]) == (200, sha("c"))
        assert client.post(f"{base}/versions/{version.json()['id']}/lock").status_code == 200
        assert client.put(f"{base}/repos/{repo.json()['id']}", json={"name": "renamed"}).status_code == 200
        state = client.get("/api/health").json()["projectConfig"]
        assert (state["backend"], state["secretKeySource"], state["secretKeyId"]) == ("postgresql", "env", kid_of_key(bytes([7]) * 32))
        assert _counts(pg_dsn, "pg-flow") == {
            "core_project_secrets": 1,
            "core_project_secret_kvs": 1,
            "core_project_repos": 1,
            "core_project_versions": 1,
        }
    _assert_no_open_sessions(pg_dsn)

    # 模拟重启：全新运行时从表里读回；已锁定版本的快照不随仓库改名而变
    with AsgiTestClient(_postgres_app(pg_dsn)) as client:
        repos = client.get("/api/v1/projects/pg-flow/repos").json()["items"]
        versions = client.get("/api/v1/projects/pg-flow/versions").json()["items"]
        secrets = client.get("/api/v1/projects/pg-flow/secrets").json()["items"]
        assert (repos[0]["name"], repos[0]["credential"]["name"]) == ("renamed", "tok")
        assert (versions[0]["status"], versions[0]["lockedByName"], versions[0]["anchors"][0]["repoName"]) == (
            "locked",
            "管理员",
            "api",
        )
        assert (secrets[0]["decryptable"], "secret" in secrets[0]) == (True, False)
        assert [(item["name"], item["kind"]) for item in secrets] == [("db", "kv"), ("tok", "token")]
        assert (secrets[0]["keys"], secrets[0]["itemCount"], "kv-plain-value" in str(secrets)) == (["password"], 1, False)
        stored = _rows(pg_dsn, "SELECT secret_enc FROM core_project_secrets")[0]["secret_enc"]
        assert stored.startswith("v1:") and "plain-token-value" not in stored
        kv_cipher = _rows(pg_dsn, "SELECT items_cipher FROM core_project_secret_kvs")[0]["items_cipher"]
        assert kv_cipher.startswith("v1:") and "kv-plain-value" not in kv_cipher
        # 操作日志里密钥写请求（两类）只记体积
        logs = client.get("/api/v1/security/oplogs", params={"page_size": 100}).json()["items"]
        writes = [row for row in logs if row["path"] == "/api/v1/projects/pg-flow/secrets"]
        assert writes and all(json.loads(row["detail"])["request"]["_omitted"] is True for row in writes)
        assert all("plain-token-value" not in row["detail"] and "kv-plain-value" not in row["detail"] for row in logs)
    _assert_no_open_sessions(pg_dsn)


async def test_webhook_audit_event_survives_restart_without_a_full_snapshot(
    pg_dsn: str, fixed_key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """公开 Webhook 入口的 202 不整份落盘、只落 audit：中间件为这次写请求记的审计事件只靠 L1 快照落库，重启后要从
    快照恢复得回来；其余命名空间这一拍一行不写（版本号不动），后台同步跑完也不补一份整盘。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    fake = FakeGit()
    fake.stub("api")
    app = _postgres_app(pg_dsn, fake)

    def _versions() -> dict[str, int]:
        rows = _rows(pg_dsn, "SELECT namespace, version FROM core_domain_snapshots")
        return {row["namespace"]: int(row["version"]) for row in rows}

    async with running(app), new_client(app) as client:
        await create_project(client, "pg-hook")
        base = "/api/v1/projects/pg-hook"
        repo = (await client.post(f"{base}/repos", json={"url": repo_url("api")})).json()
        version = (await client.post(
            f"{base}/versions", json={"name": "v1", "anchors": [{"repoId": repo["id"], "ref": "main"}]}
        )).json()
        enabled = (await client.post(f"{base}/versions/{version['id']}/hooks/{repo['id']}")).json()
        hook, secret = enabled["hook"], enabled["secret"]
        before = _versions()
        assert set(before) == {"__runtime__", *DatabasePersistenceManager.SERVICE_NAMES}
        accepted = await client.post(hook["url"], headers={"X-Webhook-Token": secret})
        assert (accepted.status_code, accepted.json()) == (
            202,
            {"accepted": True, "coalesced": False},
        ), accepted.text
        await _drain(app)
        after = _versions()
    _assert_no_open_sessions(pg_dsn)
    assert after["audit"] == before["audit"] + 1, "202 之后只落 audit 这一行"
    untouched = {ns: v for ns, v in after.items() if ns != "audit"}
    assert untouched == {ns: v for ns, v in before.items() if ns != "audit"}, "其余命名空间一行不写"

    # 模拟重启：全新运行时从快照恢复，这次调用的审计事件还在，且是匿名的（没记到默认管理员名下）
    restarted = _postgres_app(pg_dsn)
    async with running(restarted):
        events = [
            e
            for e in restarted.state.runtime.core.audit.list_events(limit=1000)
            if e.resource == hook["url"]
        ]
    _assert_no_open_sessions(pg_dsn)
    assert [(e.action, e.actor, e.tenant_id, e.decision, e.reason) for e in events] == [
        (f"POST {hook['url']}", "anonymous", "t-1", "allow", "status=202")
    ]


def test_delete_project_purges_the_config_tables(pg_dsn: str, fixed_key: str) -> None:
    fake = FakeGit()
    fake.stub("api")
    with AsgiTestClient(_postgres_app(pg_dsn, fake)) as client:
        client.post("/api/v1/projects", json={"name": "PG", "key": "pg-del"})
        base = "/api/v1/projects/pg-del"
        secret = client.post(f"{base}/secrets", json={"name": "tok", "origin": "https://10.0.8.7", "secret": "x"}).json()
        repo = client.post(f"{base}/repos", json={"url": repo_url("api"), "secretId": secret["id"]}).json()
        client.post(f"{base}/versions", json={"name": "v1", "anchors": [{"repoId": repo["id"], "ref": "main"}]})
        client.post(f"{base}/secrets", json={"name": "loose", "origin": "https://10.0.8.7", "secret": "x"})
        client.post(f"{base}/secrets", json={"name": "db", "kind": "kv", "items": [{"key": "password", "value": "x"}]})
        assert _counts(pg_dsn, "pg-del") == {
            "core_project_secrets": 2,
            "core_project_secret_kvs": 1,
            "core_project_repos": 1,
            "core_project_versions": 1,
        }

        deleted = client.delete("/api/v1/projects/pg-del")
        assert (deleted.status_code, deleted.json()) == (200, {"deleted": "pg-del", "name": "PG"})
        assert _counts(pg_dsn, "pg-del") == dict.fromkeys(TABLES, 0)
        assert client.get("/api/v1/projects/pg-del").status_code == 404
    _assert_no_open_sessions(pg_dsn)
    with AsgiTestClient(_postgres_app(pg_dsn)) as client:  # 重启后不会从旧快照里回来
        assert client.get("/api/v1/projects/pg-del/secrets").status_code == 404
        assert _counts(pg_dsn, "pg-del") == dict.fromkeys(TABLES, 0)


def test_failed_purge_keeps_the_project_and_returns_503(pg_dsn: str, fixed_key: str) -> None:
    fake = FakeGit()
    fake.stub("api")
    with AsgiTestClient(_postgres_app(pg_dsn, fake)) as client:
        client.post("/api/v1/projects", json={"name": "PG", "key": "pg-keep"})
        base = "/api/v1/projects/pg-keep"
        repo = client.post(f"{base}/repos", json={"url": repo_url("api")}).json()
        client.post(f"{base}/versions", json={"name": "v1", "anchors": [{"repoId": repo["id"], "ref": "main"}]})
        before = _counts(pg_dsn, "pg-keep")

        # 清表的第二条语句失败：第一条（删版本）必须整体回滚
        store = client.app.state.runtime.core.project_config._store

        def broken(tenant_id: str, project_id: str) -> list[tuple[str, list[Any]]]:
            return [
                ("DELETE FROM core_project_versions WHERE tenant_id = ? AND project_id = ?", [tenant_id, project_id]),
                ("DELETE FROM core_project_repos WHERE no_such_column = ?", [1]),
            ]

        store._purge_statements = broken  # type: ignore[method-assign]
        resp = client.delete("/api/v1/projects/pg-keep")
        assert (resp.status_code, resp.json()["code"]) == (503, "project_config_unavailable")
        assert "no_such_column" not in resp.text
        assert client.get("/api/v1/projects/pg-keep").status_code == 200  # 项目保持不变
        assert _counts(pg_dsn, "pg-keep") == before


def test_postgres_outage_is_reported_never_swallowed(postgres_test_dsn: str, fixed_key: str) -> None:
    unreachable = postgres_test_dsn.rsplit("/", 1)[0] + "/wharttest_missing_db"
    app = create_app(database_url=unreachable)
    with AsgiTestClient(app) as client:
        assert client.get("/api/health").json()["projectConfig"]["backend"] == "postgresql"
        assert client.post("/api/v1/projects", json={"name": "PG", "key": "pg-down"}).status_code == 200
        base = "/api/v1/projects/pg-down"
        reads = [client.get(f"{base}/secrets"), client.get(f"{base}/repos"), client.get(f"{base}/versions")]
        writes = [
            client.post(f"{base}/secrets", json={"name": "k", "origin": "https://10.0.8.7", "secret": "x"}),
            client.post(f"{base}/repos", json={"url": repo_url("api")}),
            client.post(f"{base}/versions", json={"name": "v"}),
            client.post(f"{base}/repos/refs"),
        ]
        for resp in (*reads, *writes):
            assert (resp.status_code, resp.json()["code"]) == (503, "project_config_unavailable"), resp.text
        # 绝不静默退回内存：再读仍是 503，而不是「空列表」
        assert client.get(f"{base}/secrets").status_code == 503


# ----------------------------------------------------------------------
# 服务层：两种 store 语义一致
# ----------------------------------------------------------------------
async def test_lifecycle_is_identical_on_both_stores(service: CoreProjectConfigService) -> None:
    fake: FakeGit = service.fake  # type: ignore[attr-defined]
    secret = await service.create_secret(T, P, ACTOR, {"name": "tok", "origin": "https://10.0.8.7", "secret": "plain-token-value"})
    api = await service.create_repo(T, P, ACTOR, {"url": repo_url("api"), "secretId": secret["id"], "description": "d"})
    web = await service.create_repo(T, P, ACTOR, {"url": repo_url("web")})
    version = await service.create_version(
        T, P, ACTOR, {"name": "v1", "anchors": [{"repoId": api["id"], "ref": "main"}, {"repoId": web["id"], "ref": "feature"}]}
    )
    assert [(a["repoName"], a["ref"], a["sha"]) for a in version["anchors"]] == [
        ("api", "refs/heads/main", sha("a")),
        ("web", "refs/heads/feature", sha("b")),
    ]
    assert (await service.list_secrets(T, P))[0]["referencedBy"] == [{"repoId": api["id"], "repoName": "api"}]

    fake.repos["api"].advance("main", sha("c"))
    synced = await service.sync_version(T, P, version["id"])
    assert synced["failed"] == 0
    api_row = next(r for r in await service.list_repos(T, P) if r["id"] == api["id"])
    assert (api_row["syncStatus"], api_row["credential"]["name"]) == ("ok", "tok")
    moved = await service.list_versions(T, P)
    assert [a["sha"] for a in moved[0]["anchors"]] == [sha("c"), sha("b")]  # 进行中锚点随同步前移

    locked = await service.lock_version(T, P, ACTOR, version["id"])
    assert (locked["status"], locked["lockedByName"]) == ("locked", "管理员")
    fake.repos["api"].advance("main", sha("e"))
    other = await service.create_version(
        T,
        P,
        ACTOR,
        {"name": "v2", "anchors": [{"repoId": api["id"], "ref": "main"}, {"repoId": web["id"], "ref": "feature"}]},
    )
    assert (await service.sync_version(T, P, other["id"]))["failed"] == 0  # 进行中的另一个版本照常同步
    fake.repos["web"].mode = "auth"
    failed = await service.sync_version(T, P, other["id"])
    assert failed["failed"] == 1
    web_row = next(r for r in await service.list_repos(T, P) if r["id"] == web["id"])
    assert (web_row["syncStatus"], web_row["syncError"]["code"]) == ("failed", "remote_auth_required")
    locked_item = next(v for v in await service.list_versions(T, P) if v["id"] == version["id"])
    assert [a["sha"] for a in locked_item["anchors"]] == [sha("c"), sha("b")]  # 已锁定不受影响
    assert (await service.archive_version(T, P, other["id"]))["status"] == "archived"

    assert (await service.release_version(T, P, version["id"]))["status"] == "released"
    assert (await service.archive_version(T, P, version["id"]))["status"] == "archived"
    await service.update_repo(T, P, ACTOR, api["id"], {"name": "renamed"})
    frozen = next(v for v in await service.list_versions(T, P) if v["id"] == version["id"])
    assert frozen["anchors"][0]["repoName"] == "api"  # 离开进行中后冻结

    unlinked = await service.delete_repo(T, P, api["id"])
    assert (unlinked["deleted"], unlinked["affectedVersions"]) == (api["id"], [])
    stale = next(v for v in await service.list_versions(T, P) if v["id"] == version["id"])["anchors"][0]
    assert (stale["repoId"], stale["repoName"], stale["repoUrl"]) == (None, "api", repo_url("api"))
    assert (await service.delete_secret(T, P, secret["id"])) == {"deleted": secret["id"], "name": "tok"}

    service.clock.now += remote.COMBO_COOLDOWN_S + 1  # type: ignore[attr-defined]  # 冷却结束
    fake.repos["web"].mode = "ok"
    fake.repos["web"].advance("main", sha("f"))
    fresh = await service.create_version(T, P, ACTOR, {"name": "v3", "anchors": [{"repoId": web["id"], "ref": "main"}]})
    assert (await service.sync_version(T, P, fresh["id"]))["failed"] == 0
    await service.purge_project(T, P)
    assert (await service.list_secrets(T, P), await service.list_repos(T, P), await service.list_versions(T, P)) == ([], [], [])
    with pytest.raises(ServiceError) as excinfo:
        await service.sync_version(T, P, fresh["id"])
    assert excinfo.value.code == "version_not_found"


async def test_nul_is_rejected_by_both_stores(service: CoreProjectConfigService) -> None:
    for call, expected in (
        (service.create_secret(T, P, ACTOR, {"name": "a\x00b", "origin": "https://10.0.8.7", "secret": "x"}), "invalid_name"),
        (service.create_secret(T, P, ACTOR, {"name": "ok", "origin": "https://10.0.8.7", "secret": "x", "description": "a\x00b"}), "invalid_description"),
        (service.create_secret(T, P, ACTOR, {"name": "ok", "origin": "https://10.0.8.7", "secret": "x", "username": "a\x00b"}), "invalid_username"),
        (service.create_repo(T, P, ACTOR, {"url": repo_url("api"), "name": "a\x00b"}), "invalid_name"),
        (service.create_version(T, P, ACTOR, {"name": "a\x00b"}), "invalid_name"),
        (service.create_version(T, P, ACTOR, {"name": "ok", "note": "a\x00b"}), "invalid_note"),
    ):
        with pytest.raises(ServiceError) as excinfo:
            await call
        assert (excinfo.value.code, excinfo.value.http_status) == (expected, 400)
    # 绕过服务层直接写行：两个 store 都在进 SQL 之前拒掉 NUL
    with pytest.raises(ValueError):
        service._store.insert_secret(
            {"id": "sec-nul", "tenant_id": T, "project_id": P, "name": "a\x00b", "origin": "https://10.0.8.7", "secret_enc": "v1:0123abcd:AAAA:BBBB", "created_by": "u", "created_at": "2026-11-26T10:00:00+00:00", "updated_at": "2026-11-26T10:00:00+00:00"}
        )
    assert await service.list_secrets(T, P) == []


async def test_unprintable_ids_are_not_found_on_both_stores(
    service: CoreProjectConfigService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """按路径 id 取行的入口先校验 id 的形态：含 NUL 等不可打印字符一律 404 ``<entity>_not_found``、不进存储、不出站。
    内存实现按字符串比较本来也是 404；PG 实现会在建连前抛 ``ValueError``（不在服务层的映射表里）→ 接口 500。"""
    fake: FakeGit = service.fake  # type: ignore[attr-defined]
    api = await service.create_repo(T, P, ACTOR, {"url": repo_url("api")})
    await service.create_secret(T, P, ACTOR, {"name": "tok", "origin": "https://10.0.8.7", "secret": "x"})
    version = await service.create_version(T, P, ACTOR, {"name": "v1", "anchors": [{"repoId": api["id"], "ref": "main"}]})
    outbound = len(fake.requests)
    reached: list[Any] = []
    for name in ("get_secret", "delete_secret", "get_repo", "get_version"):
        original = getattr(service._store, name)

        def spy(*args: Any, _original: Any = original) -> Any:
            reached.extend(args)
            return _original(*args)

        monkeypatch.setattr(service._store, name, spy)

    def probes(bad: str) -> list[tuple[Any, str]]:
        return [
            (service.update_secret(T, P, ACTOR, bad, {"name": "x"}), "secret_not_found"),
            (service.delete_secret(T, P, bad), "secret_not_found"),
            (service.update_repo(T, P, ACTOR, bad, {"name": "x"}), "repo_not_found"),
            (service.delete_repo(T, P, bad), "repo_not_found"),
            (service.sync_version(T, P, bad), "version_not_found"),
            (service.enable_version_hook(T, P, ACTOR, bad, "repo-x"), "version_not_found"),
            (service.disable_version_hook(T, P, bad, "repo-x"), "version_not_found"),
            (service.update_version(T, P, ACTOR, bad, {"name": "x"}), "version_not_found"),
            (service.version_anchors(T, P, bad), "version_not_found"),
            (service.lock_version(T, P, ACTOR, bad), "version_not_found"),
            (service.unlock_version(T, P, bad), "version_not_found"),
            (service.release_version(T, P, bad), "version_not_found"),
            (service.archive_version(T, P, bad), "version_not_found"),
            (service.delete_version(T, P, bad), "version_not_found"),
        ]

    for bad in ("x\x00y", "\x1b[31m", "x\x7f", "x​y", "x­y"):
        for call, code in probes(bad):
            with pytest.raises(ServiceError) as excinfo:
                await call
            assert (excinfo.value.code, excinfo.value.http_status) == (code, 404)
    assert reached == [], "带不可打印字符的 id 不进存储"
    assert len(fake.requests) == outbound
    repo, stored = await asyncio.to_thread(service._store.get_repo, T, P, api["id"]), await asyncio.to_thread(
        service._store.get_version, T, P, version["id"]
    )
    assert (repo["rev"], stored["rev"], stored["status"]) == (0, 0, "active")


async def test_unique_indexes_report_conflicts_on_both_stores(service: CoreProjectConfigService) -> None:
    def secret_row(name: str, row_id: str) -> dict[str, Any]:
        return {"id": row_id, "tenant_id": T, "project_id": P, "name": name, "origin": "https://10.0.8.7", "secret_enc": "v1:0123abcd:AAAA:BBBB", "created_by": "u", "created_at": "2026-11-26T10:00:00+00:00", "updated_at": "2026-11-26T10:00:00+00:00"}

    await asyncio.to_thread(service._store.insert_secret, secret_row("Prod", "sec-1"))
    with pytest.raises(UniqueConflict) as excinfo:
        await asyncio.to_thread(service._store.insert_secret, secret_row("PROD", "sec-2"))
    assert (excinfo.value.entity, excinfo.value.constraint) == ("secret", "name")
    # 服务层映射成 409 *_conflict
    with pytest.raises(ServiceError) as mapping:
        await service.create_secret(T, P, ACTOR, {"name": "prod", "origin": "https://10.0.8.7", "secret": "x"})
    assert (mapping.value.code, mapping.value.http_status) == ("secret_name_conflict", 409)


async def test_version_edit_is_guarded_by_the_open_time_rev_on_both_stores(service: CoreProjectConfigService) -> None:
    """编辑保存的并发保护（WHTEST-553）在内存 / PG 两个 store 上同一组断言：带旧 ``rev`` 改名 / 改备注 → 409 ``version_stale``
    且一行不写（库里的 rev 不动）；带正确 ``rev`` → 成功且 rev 加一；不带 → 照旧；并发两次带同一个 ``rev`` 的编辑只有一个成功
    （另一个 409 ``version_stale``），rev 只加一——写入本身带 ``rev`` 条件，不是「先查后写」。"""
    api = await service.create_repo(T, P, ACTOR, {"url": repo_url("api")})
    version = await service.create_version(T, P, ACTOR, {"name": "v1", "anchors": [{"repoId": api["id"], "ref": "main"}]})
    vid = version["id"]
    assert version["rev"] == 0

    async def stored_rev() -> int:
        return (await asyncio.to_thread(service._store.get_version, T, P, vid))["rev"]

    await service.update_version(T, P, ACTOR, vid, {"note": "theirs", "rev": 0})  # 另一个人先保存
    assert await stored_rev() == 1
    for body in ({"name": "mine"}, {"note": "mine"}):
        with pytest.raises(ServiceError) as excinfo:
            await service.update_version(T, P, ACTOR, vid, {**body, "rev": 0})
        assert (excinfo.value.code, excinfo.value.http_status, excinfo.value.data) == ("version_stale", 409, {})
    current = (await service.list_versions(T, P))[0]
    assert (current["name"], current["note"], current["rev"]) == ("v1", "theirs", 1), "撞 409 时一行不写"

    saved = await service.update_version(T, P, ACTOR, vid, {"note": "mine", "rev": 1})
    assert (saved["note"], saved["rev"]) == ("mine", 2)
    legacy = await service.update_version(T, P, ACTOR, vid, {"note": "legacy"})  # 不带 rev：照旧
    assert (legacy["note"], legacy["rev"]) == ("legacy", 3)

    # 并发两次带同一个 rev 的编辑：不论谁先落库，只有一个成功；另一个要么入口就发现 rev 不一致，要么写入时 CAS 撞上。
    results = await asyncio.gather(
        service.update_version(T, P, ACTOR, vid, {"note": "a", "rev": 3}),
        service.update_version(T, P, ACTOR, vid, {"note": "b", "rev": 3}),
        return_exceptions=True,
    )
    errors = [result for result in results if isinstance(result, ServiceError)]
    done = [result for result in results if not isinstance(result, ServiceError)]
    assert len(done) == 1 and done[0]["rev"] == 4
    assert [(error.code, error.http_status) for error in errors] == [("version_stale", 409)]
    final = (await service.list_versions(T, P))[0]
    assert (final["note"], final["rev"]) == (done[0]["note"], 4)
    assert await stored_rev() == 4


async def _parked_anchor_edit(
    service: CoreProjectConfigService, fake: GatedGit, version_id: str, body: dict[str, Any]
) -> tuple[asyncio.Task[dict[str, Any]], Gate]:
    """把「带 anchors 的编辑」停在它自己的出站解析里：``body`` 的锚点换成仓库 ``web``（闸门只拦这个仓库的请求），此刻编辑已读过版本
    （进行中）、还没落库。返回 ``(请求任务, 闸门)``：另一个写入（锁定解析的是 ``api``、只改备注的保存不出网）不经闸门、先落库，
    再 ``gate.release()`` 放行编辑——顺序由闸门钉死，不靠 sleep 猜时序。"""
    gate = fake.gate("web")
    task = asyncio.create_task(service.update_version(T, P, ACTOR, version_id, body))
    await gate.parked()
    return task, gate


async def test_version_cas_failures_report_the_real_reason_on_both_stores(service: CoreProjectConfigService) -> None:
    """WHTEST-568：编辑落库的条件写入（``status + rev``）撞上后重读这一行，按真实原因报——每个码只用自己的静态文案：
    出网解析期间被锁定 → 409 ``version_state_conflict``「版本当前状态不允许该操作」；期间被别人改了备注 → 409 ``version_stale``
    「这个版本已被别人修改…」。带不带 ``rev`` 同一个码、同一句话（修前带 ``rev`` 的一律 ``version_stale``、不带的报
    ``version_state_conflict`` 却复用 version_stale 的文案）；两种 store 语义一致，撞 409 时一行不写。"""
    fake: GatedGit = service.fake  # type: ignore[attr-defined]
    api = await service.create_repo(T, P, ACTOR, {"url": repo_url("api")})
    web = await service.create_repo(T, P, ACTOR, {"url": repo_url("web")})
    anchors = [{"repoId": api["id"], "ref": "main"}]
    state_conflict = ("version_state_conflict", 409, "版本当前状态不允许该操作")
    stale = ("version_stale", 409, "这个版本已被别人修改，请载入最新内容后再保存")
    for index, extra in enumerate(({}, {"rev": 0})):
        # 被锁定：编辑停在出站解析里，锁定（解析 api，不经闸门）先落库 → 放行后编辑的条件写入撞上 status。
        locked = await service.create_version(T, P, ACTOR, {"name": f"lock-{index}", "note": "opened", "anchors": anchors})
        mine, gate = await _parked_anchor_edit(
            service, fake, locked["id"], {"note": "mine", "anchors": [{"repoId": web["id"], "ref": "main"}], **extra}
        )
        assert (await service.lock_version(T, P, ACTOR, locked["id"]))["status"] == "locked"
        gate.release()
        with pytest.raises(ServiceError) as excinfo:
            await mine
        assert (excinfo.value.code, excinfo.value.http_status, excinfo.value.message) == state_conflict, extra
        row = await asyncio.to_thread(service._store.get_version, T, P, locked["id"])
        assert (row["status"], row["note"]) == ("locked", "opened"), "撞 409 时一行不写"
        # 被别人改了备注：编辑停在出站解析里，另一个只改备注的保存（不出网）先落库 → 放行后编辑的条件写入撞上 rev。
        edited = await service.create_version(T, P, ACTOR, {"name": f"note-{index}", "note": "opened", "anchors": anchors})
        mine, gate = await _parked_anchor_edit(
            service, fake, edited["id"], {"note": "mine", "anchors": [{"repoId": web["id"], "ref": "main"}], **extra}
        )
        await service.update_version(T, P, ACTOR, edited["id"], {"note": "theirs", "rev": 0})
        gate.release()
        with pytest.raises(ServiceError) as excinfo:
            await mine
        assert (excinfo.value.code, excinfo.value.http_status, excinfo.value.message) == stale, extra
        row = await asyncio.to_thread(service._store.get_version, T, P, edited["id"])
        assert (row["status"], row["note"], row["rev"]) == ("active", "theirs", 1), "别人的备注原样保留"


async def test_transition_cas_failures_report_the_real_reason_on_both_stores(
    service: CoreProjectConfigService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """迁移路径（这里是从进行中归档）的条件写入撞上后同样重读这一行、按真实原因报：归档停在它落库的那一步（``_io`` 的闸门），期间版本被锁定
    → 放行后 409 ``version_state_conflict``（状态已变）；期间被别人改了备注 / 同步前移了锚点 → 409 ``version_stale``（仍是进行中、只是被别人改过——
    确认框里没有「保存」，文案由前端换成确认框自己的说法）。撞 409 时一行不写：归档没有落库。两种 store 语义一致。"""
    api = await service.create_repo(T, P, ACTOR, {"url": repo_url("api")})
    anchors = [{"repoId": api["id"], "ref": "main"}]
    writers = (
        (
            lambda version_id: service.lock_version(T, P, ACTOR, version_id),
            ("version_state_conflict", 409, "版本当前状态不允许该操作"),
            ("locked", "opened", 1),
        ),
        (
            lambda version_id: service.update_version(T, P, ACTOR, version_id, {"note": "theirs", "rev": 0}),
            ("version_stale", 409, "这个版本已被别人修改，请载入最新内容后再保存"),
            ("active", "theirs", 1),
        ),
    )
    for index, (other, expected, after) in enumerate(writers):
        version = await service.create_version(
            T, P, ACTOR, {"name": f"archive-{index}", "note": "opened", "anchors": anchors}
        )
        gate: IoGate = _gate_io(monkeypatch, service, "update_version")  # 第一次进来的写是归档的条件写入：停住
        archive = asyncio.create_task(service.archive_version(T, P, version["id"]))
        await gate.parked()
        await other(version["id"])  # 另一个写入先落库（它的条件写入是第二次进来，闸门已放行过）
        gate.release()
        with pytest.raises(ServiceError) as excinfo:
            await archive
        assert (excinfo.value.code, excinfo.value.http_status, excinfo.value.message) == expected, index
        row = await asyncio.to_thread(service._store.get_version, T, P, version["id"])
        assert (row["status"], row["note"], row["rev"], row["archived_at"]) == (*after, None), "撞 409 时归档一行不写"


# ----------------------------------------------------------------------
# 主密钥文件丢失：拒绝生成新密钥（missing）
# ----------------------------------------------------------------------
def test_missing_key_file_after_restart_never_generates_a_new_key(pg_dsn: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    monkeypatch.delenv("WHARTTEST_SECRET_KEY", raising=False)
    key_file = storage / "keys" / KEY_FILE_NAME
    fake = FakeGit()
    fake.stub("api")
    with AsgiTestClient(_postgres_app(pg_dsn, fake)) as client:  # 首次使用：表空 → 生成密钥文件
        client.post("/api/v1/projects", json={"name": "PG", "key": "pg-key"})
        base = "/api/v1/projects/pg-key"
        secret = client.post(f"{base}/secrets", json={"name": "tok", "origin": "https://10.0.8.7", "secret": "plain-token-value"})
        assert secret.status_code == 201
        repo = client.post(f"{base}/repos", json={"url": repo_url("api"), "secretId": secret.json()["id"]})
        assert repo.status_code == 201
        version = client.post(
            f"{base}/versions", json={"name": "v1", "anchors": [{"repoId": repo.json()["id"], "ref": "main"}]}
        )
        assert version.status_code == 201
        assert key_file.is_file() and len(key_file.read_bytes()) == 32
    _assert_no_open_sessions(pg_dsn)
    key_file.unlink()  # 数据卷里的密钥文件丢了
    # 主密钥是进程内单例（secretbox 的登记表）：同进程里模拟「重启」要连登记表一起换掉，否则读到的还是缓存的那把
    monkeypatch.setattr(secretbox, "_MASTER_KEYS", secretbox._MasterKeyRegistry())

    with AsgiTestClient(_postgres_app(pg_dsn, fake)) as client:
        assert client.get("/api/health").json()["projectConfig"]["secretKeySource"] == "pending"
        listed = client.get("/api/v1/projects/pg-key/secrets")
        assert listed.status_code == 200 and listed.json()["items"][0]["decryptable"] is False  # 如实标「无法解密」
        state = client.get("/api/health").json()["projectConfig"]
        assert (state["secretKeySource"], state["secretKeyId"]) == ("missing", None)
        base = "/api/v1/projects/pg-key"
        writes = [
            client.post(f"{base}/secrets", json={"name": "new", "origin": "https://10.0.8.7", "secret": "x"}),
            client.post(f"{base}/repos", json={"url": repo_url("api2")}),
            client.post(f"{base}/versions/{version.json()['id']}/sync"),
            client.post(f"{base}/repos/refs"),
        ]
        for resp in writes:
            assert (resp.status_code, resp.json()["code"]) == (503, "secret_key_unavailable"), resp.text
        assert not key_file.exists(), "有密文却没有密钥时绝不生成新密钥"
        assert client.get(f"{base}/repos").json()["total"] == 1  # 没有回退明文，也没有落库任何新行
    _assert_no_open_sessions(pg_dsn)


def test_missing_key_file_with_only_kv_ciphertext_never_generates_a_new_key(
    pg_dsn: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """「表是否为空」要把键值对密文表也算上：库里只有键值对密文、密钥文件丢了，同样 ``missing``、绝不生成新钥——
    否则这种环境会静默换一把主密钥，已有的条目全部解不开而没人知道。"""
    storage = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    monkeypatch.delenv("WHARTTEST_SECRET_KEY", raising=False)
    key_file = storage / "keys" / KEY_FILE_NAME
    with AsgiTestClient(_postgres_app(pg_dsn, FakeGit())) as client:
        client.post("/api/v1/projects", json={"name": "PG", "key": "pg-kv-key"})
        kv = client.post(
            "/api/v1/projects/pg-kv-key/secrets",
            json={"name": "db", "kind": "kv", "items": [{"key": "password", "value": "kv-plain-value"}]},
        )
        assert kv.status_code == 201 and key_file.is_file()
    _assert_no_open_sessions(pg_dsn)
    key_file.unlink()
    monkeypatch.setattr(secretbox, "_MASTER_KEYS", secretbox._MasterKeyRegistry())

    with AsgiTestClient(_postgres_app(pg_dsn, FakeGit())) as client:
        base = "/api/v1/projects/pg-kv-key"
        listed = client.get(f"{base}/secrets").json()["items"]
        assert [(item["decryptable"], item["keys"], item["itemCount"]) for item in listed] == [(False, None, None)]
        state = client.get("/api/health").json()["projectConfig"]
        assert (state["secretKeySource"], state["secretKeyId"]) == ("missing", None)
        for resp in (
            client.post(f"{base}/secrets", json={"name": "new", "kind": "kv", "items": [{"key": "a", "value": "b"}]}),
            client.post(f"{base}/secrets", json={"name": "tok", "origin": "https://10.0.8.7", "secret": "x"}),
        ):
            assert (resp.status_code, resp.json()["code"]) == (503, "secret_key_unavailable"), resp.text
        assert not key_file.exists(), "有密文却没有密钥时绝不生成新密钥"
        assert client.get(f"{base}/secrets").json()["total"] == 1
    _assert_no_open_sessions(pg_dsn)



# ----------------------------------------------------------------------
# 删除项目 ↔ 并发创建：PG 下每次存储调用都在工作线程里，交错是真实的
# （内存模式的完整交错矩阵见 tests/test_project_config_delete_race.py）
# ----------------------------------------------------------------------
NONE = dict.fromkeys(TABLES, 0)
RACE_ENTITIES = ["secret", "kv", "repo", "version"]
FLOOD_ENTITIES = ["secret", "repo", "version"]  # 数量上限的洪泛用例按 ``_bodies`` 的实体名造请求体（两类密文的混合洪泛在内存模式那条）


def _thread_gate(monkeypatch: pytest.MonkeyPatch, obj: Any, name: str) -> Gate:
    """把 ``obj.name`` 包一层闸：工作线程执行到它时停住，直到放行。"""
    gate = Gate()
    original = getattr(obj, name)

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        gate.hold()
        return original(*args, **kwargs)

    monkeypatch.setattr(obj, name, wrapped)
    return gate


async def _race_create(
    app: Any, client: Any, monkeypatch: pytest.MonkeyPatch, entity: str, park: str
) -> tuple[asyncio.Task[httpx.Response], Gate, Any]:
    """建项目与前置行，发出创建请求并停在 ``park`` 处；返回 ``(请求任务, 闸门, 实体)``。

    ``before-write``：仓库 / 版本停在出站解析里、两类密文停在加密（都是写库前的最后一个工作线程调用）；
    ``in-write``：``insert_*`` 已交出去、尚未执行。
    """
    service = app.state.runtime.core.project_config
    fake: GatedGit = service._outbound._transport.handler  # type: ignore[attr-defined]
    spec = ENTITIES[entity]
    await create_project(client, PROJECT)
    fake.stub("api")
    ctx = await spec.prerequisites(client)
    if park == "in-write":
        gate = _thread_gate(monkeypatch, service._store, spec.insert)
    elif entity in ("secret", "kv"):
        gate = _thread_gate(monkeypatch, service._secret_box, "encrypt")
    else:
        gate = fake.gate("api")
    task = asyncio.create_task(client.post(f"{BASE}/{spec.segment}", json=spec.body(ctx)))
    await gate.parked()
    return task, gate, spec


async def _blocked(task: asyncio.Task[Any]) -> bool:
    """被挡住的任务 0.5 秒内不会自己结束（只用来断言「没结束」：没被挡住的请求这时早已返回）。"""
    done, _pending = await asyncio.wait({task}, timeout=0.5)
    return task not in done


@pytest.mark.parametrize("entity", RACE_ENTITIES)
async def test_create_parked_before_its_write_is_dropped_once_the_project_is_deleted(
    pg_dsn: str, fixed_key: str, monkeypatch: pytest.MonkeyPatch, entity: str
) -> None:
    """创建停在写库之前（工作线程里），项目先被删、同名重建，再放行：创建 404、三张表零行，新项目不继承旧配置。"""
    fake = GatedGit()
    app = _postgres_app(pg_dsn, fake)
    async with running(app), new_client(app) as client:
        task, gate, spec = await _race_create(app, client, monkeypatch, entity, "before-write")

        assert (await client.delete(BASE)).status_code == 200
        await create_project(client, PROJECT)  # 同名重建：另一个项目
        gate.release()

        resp = await asyncio.wait_for(task, 15)
        assert (resp.status_code, resp.json()["code"]) == (404, "project_not_found"), resp.text
        assert _counts(pg_dsn, PROJECT) == NONE, "PG 里留下了指向已删项目的孤儿行"
        fresh = await spec.create(client, {}, fresh=True)
        assert fresh.status_code == 201, fresh.text
        assert _counts(pg_dsn, PROJECT)[f"core_project_{spec.table}"] == 1
    _assert_no_open_sessions(pg_dsn)


@pytest.mark.parametrize("entity", RACE_ENTITIES)
async def test_create_already_writing_holds_the_mutex_so_the_delete_waits_then_clears_it(
    pg_dsn: str, fixed_key: str, monkeypatch: pytest.MonkeyPatch, entity: str
) -> None:
    """创建的 ``insert_*`` 已交到工作线程（尚未执行）时删除到：删除等互斥区；创建先 201，删除随后把它清掉。"""
    fake = GatedGit()
    app = _postgres_app(pg_dsn, fake)
    async with running(app), new_client(app) as client:
        task, gate, _spec = await _race_create(app, client, monkeypatch, entity, "in-write")

        deleting = asyncio.create_task(client.delete(BASE))
        assert await _blocked(deleting), "删除在创建写库期间就越过了清表"
        gate.release()

        created = await asyncio.wait_for(task, 15)
        assert created.status_code == 201, created.text
        assert (await asyncio.wait_for(deleting, 15)).status_code == 200
        assert _counts(pg_dsn, PROJECT) == NONE
        assert (await client.get(BASE)).status_code == 404
    _assert_no_open_sessions(pg_dsn)


@pytest.mark.parametrize("entity", RACE_ENTITIES)
async def test_create_arriving_while_the_delete_is_purging_waits_then_gets_404(
    pg_dsn: str, fixed_key: str, monkeypatch: pytest.MonkeyPatch, entity: str
) -> None:
    """删除的清表已交到工作线程（尚未执行）时创建到：创建等互斥区，删除结束后得到 404，一行不写。"""
    fake = GatedGit()
    app = _postgres_app(pg_dsn, fake)
    async with running(app), new_client(app) as client:
        await create_project(client, PROJECT)
        fake.stub("api")
        spec = ENTITIES[entity]
        ctx = await spec.prerequisites(client)
        purge = _thread_gate(monkeypatch, app.state.runtime.core.project_config._store, "purge_project")
        deleting = asyncio.create_task(client.delete(BASE))
        await purge.parked()

        task = asyncio.create_task(client.post(f"{BASE}/{spec.segment}", json=spec.body(ctx)))
        assert await _blocked(task), "创建抢在清表之前写库，随后会被留下"
        purge.release()

        assert (await asyncio.wait_for(deleting, 15)).status_code == 200
        resp = await asyncio.wait_for(task, 15)
        assert (resp.status_code, resp.json()["code"]) == (404, "project_not_found"), resp.text
        assert _counts(pg_dsn, PROJECT) == NONE
    _assert_no_open_sessions(pg_dsn)


# ----------------------------------------------------------------------
# 写库互斥的补强（合并守护修复轮 2）：PG 下每次存储调用都在工作线程里，交错是真实的。
# 数量上限与「版本落库 ↔ 解除关联」的场景函数与内存模式共用（tests/test_project_config_write_race.py）；
# 删除项目原子性的内存模式矩阵见 tests/test_project_config_delete_steps.py。
# ----------------------------------------------------------------------
SECRET_BODY = {"name": "tok", "origin": "https://10.0.8.7", "secret": "plain-token-value"}


def _down(*_args: Any, **_kwargs: Any) -> None:
    raise StoreUnavailable("down")


def _exploded(project_id: str) -> dict[str, Any]:
    raise RuntimeError("identity exploded")


def _pg_harness(monkeypatch: pytest.MonkeyPatch, app: Any) -> Harness:
    service = app.state.runtime.core.project_config
    return Harness(service, _blocked, lambda name: _thread_gate(monkeypatch, service._store, name))


async def _seed_config(client: Any) -> None:
    """一密钥 / 一键值对密文 / 一带凭据的仓库 / 一锚定该仓库的版本（经接口落库）。"""
    secret = await client.post(f"{BASE}/secrets", json=SECRET_BODY)
    kv = await client.post(
        f"{BASE}/secrets", json={"name": "db", "kind": "kv", "items": [{"key": "password", "value": "kv-plain-value"}]}
    )
    repo = await client.post(f"{BASE}/repos", json={"url": repo_url("api"), "secretId": secret.json()["id"]})
    version = await client.post(
        f"{BASE}/versions", json={"name": "v1", "anchors": [{"repoId": repo.json()["id"], "ref": "main"}]}
    )
    assert [resp.status_code for resp in (secret, kv, repo, version)] == [201, 201, 201, 201], [
        resp.text for resp in (secret, kv, repo, version)
    ]


def _full_rows(dsn: str) -> dict[str, list[dict[str, Any]]]:
    """四张表里本项目的整行（按 id 排序）：写回必须逐列原样。"""
    return {
        table: _rows(
            dsn, f"SELECT * FROM {table} WHERE tenant_id = ? AND project_id = ? ORDER BY id", (T, PROJECT)
        )
        for table in TABLES
    }


async def _until_purged(dsn: str) -> None:
    """等到清表真的提交（它在线程里，不受取消影响）。"""
    deadline = time.monotonic() + 15
    while _counts(dsn, PROJECT) != NONE:
        assert time.monotonic() < deadline, "清表没有提交"
        await asyncio.sleep(0.02)


def _degrade(monkeypatch: pytest.MonkeyPatch, runtime: Any) -> None:
    """把持久化置为「已停用」的降级状态（enabled=False），对齐 HEAD 现行契约。

    save_from_runtime 现为 capture + write_captured_snapshot：瞬时写失败只记 error 并抛
    ServiceError(persistence_write_failed, 503)，enabled 保持 True（写成功后自动恢复）；
    enabled=False 只来自启动 / 恢复读取失败路径（_mark_unavailable）。旧的 _save_all 打桩
    已不在写路径上。这里先断言新写失败契约，再经一次真实的恢复读取失败进入删除流程判定的降级状态。
    """

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("simulated persistence connection failure")

    monkeypatch.setattr(runtime.persistence, "_connect_pg", boom)
    with pytest.raises(ServiceError) as exc_info:
        runtime.persistence.save_from_runtime(runtime)
    assert (exc_info.value.code, exc_info.value.http_status) == ("persistence_write_failed", 503)
    assert runtime.persistence.enabled is True, "瞬时写失败不得永久停用持久化"
    assert runtime.persistence.error

    assert runtime.persistence.load_into_runtime(runtime) is False
    assert (runtime.persistence.enabled, runtime.persistence.memory_only) == (False, False)


@pytest.mark.parametrize("entity", FLOOD_ENTITIES)
async def test_concurrent_creates_cannot_overshoot_the_limit(
    pg_dsn: str, fixed_key: str, monkeypatch: pytest.MonkeyPatch, entity: str
) -> None:
    fake = GatedGit()
    app = _postgres_app(pg_dsn, fake)
    async with running(app), new_client(app) as client:
        await create_project(client, PROJECT)
        await flood_the_limit(client, fake, monkeypatch, app.state.runtime.core.project_config, entity)
        assert _counts(pg_dsn, PROJECT)[f"core_project_{entity}s"] == LIMIT
    _assert_no_open_sessions(pg_dsn)


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("order", SCENARIOS)
async def test_version_anchors_and_repo_unlink_are_mutually_exclusive_in_postgres(
    pg_dsn: str, fixed_key: str, monkeypatch: pytest.MonkeyPatch, operation: str, order: str
) -> None:
    fake = GatedGit()
    app = _postgres_app(pg_dsn, fake)
    async with running(app), new_client(app) as client:
        repo, editee = await seed(client, fake, operation)
        await SCENARIOS[order](_pg_harness(monkeypatch, app), client, fake, repo, operation, editee)
        assert _counts(pg_dsn, PROJECT)["core_project_repos"] == 0
    _assert_no_open_sessions(pg_dsn)


async def test_failed_identity_delete_restores_the_purged_rows_in_postgres(
    pg_dsn: str, fixed_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = GatedGit()
    app = _postgres_app(pg_dsn, fake)
    async with running(app), new_client(app) as client:
        await create_project(client, PROJECT)
        fake.stub("api")
        await _seed_config(client)
        before = _full_rows(pg_dsn)
        assert {table: len(rows) for table, rows in before.items()} == dict.fromkeys(TABLES, 1)

        monkeypatch.setattr(app.state.runtime.core.identity, "delete_project", _exploded)
        resp = await client.delete(BASE)
        assert (resp.status_code, resp.json()["code"], resp.json()["data"]) == (
            503,
            "project_delete_failed",
            {"configRestored": True},
        ), resp.text
        assert (await client.get(BASE)).status_code == 200
        assert _full_rows(pg_dsn) == before, "刚清掉的三行必须原样写回"
    _assert_no_open_sessions(pg_dsn)


async def test_cancelled_delete_does_not_leave_the_project_without_its_config(
    pg_dsn: str, fixed_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清表已交到工作线程时请求被取消：线程照常把清表提交。这一步必须走完（项目一并删除），不能停成「项目在、配置没了」。"""
    fake = GatedGit()
    app = _postgres_app(pg_dsn, fake)
    async with running(app), new_client(app) as client:
        await create_project(client, PROJECT)
        fake.stub("api")
        await _seed_config(client)
        purge = _thread_gate(monkeypatch, app.state.runtime.core.project_config._store, "purge_project")
        deleting = asyncio.create_task(client.delete(BASE))
        await purge.parked()
        deleting.cancel()
        assert await _blocked(deleting), "取消后立刻放开互斥区，清表还在工作线程里跑"
        purge.release()
        await _until_purged(pg_dsn)

        with pytest.raises(asyncio.CancelledError):
            await deleting
        assert (await client.get(BASE)).status_code == 404, "清表已提交，项目却还在：配置没了"
        await create_project(client, PROJECT)  # 同名重建：互斥区已放开，照常可用
        assert (await client.post(f"{BASE}/secrets", json=SECRET_BODY)).status_code == 201
    _assert_no_open_sessions(pg_dsn)


async def test_normal_persistence_keeps_the_project_when_the_purge_fails(
    pg_dsn: str, fixed_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """持久化正常时保持现状：清表失败 → 503，项目与配置都不动，不记待清理标记，响应不带标注。"""
    fake = GatedGit()
    app = _postgres_app(pg_dsn, fake)
    async with running(app), new_client(app) as client:
        await create_project(client, PROJECT)
        fake.stub("api")
        await _seed_config(client)
        before = _full_rows(pg_dsn)
        service = app.state.runtime.core.project_config
        assert app.state.runtime.persistence.enabled is True

        monkeypatch.setattr(service._store, "purge_project", _down)
        resp = await client.delete(BASE)
        assert (resp.status_code, resp.json()["code"]) == (503, "project_config_unavailable"), resp.text
        assert "configPurged" not in resp.json()
        assert (await client.get(BASE)).status_code == 200
        assert _full_rows(pg_dsn) == before
        assert service._pending_purges == set()
    _assert_no_open_sessions(pg_dsn)


def _unreachable(postgres_test_dsn: str) -> str:
    return postgres_test_dsn.rsplit("/", 1)[0] + "/wharttest_missing_db"


async def test_degraded_platform_deletes_the_project_though_the_config_tables_are_unreachable(
    postgres_test_dsn: str,
) -> None:
    """启动时 PG 不可达（持久化停用）：删项目不再被配置表拖住——清表失败只告警，项目照常删除并标注
    ``configPurged: false``；同名重建后配置读写入口先把旧行清掉，表仍不可用则 503。"""
    fake = GatedGit()
    app = _postgres_app(_unreachable(postgres_test_dsn), fake)
    assert (app.state.runtime.persistence.enabled, app.state.runtime.persistence.memory_only) == (False, False)
    async with running(app), new_client(app) as client:
        await create_project(client, PROJECT)
        deleted = await client.delete(BASE)
        assert (deleted.status_code, deleted.json()) == (
            200,
            {"deleted": PROJECT, "name": PROJECT, "configPurged": False},
        ), deleted.text
        assert (await client.get(BASE)).status_code == 404

        await create_project(client, PROJECT)  # 同名重建：另一个项目
        for name in ("secrets", "repos", "versions"):
            resp = await client.get(f"{BASE}/{name}")
            assert (resp.status_code, resp.json()["code"]) == (503, "project_config_unavailable"), name
        assert (await client.post(f"{BASE}/secrets", json=SECRET_BODY)).status_code == 503


async def test_rebuilt_project_clears_the_leftover_rows_before_its_first_config_access(
    pg_dsn: str, fixed_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """持久化已停用（恢复读取失败标记不可用），此刻配置表又清不动：删项目成功并标注，旧行留在表里并记为待清理；
    同名重建后第一次配置访问先把旧行清掉才放行（清不动 → 503），之后新项目的写入照常。"""
    fake = GatedGit()
    app = _postgres_app(pg_dsn, fake)
    async with running(app), new_client(app) as client:
        await create_project(client, PROJECT)
        fake.stub("api")
        await _seed_config(client)
        before = _full_rows(pg_dsn)
        runtime = app.state.runtime
        service = runtime.core.project_config
        real_purge = service._store.purge_project
        _degrade(monkeypatch, runtime)
        monkeypatch.setattr(service._store, "purge_project", _down)  # 读还行，清不动

        deleted = await client.delete(BASE)
        assert (deleted.status_code, deleted.json()) == (
            200,
            {"deleted": PROJECT, "name": PROJECT, "configPurged": False},
        ), deleted.text
        assert (await client.get(BASE)).status_code == 404
        assert _full_rows(pg_dsn) == before, "清表没成：旧行原样留在表里"

        await create_project(client, PROJECT)  # 同名重建：不能看到旧项目的配置
        for name in ("secrets", "repos", "versions"):
            resp = await client.get(f"{BASE}/{name}")
            assert (resp.status_code, resp.json()["code"]) == (503, "project_config_unavailable"), name
        assert _full_rows(pg_dsn) == before

        monkeypatch.setattr(service._store, "purge_project", real_purge)  # 存储恢复
        listed = await client.get(f"{BASE}/secrets")
        assert (listed.status_code, listed.json()) == (200, {"items": [], "total": 0}), listed.text
        assert _counts(pg_dsn, PROJECT) == NONE
        assert service._pending_purges == set()
        assert (await client.post(f"{BASE}/secrets", json=SECRET_BODY)).status_code == 201
        assert _counts(pg_dsn, PROJECT)["core_project_secrets"] == 1
    _assert_no_open_sessions(pg_dsn)


async def test_degraded_delete_with_a_data_level_purge_error_still_refuses(
    postgres_test_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """降级状态下也只有「存储不可用」才放行删除：数据级错误一律 503，项目保留，不记待清理标记。"""
    fake = GatedGit()
    app = _postgres_app(_unreachable(postgres_test_dsn), fake)
    service = app.state.runtime.core.project_config
    assert (app.state.runtime.persistence.enabled, service._pg) == (False, True)

    def corrupt(*_args: Any, **_kwargs: Any) -> None:
        raise StoreDataError("bad data")

    monkeypatch.setattr(service._store, "purge_project", corrupt)
    async with running(app), new_client(app) as client:
        await create_project(client, PROJECT)
        resp = await client.delete(BASE)
        assert (resp.status_code, resp.json()["code"]) == (503, "project_config_unavailable"), resp.text
        assert "configPurged" not in resp.json()
        assert (await client.get(BASE)).status_code == 200
        assert service._pending_purges == set()


async def test_degraded_delete_still_drops_in_flight_creates(
    pg_dsn: str, fixed_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """降级状态下的删除照样作废在途创建：停在出站解析里的旧请求醒来后 404，不会写进同名重建的新项目。"""
    fake = GatedGit()
    app = _postgres_app(pg_dsn, fake)
    async with running(app), new_client(app) as client:
        await create_project(client, PROJECT)
        fake.stub("api")
        await _seed_config(client)
        before = _full_rows(pg_dsn)
        service = app.state.runtime.core.project_config
        _degrade(monkeypatch, app.state.runtime)
        monkeypatch.setattr(service._store, "purge_project", _down)
        repo_id = before["core_project_repos"][0]["id"]

        gate = fake.gate("api")
        late = asyncio.create_task(
            client.post(
                f"{BASE}/versions", json={"name": "v-late", "anchors": [{"repoId": repo_id, "ref": "main"}]}
            )
        )
        await gate.parked()
        deleted = await client.delete(BASE)
        assert (deleted.status_code, deleted.json()["configPurged"]) == (200, False), deleted.text
        await create_project(client, PROJECT)
        gate.release()

        resp = await asyncio.wait_for(late, 15)
        assert (resp.status_code, resp.json()["code"]) == (404, "project_not_found"), resp.text
        assert _full_rows(pg_dsn) == before
    _assert_no_open_sessions(pg_dsn)


async def test_degraded_delete_whose_identity_delete_fails_leaves_no_pending_marker(
    pg_dsn: str, fixed_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """降级状态下清表没成、删除身份项目又失败：什么都没变，也不能把这个还活着的项目记成「待清理」——
    否则它下一次配置访问会把自己现有的行清掉。"""
    fake = GatedGit()
    app = _postgres_app(pg_dsn, fake)
    async with running(app), new_client(app) as client:
        await create_project(client, PROJECT)
        fake.stub("api")
        await _seed_config(client)
        before = _full_rows(pg_dsn)
        service = app.state.runtime.core.project_config
        real_purge = service._store.purge_project
        _degrade(monkeypatch, app.state.runtime)
        monkeypatch.setattr(service._store, "purge_project", _down)
        monkeypatch.setattr(app.state.runtime.core.identity, "delete_project", _exploded)

        resp = await client.delete(BASE)
        assert (resp.status_code, resp.json()["code"]) == (503, "project_delete_failed"), resp.text
        assert "identity exploded" not in resp.text
        assert (await client.get(BASE)).status_code == 200, "项目还在"
        assert service._pending_purges == set()

        monkeypatch.setattr(service._store, "purge_project", real_purge)  # 存储恢复
        listed = await client.get(f"{BASE}/secrets")
        assert (listed.status_code, listed.json()["total"]) == (200, 2), "活着的项目不是待清理：它自己的行（两类密文）必须还在"
        assert _full_rows(pg_dsn) == before
    _assert_no_open_sessions(pg_dsn)
