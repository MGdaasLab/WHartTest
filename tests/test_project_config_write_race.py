"""写库互斥的两处补强（MR !41 合并守护修复轮 2）。

- 数量上限：入口那次「数一下」与落库不在同一个临界区，N + 1 个并发创建可以一起越过上限。上限判定因此搬进互斥区
  （先数后写在同一把锁内）：放行后恰好 N 条落库、1 个 400 ``<entity>_limit_reached``。
- 悬空锚点：版本创建 / 编辑解析完锚点、落库之前，锚点仓库被解除关联（解除关联只改它当时读到的版本），新版本落库后
  带着指向已删仓库的锚点。落库时在互斥区内复核每个锚点的仓库仍在（不在 → 404 ``repo_not_found``）；解除关联的
  「读版本快照 → 改锚点 → 删仓库」整段与版本落库互斥，三种交错都一致：
  ``lands-first``（版本已在互斥区内写库，解除关联随后到）/ ``unlinked-first``（版本停在出站解析里，仓库先解除关联）/
  ``unlinked-writing``（解除关联已交到存储、尚未执行，版本随后到）。

闸门：``Flood`` 把一批并发创建都拦在互斥区之前（包住服务的 ``_commit`` 入口）；其余沿用
``tests/test_project_config_delete_race.py`` 的 ``IoGate`` / ``GatedGit``，不靠 sleep 猜时序。
内存模式、不联网；PG 模式下真实工作线程上的同一组交错见 ``tests/test_project_config_app_pg.py``（共用这里的场景函数）。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from wharttest_services.project_config import service_repos, service_secrets, service_versions

from tests.test_project_config_contracts import (
    ORIGIN,
    create_project,
    make_app,
    new_client,
    repo_url,
)
from tests.test_project_config_delete_race import (
    BASE,
    PLAIN,
    PROJECT,
    GatedGit,
    T,
    _finishes_within,
    _gate_io,
    _service,
    _settled,
)

VERSIONS = f"{BASE}/versions"
REPOS = f"{BASE}/repos"
OPERATIONS = ["create", "edit"]  # 新建版本 / 带 anchors 的 PUT

# ======================================================================
# 数量上限：N + 1 个并发创建都停在互斥区之前
# ======================================================================

LIMITS = {"secret": service_secrets, "repo": service_repos, "version": service_versions}  # 各实体的 MAX_* 所在模块
LIMIT = 3  # N：把模块上限调小，不必真的并发 51 / 101 / 201 个请求
FLOOD = LIMIT + 1


class Flood:
    """把一批并发创建都拦在互斥区之前：每个请求走到 ``_commit`` 入口先停下，到齐后一次放行。"""

    def __init__(self) -> None:
        self.arrived = 0
        self._go = asyncio.Event()

    async def hold(self) -> None:
        self.arrived += 1
        await self._go.wait()

    async def parked(self, count: int) -> None:
        deadline = time.monotonic() + 15
        while self.arrived < count:
            assert time.monotonic() < deadline, f"只有 {self.arrived} 个请求停在互斥区之前"
            await asyncio.sleep(0.01)

    def release(self) -> None:
        self._go.set()


def _flood(monkeypatch: pytest.MonkeyPatch, service: Any) -> Flood:
    flood = Flood()
    original = service._commit

    async def commit(*args: Any, **kwargs: Any) -> Any:
        await flood.hold()
        return await original(*args, **kwargs)

    monkeypatch.setattr(service, "_commit", commit)
    return flood


def _bodies(entity: str) -> list[dict[str, Any]]:
    if entity == "secret":
        return [{"name": f"k{index}", "origin": ORIGIN, "secret": PLAIN} for index in range(FLOOD)]
    if entity == "repo":
        return [{"url": repo_url(f"r{index}")} for index in range(FLOOD)]
    return [{"name": f"v{index}"} for index in range(FLOOD)]


async def flood_the_limit(
    client: Any, fake: GatedGit, monkeypatch: pytest.MonkeyPatch, service: Any, entity: str
) -> None:
    """N + 1 个并发创建都过了入口的数量判定、停在互斥区之前，一次放行：恰好 N 条落库，1 个 400。"""
    for index in range(FLOOD):
        fake.stub(f"r{index}")
    monkeypatch.setattr(LIMITS[entity], f"MAX_{entity.upper()}S", LIMIT)
    segment = f"{entity}s"
    flood = _flood(monkeypatch, service)

    tasks = [asyncio.create_task(client.post(f"{BASE}/{segment}", json=body)) for body in _bodies(entity)]
    await flood.parked(FLOOD)
    flood.release()

    responses = await asyncio.gather(*tasks)
    assert sorted(resp.status_code for resp in responses) == [201] * LIMIT + [400], [
        resp.text for resp in responses
    ]
    rejected = next(resp for resp in responses if resp.status_code == 400)
    assert rejected.json()["code"] == f"{entity}_limit_reached"
    listed = await client.get(f"{BASE}/{segment}")
    assert (listed.status_code, listed.json()["total"]) == (200, LIMIT)


@pytest.mark.parametrize("entity", ["secret", "repo", "version"])
async def test_concurrent_creates_cannot_overshoot_the_limit(
    monkeypatch: pytest.MonkeyPatch, entity: str
) -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        await flood_the_limit(client, fake, monkeypatch, _service(app), entity)


async def test_concurrent_mixed_creates_cannot_overshoot_the_combined_secret_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两类密文合计算上限：N + 1 个并发创建（令牌与键值对交替）都停在互斥区之前，一次放行后恰好 N 条落库、1 个 400。"""
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        monkeypatch.setattr(service_secrets, "MAX_SECRETS", LIMIT)
        flood = _flood(monkeypatch, _service(app))
        bodies = [
            {"name": f"k{index}", "origin": ORIGIN, "secret": PLAIN}
            if index % 2 == 0
            else {"name": f"kv{index}", "kind": "kv", "items": [{"key": "password", "value": PLAIN}]}
            for index in range(FLOOD)
        ]
        tasks = [asyncio.create_task(client.post(f"{BASE}/secrets", json=body)) for body in bodies]
        await flood.parked(FLOOD)
        flood.release()

        responses = await asyncio.gather(*tasks)
        assert sorted(resp.status_code for resp in responses) == [201] * LIMIT + [400], [resp.text for resp in responses]
        rejected = next(resp for resp in responses if resp.status_code == 400)
        assert rejected.json()["code"] == "secret_limit_reached"
        assert (await client.get(f"{BASE}/secrets")).json()["total"] == LIMIT


async def test_concurrent_creates_of_both_kinds_with_the_same_name_cannot_both_land(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跨表的名称唯一没有数据库兜底：一个令牌与一个同名键值对并发创建、都过了入口的同名判定，互斥区内的那一道必须拦下一个。"""
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        flood = _flood(monkeypatch, _service(app))
        bodies = [
            {"name": "same", "origin": ORIGIN, "secret": PLAIN},
            {"name": "SAME", "kind": "kv", "items": [{"key": "a", "value": "b"}]},
        ]
        tasks = [asyncio.create_task(client.post(f"{BASE}/secrets", json=body)) for body in bodies]
        await flood.parked(len(bodies))
        flood.release()

        responses = await asyncio.gather(*tasks)
        assert sorted(resp.status_code for resp in responses) == [201, 409], [resp.text for resp in responses]
        rejected = next(resp for resp in responses if resp.status_code == 409)
        assert rejected.json()["code"] == "secret_name_conflict"
        assert (await client.get(f"{BASE}/secrets")).json()["total"] == 1


# ======================================================================
# 悬空锚点：版本落库 ↔ 仓库解除关联（场景函数内存 / PG 共用）
# ======================================================================


@dataclass
class Harness:
    """两种 store 的停泊方式：``park_store(name)`` 让名为 ``name`` 的存储写「已交出去、尚未执行」——
    内存模式挂在服务的 ``_io`` 上（只挂起协程），PG 模式挂在 store 的方法上（工作线程里停）。"""

    service: Any
    blocked: Callable[[asyncio.Task[Any]], Awaitable[bool]]  # True = 被挡住、短暂等待后仍未结束
    park_store: Callable[[str], Any]


async def _blocked(task: asyncio.Task[Any]) -> bool:
    """被挡住的任务 0.3 秒内不会自己结束（只用来断言「没结束」：没被挡住的请求这时早已返回）。"""
    return not await _finishes_within(task)


def _memory_harness(monkeypatch: pytest.MonkeyPatch, app: Any) -> Harness:
    service = _service(app)
    return Harness(service, _blocked, lambda name: _gate_io(monkeypatch, service, name))


def _anchors(repo_id: str) -> list[dict[str, str]]:
    return [{"repoId": repo_id, "ref": "main"}]


def _dangling(service: Any) -> list[str]:
    """进行中版本里 ``repoId`` 指向已不存在仓库的锚点：直接读 store，不看接口读时的 null 校正。"""
    repos = {row["id"] for row in service._store.list_repos(T, PROJECT)}
    return [
        f"{version['id']}→{anchor.get('repoId')}"
        for version in service._store.list_versions(T, PROJECT)
        if version["status"] == "active"
        for anchor in json.loads(version["anchors_json"])
        if anchor.get("repoId") not in repos
    ]


def _assert_unlinked_anchor(resp: httpx.Response) -> None:
    assert (resp.status_code, resp.json()["code"], resp.json().get("data")) == (
        404,
        "repo_not_found",
        {"field": "anchors"},
    ), resp.text


def _write_call(operation: str) -> str:
    # 编辑带 anchors 的落库走 update_version_prune_hooks（版本更新 + 摘掉锚点的 Webhook 同一次 execute）
    return "insert_version" if operation == "create" else "update_version_prune_hooks"


def _request(client: Any, operation: str, repo: dict[str, Any], editee: dict[str, Any] | None) -> Any:
    if operation == "create":
        return client.post(VERSIONS, json={"name": "v-new", "anchors": _anchors(repo["id"])})
    assert editee is not None
    return client.put(f"{VERSIONS}/{editee['id']}", json={"note": "edited", "anchors": _anchors(repo["id"])})


def _expected(operation: str, editee: dict[str, Any] | None) -> tuple[int, list[tuple[str, list[Any], str]]]:
    """解除关联先完成时：被拒的写请求的状态码，以及之后 ``(版本 id, anchors, note)`` 的样子。"""
    if operation == "create":
        return 201, []
    assert editee is not None
    return 200, [(editee["id"], [], "")]


async def _versions(client: Any) -> list[tuple[str, list[Any], str]]:
    items = (await client.get(VERSIONS)).json()["items"]
    return [(item["id"], item["anchors"], item["note"]) for item in items]


async def lands_first(
    harness: Harness, client: Any, fake: GatedGit, repo: dict[str, Any], operation: str, editee: dict[str, Any] | None
) -> None:
    """版本已在互斥区内写库（尚未执行），解除关联随后到：解除关联要等，之后连新锚点一起移除。"""
    gate = harness.park_store(_write_call(operation))
    task = asyncio.create_task(_request(client, operation, repo, editee))
    await gate.parked()

    unlinking = asyncio.create_task(client.delete(f"{REPOS}/{repo['id']}"))
    assert await harness.blocked(unlinking), "解除关联在版本落库之前就越过去了"
    gate.release()

    landed = await _settled(task)
    status, _ = _expected(operation, editee)
    assert (landed.status_code, [anchor["repoId"] for anchor in landed.json()["anchors"]]) == (
        status,
        [repo["id"]],
    ), landed.text
    unlinked = await _settled(unlinking)
    assert unlinked.status_code == 200, unlinked.text
    assert unlinked.json()["affectedVersions"] == [
        {"versionId": landed.json()["id"], "versionName": landed.json()["name"]}
    ]
    assert _dangling(harness.service) == []
    assert await _versions(client) == [(landed.json()["id"], [], landed.json()["note"])]
    assert (await client.get(REPOS)).json()["total"] == 0


async def unlinked_first(
    harness: Harness, client: Any, fake: GatedGit, repo: dict[str, Any], operation: str, editee: dict[str, Any] | None
) -> None:
    """版本停在出站解析里（过了入口的仓库判定），仓库先被解除关联，再放行：写请求 404，一行不改。"""
    gate = fake.gate("api")
    task = asyncio.create_task(_request(client, operation, repo, editee))
    await gate.parked()

    unlinked = await client.delete(f"{REPOS}/{repo['id']}")
    affected = [] if operation == "create" else [{"versionId": editee["id"], "versionName": editee["name"]}]
    assert (unlinked.status_code, unlinked.json()["affectedVersions"]) == (200, affected), unlinked.text
    gate.release()

    _assert_unlinked_anchor(await _settled(task))
    assert _dangling(harness.service) == []
    assert await _versions(client) == _expected(operation, editee)[1]


async def unlinked_writing(
    harness: Harness, client: Any, fake: GatedGit, repo: dict[str, Any], operation: str, editee: dict[str, Any] | None
) -> None:
    """解除关联已读完版本快照、写回已交出去（尚未执行），版本随后到：版本要等，解除关联结束后 404。"""
    gate = harness.park_store("unlink_repo")
    unlinking = asyncio.create_task(client.delete(f"{REPOS}/{repo['id']}"))
    await gate.parked()

    task = asyncio.create_task(_request(client, operation, repo, editee))
    assert await harness.blocked(task), "版本的写库抢在解除关联写回之前，随后会留下悬空锚点"
    gate.release()

    assert (await _settled(unlinking)).status_code == 200
    _assert_unlinked_anchor(await _settled(task))
    assert _dangling(harness.service) == []
    assert await _versions(client) == _expected(operation, editee)[1]


SCENARIOS = {"lands-first": lands_first, "unlinked-first": unlinked_first, "unlinked-writing": unlinked_writing}


async def seed(client: Any, fake: GatedGit, operation: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """项目 + 仓库 ``api``；编辑场景再建一个锚定它的进行中版本 ``v1``。"""
    await create_project(client, PROJECT)
    fake.stub("api")
    resp = await client.post(REPOS, json={"url": repo_url("api")})
    assert resp.status_code == 201, resp.text
    repo = resp.json()
    if operation == "edit":
        resp = await client.post(VERSIONS, json={"name": "v1", "anchors": _anchors(repo["id"])})
        assert resp.status_code == 201, resp.text
        return repo, resp.json()
    return repo, None


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("order", SCENARIOS)
async def test_version_anchors_and_repo_unlink_are_mutually_exclusive(
    monkeypatch: pytest.MonkeyPatch, operation: str, order: str
) -> None:
    fake = GatedGit()
    app = make_app(fake)
    async with new_client(app) as client:
        repo, editee = await seed(client, fake, operation)
        await SCENARIOS[order](_memory_harness(monkeypatch, app), client, fake, repo, operation, editee)
