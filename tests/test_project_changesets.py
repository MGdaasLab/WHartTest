"""版本变更集（``GET /versions/{id}/changeset``）：上一版的口径、取数、缓存与固化、失败与重算、权限与清理、操作日志留痕
（只在真的出站取数时记，docs/PROJECT-CONFIG.md §12、§8）。

全部不联网：取数走注入的假 fetcher（记录每次调用的 have / want / 凭据），另有一条用片 C 的 fetch 回包夹具经
``httpx.MockTransport`` 走真实的 ``git_refs.fetch_changes``。创建时间逐次前进（``ticking_now``），版本顺序确定。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from wharttest_contracts import ServiceError
from wharttest_server import AsgiTestClient, create_app
from wharttest_server.runtime import PlatformRuntime
from wharttest_services import git_refs
from wharttest_services.git_refs import (
    Commit,
    FileChange,
    GitRemoteError,
    OutboundPolicy,
    RangeChanges,
)
from wharttest_services.persistence import CORE_SCHEMA_DDL
from wharttest_services.pg_driver import PostgresWireConnection
from wharttest_services.project_config import CoreProjectConfigService
from wharttest_services.project_config.secretbox import SecretKeyUnavailable
from wharttest_services.project_config.service_changesets import (
    MAX_CHANGESET_COMMITS,
    MAX_CHANGESET_FILES,
    _fingerprint,
    _pair_by_repo,
    _pair_by_target,
    _plan,
)
from wharttest_services.project_config.store import MemoryConfigStore

from tests.test_git_pack import RESULT, group, pack_of, raw, sideband
from tests.test_project_config_app_pg import KEY, _assert_no_open_sessions, _rows
from tests.test_project_config_contracts import (
    ADMIN_EMAIL,
    ADMIN_PWD,
    ORIGIN,
    PWD,
    FakeGit,
    create_project,
    login,
    make_app,
    new_client,
    provision,
    repo_url,
    running,
    sha,
    ticking_now,
)
from tests.test_project_config_delete_race import ACTOR, Gate, P, T, _gate_io, _service
from tests.test_project_versions import (
    BASE,
    PROJECT,
    REPOS,
    VERSIONS,
    _post,
    _repo,
    _version,
    setup,
)

HAVE, WANT = sha("1"), sha("2")
COMMIT_KEYS = {
    "sha",
    "parents",
    "authorName",
    "authorEmail",
    "authorTime",
    "committerName",
    "committerEmail",
    "commitTime",
    "summary",
    "repoId",
    "repoName",
}
ITEM_KEYS = {
    "versionId",
    "status",
    "baseline",
    "summary",
    "commits",
    "files",
    "contributors",
    "failed",
    "withoutBaseline",
    "truncated",
    "computedAt",
    "reversed",
}
README = FileChange("README.md", "modified")
UNREACHABLE = {"code": "remote_unreachable", "message": "无法连接仓库主机或响应超时"}


def _commit(digit: str, author: str = "Ada", email: str = "ada@example.com", t: int = 10) -> Commit:
    return Commit(sha(digit), (HAVE,), author, email, t, 0, author, email, t, 0, f"docs({digit})")


def _many_commits(count: int) -> tuple[Commit, ...]:
    return tuple(
        Commit(
            f"{index:040x}", (HAVE,), "Ada", "ada@example.com", 1000 - index, 0,
            "Ada", "ada@example.com", 1000 - index, 0, f"c{index}",
        )
        for index in range(count)
    )


def _changes(commits: tuple[Commit, ...], files: tuple[FileChange, ...] = (README,)) -> RangeChanges:
    return RangeChanges(commits, files, False)


class FakeFetcher:
    """假的取数（``remote.Fetcher``）：按 (have, want) 查表应答，不在表里的按 ``default``。记下每次调用。

    应答是 ``RangeChanges``，或一个要抛的异常：``GitRemoteError``（远端失败），或 ``git_refs.RangeReversedError``（反向范围，
    调用方这一侧的错）。
    """

    def __init__(self, default: RangeChanges | Exception | None = None) -> None:
        self.default: RangeChanges | Exception = (
            default if default is not None else _changes((_commit("a"), _commit("b", "Bob", "bob@example.com", 9)))
        )
        self.table: dict[tuple[str, str], RangeChanges | Exception] = {}
        self.calls: list[dict[str, Any]] = []

    def stub(self, have: str, want: str, result: RangeChanges | Exception) -> None:
        self.table[(have, want)] = result

    def __call__(self, url: str, **kwargs: Any) -> RangeChanges:
        self.calls.append({"url": url, **kwargs})
        result = self.table.get((kwargs["have"], kwargs["want"]), self.default)
        if isinstance(result, Exception):
            raise result
        return result

    def pairs(self) -> list[tuple[str, str]]:
        return [(call["have"], call["want"]) for call in self.calls]


async def _get(client: httpx.AsyncClient, version_id: str, **params: str) -> httpx.Response:
    return await client.get(f"{VERSIONS}/{version_id}/changeset", params=params)


async def _ready(client: httpx.AsyncClient, version_id: str, **params: str) -> dict[str, Any]:
    resp = await _get(client, version_id, **params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _first(client: httpx.AsyncClient) -> dict[str, Any]:
    """最早创建的那个版本（列表最新在前，取最后一项）。"""
    return (await client.get(VERSIONS)).json()["items"][-1]


def _stored(app: Any) -> list[dict[str, Any]]:
    assert isinstance(_service(app)._store, MemoryConfigStore)
    return _service(app)._store.list_changesets("t-1", PROJECT)


def _pairs_stored(app: Any) -> list[dict[str, Any]]:
    """对比详情的记录（``core_project_changeset_pairs``）。"""
    assert isinstance(_service(app)._store, MemoryConfigStore)
    return _service(app)._store.list_changeset_pairs("t-1", PROJECT)


async def _pair(client: httpx.AsyncClient, fake: FakeGit) -> tuple[dict[str, Any], dict[str, Any]]:
    """api 一个仓库两个版本：v1 锚在 HAVE 上，v2 锚在 WANT 上。"""
    fake.stub("api", branches={"main": HAVE})
    api = await _repo(client, "api")
    await _version(client, "v1", [(api["id"], "main")])
    fake.repos["api"].advance("main", WANT)
    return api, await _version(client, "v2", [(api["id"], "main")])


# ----------------------------------------------------------------------
# 上一版的口径
# ----------------------------------------------------------------------


async def test_first_version_has_no_baseline_and_nothing_is_stored() -> None:
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        repo = await _repo(client)
        one = await _version(client, "v1", [(repo["id"], "main")])
        item = await _ready(client, one["id"])
        assert (fetcher.calls, _stored(app)) == ([], [])  # 不计算、不落库
    assert item == {
        "versionId": one["id"],
        "status": "no_baseline",
        "baseline": None,
        "summary": {"commits": 0, "files": 0, "contributors": 0},
        "commits": [],
        "files": [],
        "contributors": [],
        "failed": [],
        "withoutBaseline": [],
        "truncated": False,
        "computedAt": None,
        "reversed": [],
    }


async def test_baseline_is_the_previous_version_on_the_same_repo_and_ref() -> None:
    changes = _changes((_commit("a"), _commit("b", "Bob", "bob@example.com", 9)), (README, FileChange("src/x.py", "added")))
    fetcher = FakeFetcher(changes)
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fake.stub("web")
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        one = await _version(client, "v1", [(api["id"], "main")])
        api_id = api["id"]
        two = await _version(client, "v2", [(web["id"], "main")])  # 别的仓库：不是 api 这一支的
        fake.repos["api"].advance("main", WANT)
        three = await _version(client, "v3", [(api_id, "main")])
        item = await _ready(client, three["id"])
        other = await _ready(client, two["id"])
        rows = _stored(app)
    assert item["status"] == "ready" and item["baseline"] == {"versionId": one["id"], "name": "v1"}
    assert fetcher.pairs() == [(HAVE, WANT)] and fetcher.calls[0]["url"] == repo_url("api")
    assert set(item) == ITEM_KEYS and set(item["commits"][0]) == COMMIT_KEYS
    assert [c["sha"] for c in item["commits"]] == [sha("a"), sha("b")]  # 按提交时间新到旧
    assert all(c["repoId"] == api_id and c["repoName"] == "api" for c in item["commits"])
    assert item["commits"][0]["parents"] == [HAVE] and item["commits"][0]["summary"] == "docs(a)"
    assert item["files"] == [
        {"path": "README.md", "status": "modified", "repoId": api_id, "repoName": "api"},
        {"path": "src/x.py", "status": "added", "repoId": api_id, "repoName": "api"},
    ]
    assert item["contributors"] == [
        {"name": "Ada", "email": "ada@example.com", "commits": 1},
        {"name": "Bob", "email": "bob@example.com", "commits": 1},
    ]
    assert item["summary"] == {"commits": 2, "files": 2, "contributors": 2}
    assert (item["failed"], item["withoutBaseline"], item["truncated"]) == ([], [], False)
    assert item["computedAt"] and len(rows) == 1 and len(rows[0]["fingerprint"]) == 64
    assert other["status"] == "no_baseline"  # web 那一支没有更早的同仓库版本


async def test_archived_and_unrelated_versions_are_skipped_when_picking_the_baseline() -> None:
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        fake.stub("api", branches={"main": HAVE})
        api = await _repo(client, "api")
        one = await _version(client, "v1", [(api["id"], "main")])
        fake.repos["api"].advance("main", sha("9"))
        archived = await _version(client, "v2", [(api["id"], "main")])
        assert (await _post(client, archived["id"], "lock")).status_code == 200
        assert (await _post(client, archived["id"], "archive")).status_code == 200
        await _version(client, "v2b", [])  # 没有锚点的版本：跳过
        fake.repos["api"].advance("main", WANT)
        three = await _version(client, "v3", [(api["id"], "main")])
        item = await _ready(client, three["id"])
    assert item["baseline"] == {"versionId": one["id"], "name": "v1"}  # 已归档的 v2 与无锚点的 v2b 都跳过
    assert fetcher.pairs() == [(HAVE, WANT)]


async def test_relinked_repo_matches_the_baseline_by_url() -> None:
    """仓库解除后重新关联（id 变了、地址没变）：上一版里 ``repoId`` 已置空的锚点按 ``repoUrl`` 对上，取数走新仓库的地址。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        first = await _repo(client, "api")
        one = await _version(client, "v1", [(first["id"], "main")])
        assert (await _post(client, one["id"], "lock")).status_code == 200
        assert (await client.delete(f"{REPOS}/{first['id']}")).status_code == 200  # 固化版本保留快照、repoId 置空
        fake.repos["api"].advance("main", WANT)
        second = await _repo(client, "api")  # 同一地址重新关联
        assert second["id"] != first["id"]
        two = await _version(client, "v2", [(second["id"], "main")])
        item = await _ready(client, two["id"])
    assert item["status"] == "ready" and item["baseline"]["versionId"] == one["id"]
    assert fetcher.pairs() == [(HAVE, WANT)] and fetcher.calls[0]["url"] == repo_url("api")
    assert item["commits"][0]["repoId"] == second["id"]


async def test_same_sha_is_ready_without_fetching_and_new_anchors_are_listed() -> None:
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fake.stub("web", branches={"main": sha("c")})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        await _version(client, "v1", [(api["id"], "main")])
        two = await _version(client, "v2", [(api["id"], "main"), (web["id"], "main")])
        item = await _ready(client, two["id"])
        rows = _stored(app)
    assert item["status"] == "ready" and fetcher.calls == []  # api 两端 sha 相同：跳过；web 基线里没有：withoutBaseline
    assert item["withoutBaseline"] == [{"repoId": web["id"], "repoName": "web", "ref": "refs/heads/main"}]
    assert (item["commits"], item["files"], item["contributors"], item["summary"]["commits"]) == ([], [], [], 0)
    assert len(rows) == 1


async def test_unlinked_repo_in_the_current_version_fails_inline_without_outbound() -> None:
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        repo = await _repo(client, "api")
        one = await _version(client, "v1", [(repo["id"], "main")])
        assert (await _post(client, one["id"], "lock")).status_code == 200
        fake.repos["api"].advance("main", WANT)
        two = await _version(client, "v2", [(repo["id"], "main")])
        assert (await _post(client, two["id"], "lock")).status_code == 200
        assert (await client.delete(f"{REPOS}/{repo['id']}")).status_code == 200
        item = await _ready(client, two["id"])
        row = _stored(app)[0]
    assert item["status"] == "unavailable"
    assert item["failed"] == [
        {"repoId": None, "repoName": "api", "ref": "refs/heads/main", "error": {"code": "repo_unlinked", "message": "仓库已解除关联"}}
    ]
    assert fetcher.calls == [] and (row["status"], row["reason"]) == ("unavailable", "repo_unlinked")


# ----------------------------------------------------------------------
# 缓存、固化与重算
# ----------------------------------------------------------------------


async def test_fingerprint_hit_returns_the_stored_record_without_fetching() -> None:
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        _, two = await _pair(client, fake)
        first = await _ready(client, two["id"])
        again = await _ready(client, two["id"])
        clean = await _ready(client, two["id"], refresh="true")  # 干净的 ready 不重算
    assert again == first == clean and len(fetcher.calls) == 1


def test_fingerprint_covers_everything_the_response_is_built_from() -> None:
    """指纹 = 响应全部输入的哈希：基线、各对的条目 / 地址 / from / to、无基线对应的条目；与顺序无关；仓库整行不进指纹。"""
    api = {"repoId": "repo-1", "repoName": "api", "ref": "refs/heads/main"}
    web = {"repoId": None, "repoName": "web", "ref": "refs/heads/dev"}
    pairs = [
        {"item": api, "repo": {"id": "repo-1", "secret_id": "sec-1", "sync_status": "ok"}, "url": repo_url("api"), "have": HAVE, "want": WANT},
        {"item": web, "repo": None, "url": repo_url("web"), "have": sha("c"), "want": sha("d")},
    ]
    without = [{"repoId": "repo-9", "repoName": "lib", "ref": "refs/heads/main"}]
    base = _fingerprint("ver-1", pairs, without)
    assert len(base) == 64
    assert _fingerprint("ver-1", pairs[::-1], without) == base  # 对的出现顺序无关
    assert _fingerprint("ver-1", [{**pairs[0], "repo": {"id": "repo-1", "secret_id": "sec-9", "sync_status": "failed"}}, pairs[1]], without) == base
    assert _fingerprint("ver-2", pairs, without) != base  # 基线
    for field, value in [("url", repo_url("api2")), ("have", sha("e")), ("want", sha("f"))]:
        assert _fingerprint("ver-1", [{**pairs[0], field: value}, pairs[1]], without) != base, field
    for field, value in [("repoId", "repo-7"), ("repoName", "backend"), ("ref", "refs/heads/master")]:
        assert _fingerprint("ver-1", [{**pairs[0], "item": {**api, field: value}}, pairs[1]], without) != base, field
    assert _fingerprint("ver-1", pairs, []) != base  # 无基线对应的锚点被移除
    assert _fingerprint("ver-1", pairs, [{**without[0], "repoName": "lib2"}]) != base
    assert _fingerprint("ver-1", pairs, without + [web]) != base  # 新增一个无基线对应的锚点


async def test_new_or_removed_without_baseline_anchor_invalidates_the_cache() -> None:
    """版本新增 / 移除「无基线对应」的锚点：各对没变，但 ``withoutBaseline`` 是响应的一部分，不能命中旧记录。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("web", branches={"main": sha("c")})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, two = await _pair(client, fake)
        web = await _repo(client, "web")
        assert (await _ready(client, two["id"]))["withoutBaseline"] == [] and len(fetcher.calls) == 1
        edited = await client.put(
            f"{VERSIONS}/{two['id']}",
            json={"anchors": [{"repoId": api["id"], "ref": "main"}, {"repoId": web["id"], "ref": "main"}]},
        )
        assert edited.status_code == 200, edited.text
        item = await _ready(client, two["id"])
        assert item["withoutBaseline"] == [{"repoId": web["id"], "repoName": "web", "ref": "refs/heads/main"}]
        assert fetcher.pairs() == [(HAVE, WANT)] * 2 and len(_stored(app)) == 1
        edited = await client.put(f"{VERSIONS}/{two['id']}", json={"anchors": [{"repoId": api["id"], "ref": "main"}]})
        assert edited.status_code == 200, edited.text
        assert (await _ready(client, two["id"]))["withoutBaseline"] == []
        assert fetcher.pairs() == [(HAVE, WANT)] * 3


async def test_renaming_the_repo_invalidates_the_cache() -> None:
    """仓库改名：各对没变，但 ``repoName`` 进 commits / files，不能命中旧记录。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        api, two = await _pair(client, fake)
        first = await _ready(client, two["id"])
        assert all(c["repoName"] == "api" for c in first["commits"])
        assert (await client.put(f"{REPOS}/{api['id']}", json={"name": "backend"})).status_code == 200
        renamed = await _ready(client, two["id"])
    assert all(c["repoName"] == "backend" for c in renamed["commits"])
    assert all(f["repoName"] == "backend" for f in renamed["files"])
    assert fetcher.pairs() == [(HAVE, WANT)] * 2


async def test_locked_versions_are_frozen_until_unlocked() -> None:
    """锁定后记录固化（输入变了也不重算）；解锁回进行中后不再固化，指纹变了就重算。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        api, two = await _pair(client, fake)
        assert (await _post(client, two["id"], "lock")).status_code == 200
        frozen = await _ready(client, two["id"])
        fake.repos["api"].advance("main", sha("c"))
        # 基线的 sha 前移到 c：锁定固定当前锚点后，原样带锚点的 PUT 不再重新解析顶端，版本同步才是前移的路径
        # （v1 是进行中的，只动它这一个版本）。
        first = await _first(client)
        assert (await client.post(f"{VERSIONS}/{first['id']}/sync")).status_code == 200
        assert await _ready(client, two["id"]) == frozen  # 输入变了：已锁定，仍返回固化记录
        assert len(fetcher.calls) == 1
        assert (await _post(client, two["id"], "unlock")).status_code == 200
        await _ready(client, two["id"])
    assert fetcher.pairs() == [(HAVE, WANT), (sha("c"), WANT)]  # 解锁后指纹变了：重算


async def test_truncation_caps_commits_and_files() -> None:
    many = _changes(
        _many_commits(MAX_CHANGESET_COMMITS + 5),
        tuple(FileChange(f"src/{index:05d}.py", "modified") for index in range(MAX_CHANGESET_FILES + 5)),
    )
    fetcher = FakeFetcher(many)
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        _, two = await _pair(client, fake)
        item = await _ready(client, two["id"])
    assert (len(item["commits"]), len(item["files"]), item["truncated"]) == (MAX_CHANGESET_COMMITS, MAX_CHANGESET_FILES, True)
    assert item["summary"] == {"commits": MAX_CHANGESET_COMMITS, "files": MAX_CHANGESET_FILES, "contributors": 1}
    assert item["commits"][0]["summary"] == "c0" and item["commits"][-1]["authorTime"] == 1000 - (MAX_CHANGESET_COMMITS - 1)
    assert item["files"][0]["path"] == "src/00000.py" and item["files"][-1]["path"] == f"src/{MAX_CHANGESET_FILES - 1:05d}.py"


async def test_per_pair_truncation_flag_propagates() -> None:
    fetcher = FakeFetcher(RangeChanges((), (), True))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        _, two = await _pair(client, fake)
        item = await _ready(client, two["id"])
    assert (item["status"], item["truncated"], item["commits"]) == ("ready", True, [])


# ----------------------------------------------------------------------
# 失败与重算
# ----------------------------------------------------------------------


async def _two_repos(client: httpx.AsyncClient, fake: FakeGit) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """两个仓库放在不同主机上：同一 origin、同一（空）凭据的组合共享一次冷却，一个失败另一个会被短路。"""
    api = await _repo(client, "api")
    created = await client.post(REPOS, json={"url": repo_url("web", host="10.0.8.8")})
    assert created.status_code == 201, created.text
    web = created.json()
    await _version(client, "v1", [(api["id"], "main"), (web["id"], "main")])
    fake.repos["api"].advance("main", sha("2"))
    fake.repos["web"].advance("main", sha("3"))
    return api, web, await _version(client, "v2", [(api["id"], "main"), (web["id"], "main")])


async def test_partial_failure_keeps_the_other_pairs() -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fake.stub("web", branches={"main": HAVE})
    fetcher = FakeFetcher()
    fetcher.stub(HAVE, sha("2"), GitRemoteError("remote_unreachable"))
    fetcher.stub(HAVE, sha("3"), _changes((_commit("c", "Cid"),)))
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        api, _, two = await _two_repos(client, fake)
        item = await _ready(client, two["id"])
    assert item["status"] == "ready" and [c["sha"] for c in item["commits"]] == [sha("c")]
    assert item["failed"] == [{"repoId": api["id"], "repoName": "api", "ref": "refs/heads/main", "error": UNREACHABLE}]
    assert item["summary"] == {"commits": 1, "files": 1, "contributors": 1}
    assert sorted(fetcher.pairs()) == [(HAVE, sha("2")), (HAVE, sha("3"))]


async def test_all_pairs_failing_is_unavailable_with_a_static_reason() -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fake.stub("web", branches={"main": HAVE})
    fetcher = FakeFetcher(GitRemoteError("remote_auth_failed"))
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _, _, two = await _two_repos(client, fake)
        item = await _ready(client, two["id"])
        row = _stored(app)[0]
    assert item["status"] == "unavailable" and (item["commits"], item["files"], item["contributors"]) == ([], [], [])
    assert [entry["error"]["code"] for entry in item["failed"]] == ["remote_auth_failed"] * 2
    assert (row["status"], row["reason"]) == ("unavailable", "remote_auth_failed")
    assert "reason" not in item  # reason 只在表里；接口用 failed[] 说明


async def test_rolled_back_ref_fails_inline_with_its_own_code_and_keeps_the_other_pairs() -> None:
    """WHTEST-627：引用被回退——当前版本锚在上一版所指提交的祖先上，这一对是反向范围（want 在 have 的历史里）。
    远端没有出错：取数抛的是 ``RangeReversedError`` 而不是 ``GitRemoteError``，变更集把它记成可区分的行内错误，
    不归成 ``remote_protocol_error``，也不连累其它对。"""
    reversed_range = git_refs.RangeReversedError()
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fake.stub("web", branches={"main": HAVE})
    fetcher = FakeFetcher()
    fetcher.stub(HAVE, sha("2"), reversed_range)
    fetcher.stub(HAVE, sha("3"), _changes((_commit("c", "Cid"),)))
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, _, two = await _two_repos(client, fake)
        item = await _ready(client, two["id"])
    assert item["status"] == "ready" and [c["sha"] for c in item["commits"]] == [sha("c")]
    reversed_error = {"code": "changes_range_reversed", "message": reversed_range.message}
    assert item["failed"] == [{"repoId": api["id"], "repoName": "api", "ref": "refs/heads/main", "error": reversed_error}]
    assert item["summary"] == {"commits": 1, "files": 1, "contributors": 1}
    assert sorted(fetcher.pairs()) == [(HAVE, sha("2")), (HAVE, sha("3"))]
    assert _service(app)._outbound._fetch_breaker._size() == 0  # 远端没有出错：取数熔断表不登记


async def test_refresh_recomputes_records_with_failures_but_not_clean_ones() -> None:
    fake = FakeGit()
    fetcher = FakeFetcher(GitRemoteError("remote_busy"))
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        _, two = await _pair(client, fake)
        assert (await _ready(client, two["id"]))["status"] == "unavailable" and len(fetcher.calls) == 1
        assert (await _ready(client, two["id"]))["status"] == "unavailable" and len(fetcher.calls) == 1  # 指纹相同：不重算
        fetcher.default = _changes((_commit("d", "Dan", "dan@example.com"),))
        recovered = await _ready(client, two["id"], refresh="true")
        assert recovered["status"] == "ready" and [c["sha"] for c in recovered["commits"]] == [sha("d")]
        assert len(fetcher.calls) == 2
        assert (await _ready(client, two["id"]))["status"] == "ready" and len(fetcher.calls) == 2  # 干净的 ready：refresh 也不重算
        fetcher.default = GitRemoteError("remote_busy")
        assert (await _ready(client, two["id"], refresh="true"))["status"] == "ready" and len(fetcher.calls) == 2


async def test_refresh_recomputes_a_frozen_record_that_has_failures() -> None:
    fake = FakeGit()
    fetcher = FakeFetcher(GitRemoteError("remote_unreachable"))
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        _, two = await _pair(client, fake)
        assert (await _ready(client, two["id"]))["status"] == "unavailable"
        assert (await _post(client, two["id"], "lock")).status_code == 200
        assert (await _ready(client, two["id"]))["status"] == "unavailable" and len(fetcher.calls) == 1  # 固化：不自动重算
        fetcher.default = _changes((_commit("e"),))
        assert (await _ready(client, two["id"], refresh="true"))["status"] == "ready" and len(fetcher.calls) == 2
        assert (await _ready(client, two["id"]))["status"] == "ready" and len(fetcher.calls) == 2  # 干净后固化


async def test_partial_failure_is_recomputed_on_refresh() -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fake.stub("web", branches={"main": HAVE})
    fetcher = FakeFetcher(GitRemoteError("remote_unreachable"))
    fetcher.stub(HAVE, sha("2"), _changes((_commit("c", "Cid"),)))
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        _, _, two = await _two_repos(client, fake)
        partial = await _ready(client, two["id"])
        assert partial["status"] == "ready" and len(partial["failed"]) == 1 and len(fetcher.calls) == 2
        fetcher.default = _changes((_commit("d", "Dee", "dee@example.com"),))
        full = await _ready(client, two["id"], refresh="true")
        assert (full["status"], full["failed"], len(fetcher.calls)) == ("ready", [], 4)
        assert sorted(c["sha"] for c in full["commits"]) == [sha("c"), sha("d")]


# ----------------------------------------------------------------------
# 显式起始版本（对比详情，?base=）
# ----------------------------------------------------------------------


async def _ladder(
    client: httpx.AsyncClient, fake: FakeGit
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """api 一个仓库三个版本，都锚在 main 上：v1 在 HAVE、v2 在 WANT、v3 在 sha("3")（相邻两个版本差一次前移）。"""
    fake.stub("api", branches={"main": HAVE})
    api = await _repo(client, "api")
    one = await _version(client, "v1", [(api["id"], "main")])
    fake.repos["api"].advance("main", WANT)
    two = await _version(client, "v2", [(api["id"], "main")])
    fake.repos["api"].advance("main", sha("3"))
    return api, one, two, await _version(client, "v3", [(api["id"], "main")])


async def _rolled_back(
    client: httpx.AsyncClient, fake: FakeGit
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """api 的引用被回退：v1 锚在 WANT（当时的顶端）上，之后 main 回到 HAVE，v2 锚在 HAVE 上。v1 → v2 是反向范围。"""
    fake.stub("api", branches={"main": WANT})
    api = await _repo(client, "api")
    one = await _version(client, "v1", [(api["id"], "main")])
    fake.repos["api"].advance("main", HAVE)
    return api, one, await _version(client, "v2", [(api["id"], "main")])


def _repo_item(repo: dict[str, Any]) -> dict[str, Any]:
    return {"repoId": repo["id"], "repoName": repo["name"], "ref": "refs/heads/main"}


async def _frozen_base_pair(
    client: httpx.AsyncClient, fake: FakeGit
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """v1 锚在 HAVE 上并锁定（锁定固定的是当前锚点），远端前移到 WANT 后 v2 锚在 WANT 上：两个版本两端 sha 不同，v2 可以随时锁定。"""
    fake.stub("api", branches={"main": HAVE})
    api = await _repo(client, "api")
    one = await _version(client, "v1", [(api["id"], "main")])
    assert (await _post(client, one["id"], "lock")).status_code == 200
    fake.repos["api"].advance("main", WANT)
    return api, one, await _version(client, "v2", [(api["id"], "main")])


REVERSED_ERROR = {"code": "changes_range_reversed", "message": git_refs.RangeReversedError().message}


async def test_explicit_base_pairs_anchors_by_repository_regardless_of_ref() -> None:
    """对比详情只按仓库对齐、不要求同引用：起始版本锚在 main、目标版本锚在 develop 也配成一对
    （自动上一版要求同引用，这一对在它那里是 no_baseline）。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE, "develop": WANT})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api = await _repo(client, "api")
        one = await _version(client, "v1", [(api["id"], "main")])
        two = await _version(client, "v2", [(api["id"], "develop")])
        assert (await _ready(client, two["id"]))["status"] == "no_baseline" and fetcher.calls == []
        item = await _ready(client, two["id"], base=one["id"])
        rows = _pairs_stored(app)
    assert item["status"] == "ready" and item["baseline"] == {"versionId": one["id"], "name": "v1"}
    assert set(item) == ITEM_KEYS
    assert fetcher.pairs() == [(HAVE, WANT)] and fetcher.calls[0]["url"] == repo_url("api")
    assert item["reversed"] == [] and [c["sha"] for c in item["commits"]] == [sha("a"), sha("b")]
    assert all(entry["repoId"] == api["id"] for entry in item["commits"] + item["files"])
    assert (item["failed"], item["withoutBaseline"], item["truncated"]) == ([], [], False)
    assert item["summary"] == {"commits": 2, "files": 1, "contributors": 2} and item["computedAt"]
    assert [(row["base_version_id"], row["version_id"], row["status"]) for row in rows] == [
        (one["id"], two["id"], "ready")
    ]
    assert len(rows[0]["fingerprint"]) == 64 and _stored(app) == []  # 自动上一版那张表不写


async def test_explicit_base_pairs_a_relinked_repository_by_url() -> None:
    """仓库解除后重新关联（id 变了、地址没变）：起始版本里 ``repoId`` 已置空的锚点按 ``repoUrl`` 对上，取数走新仓库的地址。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        first = await _repo(client, "api")
        one = await _version(client, "v1", [(first["id"], "main")])
        assert (await _post(client, one["id"], "lock")).status_code == 200
        assert (await client.delete(f"{REPOS}/{first['id']}")).status_code == 200  # 固化版本保留快照、repoId 置空
        fake.repos["api"].advance("main", WANT)
        second = await _repo(client, "api")  # 同一地址重新关联
        assert second["id"] != first["id"]
        two = await _version(client, "v2", [(second["id"], "main")])
        item = await _ready(client, two["id"], base=one["id"])
    assert item["status"] == "ready" and fetcher.pairs() == [(HAVE, WANT)]
    assert fetcher.calls[0]["url"] == repo_url("api")
    assert item["commits"][0]["repoId"] == second["id"] and item["files"][0]["repoId"] == second["id"]


# ----------------------------------------------------------------------
# 对齐：与前端 compareVersions 同一规则、同一份输入（WHTEST-710）
# ----------------------------------------------------------------------


def _memory_service(fake: FakeGit, fetcher: FakeFetcher) -> CoreProjectConfigService:
    """不经过路由的服务层 + 内存 store：出站走假 Git 服务端、取数走假 fetcher。
    绑定内存持久化管理器是为了登记主密钥来源（未绑定的 SecretBox 拒绝加解密）。"""
    service = CoreProjectConfigService(
        transport=httpx.MockTransport(fake),
        fetcher=fetcher,
        policy=OutboundPolicy(),
        now=ticking_now(),
    )
    service.bind_persistence(SimpleNamespace(dsn=None, memory_only=True))
    return service


async def _anchored(
    service: CoreProjectConfigService, name: str, repo: dict[str, Any]
) -> dict[str, Any]:
    """一个只锚在 ``repo`` 的 main 上的版本（建出来是进行中）。"""
    anchors = [{"repoId": repo["id"], "ref": "main"}]
    return await service.create_version(T, P, ACTOR, {"name": name, "anchors": anchors})


async def _anchors_of(
    service: CoreProjectConfigService,
) -> dict[str, list[tuple[str | None, str, str]]]:
    """各版本的锚点（版本 item 里的 ``anchors``，对比弹窗拿到的就是这一份）：(repoId, repoUrl, sha)。"""
    shown = await service.list_versions(T, P)
    return {
        version["name"]: [(a["repoId"], a["repoUrl"], a["sha"]) for a in version["anchors"]]
        for version in shown
    }


async def _swapped_addresses(
    fake: FakeGit, service: CoreProjectConfigService
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """守护的复现序列（WHTEST-710）：X 在 moved、Y 在 y-old；v1 按 [X, Y] 的顺序建锚点后锁定；X 改到别的地址、Y 再改到 moved；
    v2 只含 Y（提交已经前移）。返回 (X, Y, v1, v2)。此时 v1 里 X 的快照地址与 v2 里 Y 的地址相同——按地址比，X 也会命中。"""
    fake.stub("moved", branches={"main": sha("1")})  # X 起初的地址
    fake.stub("y-old", branches={"main": sha("2")})  # Y 起初的地址
    fake.stub("x-new", branches={"main": sha("1")})  # X 后来改到的地址
    x = await service.create_repo(T, P, ACTOR, {"url": repo_url("moved")})
    y = await service.create_repo(T, P, ACTOR, {"url": repo_url("y-old")})
    anchors = [{"repoId": repo["id"], "ref": "main"} for repo in (x, y)]  # 锚点顺序 [X, Y]
    one = await service.create_version(T, P, ACTOR, {"name": "v1", "anchors": anchors})
    await service.lock_version(T, P, ACTOR, one["id"])
    await service.update_repo(T, P, ACTOR, x["id"], {"url": repo_url("x-new")})
    await service.update_repo(T, P, ACTOR, y["id"], {"url": repo_url("moved")})
    fake.repos["moved"].advance("main", sha("3"))
    return x, y, one, await _anchored(service, "v2", y)


async def test_explicit_base_pairs_by_repo_id_first_even_after_repository_addresses_swap() -> None:
    """WHTEST-710（守护的复现序列，见 ``_swapped_addresses``）——对比详情。v1 → v2：Y 按 ``repoId`` 就配上了，X 不进任何一对，
    取数的 have 是 v1 里 Y 的提交。修之前服务端逐个目标锚点、按起始锚点顺序取首个命中：X 的快照地址先按地址命中，
    实际取的是 v1.X → v2.Y，而前端这一行展示的是 v1.Y → v2.Y。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    service = _memory_service(fake, fetcher)
    x, y, one, two = await _swapped_addresses(fake, service)
    item = await service.version_changeset(T, P, two["id"], base=one["id"])
    assert await _anchors_of(service) == {
        "v2": [(y["id"], repo_url("moved"), sha("3"))],
        "v1": [(x["id"], repo_url("moved"), sha("1")), (y["id"], repo_url("y-old"), sha("2"))],
    }
    assert fetcher.pairs() == [(sha("2"), sha("3"))]  # have 是 v1 里 Y 的提交；X 的提交不在任何一对里
    assert (item["status"], item["withoutBaseline"], item["reversed"]) == ("ready", [], [])
    assert item["commits"] and {commit["repoId"] for commit in item["commits"]} == {y["id"]}


async def test_previous_version_pairs_by_repo_id_first_after_repository_addresses_swap() -> None:
    """同一个序列在自动上一版模式下（守护的复现序列，见 ``_swapped_addresses``）：v2 的上一版是 v1（Y 同仓库同引用），
    配对同样是「先 repoId + ref、再 repoUrl + ref」——取数的 have 是 v1 里 Y 的提交，X 不进任何一对。
    修之前逐个目标锚点取首个「同仓库同引用」命中：X 与 Y 同引用、快照地址又相同，先命中 X。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    service = _memory_service(fake, fetcher)
    x, y, one, two = await _swapped_addresses(fake, service)
    item = await service.version_changeset(T, P, two["id"])
    assert item["baseline"] == {"versionId": one["id"], "name": "v1"}
    assert fetcher.pairs() == [(sha("2"), sha("3"))]  # have 是 v1 里 Y 的提交；X 的提交不在任何一对里
    assert (item["status"], item["withoutBaseline"]) == ("ready", [])
    assert item["commits"] and {commit["repoId"] for commit in item["commits"]} == {y["id"]}


async def test_pairing_reads_the_anchors_the_compare_dialog_is_shown() -> None:
    """规则相同，输入也得是同一份（版本 item 里的锚点）：进行中版本的仓库地址读时取仓库**当前**的地址，锚点里存的还是旧快照。
    仓库 R 建锚点之后改了地址、新地址恰好是起始版本（已锁定）里一个后来被解除关联的仓库留下的——前端按地址把这一行对上，
    服务端也按地址对上并取数（按旧快照比就把它算成「没有基线对应」，界面却在等这一行的数据）。
    自动上一版模式读的也是这一份：按锚点里的旧地址选上一版时，v2 根本选不出上一版（``no_baseline``）。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("moved", branches={"main": sha("1")})
    fake.stub("r-old", branches={"main": sha("2")})
    service = _memory_service(fake, fetcher)
    gone = await service.create_repo(T, P, ACTOR, {"url": repo_url("moved")})
    one = await _anchored(service, "v1", gone)
    await service.lock_version(T, P, ACTOR, one["id"])
    await service.delete_repo(T, P, gone["id"])  # 固化版本保留快照：repoId 置空、地址还是 moved
    repo = await service.create_repo(T, P, ACTOR, {"url": repo_url("r-old")})
    two = await _anchored(service, "v2", repo)
    await service.update_repo(T, P, ACTOR, repo["id"], {"url": repo_url("moved")})
    stored = json.loads(service._store.get_version(T, P, two["id"])["anchors_json"])[0]
    assert stored["repoUrl"] == repo_url("r-old")  # 锚点里存的还是建锚点当时的地址
    assert await _anchors_of(service) == {
        "v2": [(repo["id"], repo_url("moved"), sha("2"))],  # 读时取仓库当前的地址
        "v1": [(None, repo_url("moved"), sha("1"))],
    }
    item = await service.version_changeset(T, P, two["id"], base=one["id"])
    assert fetcher.pairs() == [(sha("1"), sha("2"))]
    assert fetcher.calls[0]["url"] == repo_url("moved")
    assert (item["status"], item["withoutBaseline"]) == ("ready", [])
    assert item["commits"] and {commit["repoId"] for commit in item["commits"]} == {repo["id"]}
    fetcher.calls.clear()
    auto = await service.version_changeset(T, P, two["id"])
    assert (auto["status"], auto["withoutBaseline"]) == ("ready", [])
    assert auto["baseline"] == {"versionId": one["id"], "name": "v1"}
    assert fetcher.pairs() == [(sha("1"), sha("2"))]


async def test_pairing_reads_the_live_address_of_an_active_start_version() -> None:
    """同一个规则的另一头：起始版本进行中（地址读时取仓库当前的）、目标版本已锁定且它的仓库后来被解除关联
    （``repoId`` 为 null，只剩快照地址）。前端按地址把这一行对上；服务端也配上——目标锚点所指的仓库已不在，
    这一对按 ``repo_unlinked`` 记失败、不出站，而不是把它算成「没有基线对应」。
    自动上一版模式读的也是这一份：按锚点里的旧地址选上一版时同样选不出 v1。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("moved", branches={"main": sha("1")})
    fake.stub("r-old", branches={"main": sha("2")})
    service = _memory_service(fake, fetcher)
    repo = await service.create_repo(T, P, ACTOR, {"url": repo_url("r-old")})
    one = await _anchored(service, "v1", repo)  # 起始版本进行中，建在 v2 之前
    gone = await service.create_repo(T, P, ACTOR, {"url": repo_url("moved")})
    two = await _anchored(service, "v2", gone)
    await service.lock_version(T, P, ACTOR, two["id"])
    await service.delete_repo(T, P, gone["id"])
    await service.update_repo(T, P, ACTOR, repo["id"], {"url": repo_url("moved")})
    assert await _anchors_of(service) == {
        "v1": [(repo["id"], repo_url("moved"), sha("2"))],
        "v2": [(None, repo_url("moved"), sha("1"))],
    }
    item = await service.version_changeset(T, P, two["id"], base=one["id"])
    assert item["status"] == "unavailable"
    assert item["failed"] == [
        {
            "repoId": None,
            "repoName": "moved",
            "ref": "refs/heads/main",
            "error": {"code": "repo_unlinked", "message": "仓库已解除关联"},
        }
    ]
    assert (item["withoutBaseline"], fetcher.calls) == ([], [])
    auto = await service.version_changeset(T, P, two["id"])
    assert (auto["status"], auto["baseline"]["versionId"]) == ("unavailable", one["id"])
    assert (auto["failed"], auto["withoutBaseline"], fetcher.calls) == (item["failed"], [], [])


def _anchor(
    repo_id: str | None,
    name: str,
    commit: str,
    *,
    ref: str = "refs/heads/main",
    url: str | None = None,
) -> dict[str, Any]:
    """与 ``versionsCompare.test.ts`` 的 ``anchor`` 同一构造：仓库 id（解除关联后为 None）、名称、提交；引用与地址可改。"""
    return {
        "repoId": repo_id,
        "repoName": name,
        "repoUrl": url or f"https://git.example/{name}.git",
        "ref": ref,
        "sha": commit,
    }


def _row(base: dict[str, Any] | None, target: dict[str, Any] | None) -> str:
    """一行「行键 结论 是否取数」；行键 / 结论 / 是否取数的算法照抄前端的 ``compareRow``。"""
    if target is None:
        kind, key = "onlyFrom", base["repoId"] or f"url:{base['repoUrl']}"
    elif base is None:
        kind, key = "onlyTo", target["repoId"] or f"url:{target['repoUrl']}"
    else:
        kind = "changed" if base["sha"] != target["sha"] or base["ref"] != target["ref"] else "same"
        key = target["repoId"] or base["repoId"] or f"url:{target['repoUrl']}"
    ranged = base is not None and target is not None and base["sha"] != target["sha"]
    return f"{key} {kind} {'ranged' if ranged else '-'}"


def _server_rows(bases: list[dict[str, Any]], targets: list[dict[str, Any]]) -> list[str]:
    """服务端配对结论的速写，与前端 ``versionsCompare.test.ts`` 的 ``outline(compareVersions(from, to))`` 是同一种写法：
    行按起始版本的锚点顺序排、只在目标版本里的排在后面。"""
    pairs = _pair_by_repo(targets, bases)
    paired = [(target, hit) for target, hit in zip(targets, pairs, strict=True)]
    rows = [(base, next((t for t, hit in paired if hit is base), None)) for base in bases]
    rows += [(None, target) for target, hit in paired if hit is None]
    return [_row(base, target) for base, target in rows]


def _server_fetch(
    bases: list[dict[str, Any]], targets: list[dict[str, Any]]
) -> tuple[list[tuple[str, str]], list[str]]:
    """服务端为这一对版本真正取数的 (have, want)，与 ``withoutBaseline`` 里的仓库。"""
    pairs = _pair_by_repo(targets, bases)
    repos = {
        target["repoId"]: {
            "id": target["repoId"],
            "name": target["repoName"],
            "url": target["repoUrl"],
            "secret_id": None,
        }
        for target in targets
        if target["repoId"]
    }
    plan, without = _plan({"status": "active"}, repos, targets, pairs)
    fetched = sorted((pair["have"], pair["want"]) for pair in plan)
    return fetched, [entry["repoId"] or entry["repoName"] for entry in without]


def _a(repo_id: str | None, name: str, commit: str, **where: str) -> dict[str, Any]:
    return _anchor(repo_id, name, sha(commit), **where)


U = "https://git.example"
# 与 apps/web/tests/versionsCompare.test.ts 的对齐用例一一对应：锚点表照抄，期望值是那边断言的 outline 原文，
# 外加服务端据此取数的 (have, want) 与「没有基线对应」的仓库。两边任何一侧改了规则，这里都要跟着改。
FRONTEND_ALIGN_CASES = [
    # 「anchors of the two versions line up by repoId first: paired rows keep the starting version
    # order, to-only rows follow」
    (
        "by-repo-id-first",
        [_a("api", "api", "1"), _a("web", "web", "2"), _a("lib", "lib", "3")],
        [
            _a("web", "web", "9"),
            _a("lib", "lib", "3", ref="refs/tags/v1"),
            _a("api", "api", "1"),
            _a("svc", "svc", "4"),
        ],
        ["api same -", "web changed ranged", "lib changed -", "svc onlyTo -"],
        [(sha("2"), sha("9"))],
        ["svc"],
    ),
    # 同一对版本反过来比：svc 成了「仅起始版本」，行序仍跟着起始版本
    (
        "by-repo-id-first-reversed",
        [
            _a("web", "web", "9"),
            _a("lib", "lib", "3", ref="refs/tags/v1"),
            _a("api", "api", "1"),
            _a("svc", "svc", "4"),
        ],
        [_a("api", "api", "1"), _a("web", "web", "2"), _a("lib", "lib", "3")],
        ["web changed ranged", "lib changed -", "api same -", "svc onlyFrom -"],
        [(sha("9"), sha("2"))],
        [],
    ),
    ("no-anchors", [], [], [], [], []),
    # 「a repository unlinked and linked again (same URL, new id) still lines up by URL,
    # whichever side carries the id」
    (
        "relinked-start-unlinked",
        [_a(None, "api", "1")],
        [_a("r-new", "api", "2")],
        ["r-new changed ranged"],
        [(sha("1"), sha("2"))],
        [],
    ),
    (
        "relinked-target-unlinked",
        [_a("r-old", "api", "1")],
        [_a(None, "api", "2")],
        ["r-old changed ranged"],
        [(sha("1"), sha("2"))],  # 服务端照常配上；仓库已不在，取数阶段按 repo_unlinked 记失败、不出站
        [],
    ),
    (
        "relinked-both-unlinked",
        [_a(None, "api", "1")],
        [_a(None, "api", "2")],
        [f"url:{U}/api.git changed ranged"],
        [(sha("1"), sha("2"))],
        [],
    ),
    (
        "relinked-target-only",
        [],
        [_a(None, "api", "1")],
        [f"url:{U}/api.git onlyTo -"],
        [],
        ["api"],
    ),
    (
        "relinked-same-commit",
        [_a(None, "api", "1")],
        [_a("r-new", "api", "1")],
        ["r-new same -"],
        [],
        [],
    ),
    (
        "relinked-different-repositories",
        [_a(None, "api", "1")],
        [_a(None, "web", "2")],
        [f"url:{U}/api.git onlyFrom -", f"url:{U}/web.git onlyTo -"],
        [],
        ["web"],
    ),
    # 「repoId wins over repoUrl: an anchor already paired by id is never paired again by URL」——
    # 仓库 1 改过地址（起始在 shared、目标在 moved），新关联的仓库 2 用了它原来的地址：1 仍按 id 对上，2 是「仅目标版本」
    (
        "id-wins-over-url",
        [_a("1", "one", "1", url=f"{U}/shared.git")],
        [_a("1", "one", "2", url=f"{U}/moved.git"), _a("2", "two", "3", url=f"{U}/shared.git")],
        ["1 changed ranged", "2 onlyTo -"],
        [(sha("1"), sha("2"))],
        ["2"],
    ),
    # 目标版本里另一个仓库的地址恰好等于仓库 1 的地址、且排在它前面：带 id 的那个先对上，另一个不会按地址抢同一个起始锚点
    (
        "id-wins-though-another-anchor-sits-on-the-url-first",
        [_a("1", "one", "1", url=f"{U}/shared.git")],
        [_a("x", "x", "3", url=f"{U}/shared.git"), _a("1", "one", "4")],
        ["1 changed ranged", "x onlyTo -"],
        [(sha("1"), sha("4"))],
        ["x"],
    ),
    # 「only rows whose two anchors sit on different commits have a range — the pairs the server
    # fetches」：提交与引用都相同 → 相同；提交相同、引用不同 → 已变化但没有范围；只有一侧有锚点 → 没有范围
    (
        "range-only-where-commits-differ",
        [_a("api", "api", "a"), _a("web", "web", "b"), _a("lib", "lib", "c")],
        [_a("api", "api", "a"), _a("web", "web", "b", ref="refs/tags/v1"), _a("svc", "svc", "d")],
        ["api same -", "web changed -", "lib onlyFrom -", "svc onlyTo -"],
        [],
        ["svc"],
    ),
    (
        "no-range-when-target-has-no-anchors",
        [_a("api", "api", "a"), _a("web", "web", "b"), _a("lib", "lib", "c")],
        [],
        ["api onlyFrom -", "web onlyFrom -", "lib onlyFrom -"],
        [],
        [],
    ),
]


@pytest.mark.parametrize(
    ("bases", "targets", "outline", "fetched", "without"),
    [case[1:] for case in FRONTEND_ALIGN_CASES],
    ids=[case[0] for case in FRONTEND_ALIGN_CASES],
)
def test_server_pairing_agrees_with_the_frontend_compare_rows(
    bases: list[dict[str, Any]],
    targets: list[dict[str, Any]],
    outline: list[str],
    fetched: list[tuple[str, str]],
    without: list[str],
) -> None:
    """锁住「两边结论相同」：前端每一行标了要取数的，服务端恰好为那一对 (起始提交 → 目标提交) 取数；标了「仅目标版本」的
    进 ``withoutBaseline``；其余的（相同 / 仅起始版本 / 提交相同只有引用不同）服务端不出站。"""
    assert _server_rows(bases, targets) == outline
    assert _server_fetch(bases, targets) == (fetched, without)


DEV = "refs/heads/dev"
# 自动上一版的配对（``_pair_by_target``）——「同仓库同引用」：先 repoId + ref，剩下的再 repoUrl + ref，每个锚点至多配一次。
# 每个用例给出 (基线锚点, 当前锚点, 期望)，期望是每个当前锚点配上的基线锚点下标、没配上为 None。
PREVIOUS_PAIRING_CASES = [
    # 守护的复现序列：v1 = [X@moved, Y@y-old]，v2 = [Y@moved]。按地址比 X 也命中，但 Y 按 repoId 就配上了
    (
        "guardian-sequence",
        [_a("x", "x", "1", url=f"{U}/moved.git"), _a("y", "y", "2", url=f"{U}/y-old.git")],
        [_a("y", "y", "3", url=f"{U}/moved.git")],
        [1],
    ),
    (
        "repo-id-wins-over-url",
        [_a("1", "one", "1", url=f"{U}/shared.git")],
        [_a("1", "one", "2", url=f"{U}/moved.git"), _a("2", "two", "3", url=f"{U}/shared.git")],
        [0, None],
    ),
    # 仓库解除后重新关联（id 变了、地址没变）：按地址 + 引用对上，哪一侧没有 id 都行
    ("relinked-by-url", [_a(None, "api", "1")], [_a("r-new", "api", "2")], [0]),
    ("relinked-by-url-target-unlinked", [_a("r-old", "api", "1")], [_a(None, "api", "2")], [0]),
    # 同引用是硬条件：仓库相同、引用不同不配（按地址的那一遍同样要求引用相同）
    ("ref-must-match", [_a("api", "api", "1")], [_a("api", "api", "2", ref=DEV)], [None]),
    (
        "url-fallback-needs-same-ref",
        [_a(None, "api", "1")],
        [_a("r-new", "api", "2", ref=DEV)],
        [None],
    ),
    # 每个锚点至多配一次：同一侧出现重复的地址（经接口造不出来）时，只有先到的那一个配得上
    (
        "base-anchor-taken-once",
        [_a(None, "api", "1")],
        [_a("r-new", "api", "2"), _a("r-2", "api", "3")],
        [0, None],
    ),
    # 各按各的仓库配，与顺序无关；引用不同的 lib、只在当前版本里的 svc 都不配
    (
        "several-repositories",
        [_a("api", "api", "1"), _a("web", "web", "2"), _a("lib", "lib", "3")],
        [
            _a("web", "web", "9"),
            _a("lib", "lib", "3", ref="refs/tags/v1"),
            _a("api", "api", "1"),
            _a("svc", "svc", "4"),
        ],
        [1, None, 0, None],
    ),
]


@pytest.mark.parametrize(
    ("bases", "targets", "expected"),
    [case[1:] for case in PREVIOUS_PAIRING_CASES],
    ids=[case[0] for case in PREVIOUS_PAIRING_CASES],
)
def test_previous_pairing_is_repo_id_and_ref_first_then_url_and_ref(
    bases: list[dict[str, Any]], targets: list[dict[str, Any]], expected: list[int | None]
) -> None:
    """自动上一版的配对规则：两个模式共用同一个裁决（``_pair_in_two_passes``），只是多了「引用相同」这一列。"""
    matched: list[int | None] = []
    for hit in _pair_by_target(targets, bases):
        index = None if hit is None else next(i for i, base in enumerate(bases) if base is hit)
        matched.append(index)
    assert matched == expected


async def test_explicit_base_skips_identical_anchors_and_lists_target_anchors_without_a_counterpart() -> None:
    """两端 sha 相同的锚点跳过（不出站）；目标版本里有、起始版本里没有对应锚点的进 ``withoutBaseline``。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fake.stub("web", branches={"main": sha("c")})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        one = await _version(client, "v1", [(api["id"], "main")])
        two = await _version(client, "v2", [(api["id"], "main"), (web["id"], "main")])  # api 两端同一个提交
        item = await _ready(client, two["id"], base=one["id"])
        rows = _pairs_stored(app)
    assert item["status"] == "ready" and fetcher.calls == []
    assert item["withoutBaseline"] == [_repo_item(web)]
    assert (item["commits"], item["files"], item["contributors"], item["reversed"]) == ([], [], [], [])
    assert item["summary"] == {"commits": 0, "files": 0, "contributors": 0} and item["computedAt"]
    assert len(rows) == 1 and json.loads(rows[0]["without_baseline_json"]) == item["withoutBaseline"]


async def test_explicit_base_with_nothing_to_compare_is_ready_with_empty_lists() -> None:
    """没有任何可比较的对（目标版本没有锚点 / 起始版本没有锚点）：``ready`` + 空清单，不设 ``no_baseline``；
    照落一条记录，之后命中缓存。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api = await _repo(client, "api")
        one = await _version(client, "v1", [(api["id"], "main")])
        empty = await _version(client, "v2")  # 零锚点：自动上一版是 no_baseline，对比详情是 ready
        item = await _ready(client, empty["id"], base=one["id"])
        again = await _ready(client, empty["id"], base=one["id"])
        assert (await _ready(client, empty["id"]))["status"] == "no_baseline"
        bare = await _version(client, "v3")  # 起始版本没有锚点：目标版本的锚点全部进 withoutBaseline
        other = await _ready(client, one["id"], base=bare["id"])
        rows = _pairs_stored(app)
    assert item == {
        "versionId": empty["id"],
        "status": "ready",
        "baseline": {"versionId": one["id"], "name": "v1"},
        "summary": {"commits": 0, "files": 0, "contributors": 0},
        "commits": [],
        "files": [],
        "contributors": [],
        "failed": [],
        "withoutBaseline": [],
        "truncated": False,
        "computedAt": item["computedAt"],
        "reversed": [],
    }
    assert again == item and fetcher.calls == []
    assert other["status"] == "ready" and other["withoutBaseline"] == [_repo_item(api)]
    assert sorted((row["base_version_id"], row["version_id"]) for row in rows) == sorted(
        [(one["id"], empty["id"]), (bare["id"], one["id"])]
    )
    assert all(row["status"] == "ready" for row in rows) and _stored(app) == []


async def test_explicit_base_cache_hit_and_upsert_keep_the_first_record_id() -> None:
    """一对版本一条记录：指纹相同直接返回；输入变了（仓库改名）现算并整行换掉，``id`` 保持首次写入的值。"""
    fake = FakeGit()
    fetcher = FakeFetcher()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, one, two, three = await _ladder(client, fake)
        adjacent = await _ready(client, three["id"], base=two["id"])
        assert await _ready(client, three["id"], base=two["id"]) == adjacent
        apart = await _ready(client, three["id"], base=one["id"])  # 另一对版本：另一条记录
        assert fetcher.pairs() == [(WANT, sha("3")), (HAVE, sha("3"))]
        assert await _ready(client, three["id"], base=two["id"]) == adjacent
        assert len(fetcher.calls) == 2
        ids = {(row["base_version_id"], row["version_id"]): row["id"] for row in _pairs_stored(app)}
        assert (await client.put(f"{REPOS}/{api['id']}", json={"name": "backend"})).status_code == 200
        renamed = await _ready(client, three["id"], base=two["id"])
        renamed_apart = await _ready(client, three["id"], base=one["id"])
        rows = {(row["base_version_id"], row["version_id"]): row["id"] for row in _pairs_stored(app)}
    assert all(c["repoName"] == "backend" for c in renamed["commits"] + renamed_apart["commits"])
    assert apart["commits"][0]["repoName"] == "api" and fetcher.pairs()[2:] == fetcher.pairs()[:2]
    assert rows == ids and len(rows) == 2  # 两条记录各自 upsert：id 不变、没有多出来的行


class _EchoCommitLister:
    """假的取最近提交（WHTEST-1081 的锁定确认用）：回包里就是 ``want`` 这一条，记下每次调用。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, url: str, *, want: str, depth: int, **kwargs: Any) -> RangeChanges:
        self.calls.append(want)
        return RangeChanges(
            (
                Commit(
                    want, (), "Ada", "ada@example.com", 1_700_000_000, 0, "Ada", "ada@example.com", 1_700_000_000, 0, "echo"
                ),
            ),
            (),
            False,
        )


async def test_explicit_base_recomputes_while_either_version_is_still_active() -> None:
    """两个版本都已固化记录才固化：只固化起始版本、或只固化目标版本时，任何一端的输入变了都重算。
    （锁定固定的是当前锚点：v1 先用版本同步推到顶端 sha("3") 再锁定；远端前移后，解锁回来的 v1 同样用版本同步
    推到 sha("5")——同步只动这一个版本，原样带锚点的 PUT 不再重新解析顶端。）"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    echo = _EchoCommitLister()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, one, two, _ = await _ladder(client, fake)
        assert (await _post(client, one["id"], "sync")).status_code == 200  # v1 推到顶端 sha("3")：要顶端先同步
        app.state.runtime.core.project_config._outbound._commit_lister = echo  # 锁定的库存提交确认（WHTEST-1081）
        assert (await _post(client, one["id"], "lock")).status_code == 200  # 只固化起始版本（v1 固化在 sha("3")）
        await _ready(client, two["id"], base=one["id"])
        fake.repos["api"].advance("main", sha("4"))
        assert (await _post(client, two["id"], "sync")).status_code == 200  # 进行中的目标版本跟着前移
        await _ready(client, two["id"], base=one["id"])
        assert (await _post(client, one["id"], "unlock")).status_code == 200
        assert (await _post(client, two["id"], "lock")).status_code == 200  # 换过来：只固化目标版本（v2 停在 sha("4")）
        fake.repos["api"].advance("main", sha("5"))
        # 进行中的起始版本跟着前移：输入真的变了（锁定固定当前锚点后，原样带锚点的 PUT 不再重新解析顶端，
        # 版本同步才是前移的路径——只动这一个版本）。
        assert (await client.post(f"{VERSIONS}/{one['id']}/sync")).status_code == 200
        await _ready(client, two["id"], base=one["id"])
    assert fetcher.pairs() == [(sha("3"), WANT), (sha("3"), sha("4")), (sha("5"), sha("4"))]


async def test_explicit_base_record_is_frozen_once_both_versions_are_frozen() -> None:
    """两个版本都已锁定 / 已发布 / 已归档：记录固化，输入变了（仓库被解除关联）也不重算。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        api, one, two = await _frozen_base_pair(client, fake)
        first = await _ready(client, two["id"], base=one["id"])
        assert (await _post(client, two["id"], "lock")).status_code == 200
        assert (await client.delete(f"{REPOS}/{api['id']}")).status_code == 200  # 锚点留快照、repoId 置空
        frozen = await _ready(client, two["id"], base=one["id"])
    assert frozen == first and len(fetcher.calls) == 1


async def test_explicit_base_refresh_recomputes_only_records_with_failures() -> None:
    fake = FakeGit()
    fetcher = FakeFetcher(GitRemoteError("remote_busy"))
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _, two = await _pair(client, fake)
        one = await _first(client)
        failed = await _ready(client, two["id"], base=one["id"])
        assert (failed["status"], len(fetcher.calls)) == ("unavailable", 1)
        assert await _ready(client, two["id"], base=one["id"]) == failed and len(fetcher.calls) == 1  # 指纹相同
        stuck = await _ready(client, two["id"], base=one["id"], refresh="true")
        assert (stuck["status"], len(fetcher.calls)) == ("unavailable", 2)  # 带失败：重算（仍然失败）
        fetcher.default = _changes((_commit("d", "Dan", "dan@example.com"),))
        recovered = await _ready(client, two["id"], base=one["id"], refresh="true")
        assert (recovered["status"], [c["sha"] for c in recovered["commits"]], len(fetcher.calls)) == (
            "ready",
            [sha("d")],
            3,
        )
        assert await _ready(client, two["id"], base=one["id"]) == recovered and len(fetcher.calls) == 3
        fetcher.default = GitRemoteError("remote_busy")
        clean = await _ready(client, two["id"], base=one["id"], refresh="true")
        assert clean == recovered and len(fetcher.calls) == 3  # 干净的 ready：refresh 也不重算
        assert len(_pairs_stored(app)) == 1


async def test_explicit_base_refresh_recomputes_a_frozen_record_that_has_failures() -> None:
    """两个版本都已固化、记录带失败：不自动重算；``refresh`` 重算（每对穿透一次组合冷却），干净后固化。"""
    fetcher = FakeFetcher(GitRemoteError("remote_unreachable"))
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        _, one, two = await _frozen_base_pair(client, fake)
        assert (await _ready(client, two["id"], base=one["id"]))["status"] == "unavailable"
        assert (await _post(client, two["id"], "lock")).status_code == 200
        assert (await _ready(client, two["id"], base=one["id"]))["status"] == "unavailable"
        assert len(fetcher.calls) == 1  # 固化：不自动重算
        fetcher.default = _changes((_commit("e"),))
        assert (await _ready(client, two["id"], base=one["id"], refresh="true"))["status"] == "ready"
        assert len(fetcher.calls) == 2  # 带失败的固化记录：refresh 重算，穿透一次组合冷却
        assert (await _ready(client, two["id"], base=one["id"]))["status"] == "ready" and len(fetcher.calls) == 2


async def test_explicit_base_partial_failure_keeps_the_other_pairs_and_is_recomputed_on_refresh() -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fake.stub("web", branches={"main": HAVE})
    fetcher = FakeFetcher(GitRemoteError("remote_unreachable"))
    fetcher.stub(HAVE, sha("3"), _changes((_commit("c", "Cid"),)))
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        api, _, two = await _two_repos(client, fake)
        one = await _first(client)
        partial = await _ready(client, two["id"], base=one["id"])
        fetcher.default = _changes((_commit("d", "Dee", "dee@example.com"),))
        full = await _ready(client, two["id"], base=one["id"], refresh="true")
    assert partial["status"] == "ready" and [c["sha"] for c in partial["commits"]] == [sha("c")]
    assert partial["failed"] == [{**_repo_item(api), "error": UNREACHABLE}]
    assert partial["summary"] == {"commits": 1, "files": 1, "contributors": 1}
    assert (full["status"], full["failed"], len(fetcher.calls)) == ("ready", [], 4)
    assert sorted(c["sha"] for c in full["commits"]) == [sha("c"), sha("d")]


async def test_explicit_base_all_pairs_failing_is_unavailable_with_a_static_reason() -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fake.stub("web", branches={"main": HAVE})
    fetcher = FakeFetcher(GitRemoteError("remote_auth_failed"))
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _, _, two = await _two_repos(client, fake)
        one = await _first(client)
        item = await _ready(client, two["id"], base=one["id"])
        row = _pairs_stored(app)[0]
    assert item["status"] == "unavailable"
    assert (item["commits"], item["files"], item["contributors"], item["reversed"]) == ([], [], [], [])
    assert [entry["error"]["code"] for entry in item["failed"]] == ["remote_auth_failed"] * 2
    assert "reason" not in item
    assert (row["status"], row["reason"]) == ("unavailable", "remote_auth_failed")


@pytest.mark.parametrize("per_pair", [False, True], ids=["caps", "per-pair-flag"])
async def test_explicit_base_truncation_is_reported_like_the_auto_mode(per_pair: bool) -> None:
    many = _changes(
        _many_commits(MAX_CHANGESET_COMMITS + 5),
        tuple(FileChange(f"src/{index:05d}.py", "modified") for index in range(MAX_CHANGESET_FILES + 5)),
    )
    fetcher = FakeFetcher(RangeChanges((), (), True) if per_pair else many)
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _, two = await _pair(client, fake)
        one = await _first(client)
        item = await _ready(client, two["id"], base=one["id"])
        row = _pairs_stored(app)[0]
    if per_pair:
        assert (item["status"], item["truncated"], item["commits"]) == ("ready", True, [])
    else:
        assert (len(item["commits"]), len(item["files"]), item["truncated"]) == (
            MAX_CHANGESET_COMMITS,
            MAX_CHANGESET_FILES,
            True,
        )
        assert item["summary"] == {
            "commits": MAX_CHANGESET_COMMITS,
            "files": MAX_CHANGESET_FILES,
            "contributors": 1,
        }
    assert row["truncated"] == 1


async def test_explicit_base_reuses_the_auto_record_when_the_inputs_are_identical() -> None:
    """相邻版本、引用没变：对比详情的输入与「自动上一版」那条记录完全相同 → 直接复用，不取数、不写对记录。
    两张表各管各的缓存：自动上一版的记录还没算时，对比详情照常取数并落对记录。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _, one, two, three = await _ladder(client, fake)
        explicit = await _ready(client, three["id"], base=two["id"])  # 自动上一版的记录还没算
        assert fetcher.pairs() == [(WANT, sha("3"))]
        auto = await _ready(client, three["id"])  # 输入相同，但它只认自己那张表
        assert fetcher.pairs() == [(WANT, sha("3"))] * 2
        assert len(_pairs_stored(app)) == 1 and len(_stored(app)) == 1
        assert {k: v for k, v in auto.items() if k != "computedAt"} == {
            k: v for k, v in explicit.items() if k != "computedAt"
        }
        # 相邻的另一对：自动上一版的记录已在，对比详情直接复用（不出站，所以也不留痕）
        advance = await _get(client, two["id"])
        assert advance.status_code == 200, advance.text
        reused = await _get(client, two["id"], base=one["id"])
        assert reused.status_code == 200 and reused.json() == advance.json()
        assert fetcher.pairs()[2:] == [(HAVE, WANT)]
        logged = await _logged(client, f"{VERSIONS}/{two['id']}/changeset")
        assert sorted(logged) == [advance.headers["x-trace-id"]]
        assert [(row["base_version_id"], row["version_id"]) for row in _pairs_stored(app)] == [
            (two["id"], three["id"])
        ]
        # 起始版本换人（不相邻）：输入不同，取数并落自己的记录
        apart = await _ready(client, three["id"], base=one["id"])
        assert fetcher.pairs()[3:] == [(HAVE, sha("3"))] and apart["baseline"]["versionId"] == one["id"]
        assert len(_pairs_stored(app)) == 2
    assert len(fetcher.calls) == 4


async def test_explicit_base_falls_back_to_the_swapped_range_for_a_rolled_back_target() -> None:
    """目标版本在该仓库上落后于起始版本（引用被回退过）：起始 → 目标是反向范围，调换 have / want 再取一次。
    取到 → 提交照列（起始版本里有、目标版本里没有的），文件状态换算回「起始 → 目标」方向（added ↔ deleted），
    这一对进 ``reversed``。自动上一版不做这一步：同一对版本照旧把反向范围记进 failed；它那条带反向范围的记录也不被复用。"""
    changes = _changes(
        (_commit("a"),),
        (FileChange("README.md", "added"), FileChange("old.txt", "deleted"), FileChange("src/x.py", "modified")),
    )
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, one, two = await _rolled_back(client, fake)
        fetcher.stub(WANT, HAVE, git_refs.RangeReversedError())  # 起始（WANT）→ 目标（HAVE）：反向范围
        fetcher.stub(HAVE, WANT, changes)  # 调换后：目标 → 起始
        auto = await _ready(client, two["id"])
        assert fetcher.pairs() == [(WANT, HAVE)]
        item = await _ready(client, two["id"], base=one["id"])
        cached = await _ready(client, two["id"], base=one["id"])
        row = _pairs_stored(app)[0]
    assert auto["status"] == "unavailable" and auto["failed"] == [{**_repo_item(api), "error": REVERSED_ERROR}]
    assert auto["reversed"] == []  # 自动上一版：反向范围照旧是失败
    assert fetcher.pairs() == [(WANT, HAVE), (WANT, HAVE), (HAVE, WANT)]
    assert [call["url"] for call in fetcher.calls] == [repo_url("api")] * 3
    assert (item["status"], item["failed"], item["truncated"]) == ("ready", [], False)
    assert item["reversed"] == [_repo_item(api)]
    assert [(c["sha"], c["repoId"]) for c in item["commits"]] == [(sha("a"), api["id"])]  # 提交照列
    assert item["files"] == [
        {"path": "README.md", "status": "deleted", "repoId": api["id"], "repoName": "api"},
        {"path": "old.txt", "status": "added", "repoId": api["id"], "repoName": "api"},
        {"path": "src/x.py", "status": "modified", "repoId": api["id"], "repoName": "api"},
    ]
    assert item["summary"] == {"commits": 1, "files": 3, "contributors": 1}
    assert cached == item  # 命中缓存：reversed 等各列原样读回
    assert (row["status"], json.loads(row["reversed_json"]), json.loads(row["failed_json"])) == (
        "ready",
        [_repo_item(api)],
        [],
    )


async def test_explicit_base_keeps_the_reversed_error_when_the_swapped_range_fails_too() -> None:
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, one, two = await _rolled_back(client, fake)
        fetcher.stub(WANT, HAVE, git_refs.RangeReversedError())
        fetcher.stub(HAVE, WANT, GitRemoteError("remote_unreachable"))  # 调换后仍取不到
        item = await _ready(client, two["id"], base=one["id"])
        row = _pairs_stored(app)[0]
    assert fetcher.pairs() == [(WANT, HAVE), (HAVE, WANT)]
    assert item["status"] == "unavailable" and item["failed"] == [{**_repo_item(api), "error": REVERSED_ERROR}]
    assert (item["reversed"], item["commits"], item["files"]) == ([], [], [])
    assert (row["status"], row["reason"], json.loads(row["reversed_json"])) == (
        "unavailable",
        "changes_range_reversed",
        [],
    )


async def test_explicit_base_flips_only_the_rolled_back_pairs() -> None:
    """两个仓库：api 回退（调换后取到）、web 正常前移。文件状态只对回退的那一对换算，``reversed`` 只列它。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("api", branches={"main": WANT})
    fake.stub("web", branches={"main": sha("5")})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        one = await _version(client, "v1", [(api["id"], "main"), (web["id"], "main")])
        fake.repos["api"].advance("main", HAVE)  # 回退
        fake.repos["web"].advance("main", sha("6"))
        two = await _version(client, "v2", [(api["id"], "main"), (web["id"], "main")])
        fetcher.stub(WANT, HAVE, git_refs.RangeReversedError())
        fetcher.stub(HAVE, WANT, _changes((_commit("a"),), (FileChange("api.txt", "added"),)))
        web_changes = _changes((_commit("b", "Bob", "bob@example.com", 9),), (FileChange("web.txt", "deleted"),))
        fetcher.stub(sha("5"), sha("6"), web_changes)
        item = await _ready(client, two["id"], base=one["id"])
    assert sorted(fetcher.pairs()[:2]) == [(WANT, HAVE), (sha("5"), sha("6"))]
    assert fetcher.pairs()[2:] == [(HAVE, WANT)]  # 第一轮都回来之后才调换再取一次
    assert (item["status"], item["failed"], item["reversed"]) == ("ready", [], [_repo_item(api)])
    assert [c["sha"] for c in item["commits"]] == [sha("a"), sha("b")]
    assert [(f["path"], f["status"]) for f in item["files"]] == [
        ("api.txt", "deleted"),  # 目标 → 起始是 added：换算回「起始 → 目标」
        ("web.txt", "deleted"),  # 没有回退：不换算
    ]


async def test_explicit_base_reports_an_unlinked_repository_inline_without_outbound() -> None:
    """目标版本的锚点所指仓库已解除关联：这一对按 ``repo_unlinked`` 进 ``failed``，不出站。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, one, two = await _frozen_base_pair(client, fake)
        assert (await _post(client, two["id"], "lock")).status_code == 200
        assert (await client.delete(f"{REPOS}/{api['id']}")).status_code == 200  # 固化版本保留锚点快照
        item = await _ready(client, two["id"], base=one["id"])
        row = _pairs_stored(app)[0]
    assert item["status"] == "unavailable"
    assert item["failed"] == [
        {
            "repoId": None,
            "repoName": "api",
            "ref": "refs/heads/main",
            "error": {"code": "repo_unlinked", "message": "仓库已解除关联"},
        }
    ]
    assert (fetcher.calls, item["reversed"], row["reason"]) == ([], [], "repo_unlinked")


async def test_explicit_base_rejects_the_target_itself_and_unknown_versions() -> None:
    """起始版本与目标版本相同 → 400 ``invalid_base``；目标版本不存在 → 404；起始版本不存在（含不可打印的形态）→ 404。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _, two = await _pair(client, fake)
        one = await _first(client)
        same = await _get(client, two["id"], base=two["id"])
        unknown = await _get(client, two["id"], base="ver-missing")
        unprintable = await _get(client, two["id"], base="ver-\x00x")
        no_target = await _get(client, "ver-missing", base=one["id"])
    assert (same.status_code, same.json()["code"], same.json()["message"]) == (
        400,
        "invalid_base",
        "起始版本与目标版本不能相同",
    )
    for resp in (unknown, unprintable, no_target):
        assert (resp.status_code, resp.json()["code"]) == (404, "version_not_found")
    assert (fetcher.calls, _pairs_stored(app), _stored(app)) == ([], [], [])


# ----------------------------------------------------------------------
# 权限、可见性与清理
# ----------------------------------------------------------------------


async def test_changeset_permission_matrix() -> None:
    fake = FakeGit()
    app = make_app(fake, fetcher=FakeFetcher(), require_auth=True, now=ticking_now())
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        viewer = await provision(admin, "cs_viewer", ["project.view"], "cs-viewer@example.com")
        await provision(admin, "cs_out", ["project.view"], "cs-out@example.com")
        assert (await admin.post(f"{BASE}/members", json={"name": viewer})).status_code == 200
        _, two = await _pair(admin, fake)
        path = f"{VERSIONS}/{two['id']}/changeset"
        assert (await admin.get(path)).status_code == 200
        async with new_client(app) as anonymous, new_client(app) as view, new_client(app) as out:
            assert (await anonymous.get(path)).status_code == 401
            await login(view, "cs-viewer@example.com", PWD)
            await login(out, "cs-out@example.com", PWD)
            assert (await view.get(path)).status_code == 200  # 只读权限就能看
            assert (await out.get(path)).status_code == 404  # 非成员
        missing = await admin.get(f"{VERSIONS}/ver-missing/changeset")
        assert (missing.status_code, missing.json()["code"]) == (404, "version_not_found")


async def test_explicit_base_permission_matrix() -> None:
    """对比详情与自动上一版同一个权限点：只读权限就能看；成员但没有 ``project.view`` 是 403，非成员 404，未登录 401；
    归档项目照常可读。"""
    fake = FakeGit()
    app = make_app(fake, fetcher=FakeFetcher(), require_auth=True, now=ticking_now())
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        viewer = await provision(admin, "cs_viewer", ["project.view"], "cs-viewer@example.com")
        blind = await provision(admin, "cs_blind", ["approval.view"], "cs-blind@example.com")
        await provision(admin, "cs_out", ["project.view"], "cs-out@example.com")
        for name in (viewer, blind):
            assert (await admin.post(f"{BASE}/members", json={"name": name})).status_code == 200
        _, two = await _pair(admin, fake)
        one = await _first(admin)
        path, query = f"{VERSIONS}/{two['id']}/changeset", {"base": one["id"]}
        assert (await admin.get(path, params=query)).status_code == 200
        async with (
            new_client(app) as anonymous,
            new_client(app) as view,
            new_client(app) as no_view,
            new_client(app) as out,
        ):
            assert (await anonymous.get(path, params=query)).status_code == 401
            await login(view, "cs-viewer@example.com", PWD)
            await login(no_view, "cs-blind@example.com", PWD)
            await login(out, "cs-out@example.com", PWD)
            assert (await view.get(path, params=query)).status_code == 200  # 只读权限就能看
            assert (await no_view.get(path, params=query)).status_code == 403
            assert (await out.get(path, params=query)).status_code == 404  # 非成员
        assert (await admin.post(f"{BASE}/archive")).status_code == 200
        assert (await admin.get(path, params=query)).status_code == 200  # 归档项目照常可读


async def test_deleting_the_version_removes_its_changeset_and_purge_clears_the_rest() -> None:
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, two = await _pair(client, fake)
        three = await _version(client, "v3", [(api["id"], "main")])
        await _ready(client, two["id"])
        await _ready(client, three["id"])
        assert sorted(row["version_id"] for row in _stored(app)) == sorted([two["id"], three["id"]])
        assert (await client.delete(f"{VERSIONS}/{two['id']}")).status_code == 200
        assert [row["version_id"] for row in _stored(app)] == [three["id"]]  # 删版本连带删变更集
        assert (await client.delete(f"/api/v1/projects/{PROJECT}")).status_code == 200
        assert _stored(app) == []  # 删项目随 purge 清掉


async def test_deleting_either_version_of_a_pair_removes_its_record_and_purge_clears_the_rest() -> None:
    """对比详情的记录以它为起始版本或目标版本的版本被删时连带删掉；删项目随 purge 清掉。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _, one, two, three = await _ladder(client, fake)
        for target, base in ((three, two), (three, one), (two, one)):
            await _ready(client, target["id"], base=base["id"])

        def keys() -> list[tuple[str, str]]:
            return sorted((row["base_version_id"], row["version_id"]) for row in _pairs_stored(app))

        assert keys() == sorted([(two["id"], three["id"]), (one["id"], three["id"]), (one["id"], two["id"])])
        assert (await client.delete(f"{VERSIONS}/{two['id']}")).status_code == 200
        assert keys() == [(one["id"], three["id"])]  # two 既是起始版本又是目标版本：两条都删
        gone = await _get(client, three["id"], base=two["id"])
        assert (gone.status_code, gone.json()["code"]) == (404, "version_not_found")  # 被删的版本不能再当起始版本
        assert (await client.delete(f"/api/v1/projects/{PROJECT}")).status_code == 200
        assert (_pairs_stored(app), _stored(app)) == ([], [])


async def test_failed_identity_delete_writes_the_pair_records_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """删除身份项目失败：刚清掉的对比详情记录随其它表一起原样写回（缓存还在，不用再取数）。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _, two = await _pair(client, fake)
        one = await _first(client)
        item = await _ready(client, two["id"], base=one["id"])
        before = _pairs_stored(app)

        def exploded(project_id: str) -> dict[str, Any]:
            raise RuntimeError("identity exploded")

        monkeypatch.setattr(app.state.runtime.core.identity, "delete_project", exploded)
        resp = await client.delete(f"/api/v1/projects/{PROJECT}")
        assert (resp.status_code, resp.json()["code"], resp.json()["data"]) == (
            503,
            "project_delete_failed",
            {"configRestored": True},
        ), resp.text
        assert _pairs_stored(app) == before
        assert await _ready(client, two["id"], base=one["id"]) == item and len(fetcher.calls) == 1


async def test_explicit_base_request_is_abandoned_when_the_project_is_deleted_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """在途登记发生在读起始版本之前：请求停在「读对记录」这一步时项目被删除 → 放行后以 404 结束、一行不写。
    （登记若在读版本之后，放行后会按「仓库已解除」算出一条指向已删项目的记录。）"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _, two = await _pair(client, fake)
        one = await _first(client)
        service = _service(app)
        gate = _gate_io(monkeypatch, service, "get_changeset_pair")
        task = asyncio.create_task(service.version_changeset("t-1", PROJECT, two["id"], base=one["id"]))
        await gate.parked()
        assert await service.purge_project("t-1", PROJECT, forget=lambda: "forgotten") == "forgotten"
        gate.release()
        with pytest.raises(ServiceError) as excinfo:
            await asyncio.wait_for(task, 15)
        pairs = service._store.list_changeset_pairs("t-1", PROJECT)
    assert (excinfo.value.code, excinfo.value.http_status) == ("project_not_found", 404)
    assert (pairs, fetcher.calls) == ([], [])


# ----------------------------------------------------------------------
# 取数途中版本被删除：一行不写（WHTEST-711）
# ----------------------------------------------------------------------


class GatedFetcher(FakeFetcher):
    """取数停在工作线程里、直到放行：制造「取数途中」的窗口（这一步既不占事件循环，也不占互斥区）。"""

    def __init__(self) -> None:
        super().__init__()
        self.gate = Gate()

    def __call__(self, url: str, **kwargs: Any) -> RangeChanges:
        self.gate.hold()
        return super().__call__(url, **kwargs)


async def _two_versions(
    service: CoreProjectConfigService, fake: FakeGit
) -> tuple[dict[str, Any], dict[str, Any]]:
    """api 在 HAVE 上建 v1，远端前移到 WANT 后建 v2（都进行中）：v2 相对 v1 有一对要取数。"""
    fake.stub("api", branches={"main": HAVE})
    api = await service.create_repo(T, P, ACTOR, {"url": repo_url("api")})
    one = await _anchored(service, "v1", api)
    fake.repos["api"].advance("main", WANT)
    return one, await _anchored(service, "v2", api)


@pytest.mark.parametrize(
    ("explicit", "victim"),
    [
        (True, "two"),
        (True, "one"),
        (False, "two"),
        (True, None),
        (False, None),
    ],
    ids=[
        "compare-target-deleted",
        "compare-base-deleted",
        "previous-target-deleted",
        "compare-both-kept",
        "previous-both-kept",
    ],
)
async def test_changeset_row_is_written_only_if_its_versions_survive_the_fetch(
    explicit: bool, victim: str | None
) -> None:
    """WHTEST-711：对比详情首次取数（可达几十秒）期间删掉目标版本或起始版本、自动上一版取数期间删掉当前版本 → 取数完成后
    落库前在互斥区内按此刻的版本表复核，任一不在 → 404 ``version_not_found``、一行不写（级联清理只覆盖删除那一刻已经在表里的行，
    写下去就是指向已删版本的孤儿行）。两个版本都还在时照常落库。"""
    fetcher = GatedFetcher()
    fake = FakeGit()
    service = _memory_service(fake, fetcher)
    one, two = await _two_versions(service, fake)
    versions = {"one": one, "two": two}
    computing = asyncio.create_task(
        service.version_changeset(T, P, two["id"], base=one["id"] if explicit else None)
    )
    try:
        await fetcher.gate.parked()
        if victim is not None:
            await service.delete_version(T, P, versions[victim]["id"])
    finally:
        fetcher.gate.release()
    if victim is None:
        item = await asyncio.wait_for(computing, 15)
        assert item["status"] == "ready" and item["commits"]
    else:
        with pytest.raises(ServiceError) as excinfo:
            await asyncio.wait_for(computing, 15)
        assert (excinfo.value.code, excinfo.value.http_status) == ("version_not_found", 404)
    store = service._store
    assert isinstance(store, MemoryConfigStore)
    pairs, changesets = store.list_changeset_pairs(T, P), store.list_changesets(T, P)
    if victim is None:
        # 两个版本都还在：照常落库（对比详情落对记录，自动上一版落变更集记录）
        assert (len(pairs), len(changesets)) == ((1, 0) if explicit else (0, 1))
    else:
        assert (pairs, changesets) == ([], [])  # 一行不写：没有指向已删版本的孤儿行


async def test_deleting_a_version_waits_for_a_changeset_row_being_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-711 的另一半：落库的「复核 → 写入」与删版本在同一段互斥里。落库停在互斥区内（复核已过、还没写）时，删除要等它
    写完，再由级联清理把刚写的这一行带走——删除若能插进「复核之后、写入之前」，这一行就成了指向已删版本的孤儿行。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    service = _memory_service(fake, fetcher)
    one, two = await _two_versions(service, fake)
    gate = _gate_io(monkeypatch, service, "put_changeset_pair")
    computing = asyncio.create_task(service.version_changeset(T, P, two["id"], base=one["id"]))
    await gate.parked()
    deleting = asyncio.create_task(service.delete_version(T, P, two["id"]))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not deleting.done(), "落库还没写完：删除得等"
    gate.release()
    item = await asyncio.wait_for(computing, 15)
    assert await asyncio.wait_for(deleting, 15) == {"deleted": two["id"], "name": "v2"}
    store = service._store
    assert isinstance(store, MemoryConfigStore)
    assert item["status"] == "ready" and store.list_changeset_pairs(T, P) == []  # 刚写的那一行被级联清理带走
    assert store.get_version(T, P, two["id"]) is None


async def test_a_version_deleted_mid_fetch_is_a_logged_404_and_leaves_no_row() -> None:
    """路由的操作日志：取过数之后才 404 的按 failure 记一条（错误码 ``version_not_found``），与「出站之后整单失败」同口径；
    表里没有新行。"""
    fetcher = GatedFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        _, two = await _pair(client, fake)
        one = await _first(client)
        path, query = f"{VERSIONS}/{two['id']}/changeset", {"base": one["id"]}
        request = asyncio.create_task(client.get(path, params=query))
        try:
            await fetcher.gate.parked()
            async with new_client(app) as other:
                assert (await other.delete(f"{VERSIONS}/{two['id']}")).status_code == 200
        finally:
            fetcher.gate.release()
        resp = await asyncio.wait_for(request, 15)
        rows = await _logged(client, path)
    assert (resp.status_code, resp.json()["code"]) == (404, "version_not_found")
    assert _pairs_stored(app) == [] and fetcher.calls
    assert sorted(rows) == [resp.headers["x-trace-id"]], "取过数：404 也要留痕，且只记一条"
    (row,) = rows.values()
    assert (row["status"], row["statusCode"], row["action"]) == ("failure", 404, CHANGESET_ACTION)
    assert _detail(row) == {
        "params": {"project_id": PROJECT, "version_id": two["id"]},
        "query": {"base": one["id"]},
        "error": {"code": "version_not_found"},
    }


async def test_archived_project_still_serves_the_changeset() -> None:
    fetcher = FakeFetcher()
    fake = FakeGit()
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        _, two = await _pair(client, fake)
        await _ready(client, two["id"])
        assert (await client.post(f"{BASE}/archive")).status_code == 200
        item = await _ready(client, two["id"])
    assert item["status"] == "ready"


# ----------------------------------------------------------------------
# 操作日志留痕
# ----------------------------------------------------------------------

CHANGESET_ACTION = "GET /api/v1/projects/{project_id}/versions/{version_id}/changeset"
TOKEN = "plain-token-value"


def _fetch_state(resp: httpx.Response, fetcher: FakeFetcher) -> tuple[int, str, int]:
    """(状态码, 变更集 status, 到此为止的出站次数)。"""
    return resp.status_code, resp.json()["status"], len(fetcher.calls)


async def _logged(client: httpx.AsyncClient, path: str) -> dict[str, dict[str, Any]]:
    """这条变更集路径上的操作日志行：traceId → 行（用响应头里的 x-trace-id 对回每一次请求）。"""
    resp = await client.get("/api/v1/security/oplogs", params={"action": "/changeset"})
    assert resp.status_code == 200, resp.text
    return {row["traceId"]: row for row in resp.json()["items"] if row["path"] == path}


def _detail(row: dict[str, Any]) -> dict[str, Any]:
    return json.loads(row["detail"])


async def test_changeset_get_is_logged_only_when_it_actually_fetches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-647：变更集的 GET 会带着存储的 Git 凭据出站取数，只要 ``project.view`` 就能触发——真的发起了取数才记一条
    操作日志（操作人、项目 / 版本 id）。命中缓存的读取、干净记录上的 ``refresh``（不重算）、没进服务的 401 / 403 / 404
    都不记。它不改任何 L1 服务状态：不落 L1 快照；令牌不进日志。"""
    fake = FakeGit()
    fetcher = FakeFetcher()
    app = make_app(fake, fetcher=fetcher, require_auth=True, now=ticking_now())
    persisted: list[str] = []

    async def _persist_async() -> None:
        persisted.append("async")

    # 中间件落盘的两个入口都换成探针：变更集的 GET 一次都不能落（同步入口一并盯着）。
    monkeypatch.setattr(app.state.runtime, "persist_state", lambda: persisted.append("sync"))
    monkeypatch.setattr(app.state.runtime, "persist_state_async", _persist_async)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        viewer = await provision(admin, "cs_viewer", ["project.view"], "cs-viewer@example.com")
        blind = await provision(admin, "cs_blind", ["approval.view"], "cs-blind@example.com")
        await provision(admin, "cs_out", ["project.view"], "cs-out@example.com")  # 非成员：只登录、不加进项目
        for name in (viewer, blind):
            assert (await admin.post(f"{BASE}/members", json={"name": name})).status_code == 200
        fake.stub("api", branches={"main": HAVE})
        secret = await admin.post(
            f"{BASE}/secrets", json={"name": "tok", "origin": ORIGIN, "secret": TOKEN}
        )
        assert secret.status_code == 201, secret.text
        api = await admin.post(
            REPOS, json={"url": repo_url("api"), "secretId": secret.json()["id"]}
        )
        assert api.status_code == 201, api.text
        await _version(admin, "v1", [(api.json()["id"], "main")])
        fake.repos["api"].advance("main", WANT)
        two = await _version(admin, "v2", [(api.json()["id"], "main")])
        path = f"{VERSIONS}/{two['id']}/changeset"
        async with (
            new_client(app) as anonymous,
            new_client(app) as view,
            new_client(app) as no_view,
            new_client(app) as out,
        ):
            await login(view, "cs-viewer@example.com", PWD)
            await login(no_view, "cs-blind@example.com", PWD)
            await login(out, "cs-out@example.com", PWD)
            persisted.clear()
            first = await view.get(path)  # 缓存未命中：出站取数
            cached = await view.get(path)  # 命中缓存：不出站
            clean = await view.get(path, params={"refresh": "true"})  # 干净的 ready：refresh 也不重算
            denied = await no_view.get(path)  # 成员、没有 project.view
            missing = await out.get(path)  # 非成员
            unauthenticated = await anonymous.get(path)  # 未登录
            no_version = await view.get(f"{VERSIONS}/ver-missing/changeset")
            listed = await view.get(VERSIONS)  # 不出站的读
        states = [_fetch_state(resp, fetcher) for resp in (first, cached, clean)]
        assert states == [(200, "ready", 1)] * 3, "只有第一次出站；后两次不出站"
        codes = [resp.status_code for resp in (denied, missing, unauthenticated)]
        assert codes == [403, 404, 401]
        assert (no_version.status_code, no_version.json()["code"]) == (404, "version_not_found")
        assert listed.status_code == 200
        assert [call["secret"] for call in fetcher.calls] == [TOKEN], "出站确实带着存储的凭据"
        assert persisted == [], "变更集是只读入口：不落 L1 快照"
        rows = await _logged(admin, path)

    assert list(rows) == [first.headers["x-trace-id"]], "只有真的取了数的那一次进操作日志"
    (row,) = rows.values()
    assert (row["action"], row["path"], row["module"]) == (CHANGESET_ACTION, path, "projects")
    assert (row["status"], row["statusCode"]) == ("success", 200)
    assert row["actor"] != "anonymous" and row["actorName"] == "cs-viewer", "记下发起取数的操作人"
    assert _detail(row) == {"params": {"project_id": PROJECT, "version_id": two["id"]}}
    assert TOKEN not in json.dumps(row) and "request" not in _detail(row), "令牌不进日志；GET 没有请求体"


async def test_failed_fetches_are_logged_and_only_a_refresh_that_fetches_adds_a_row() -> None:
    """出站以「发起」为准、不以成功为准：取了数但没取到（全部失败的 unavailable）记 failure；之后命中缓存的读取不记；
    带失败的重算真的再出站才再记一条（带查询串）；干净记录上的 refresh 不重算、不记。"""
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fetcher = FakeFetcher(GitRemoteError("remote_unreachable"))
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        _, two = await _pair(client, fake)
        path = f"{VERSIONS}/{two['id']}/changeset"
        failed = await _get(client, two["id"])  # 出站了：远端不可达
        cached = await _get(client, two["id"])  # 指纹相同：读缓存、不出站
        fetcher.default = _changes((_commit("d", "Dan", "dan@example.com"),))
        retried = await _get(client, two["id"], refresh="true")  # 带失败的重算：再次出站
        clean = await _get(client, two["id"], refresh="true")  # 干净的 ready：refresh 也不重算
        rows = await _logged(client, path)
    assert [resp.json()["status"] for resp in (failed, cached, retried, clean)] == [
        "unavailable",
        "unavailable",
        "ready",
        "ready",
    ]
    assert len(fetcher.calls) == 2
    assert sorted(rows) == sorted([failed.headers["x-trace-id"], retried.headers["x-trace-id"]]), (
        "只有两次真的出站的请求进操作日志"
    )
    params = {"project_id": PROJECT, "version_id": two["id"]}
    failed_row = rows[failed.headers["x-trace-id"]]
    retried_row = rows[retried.headers["x-trace-id"]]
    assert (failed_row["status"], failed_row["statusCode"], failed_row["action"]) == (
        "failure",
        200,
        CHANGESET_ACTION,
    )
    assert _detail(failed_row) == {"params": params, "error": {"code": "remote_unreachable"}}
    assert (retried_row["status"], retried_row["statusCode"]) == ("success", 200)
    assert _detail(retried_row) == {"params": params, "query": {"refresh": "true"}}


async def test_partially_failed_fetches_are_logged_with_the_failed_codes() -> None:
    """单对失败进 failed、其余对取到（status 仍是 ready）也是失败结局：记一条 failure，错误码只列没取到的那几对。"""
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fake.stub("web", branches={"main": HAVE})
    fetcher = FakeFetcher()  # web 取得到
    fetcher.stub(HAVE, sha("2"), GitRemoteError("remote_unreachable"))  # api 取不到
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        _, _, two = await _two_repos(client, fake)
        path = f"{VERSIONS}/{two['id']}/changeset"
        partial = await _get(client, two["id"])
        fetcher.default = GitRemoteError("remote_auth_failed")  # 重算时 web 也认证失败
        all_failed = await _get(client, two["id"], refresh="true")
        rows = await _logged(client, path)
    assert partial.json()["status"] == "ready"
    assert [entry["error"]["code"] for entry in partial.json()["failed"]] == ["remote_unreachable"]
    assert all_failed.json()["status"] == "unavailable"
    assert len(rows) == 2, "两次都真的出站了"
    assert [row["status"] for row in rows.values()] == ["failure", "failure"]
    assert _detail(rows[partial.headers["x-trace-id"]])["error"] == {"code": "remote_unreachable"}
    assert _detail(rows[all_failed.headers["x-trace-id"]]) == {
        "params": {"project_id": PROJECT, "version_id": two["id"]},
        "query": {"refresh": "true"},
        "error": {"codes": ["remote_auth_failed", "remote_unreachable"]},
    }


async def test_a_fetch_that_ends_in_503_is_still_logged_as_a_failure() -> None:
    """发起出站之后整单失败（主密钥不可用的 503）同样算取过数：记一条 failure，状态码与错误码按实际的。"""
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    no_key = FakeFetcher(SecretKeyUnavailable())  # 出站前复核时主密钥不可用：整单 503
    async with setup(fake, fetcher=no_key, now=ticking_now()) as (client, _):
        _, two = await _pair(client, fake)
        resp = await _get(client, two["id"])
        rows = await _logged(client, f"{VERSIONS}/{two['id']}/changeset")
    assert (resp.status_code, resp.json()["code"]) == (503, "secret_key_unavailable")
    assert len(rows) == 1, "发起过取数就要留痕，哪怕整单失败"
    (row,) = rows.values()
    assert (row["status"], row["statusCode"], row["action"]) == ("failure", 503, CHANGESET_ACTION)
    assert _detail(row) == {
        "params": {"project_id": PROJECT, "version_id": two["id"]},
        "error": {"code": "secret_key_unavailable"},
    }


async def test_no_baseline_and_frozen_gets_are_not_logged_but_a_recompute_after_unlock_is() -> None:
    """没有出站的结局不记：无基线、已固化（输入变了也不重算）。解锁后指纹变了的重算会出站，照记。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        api, two = await _pair(client, fake)
        first = (await client.get(VERSIONS)).json()["items"][-1]  # 最新在后的那个是 v1
        no_baseline = await _get(client, first["id"])  # 不计算、不出站
        assert await _logged(client, f"{VERSIONS}/{first['id']}/changeset") == {}
        path = f"{VERSIONS}/{two['id']}/changeset"
        computed = await _get(client, two["id"])  # 缓存未命中：出站
        assert (await _post(client, two["id"], "lock")).status_code == 200
        fake.repos["api"].advance("main", sha("c"))
        # 进行中的起始版本跟着前移：输入真的变了（锁定固定当前锚点后，原样带锚点的 PUT 不再重新解析顶端，
        # 版本同步才是前移的路径——只动 v1 这一个版本）。
        assert (await client.post(f"{VERSIONS}/{first['id']}/sync")).status_code == 200
        frozen = await _get(client, two["id"])  # 输入变了：已锁定，返回固化记录、不出站
        assert frozen.json() == computed.json()
        assert len(fetcher.calls) == 1
        assert (await _post(client, two["id"], "unlock")).status_code == 200
        recomputed = await _get(client, two["id"])  # 解锁后指纹变了：重算、出站
        rows = await _logged(client, path)
    assert no_baseline.json()["status"] == "no_baseline"
    assert fetcher.pairs() == [(HAVE, WANT), (sha("c"), WANT)]
    assert sorted(rows) == sorted(
        [computed.headers["x-trace-id"], recomputed.headers["x-trace-id"]]
    )
    assert [row["status"] for row in rows.values()] == ["success", "success"]


async def test_an_unlinked_repo_is_not_a_fetch() -> None:
    """仓库已解除时这一对按 repo_unlinked 进 failed，不出站——不算取数，不记。进行中的版本在解除关联时会摘掉锚点，
    所以先把两版锁定再解除：锚点留着快照（repoId 为空），当前版本这一对才走得到「仓库已解除」。锁定固定的是当前锚点，
    两版各自停在创建时的提交，两端 sha 天然不同（锁定还会确认库存提交仍在远端，所以这里不给远端前移）。"""
    fetcher = FakeFetcher()
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, app):
        api, two = await _pair(client, fake)
        first = (await client.get(VERSIONS)).json()["items"][-1]  # 最新在后的那个是 v1
        app.state.runtime.core.project_config._outbound._commit_lister = _EchoCommitLister()  # v1 锁定确认：顶端 WANT ≠ 库存 HAVE（WHTEST-1081）
        assert (await _post(client, first["id"], "lock")).status_code == 200  # 固定在创建时的 HAVE
        assert (await _post(client, two["id"], "lock")).status_code == 200  # 固定在创建时的 WANT（顶端仍是 WANT：不多出确认取数）
        assert (await client.delete(f"{REPOS}/{api['id']}")).status_code == 200  # 固化版本保留锚点快照
        resp = await _get(client, two["id"])  # 还没算过的固化版本：照常现算，但这一对取不了
        rows = await _logged(client, f"{VERSIONS}/{two['id']}/changeset")
    assert (resp.status_code, resp.json()["status"]) == (200, "unavailable")
    assert [entry["error"]["code"] for entry in resp.json()["failed"]] == ["repo_unlinked"]
    assert (fetcher.calls, rows) == ([], {})


async def test_explicit_base_get_is_logged_only_when_it_actually_fetches() -> None:
    """对比详情与自动上一版同一口径：真的发起了取数才记一条，``detail.query`` 里带 ``base``。回退时正反两个方向各出站一次、
    只记一条；命中缓存、干净记录上的 refresh、400 / 404，以及没进服务的 401 / 403 / 404 都不记；令牌不进日志。"""
    fake = FakeGit()
    fetcher = FakeFetcher()
    app = make_app(fake, fetcher=fetcher, require_auth=True, now=ticking_now())
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        viewer = await provision(admin, "cs_viewer", ["project.view"], "cs-viewer@example.com")
        blind = await provision(admin, "cs_blind", ["approval.view"], "cs-blind@example.com")
        await provision(admin, "cs_out", ["project.view"], "cs-out@example.com")  # 非成员：只登录、不加进项目
        for name in (viewer, blind):
            assert (await admin.post(f"{BASE}/members", json={"name": name})).status_code == 200
        fake.stub("api", branches={"main": HAVE})
        secret = await admin.post(
            f"{BASE}/secrets", json={"name": "tok", "origin": ORIGIN, "secret": TOKEN}
        )
        assert secret.status_code == 201, secret.text
        created = await admin.post(
            REPOS, json={"url": repo_url("api"), "secretId": secret.json()["id"]}
        )
        assert created.status_code == 201, created.text
        api = created.json()
        fake.repos["api"].advance("main", WANT)
        one = await _version(admin, "v1", [(api["id"], "main")])
        fake.repos["api"].advance("main", HAVE)  # 回退：这一对按反向范围取
        two = await _version(admin, "v2", [(api["id"], "main")])
        fetcher.stub(WANT, HAVE, git_refs.RangeReversedError())
        path, query = f"{VERSIONS}/{two['id']}/changeset", {"base": one["id"]}
        async with (
            new_client(app) as anonymous,
            new_client(app) as view,
            new_client(app) as no_view,
            new_client(app) as out,
        ):
            await login(view, "cs-viewer@example.com", PWD)
            await login(no_view, "cs-blind@example.com", PWD)
            await login(out, "cs-out@example.com", PWD)
            first = await view.get(path, params=query)  # 缓存未命中：出站两次（正向、调换后）
            cached = await view.get(path, params=query)  # 命中缓存：不出站
            clean = await view.get(path, params={**query, "refresh": "true"})  # 干净的 ready：不重算
            same = await view.get(path, params={"base": two["id"]})  # 400：起始版本与目标版本相同
            no_base = await view.get(path, params={"base": "ver-missing"})  # 404：起始版本不存在
            denied = await no_view.get(path, params=query)  # 成员、没有 project.view
            missing = await out.get(path, params=query)  # 非成员
            unauthenticated = await anonymous.get(path, params=query)  # 未登录
        assert (first.status_code, first.json()["status"], len(fetcher.calls)) == (200, "ready", 2)
        assert [call["secret"] for call in fetcher.calls] == [TOKEN, TOKEN], "两个方向都带着存储的凭据"
        assert [resp.status_code for resp in (cached, clean, same, no_base, denied, missing, unauthenticated)] == [
            200,
            200,
            400,
            404,
            403,
            404,
            401,
        ]
        rows = await _logged(admin, path)

    assert list(rows) == [first.headers["x-trace-id"]], "只有真的取了数的那一次进操作日志"
    (row,) = rows.values()
    assert (row["status"], row["statusCode"], row["action"]) == ("success", 200, CHANGESET_ACTION)
    assert row["actorName"] == "cs-viewer"
    assert _detail(row) == {
        "params": {"project_id": PROJECT, "version_id": two["id"]},
        "query": {"base": one["id"]},
    }
    assert TOKEN not in json.dumps(row)


async def test_explicit_base_failed_fetches_are_logged_and_only_a_refresh_that_fetches_adds_a_row() -> None:
    """取了数但没取到记 failure；之后命中缓存的读取不记；带失败的重算真的再出站才再记一条（查询串带 ``base`` 与 ``refresh``）。"""
    fake = FakeGit()
    fake.stub("api", branches={"main": HAVE})
    fetcher = FakeFetcher(GitRemoteError("remote_unreachable"))
    async with setup(fake, fetcher=fetcher, now=ticking_now()) as (client, _):
        _, one, _, three = await _ladder(client, fake)
        path = f"{VERSIONS}/{three['id']}/changeset"
        failed = await _get(client, three["id"], base=one["id"])  # 出站了：远端不可达
        cached = await _get(client, three["id"], base=one["id"])  # 指纹相同：读缓存、不出站
        fetcher.default = _changes((_commit("d", "Dan", "dan@example.com"),))
        retried = await _get(client, three["id"], base=one["id"], refresh="true")  # 带失败的重算：再次出站
        clean = await _get(client, three["id"], base=one["id"], refresh="true")  # 干净的 ready：不重算
        rows = await _logged(client, path)
    assert [resp.json()["status"] for resp in (failed, cached, retried, clean)] == [
        "unavailable",
        "unavailable",
        "ready",
        "ready",
    ]
    assert len(fetcher.calls) == 2
    assert sorted(rows) == sorted([failed.headers["x-trace-id"], retried.headers["x-trace-id"]]), (
        "只有两次真的出站的请求进操作日志"
    )
    params = {"project_id": PROJECT, "version_id": three["id"]}
    failed_row = rows[failed.headers["x-trace-id"]]
    retried_row = rows[retried.headers["x-trace-id"]]
    assert (failed_row["status"], failed_row["statusCode"], failed_row["action"]) == (
        "failure",
        200,
        CHANGESET_ACTION,
    )
    assert _detail(failed_row) == {
        "params": params,
        "query": {"base": one["id"]},
        "error": {"code": "remote_unreachable"},
    }
    assert (retried_row["status"], retried_row["statusCode"]) == ("success", 200)
    assert _detail(retried_row) == {"params": params, "query": {"base": one["id"], "refresh": "true"}}


# ----------------------------------------------------------------------
# PG 往返
# ----------------------------------------------------------------------


@pytest.fixture
def pg_dsn(postgres_test_dsn: str) -> Iterator[str]:
    """空库上执行基座 DDL；用例结束不得残留连接（与 ``test_project_config_app_pg`` 同形）。"""
    with PostgresWireConnection(postgres_test_dsn) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
    yield postgres_test_dsn
    _assert_no_open_sessions(postgres_test_dsn)


@pytest.fixture
def fixed_key(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("WHARTTEST_SECRET_KEY", KEY)
    return KEY


def _pg_app(dsn: str, fake: FakeGit, fetcher: FakeFetcher) -> Any:
    runtime = PlatformRuntime(database_url=dsn)
    injected = CoreProjectConfigService(
        transport=httpx.MockTransport(fake), fetcher=fetcher, policy=OutboundPolicy(), now=ticking_now()
    )
    runtime.core.project_config = injected
    injected.bind_persistence(runtime.persistence)
    return create_app(runtime)


def test_changeset_lands_in_postgres_and_survives_restart(pg_dsn: str, fixed_key: str) -> None:
    fake = FakeGit()
    fetcher = FakeFetcher()
    with AsgiTestClient(_pg_app(pg_dsn, fake, fetcher)) as client:
        client.post("/api/v1/projects", json={"name": "PG", "key": "pg-cs"})
        base = "/api/v1/projects/pg-cs"
        fake.stub("api", branches={"main": HAVE})
        api = client.post(f"{base}/repos", json={"url": repo_url("api")}).json()
        client.post(f"{base}/versions", json={"name": "v1", "anchors": [{"repoId": api["id"], "ref": "main"}]})
        fake.repos["api"].advance("main", WANT)
        two = client.post(f"{base}/versions", json={"name": "v2", "anchors": [{"repoId": api["id"], "ref": "main"}]}).json()
        item = client.get(f"{base}/versions/{two['id']}/changeset").json()
        assert item["status"] == "ready" and len(fetcher.calls) == 1
        rows = _rows(
            pg_dsn,
            "SELECT version_id, baseline_version_id, status, truncated, extra_json, commits_json "
            "FROM core_project_changesets WHERE tenant_id = ? AND project_id = ?",
            ("t-1", "pg-cs"),
        )
        assert [(r["version_id"], r["baseline_version_id"], r["status"], r["truncated"], r["extra_json"]) for r in rows] == [
            (two["id"], item["baseline"]["versionId"], "ready", 0, "{}")
        ]
        assert json.loads(rows[0]["commits_json"]) == item["commits"]
    _assert_no_open_sessions(pg_dsn)

    fresh = FakeFetcher()  # 重启：全新运行时从表里读回，不再取数
    with AsgiTestClient(_pg_app(pg_dsn, fake, fresh)) as client:
        again = client.get(f"/api/v1/projects/pg-cs/versions/{two['id']}/changeset").json()
        assert again == item and fresh.calls == []
        assert client.delete("/api/v1/projects/pg-cs").status_code == 200
        assert _rows(pg_dsn, "SELECT count(*) AS n FROM core_project_changesets WHERE project_id = ?", ("pg-cs",))[0]["n"] == 0
    _assert_no_open_sessions(pg_dsn)


def test_pair_changeset_lands_in_postgres_and_survives_restart(pg_dsn: str, fixed_key: str) -> None:
    """对比详情的记录落 ``core_project_changeset_pairs``：重启后从表里读回（含回退的那几对），不再取数；删起始版本 / 删项目连带清掉。"""
    fake = FakeGit()
    fetcher = FakeFetcher()
    with AsgiTestClient(_pg_app(pg_dsn, fake, fetcher)) as client:
        client.post("/api/v1/projects", json={"name": "PG", "key": "pg-cs"})
        base = "/api/v1/projects/pg-cs"
        fake.stub("api", branches={"main": WANT})
        api = client.post(f"{base}/repos", json={"url": repo_url("api")}).json()
        anchors = [{"repoId": api["id"], "ref": "main"}]
        one = client.post(f"{base}/versions", json={"name": "v1", "anchors": anchors}).json()
        fake.repos["api"].advance("main", HAVE)  # 回退：这一对按反向范围取
        two = client.post(f"{base}/versions", json={"name": "v2", "anchors": anchors}).json()
        fetcher.stub(WANT, HAVE, git_refs.RangeReversedError())
        fetcher.default = _changes((_commit("a"),), (FileChange("README.md", "added"),))
        path = f"{base}/versions/{two['id']}/changeset"
        item = client.get(path, params={"base": one["id"]}).json()
        assert (item["status"], item["reversed"], len(fetcher.calls)) == ("ready", [_repo_item(api)], 2)
        rows = _rows(
            pg_dsn,
            "SELECT version_id, base_version_id, status, truncated, extra_json, reversed_json, files_json "
            "FROM core_project_changeset_pairs WHERE tenant_id = ? AND project_id = ?",
            ("t-1", "pg-cs"),
        )
        assert [
            (r["version_id"], r["base_version_id"], r["status"], r["truncated"], r["extra_json"])
            for r in rows
        ] == [(two["id"], one["id"], "ready", 0, "{}")]
        assert json.loads(rows[0]["reversed_json"]) == item["reversed"]
        assert json.loads(rows[0]["files_json"]) == item["files"]
        assert item["files"][0]["status"] == "deleted"  # README 在换算后的方向上是删除
    _assert_no_open_sessions(pg_dsn)

    def pair_rows() -> int:
        return _rows(pg_dsn, "SELECT count(*) AS n FROM core_project_changeset_pairs WHERE project_id = ?", ("pg-cs",))[0]["n"]

    fresh = FakeFetcher()  # 重启：全新运行时从表里读回，不再取数
    with AsgiTestClient(_pg_app(pg_dsn, fake, fresh)) as client:
        again = client.get(path, params={"base": one["id"]}).json()
        assert again == item and fresh.calls == []
        assert client.delete(f"{base}/versions/{one['id']}").status_code == 200  # 删起始版本：连带删对记录
        gone = client.get(path, params={"base": one["id"]})
        assert (gone.status_code, gone.json()["code"]) == (404, "version_not_found")
        assert pair_rows() == 0
        fake.repos["api"].advance("main", sha("3"))
        three = client.post(f"{base}/versions", json={"name": "v3", "anchors": anchors}).json()
        compared = client.get(f"{base}/versions/{three['id']}/changeset", params={"base": two["id"]})
        assert compared.status_code == 200 and compared.json()["status"] == "ready" and pair_rows() == 1
        assert client.delete("/api/v1/projects/pg-cs").status_code == 200  # 删项目：随 purge 清掉
        assert pair_rows() == 0
    _assert_no_open_sessions(pg_dsn)


# ----------------------------------------------------------------------
# 端到端：真实的 fetch_changes 经 MockTransport 取片 C 的 fetch 回包夹具
# ----------------------------------------------------------------------


class ServingPacks:
    """把带 ``command=fetch`` 的 POST 交给片 C 的夹具应答（基线包 / 范围包），其余照旧走应用级的假 Git 服务端
    （它的 v2 通告本来就带 ``fetch=shallow filter``）。``base`` / ``rng`` 给了就代替夹具里的基线包 / 范围包。"""

    def __init__(
        self, fake: FakeGit, name: str = "linear", *, base: bytes | None = None, rng: bytes | None = None
    ) -> None:
        self.fake, self.name, self.base, self.rng = fake, name, base, rng
        self.fetches: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/git-upload-pack") and b"command=fetch\n" in request.content:
            self.fetches.append(request)
            if b"deepen 1\n" in request.content:
                body = self.base if self.base is not None else raw(self.name, "base.bin")
            else:
                body = self.rng if self.rng is not None else raw(self.name, "range.bin")
            return httpx.Response(200, headers={"Content-Type": RESULT}, content=body)
        return self.fake(request)


async def test_end_to_end_over_the_real_fetch_changes_with_pack_fixtures() -> None:
    data = group("linear")
    fake = FakeGit()
    fake.stub("api", branches={"main": data["have"]})
    serving = ServingPacks(fake)
    app = make_app(transport=httpx.MockTransport(serving), policy=OutboundPolicy(), now=ticking_now())
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        api = await _repo(client, "api")
        await _version(client, "v1", [(api["id"], "main")])
        fake.repos["api"].advance("main", data["want"])
        two = await _version(client, "v2", [(api["id"], "main")])
        item = await _ready(client, two["id"])
    assert item["status"] == "ready" and item["baseline"]["name"] == "v1"
    assert all(set(c) == COMMIT_KEYS for c in item["commits"])
    by_sha = {c["sha"]: c for c in item["commits"]}  # 顺序由服务端按提交时间排，这里只逐条比对
    assert sorted(by_sha) == sorted(c["sha"] for c in data["commits"])
    for expected in data["commits"]:
        got = by_sha[expected["sha"]]
        assert (got["summary"], got["authorName"], got["authorEmail"], got["authorTime"], got["parents"]) == (
            expected["summary"],
            expected["author_name"],
            expected["author_email"],
            expected["author_time"],
            expected["parents"],
        )
    assert [(f["path"], f["status"]) for f in item["files"]] == [(f["path"], f["status"]) for f in data["files"]]
    assert item["summary"] == {"commits": len(data["commits"]), "files": len(data["files"]), "contributors": 1}
    assert all(c["repoId"] == api["id"] for c in item["commits"]) and all(f["repoId"] == api["id"] for f in item["files"])
    assert len(serving.fetches) == 2  # 基线包 + 范围包，各一次
    base, rng = (request.content for request in serving.fetches)
    assert f"want {data['have']}".encode() in base and b"deepen 1" in base
    assert f"want {data['want']}".encode() in rng and f"have {data['have']}".encode() in rng


@pytest.mark.parametrize("name", ["linear", "merge"])
async def test_end_to_end_groups(name: str) -> None:
    data = group(name)
    fake = FakeGit()
    fake.stub("api", branches={"main": data["have"]})
    serving = ServingPacks(fake, name)
    app = make_app(transport=httpx.MockTransport(serving), policy=OutboundPolicy(), now=ticking_now())
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        api = await _repo(client, "api")
        await _version(client, "v1", [(api["id"], "main")])
        fake.repos["api"].advance("main", data["want"])
        two = await _version(client, "v2", [(api["id"], "main")])
        item = await _ready(client, two["id"])
    assert sorted(c["sha"] for c in item["commits"]) == sorted(c["sha"] for c in data["commits"])
    assert sorted((f["path"], f["status"]) for f in item["files"]) == sorted((f["path"], f["status"]) for f in data["files"])
    assert item["truncated"] is False


async def test_end_to_end_rolled_back_ref_is_a_reversed_range_not_a_remote_failure() -> None:
    """WHTEST-627：v1 锚在 tip 上，之后引用被回退到 tip 的父提交、v2 锚在那里。这一对是反向范围（have 是 want 的后代）：
    服务端回空范围包（与两端相同那次同一个形状，本机 git 实测），远端没有出错。修之前这里记成 remote_protocol_error（归罪远端）。
    """
    data = group("linear")
    (tip,) = [commit for commit in data["commits"] if commit["sha"] == data["want"]]
    rolled_back = tip["parents"][0]
    fake = FakeGit()
    fake.stub("api", branches={"main": data["want"]})
    # 基线包只要含 have（tip）的提交：用范围包夹具代替；范围包是空包
    serving = ServingPacks(fake, base=raw("linear", "range.bin"), rng=sideband(pack_of(0, b"")))
    app = make_app(transport=httpx.MockTransport(serving), policy=OutboundPolicy(), now=ticking_now())
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        api = await _repo(client, "api")
        await _version(client, "v1", [(api["id"], "main")])
        fake.repos["api"].advance("main", rolled_back)  # 回退：main 回到 tip 的父提交
        two = await _version(client, "v2", [(api["id"], "main")])
        item = await _ready(client, two["id"])
    reversed_error = {"code": "changes_range_reversed", "message": git_refs.RangeReversedError().message}
    assert item["status"] == "unavailable" and (item["commits"], item["files"], item["contributors"]) == ([], [], [])
    assert item["failed"] == [{"repoId": api["id"], "repoName": "api", "ref": "refs/heads/main", "error": reversed_error}]
    assert "reason" not in item
    (row,) = _stored(app)
    assert (row["status"], row["reason"]) == ("unavailable", "changes_range_reversed")
    assert _service(app)._outbound._fetch_breaker._size() == 0  # 远端没有出错：取数熔断表不登记
    assert len(serving.fetches) == 2  # 基线包 + 空范围包，各一次
    baseline, rng = (request.content for request in serving.fetches)
    assert f"want {data['want']}".encode() in baseline and b"deepen 1" in baseline
    assert f"want {rolled_back}".encode() in rng and f"have {data['want']}".encode() in rng
