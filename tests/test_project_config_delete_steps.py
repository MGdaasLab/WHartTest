"""删除项目的原子性（MR !41 合并守护修复轮 2）。

「校验项目存在 → 清三张表 → 从 identity 删除项目」是不该半途失败的一步：

- 清表之前先在同一临界区里确认删除身份项目必然成功（路由以 ``ensure`` 传入同一判定）：项目此刻已不在 → 404，一行不清。
- 万一删除身份项目仍失败，把刚清掉的行原样写回（补偿）——项目在，配置就必须在。接口回 503 ``project_delete_failed``
  （``data.configRestored`` 说明写回是否成功）；抛出的是 ``ServiceError`` 且已写回时原样返回它的码。
- 清表失败：项目与配置都不动、503。显式内存模式与持久化正常时都是这样；持久化已停用的降级状态见
  ``tests/test_project_config_app_pg.py``。

全部内存模式、不联网。
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.git_refs import OutboundPolicy
from wharttest_services.project_config import CoreProjectConfigService
from wharttest_services.project_config.store import StoreDataError, StoreUnavailable

from tests.test_project_config_contracts import (
    ORIGIN,
    create_project,
    fixed_now,
    make_app,
    new_client,
    repo_url,
)
from tests.test_project_config_delete_race import BASE, PLAIN, PROJECT, GatedGit, _service

VERSIONS = f"{BASE}/versions"
REPOS = f"{BASE}/repos"
TABLES = ("secrets", "repos", "versions")
T = "t-1"


def _down(*_args: Any, **_kwargs: Any) -> None:
    raise StoreUnavailable("down")


def _exploded(project_id: str) -> dict[str, Any]:
    raise RuntimeError("identity exploded")


def _memory_app(fake: Any) -> Any:
    """显式内存模式的真实运行时（``WHARTTEST_MEMORY_ONLY=1``）：项目配置服务绑定到内存持久化管理器，出站走假 Git 服务端。"""
    runtime = PlatformRuntime()
    assert (runtime.persistence.memory_only, runtime.persistence.enabled) == (True, False)
    injected = CoreProjectConfigService(
        transport=httpx.MockTransport(fake), policy=OutboundPolicy(), now=fixed_now()
    )
    runtime.core.project_config = injected
    injected.bind_persistence(runtime.persistence)
    return create_app(runtime)


async def _seed(client: Any, fake: GatedGit) -> dict[str, str]:
    """一密钥 / 一带凭据的仓库 / 一锚定该仓库的版本；同步一次让仓库的 ``rev`` 离开 0（写回必须是整行原样）。"""
    await create_project(client, PROJECT)
    fake.stub("api")
    secret = await client.post(f"{BASE}/secrets", json={"name": "tok", "description": "d", "origin": ORIGIN, "secret": PLAIN})
    repo = await client.post(REPOS, json={"url": repo_url("api"), "secretId": secret.json()["id"]})
    version = await client.post(
        VERSIONS,
        json={"name": "v1", "note": "n", "anchors": [{"repoId": repo.json()["id"], "ref": "main"}]},
    )
    synced = await client.post(f"{VERSIONS}/{version.json()['id']}/sync")
    assert [resp.status_code for resp in (secret, repo, version, synced)] == [201, 201, 201, 200], [
        resp.text for resp in (secret, repo, version, synced)
    ]
    return {"secret": secret.json()["id"], "repo": repo.json()["id"], "version": version.json()["id"]}


def _snapshot(app: Any) -> dict[str, list[dict[str, Any]]]:
    """三张表里这个项目的整行（直接读 store，按 id 排序）。"""
    service = _service(app)
    return {
        name: sorted(getattr(service._store, f"list_{name}")(T, PROJECT), key=lambda row: row["id"])
        for name in TABLES
    }


async def _assert_intact(client: Any, before: dict[str, list[dict[str, Any]]], app: Any) -> None:
    assert (await client.get(BASE)).status_code == 200, "项目还在"
    after = _snapshot(app)
    assert {name: len(rows) for name, rows in after.items()} == {name: 1 for name in TABLES}
    assert after == before, "三张表的行必须原样保留（含 rev、时间戳、锚点 JSON）"
    assert before["repos"][0]["rev"] == 1


# ======================================================================
# 删除身份项目失败：刚清掉的行原样写回
# ======================================================================


async def test_failed_identity_delete_restores_the_purged_rows_and_reports_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await _seed(client, fake)
        before = _snapshot(app)

        monkeypatch.setattr(app.state.runtime.core.identity, "delete_project", _exploded)
        resp = await client.delete(BASE)
        assert (resp.status_code, resp.json()["code"], resp.json()["data"]) == (
            503,
            "project_delete_failed",
            {"configRestored": True},
        ), resp.text
        assert "identity exploded" not in resp.text, "异常文本不进响应"
        await _assert_intact(client, before, app)

        # 补偿之后一切照常：身份删除不再失败时，再删一次就干净了
        monkeypatch.undo()
        assert (await client.delete(BASE)).status_code == 200
        assert all(rows == [] for rows in _snapshot(app).values())
        assert (await client.get(BASE)).status_code == 404


async def test_failed_identity_delete_reraises_its_service_error_after_restoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await _seed(client, fake)
        before = _snapshot(app)

        def vanished(project_id: str) -> dict[str, Any]:
            raise ServiceError("project_not_found", "项目不存在或已被删除", http_status=404)

        monkeypatch.setattr(app.state.runtime.core.identity, "delete_project", vanished)
        resp = await client.delete(BASE)
        assert (resp.status_code, resp.json()["code"]) == (404, "project_not_found"), resp.text
        await _assert_intact(client, before, app)


async def test_restore_failure_is_reported_and_never_masquerades_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """删除身份项目失败、写回也失败：仍是明确的 503，``configRestored: false`` 如实说明配置没能回来。"""
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await _seed(client, fake)
        monkeypatch.setattr(app.state.runtime.core.identity, "delete_project", _exploded)
        monkeypatch.setattr(_service(app)._store, "restore_project", _down)

        resp = await client.delete(BASE)
        assert (resp.status_code, resp.json()["code"], resp.json()["data"]) == (
            503,
            "project_delete_failed",
            {"configRestored": False},
        ), resp.text
        assert (await client.get(BASE)).status_code == 200, "项目没有被动过"


async def test_project_vanishing_before_the_purge_is_a_plain_404_and_nothing_is_purged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """路由校验之后、进互斥区之前项目没了：清表前的同一判定拦下（404）——根本不去清表，更不需要写回。"""
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await _seed(client, fake)
        before = _snapshot(app)
        identity = app.state.runtime.core.identity
        original = identity.get_project
        seen: list[str] = []

        def flaky(project_id: str, **kwargs: Any) -> Any:
            seen.append(project_id)
            if len(seen) > 1:  # 路由那一次之后：项目已经不在了
                raise ServiceError("project_not_found", "项目不存在或已被删除", http_status=404)
            return original(project_id, **kwargs)

        monkeypatch.setattr(identity, "get_project", flaky)
        writes = _spy_writes(monkeypatch, _service(app)._store)
        resp = await client.delete(BASE)
        assert (resp.status_code, resp.json()["code"]) == (404, "project_not_found"), resp.text
        assert _snapshot(app) == before, "项目已经不在，更不该把它的配置清掉"
        assert seen == [PROJECT, PROJECT]  # 路由一次 + 清表前的确认一次
        assert writes == [], "先确认再清表：项目已经不在，一次存储写都不该发生（不是清了再写回）"


def _spy_writes(monkeypatch: pytest.MonkeyPatch, store: Any) -> list[str]:
    """记录 store 的 ``purge_project`` / ``restore_project`` 被调用的顺序。"""
    writes: list[str] = []
    for name in ("purge_project", "restore_project"):
        original = getattr(store, name, None)

        def spy(*args: Any, _name: str = name, _original: Any = original) -> Any:
            writes.append(_name)
            return _original(*args)

        monkeypatch.setattr(store, name, spy, raising=False)
    return writes


# ======================================================================
# 清表失败：项目与配置都不动（显式内存模式、未绑定持久化时都一样）
# ======================================================================


@pytest.mark.parametrize("error", [StoreUnavailable("down"), StoreDataError("bad data")], ids=["down", "data"])
async def test_failed_purge_leaves_the_project_and_its_rows_untouched(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await _seed(client, fake)
        before = _snapshot(app)

        def broken(*_args: Any, **_kwargs: Any) -> None:
            raise error

        monkeypatch.setattr(_service(app)._store, "purge_project", broken)
        resp = await client.delete(BASE)
        assert (resp.status_code, resp.json()["code"]) == (503, "project_config_unavailable"), resp.text
        assert "configPurged" not in resp.json()
        await _assert_intact(client, before, app)
        assert not getattr(_service(app), "_pending_purges", ())


async def test_explicit_memory_mode_still_blocks_the_delete_when_the_purge_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """显式内存模式（``WHARTTEST_MEMORY_ONLY=1``）不是降级状态：清表失败照旧 503、项目保留、不记待清理标记。"""
    fake = GatedGit()
    app = _memory_app(fake)
    async with new_client(app) as client:
        await _seed(client, fake)
        before = _snapshot(app)

        monkeypatch.setattr(_service(app)._store, "purge_project", _down)
        resp = await client.delete(BASE)
        assert (resp.status_code, resp.json()["code"]) == (503, "project_config_unavailable"), resp.text
        assert "configPurged" not in resp.json()
        await _assert_intact(client, before, app)
        assert _service(app)._pending_purges == set()
