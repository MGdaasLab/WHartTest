"""版本控制（``/versions``）：状态机、锚点解析与快照、锁定 / 解锁 / 发布 / 归档、实时锚点、权限
（design-v2 §1.2、§2.3、§2.4、§7.3、§9.1）。

全部不联网：出站一律走注入的 ``httpx.MockTransport`` 假 Git 服务端。时间戳固定为 2026-11-26T10:00:00+00:00。
「条件写入撞上并发的锁定 / 别人的保存」这类交错用闸门钉死顺序（``GatedGit``：编辑停在它自己的出站解析里），不靠 sleep 猜时序。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from wharttest_services.git_refs import Commit, GitRemoteError, RangeChanges
from wharttest_services.project_config import remote
from wharttest_services.project_config.service_versions import MAX_VERSIONS

from tests.test_project_config_contracts import (
    ADMIN_EMAIL,
    ADMIN_PWD,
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
from tests.test_project_config_delete_race import Gate, GatedGit

PROJECT = "vp"
BASE = f"/api/v1/projects/{PROJECT}"
VERSIONS = f"{BASE}/versions"
REPOS = f"{BASE}/repos"
NOW = "2026-11-26T10:00:00+00:00"
VERSION_KEYS = {
    "id",
    "name",
    "note",
    "status",
    "anchors",
    "createdBy",
    "createdByName",
    "createdAt",
    "updatedAt",
    "lockedAt",
    "lockedByName",
    "releasedAt",
    "archivedAt",
    "rev",
}
ACTIONS = ("anchors", "sync", "lock", "unlock", "release", "archive")


def _err(resp: httpx.Response) -> tuple[int, str]:
    return resp.status_code, str(resp.json().get("code"))


@asynccontextmanager
async def setup(fake: FakeGit, **overrides: Any) -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    app = make_app(fake, **overrides)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        yield client, app


async def _repo(client: httpx.AsyncClient, name: str = "api") -> dict[str, Any]:
    resp = await client.post(REPOS, json={"url": repo_url(name)})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _version(
    client: httpx.AsyncClient, name: str, anchors: list[tuple[str, str]] | None = None, **body: Any
) -> dict[str, Any]:
    resp = await client.post(
        VERSIONS,
        json={"name": name, "anchors": [{"repoId": repo, "ref": ref} for repo, ref in anchors or []], **body},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _post(client: httpx.AsyncClient, version_id: str, action: str) -> httpx.Response:
    return await client.post(f"{VERSIONS}/{version_id}/{action}")


async def _list(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
    payload = (await client.get(VERSIONS)).json()
    assert payload["total"] == len(payload["items"])
    return {item["name"]: item for item in payload["items"]}


def _shas(version: dict[str, Any]) -> list[str]:
    return [anchor["sha"] for anchor in version["anchors"]]


# ----------------------------------------------------------------------
# 状态机
# ----------------------------------------------------------------------
async def test_state_machine_matrix() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        repo = await _repo(client)
        one = [(repo["id"], "main")]
        v1 = await _version(client, "v1", one, note="第一版\n第二行")
        assert set(v1) == VERSION_KEYS and v1["id"].startswith("ver-")
        assert (v1["status"], v1["note"], v1["lockedAt"], v1["lockedByName"], v1["releasedAt"], v1["archivedAt"]) == (
            "active",
            "第一版\n第二行",
            None,
            "",
            None,
            None,
        )
        assert v1["anchors"] == [
            {
                "repoId": repo["id"],
                "repoName": "api",
                "repoUrl": repo_url("api"),
                "ref": "refs/heads/main",
                "sha": sha("a"),
                "hookEnabled": False,
                "hookUrl": None,
            }
        ]
        assert (v1["createdBy"], v1["createdByName"], v1["createdAt"], v1["updatedAt"]) == ("u-admin", "管理员", NOW, NOW)
        path = f"{VERSIONS}/{v1['id']}"
        conflict = (409, "version_state_conflict")
        assert _err(await _post(client, v1["id"], "release")) == conflict  # 进行中不能直接发布
        assert _err(await _post(client, v1["id"], "unlock")) == conflict

        locked = await _post(client, v1["id"], "lock")
        assert locked.status_code == 200
        assert (locked.json()["status"], locked.json()["lockedAt"], locked.json()["lockedByName"]) == ("locked", NOW, "管理员")
        assert _err(await _post(client, v1["id"], "lock")) == conflict  # 已锁定不能再锁定
        assert _err(await client.put(path, json={"name": "v1x"})) == conflict  # 已锁定不能编辑
        assert _err(await client.put(path, json={"anchors": []})) == conflict

        released = await _post(client, v1["id"], "release")
        assert (released.json()["status"], released.json()["releasedAt"]) == ("released", NOW)
        assert released.json()["lockedAt"] == NOW  # 发布不抹掉锁定时间
        for action in ("release", "unlock", "lock"):
            assert _err(await _post(client, v1["id"], action)) == conflict
        assert _err(await client.put(path, json={"note": "x"})) == conflict

        archived = await _post(client, v1["id"], "archive")
        assert (archived.json()["status"], archived.json()["archivedAt"]) == ("archived", NOW)
        assert _err(await _post(client, v1["id"], "archive")) == conflict  # 已归档再归档
        deleted = await client.delete(path)
        assert (deleted.status_code, deleted.json()) == (200, {"deleted": v1["id"], "name": "v1"})
        assert _err(await client.delete(path)) == (404, "version_not_found")

        # 已锁定 → 解锁 → 进行中：清空锁定时间与锁定人
        v2 = await _version(client, "v2", one)
        assert (await _post(client, v2["id"], "lock")).status_code == 200
        unlocked = await _post(client, v2["id"], "unlock")
        assert (unlocked.status_code, unlocked.json()["status"], unlocked.json()["lockedAt"], unlocked.json()["lockedByName"]) == (
            200,
            "active",
            None,
            "",
        )
        assert (await client.put(f"{VERSIONS}/{v2['id']}", json={"name": "v2-renamed"})).status_code == 200

        # 已锁定 → 归档；进行中 → 归档；已发布 / 已归档 → 删除
        v3 = await _version(client, "v3", one)
        assert (await _post(client, v3["id"], "lock")).status_code == 200
        assert (await _post(client, v3["id"], "archive")).status_code == 200
        v4 = await _version(client, "v4", one)
        assert (await _post(client, v4["id"], "archive")).json()["archivedAt"] == NOW
        v5 = await _version(client, "v5", one)
        assert (await _post(client, v5["id"], "lock")).status_code == 200
        assert (await _post(client, v5["id"], "release")).status_code == 200
        assert (await client.delete(f"{VERSIONS}/{v5['id']}")).status_code == 200
        assert (await client.delete(f"{VERSIONS}/{v4['id']}")).status_code == 200
        # 列表含全部状态，最新在前
        assert set(await _list(client)) == {"v3", "v2-renamed"}
        assert _err(await client.delete(f"{VERSIONS}/ver-missing")) == (404, "version_not_found")


async def test_version_sorting_is_newest_first() -> None:
    async with setup(FakeGit(), now=ticking_now()) as (client, _):
        for name in ("old", "middle", "new"):
            await _version(client, name)
        payload = (await client.get(VERSIONS)).json()
        assert (payload["total"], [item["name"] for item in payload["items"]]) == (3, ["new", "middle", "old"])


# ----------------------------------------------------------------------
# 名称与锚点校验
# ----------------------------------------------------------------------
async def test_version_names_are_unique_ignoring_case() -> None:
    async with setup(FakeGit()) as (client, _):
        await _version(client, "Release")
        assert _err(await client.post(VERSIONS, json={"name": "release"})) == (409, "version_name_conflict")
        await _version(client, "other")
        assert _err(await client.post(VERSIONS, json={"name": "RELEASE"})) == (409, "version_name_conflict")
        other = (await _list(client))["other"]
        assert _err(await client.put(f"{VERSIONS}/{other['id']}", json={"name": "release"})) == (409, "version_name_conflict")
        # 改成自身的大小写变体放行
        own = (await _list(client))["Release"]
        renamed = await client.put(f"{VERSIONS}/{own['id']}", json={"name": "RELEASE"})
        assert renamed.status_code == 200 and renamed.json()["name"] == "RELEASE"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"name": ""}, "invalid_name"),
        ({"name": "n" * 65}, "invalid_name"),
        ({"name": None}, "invalid_name"),
        ({"name": "ok", "note": "n" * 201}, "invalid_note"),
        ({"name": "ok", "note": "a\x00b"}, "invalid_note"),
        ({"name": "ok", "note": "a​b"}, "invalid_note"),
        ({"name": "ok", "note": None}, "invalid_note"),
        ({"name": "ok", "anchors": {}}, "invalid_anchors"),
        ({"name": "ok", "anchors": "main"}, "invalid_anchors"),
        ({"name": "ok", "anchors": None}, "invalid_anchors"),
    ],
)
async def test_version_field_validation(body: dict[str, Any], code: str) -> None:
    async with setup(FakeGit()) as (client, _):
        assert _err(await client.post(VERSIONS, json=body)) == (400, code)
        assert await _list(client) == {}


async def test_anchor_validation_is_all_or_nothing() -> None:
    fake = FakeGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, _):
        api = await _repo(client, "api")
        down = await _repo(client, "web")
        fake.repos["web"].mode = "auth"  # 登记之后远端开始要求认证
        outbound = len(fake.requests)

        # 仓库不存在或不属本项目 → 404 repo_not_found（data.field = anchors），且零出站
        foreign = await client.post(VERSIONS, json={"name": "x", "anchors": [{"repoId": "repo-nope", "ref": "main"}]})
        assert (foreign.status_code, foreign.json()["code"], foreign.json()["data"]) == (
            404,
            "repo_not_found",
            {"field": "anchors"},
        )
        bad_shape = await client.post(VERSIONS, json={"name": "x", "anchors": ["main"]})
        assert _err(bad_shape) == (404, "repo_not_found")
        # 同一仓库出现两次 → invalid_anchors
        twice = await client.post(
            VERSIONS,
            json={"name": "x", "anchors": [{"repoId": api["id"], "ref": "main"}, {"repoId": api["id"], "ref": "develop"}]},
        )
        assert _err(twice) == (400, "invalid_anchors")
        # 引用名不合法 → invalid_ref，且零出站
        for ref in ("bad..name", "", "refs/pull/1/head", "a b", 123, None):
            resp = await client.post(VERSIONS, json={"name": "x", "anchors": [{"repoId": api["id"], "ref": ref}]})
            assert _err(resp) == (400, "invalid_ref"), ref
        assert len(fake.requests) == outbound

        # 有锚点解析不了 → 400 + data.unresolved 一次给出全部原因，整单不落库
        unresolved = await client.post(
            VERSIONS,
            json={
                "name": "x",
                "anchors": [{"repoId": api["id"], "ref": "main"}, {"repoId": down["id"], "ref": "main"}],
            },
        )
        assert _err(unresolved) == (400, "version_anchors_unresolved")
        assert unresolved.json()["data"] == {
            "unresolved": [  # 只列解析不了的行，一次给全
                {
                    "repoId": down["id"],
                    "repoName": "web",
                    "ref": "refs/heads/main",
                    "sha": None,
                    "ok": False,
                    "error": {"code": "remote_auth_required", "message": "仓库需要认证，请选择密钥"},
                }
            ]
        }
        assert await _list(client) == {}  # 整单不落库：可达的那个锚点也没有被保存
        # 远端没有这个引用 → remote_ref_missing 计入 unresolved
        missing = await client.post(VERSIONS, json={"name": "x", "anchors": [{"repoId": api["id"], "ref": "nope"}]})
        assert _err(missing) == (400, "version_anchors_unresolved")
        assert missing.json()["data"]["unresolved"][0]["error"]["code"] == "remote_ref_missing"


# ----------------------------------------------------------------------
# 锚点显式指定提交（sha）
# ----------------------------------------------------------------------
class PinnedLister:
    """假的 ``_commit_lister``：无论 ``want`` 是什么都回「want 这一条提交」（``depth=1`` 的回包）——
    锚点显式指定的提交只要远端存在就算数（服务层不校验它在不在该分支上）；按 ``failure`` 抛远端错误；记下每次调用。"""

    def __init__(self, failure: Exception | None = None) -> None:
        self.failure = failure
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, *, want: str, depth: int, **kwargs: Any) -> RangeChanges:
        self.calls.append({"want": want, "depth": depth})
        if self.failure is not None:
            raise self.failure
        commit = Commit(
            want, (), "Ada", "ada@example.com", 1_700_000_000, 0, "Ada", "ada@example.com", 1_700_000_000, 0, "pinned"
        )
        return RangeChanges((commit,), (), False)


class StrangerLister:
    """取数成功、但回包里没有想要的那个提交（只回另一条）：覆盖「取到了但没有这个提交」的分支。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, url: str, *, want: str, depth: int, **kwargs: Any) -> RangeChanges:
        self.calls.append(want)
        commit = Commit(
            sha("1"), (), "Ada", "ada@example.com", 1_700_000_000, 0, "Ada", "ada@example.com", 1_700_000_000, 0, "other"
        )
        return RangeChanges((commit,), (), False)


def _pin(app: Any, lister: Any) -> None:
    """把假的取最近提交注入 app 的出站层（真实注入点 ``Outbound._commit_lister``，与 test_project_repos 同一写法）。"""
    app.state.runtime.core.project_config._outbound._commit_lister = lister


async def test_anchors_may_pin_a_commit_sha() -> None:
    """带 ``sha`` 的锚点：引用照常解析（落库的 ``ref`` 仍是完整引用名），落库的 ``sha`` 是给定的提交——
    不必是引用此刻的顶端（不校验在不在该分支上）。编辑没带 sha（含显式 ``null``）且引用没变 → 沿用库里的提交（WHTEST-1065，
    不出站确认）；要重置到引用顶端必须显式带顶端的 ``sha``。"""
    fake = FakeGit()
    stub = fake.stub("api", branches={"main": sha("a")})
    lister = PinnedLister()
    async with setup(fake) as (client, app):
        api = await _repo(client)
        _pin(app, lister)
        created = await client.post(
            VERSIONS, json={"name": "v", "anchors": [{"repoId": api["id"], "ref": "main", "sha": sha("9")}]}
        )
        assert created.status_code == 201, created.text
        assert created.json()["anchors"] == [
            {
                "repoId": api["id"],
                "repoName": "api",
                "repoUrl": repo_url("api"),
                "ref": "refs/heads/main",
                "sha": sha("9"),
                "hookEnabled": False,
                "hookUrl": None,
            }
        ]
        assert [(call["want"], call["depth"]) for call in lister.calls] == [(sha("9"), 1)]
        version_id = created.json()["id"]

        # 编辑：显式带 sha 覆盖；没带（显式 null 与缺省同义）且引用没变 → 沿用库里的提交，不被挪到顶端；显式带顶端的 sha 才重置。
        stub.advance("main", sha("b"))
        edited = await client.put(
            f"{VERSIONS}/{version_id}", json={"anchors": [{"repoId": api["id"], "ref": "main", "sha": sha("8")}]}
        )
        assert _shas(edited.json()) == [sha("8")]
        null = await client.put(
            f"{VERSIONS}/{version_id}", json={"anchors": [{"repoId": api["id"], "ref": "main", "sha": None}]}
        )
        assert _shas(null.json()) == [sha("8")]
        plain = await client.put(f"{VERSIONS}/{version_id}", json={"anchors": [{"repoId": api["id"], "ref": "main"}]})
        assert _shas(plain.json()) == [sha("8")]
        reset = await client.put(
            f"{VERSIONS}/{version_id}", json={"anchors": [{"repoId": api["id"], "ref": "main", "sha": sha("b")}]}
        )
        assert _shas(reset.json()) == [sha("b")]
        # 只有显式带 sha 的锚点才取数确认：上面四笔里 sha("9") / sha("8") / 重置的 sha("b") 各一次，沿用的不取。
        assert [(call["want"], call["depth"]) for call in lister.calls] == [(sha("9"), 1), (sha("8"), 1), (sha("b"), 1)]


@pytest.mark.parametrize(
    "bad",
    ["Z" * 40, "a" * 39, "a" * 41, f"{sha('a')}\n", f"{'a' * 12}-{'-' * 28}", 123, True, ""],
)
async def test_bad_anchor_sha_is_rejected_without_outbound(bad: Any) -> None:
    """``sha`` 给了就必须是 40 位小写十六进制：400 ``invalid_anchor_sha``（``data.field = "anchors"``）、整单不落库、零出站；
    文案是提交号自己的那句，不复用「同一仓库只能出现一次」。"""
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        api = await _repo(client)
        before = len(fake.requests)
        resp = await client.post(VERSIONS, json={"name": "x", "anchors": [{"repoId": api["id"], "ref": "main", "sha": bad}]})
        assert _err(resp) == (400, "invalid_anchor_sha")
        assert resp.json()["message"] == "锚点的提交必须是 40 位小写十六进制"
        assert resp.json()["data"] == {"field": "anchors"}
        assert await _list(client) == {} and len(fake.requests) == before
        version = await _version(client, "v")
        edited = await client.put(
            f"{VERSIONS}/{version['id']}", json={"anchors": [{"repoId": api["id"], "ref": "main", "sha": bad}]}
        )
        assert _err(edited) == (400, "invalid_anchor_sha")
        assert len(fake.requests) == before  # 编辑同样在出站之前判定


async def test_pinned_sha_missing_on_the_remote_is_a_row_error_and_writes_nothing() -> None:
    """远端拒绝这次 ``want``（``remote_client_error``）、或取到了但回包里没有这个提交：行内 ``remote_commit_missing``
    计入 ``data.unresolved``、整单 400 ``version_anchors_unresolved``、一行不写（可达的不带 ``sha`` 的行也不写）。"""
    fake = FakeGit()
    fake.stub("api")
    fake.stub("web")
    lister = PinnedLister(failure=GitRemoteError("remote_client_error"))
    async with setup(fake) as (client, app):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        _pin(app, lister)
        resp = await client.post(
            VERSIONS,
            json={
                "name": "x",
                "anchors": [
                    {"repoId": api["id"], "ref": "main"},
                    {"repoId": web["id"], "ref": "main", "sha": sha("9")},
                ],
            },
        )
        assert _err(resp) == (400, "version_anchors_unresolved")
        assert resp.json()["data"] == {
            "unresolved": [  # 只列带 sha 且远端没有的那一行
                {
                    "repoId": web["id"],
                    "repoName": "web",
                    "ref": "refs/heads/main",
                    "sha": None,
                    "ok": False,
                    "error": {"code": "remote_commit_missing", "message": remote.MESSAGES["remote_commit_missing"]},
                }
            ]
        }
        assert await _list(client) == {}  # 一行不写

        # 取到了通告、但回包里没有这个提交：同一个码。
        _pin(app, StrangerLister())
        stranger = await client.post(
            VERSIONS, json={"name": "y", "anchors": [{"repoId": api["id"], "ref": "main", "sha": sha("9")}]}
        )
        assert _err(stranger) == (400, "version_anchors_unresolved")
        assert stranger.json()["data"]["unresolved"][0]["error"]["code"] == "remote_commit_missing"
        assert await _list(client) == {}


async def test_pinned_sha_other_remote_failures_fail_the_whole_order() -> None:
    """确认提交时的其它远端失败（不可达、认证…）按 ``_outcome_failure`` 整单失败（502 / 503）、不落库，
    与「远端没有这个提交」的行内错误分开。"""
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        api = await _repo(client)
        _pin(app, PinnedLister(failure=GitRemoteError("remote_unreachable")))
        resp = await client.post(
            VERSIONS, json={"name": "x", "anchors": [{"repoId": api["id"], "ref": "main", "sha": sha("9")}]}
        )
        assert _err(resp) == (502, "remote_unreachable")
        assert await _list(client) == {}


async def test_edit_keeps_stored_anchor_sha_when_ref_is_unchanged() -> None:
    """编辑没带 ``sha`` 且引用与库里相同的锚点沿用库里的提交、不取顶端（WHTEST-1065）：两个锚点都钉在早期提交上，
    只改其中一个，另一个原样保留——「每存一次把没动的锚点悄悄挪到顶端」曾是正确性缺陷。要重置到引用顶端必须显式带顶端的 ``sha``。"""
    fake = FakeGit()
    fake.stub("api", branches={"main": sha("a")})
    fake.stub("web", branches={"main": sha("a")})
    lister = PinnedLister()
    async with setup(fake) as (client, app):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        _pin(app, lister)
        created = await client.post(
            VERSIONS,
            json={
                "name": "v",
                "anchors": [
                    {"repoId": api["id"], "ref": "main", "sha": sha("1")},
                    {"repoId": web["id"], "ref": "main", "sha": sha("1")},
                ],
            },
        )
        assert created.status_code == 201, created.text
        fake.repos["api"].advance("main", sha("2"))  # 两边顶端都前移：沿用的行不许跟着动
        fake.repos["web"].advance("main", sha("3"))
        edited = await client.put(
            f"{VERSIONS}/{created.json()['id']}",
            json={
                "anchors": [
                    {"repoId": api["id"], "ref": "main"},  # 没带 sha、引用没变 → 沿用 sha("1")
                    {"repoId": web["id"], "ref": "main", "sha": sha("9")},  # 显式换提交 → 确认后落库
                ]
            },
        )
        assert edited.status_code == 200, edited.text
        assert [(a["repoName"], a["ref"], a["sha"]) for a in edited.json()["anchors"]] == [
            ("api", "refs/heads/main", sha("1")),
            ("web", "refs/heads/main", sha("9")),
        ]
        # 显式带此刻顶端的 sha：重置到顶端（api 的顶端已是 sha("2")）。
        reset = await client.put(
            f"{VERSIONS}/{created.json()['id']}",
            json={"anchors": [{"repoId": api["id"], "ref": "main", "sha": sha("2")}]},
        )
        assert reset.status_code == 200, reset.text
        assert _shas(reset.json()) == [sha("2")]  # web 的锚点这次没带上：锚点 PUT 是整组替换，只剩 api 这一条
        assert [(call["want"], call["depth"]) for call in lister.calls] == [
            (sha("1"), 1),
            (sha("1"), 1),  # 创建时两条各确认一次
            (sha("9"), 1),
            (sha("2"), 1),  # 编辑只有显式的两条出站；api 那条 sha("1") 是沿用、不取
        ]


async def test_pinned_sha_confirmation_is_batch_budgeted(monkeypatch: pytest.MonkeyPatch) -> None:
    """带 ``sha`` 的确认整批一个 ``BATCH_BUDGET_S`` 总预算（WHTEST-1068）：到点整单 503 ``remote_busy``、一行不写——
    逐个串行确认会让 N 个锚点吃 N 倍时间，慢远端拖死整单；预算恢复后照常创建。"""

    class SlowLister:
        """慢远端：每次取数睡 0.5 秒再回包。"""

        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, url: str, *, want: str, depth: int, **kwargs: Any) -> RangeChanges:
            self.calls += 1
            time.sleep(0.5)
            commit = Commit(
                want, (), "Ada", "ada@example.com", 1_700_000_000, 0, "Ada", "ada@example.com", 1_700_000_000, 0, "slow"
            )
            return RangeChanges((commit,), (), False)

    fake = FakeGit()
    fake.stub("api", branches={"main": sha("a")})
    fake.stub("web", branches={"main": sha("a")})
    slow = SlowLister()
    async with setup(fake) as (client, app):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        app.state.runtime.core.project_config._outbound._commit_lister = slow
        budget = remote.BATCH_BUDGET_S
        monkeypatch.setattr(remote, "BATCH_BUDGET_S", 0.05)
        resp = await client.post(
            VERSIONS,
            json={
                "name": "x",
                "anchors": [
                    {"repoId": api["id"], "ref": "main", "sha": sha("1")},
                    {"repoId": web["id"], "ref": "main", "sha": sha("2")},
                ],
            },
        )
        monkeypatch.setattr(remote, "BATCH_BUDGET_S", budget)
        assert _err(resp) == (503, "remote_busy")
        assert await _list(client) == {}  # 一行不写
        ok = await client.post(VERSIONS, json={"name": "y", "anchors": [{"repoId": api["id"], "ref": "main", "sha": sha("1")}]})
        assert ok.status_code == 201, ok.text  # 预算恢复后照常创建


async def test_refs_are_stored_as_full_names_and_resolved_like_git() -> None:
    fake = FakeGit()
    shape = dict(
        branches={"main": sha("a"), "release": sha("b")},
        tags={"v1": (sha("c"), sha("d")), "release": (sha("e"), None)},  # v1 是附注标签；release 分支与标签同名
    )
    names = ["same-name", "annotated", "short-tag", "full-branch"]
    for name in names:  # 同一仓库在一个版本里只能出现一次：四个内容相同的远端
        fake.stub(name, **shape)
    async with setup(fake) as (client, _):
        repos = [await _repo(client, name) for name in names]
        refs = ["release", "refs/tags/v1", "v1", "refs/heads/main"]
        version = await _version(client, "v", [(repo["id"], ref) for repo, ref in zip(repos, refs, strict=True)])
        assert [(a["repoName"], a["ref"], a["sha"]) for a in version["anchors"]] == [
            ("same-name", "refs/heads/release", sha("b")),  # 同名分支与标签并存取分支
            ("annotated", "refs/tags/v1", sha("d")),  # 附注标签取剥离后的提交
            ("short-tag", "refs/tags/v1", sha("d")),  # 短名：没有同名分支时落到标签
            ("full-branch", "refs/heads/main", sha("a")),
        ]
        assert all(a["repoUrl"] == repo_url(a["repoName"]) for a in version["anchors"])


async def test_zero_anchor_versions_can_be_created_but_not_locked() -> None:
    async with setup(FakeGit()) as (client, _):
        empty = await _version(client, "empty")
        assert empty["anchors"] == []
        assert _err(await _post(client, empty["id"], "lock")) == (400, "version_anchors_empty")
        assert (await _post(client, empty["id"], "archive")).status_code == 200
        assert (await client.post(f"{VERSIONS}/{empty['id']}/anchors")).json() == {"items": []}
        assert _err(await client.post(f"{VERSIONS}/ver-missing/anchors")) == (404, "version_not_found")


# ----------------------------------------------------------------------
# 锁定 / 解锁 / 归档与快照
# ----------------------------------------------------------------------
async def test_lock_freezes_the_stored_anchor_not_the_live_tip() -> None:
    fake = FakeGit()
    stub = fake.stub("api")
    lister = PinnedLister()
    async with setup(fake) as (client, app):
        api = await _repo(client)
        _pin(app, lister)
        version = await _version(client, "v", [(api["id"], "main")])
        assert _shas(version) == [sha("a")]
        stub.advance("main", sha("c"))  # 周一解析到 A、周五有人推了 C：锁定固化的是版本当前的锚点（A），不再自动跳到顶端
        locked = await _post(client, version["id"], "lock")
        # 顶端前移后库里那份（A）要确认仍在远端（WHTEST-1081）：PinnedLister 回包里有它，照常锁定、固化 A。
        assert (locked.status_code, _shas(locked.json())) == (200, [sha("a")])
        assert [(call["want"], call["depth"]) for call in lister.calls] == [(sha("a"), 1)]
        stub.advance("main", sha("d"))
        assert _err(await _post(client, version["id"], "sync")) == (409, "version_state_conflict")  # 已锁定不能同步
        assert _shas((await _list(client))["v"]) == [sha("a")]  # 锁定后锚点不随远端前移


async def test_lock_keeps_a_pinned_anchor_while_the_ref_resolves() -> None:
    """锁定的核对只看引用解析得了（顶端前移不影响结论）；固化的是库里那个提交——显式指定的早期提交不会一锁就没。
    库存提交还要确认仍在远端（WHTEST-1081）；要包含最新提交先同步（或编辑时显式选「分支最新提交」）。"""
    fake = FakeGit()
    stub = fake.stub("api")
    lister = PinnedLister()
    async with setup(fake) as (client, app):
        api = await _repo(client)
        _pin(app, lister)
        created = await client.post(
            VERSIONS, json={"name": "v", "anchors": [{"repoId": api["id"], "ref": "main", "sha": sha("9")}]}
        )
        assert created.status_code == 201, created.text
        version = created.json()
        assert _shas(version) == [sha("9")]
        stub.advance("main", sha("b"))  # 远端顶端已前移：引用照样解析得了，固化仍是 sha("9")
        locked = await _post(client, version["id"], "lock")
        assert (locked.status_code, _shas(locked.json())) == (200, [sha("9")])
        # 创建确认一次；锁定时顶端 ≠ 库存 → 再确认一次（仍在远端 → 照常锁定）。
        assert [(call["want"], call["depth"]) for call in lister.calls] == [(sha("9"), 1), (sha("9"), 1)]


async def test_lock_rejects_when_the_stored_commit_is_gone_from_the_remote() -> None:
    """force push 抹掉锚点提交后不许锁定出悬空锚点（WHTEST-1081）：库存提交确认不到 → 行内 ``remote_commit_missing``、
    整单 ``version_lock_unresolved``、一行不写（版本仍进行中、锚点未变）。核对弹窗读的 ``/anchors`` 同场景先一步显示出来；
    顶端恰好等于库存 sha 的行不多出取数。"""
    fake = FakeGit()
    stub = fake.stub("api", branches={"main": sha("a")})
    lister = StrangerLister()  # 取数成功但回包里只有别的提交 = 这个提交已经不在远端的历史里
    async with setup(fake) as (client, app):
        api = await _repo(client)
        _pin(app, lister)
        version = await _version(client, "v", [(api["id"], "main")])
        assert _shas(version) == [sha("a")]
        stub.advance("main", sha("d"))  # force push：顶端换了、旧提交不在新历史里
        locked = await _post(client, version["id"], "lock")
        assert _err(locked) == (400, "version_lock_unresolved")
        assert locked.json()["data"] == {
            "unresolved": [
                {
                    "repoId": api["id"],
                    "repoName": "api",
                    "ref": "refs/heads/main",
                    "sha": None,
                    "ok": False,
                    "error": {"code": "remote_commit_missing", "message": remote.MESSAGES["remote_commit_missing"]},
                }
            ]
        }
        current = (await _list(client))["v"]
        assert (current["status"], current["lockedAt"], _shas(current)) == ("active", None, [sha("a")])  # 一行不写

        # 核对弹窗读的实时锚点：同一场景先一步给出 remote_commit_missing。
        rows = (await client.post(f"{VERSIONS}/{version['id']}/anchors")).json()["items"]
        assert [(row["ok"], row["error"]["code"]) for row in rows] == [(False, "remote_commit_missing")]

        # 顶端恰好等于库存 sha：不用再确认（通告已证明它在），不多出取数。
        lister.calls.clear()
        stub.advance("main", sha("a"))  # 「回退」回库存提交：顶端 == 库存
        locked2 = await _post(client, version["id"], "lock")
        assert (locked2.status_code, _shas(locked2.json())) == (200, [sha("a")])
        assert lister.calls == []


async def test_lock_fails_as_a_whole_when_any_anchor_is_unresolvable() -> None:
    fake = FakeGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, _):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        version = await _version(client, "v", [(api["id"], "main"), (web["id"], "main")])
        fake.repos["web"].mode = "auth"
        resp = await _post(client, version["id"], "lock")
        assert _err(resp) == (400, "version_lock_unresolved")
        assert resp.json()["data"] == {
            "unresolved": [
                {
                    "repoId": web["id"],
                    "repoName": "web",
                    "ref": "refs/heads/main",
                    "sha": None,
                    "ok": False,
                    "error": {"code": "remote_auth_required", "message": "仓库需要认证，请选择密钥"},
                }
            ]
        }
        current = (await _list(client))["v"]
        assert (current["status"], current["lockedAt"]) == ("active", None)


async def test_lock_reports_repo_unlinked_for_dangling_anchor_repo_ids() -> None:
    """§9.1「解除关联后的锁定残留 → repo_unlinked」：进行中版本里残留的悬空 ``repoId``（读时校正为 null）在实时锚点与锁定里
    都按 ``repo_unlinked`` 计入 unresolved；锁定整单失败、版本仍是进行中；这些锚点不出站。"""
    fake = FakeGit()
    async with setup(fake) as (client, app):
        orphan = await _version(client, "orphan")
        dangling = [
            {"repoId": f"repo-{name}", "repoName": name, "repoUrl": repo_url(name), "ref": "refs/heads/main", "sha": sha(digit)}
            for name, digit in (("gone", "a"), ("lost", "b"))
        ]
        app.state.runtime.core.project_config._store.update_version(  # 直接往 store 写：相当于两个仓库在并发里被解除关联
            "t-1", PROJECT, orphan["id"], 0, "active", {"anchors_json": json.dumps(dangling)}
        )
        unlinked = {"code": "repo_unlinked", "message": "仓库已解除关联"}
        rows = (await client.post(f"{VERSIONS}/{orphan['id']}/anchors")).json()["items"]
        assert [(row["repoId"], row["repoName"], row["ok"], row["error"]) for row in rows] == [
            (None, "gone", False, unlinked),
            (None, "lost", False, unlinked),
        ]
        locked = await _post(client, orphan["id"], "lock")
        assert (_err(locked), locked.json()["data"]) == (
            (400, "version_lock_unresolved"),
            {
                "unresolved": [
                    {"repoId": None, "repoName": name, "ref": "refs/heads/main", "sha": None, "ok": False, "error": unlinked}
                    for name in ("gone", "lost")
                ]
            },
        )
        current = (await _list(client))["orphan"]
        assert (current["status"], current["lockedAt"], len(current["anchors"])) == ("active", None, 2)
        assert fake.requests == []


async def test_batch_budget_exhausted_fails_anchors_lock_and_anchor_puts(monkeypatch: pytest.MonkeyPatch) -> None:
    """§6.5 / §7.3：保存与锁定锚点的批量解析与 refs 共用 ``BATCH_BUDGET_S``。到点后未出站的行标 ``remote_busy``
    （「本次解析预算已用完，请重试」）：实时锚点行内给出；锁定整单失败并计入 ``data.unresolved``，版本仍是进行中；
    带 anchors 的 PUT 整单不落库。全程零出站。"""
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        api = await _repo(client)
        version = await _version(client, "v", [(api["id"], "main")])
        path = f"{VERSIONS}/{version['id']}"
        before = len(fake.requests)
        budget = remote.BATCH_BUDGET_S
        monkeypatch.setattr(remote, "BATCH_BUDGET_S", -1.0)
        busy = {"code": "remote_busy", "message": f"{remote.MESSAGES['remote_busy']}（{remote.BUDGET_BUSY_NOTE}）"}
        row = {"repoId": api["id"], "repoName": "api", "ref": "refs/heads/main", "sha": None, "ok": False, "error": busy}

        assert (await client.post(f"{path}/anchors")).json() == {"items": [row]}
        locked = await _post(client, version["id"], "lock")
        assert (_err(locked), locked.json()["data"]) == ((400, "version_lock_unresolved"), {"unresolved": [row]})
        edited = await client.put(path, json={"name": "renamed", "anchors": [{"repoId": api["id"], "ref": "main"}]})
        assert (_err(edited), edited.json()["data"]) == ((400, "version_anchors_unresolved"), {"unresolved": [row]})
        current = (await _list(client))["v"]
        assert (current["status"], current["name"], current["lockedAt"], _shas(current)) == ("active", "v", None, [sha("a")])
        assert len(fake.requests) == before

        monkeypatch.setattr(remote, "BATCH_BUDGET_S", budget)
        assert (await _post(client, version["id"], "lock")).status_code == 200  # 预算恢复后照常出站、照常锁定


async def test_unlock_clears_the_lock_and_drops_unlinked_anchors() -> None:
    fake = FakeGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, _):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        version = await _version(client, "v", [(api["id"], "main"), (web["id"], "main")])
        assert (await _post(client, version["id"], "lock")).status_code == 200
        assert (await client.delete(f"{REPOS}/{web['id']}")).status_code == 200  # 已锁定版本：锚点只把 repoId 置空
        frozen = (await _list(client))["v"]
        assert [(a["repoId"], a["repoName"], a["sha"]) for a in frozen["anchors"]] == [
            (api["id"], "api", sha("a")),
            (None, "web", sha("a")),
        ]
        live = (await client.post(f"{VERSIONS}/{version['id']}/anchors")).json()["items"]
        assert [(row["repoId"], row["ok"], row["error"] and row["error"]["code"]) for row in live] == [
            (api["id"], True, None),
            (None, False, "repo_unlinked"),  # 仓库已解除关联
        ]

        unlocked = await _post(client, version["id"], "unlock")
        assert (unlocked.json()["status"], unlocked.json()["lockedAt"], unlocked.json()["lockedByName"]) == ("active", None, "")
        assert _shas(unlocked.json()) == [sha("a")]  # repoId 为 null 的锚点被移除：进行中版本的锚点恒可解析
        fake.repos["api"].advance("main", sha("c"))  # 回到「随同步前移」
        assert (await _post(client, version["id"], "sync")).status_code == 200
        assert _shas((await _list(client))["v"]) == [sha("c")]


async def test_direct_archive_freezes_the_snapshot_at_archive_time() -> None:
    fake = FakeGit()
    fake.stub("api")
    fake.stub("moved")
    async with setup(fake) as (client, _):
        api = await _repo(client)
        version = await _version(client, "v", [(api["id"], "main")])
        fake.repos["api"].advance("main", sha("c"))
        archived = await _post(client, version["id"], "archive")
        assert (archived.json()["status"], archived.json()["archivedAt"], archived.json()["lockedAt"]) == ("archived", NOW, None)
        assert _shas(archived.json()) == [sha("a")]  # 归档不重新解析：只冻结仓库当时的名称 / 地址
        assert (await client.put(f"{REPOS}/{api['id']}", json={"name": "renamed", "url": repo_url("moved")})).status_code == 200
        anchors = (await _list(client))["v"]["anchors"]
        assert [(a["repoName"], a["repoUrl"], a["sha"]) for a in anchors] == [("api", repo_url("api"), sha("a"))]


async def test_put_resolves_only_when_anchors_are_present() -> None:
    fake = FakeGit()
    stub = fake.stub("api")
    lister = PinnedLister()
    async with setup(fake) as (client, app):
        api = await _repo(client)
        _pin(app, lister)
        version = await _version(client, "v", [(api["id"], "main")], note="old")
        path = f"{VERSIONS}/{version['id']}"
        outbound = len(fake.requests)
        stub.advance("main", sha("c"))
        renamed = await client.put(path, json={"name": "v2", "note": "line1\nline2"})
        assert (renamed.status_code, renamed.json()["name"], renamed.json()["note"]) == (200, "v2", "line1\nline2")
        assert len(fake.requests) == outbound and _shas(renamed.json()) == [sha("a")]  # 只改名 / 改备注不出网
        # 带锚点的 PUT：引用没变的锚点沿用库里的提交（WHTEST-1065）——照常实时解析引用（2 次请求）但不出站确认、不取顶端；
        # 显式带顶端的 sha 才前移（确认取数走注入的 lister，不出网）。
        carried = await client.put(path, json={"anchors": [{"repoId": api["id"], "ref": "main"}]})
        assert _shas(carried.json()) == [sha("a")] and len(fake.requests) == outbound + 2 and lister.calls == []
        advanced = await client.put(path, json={"anchors": [{"repoId": api["id"], "ref": "main", "sha": sha("c")}]})
        assert _shas(advanced.json()) == [sha("c")] and len(fake.requests) == outbound + 4
        assert [(call["want"], call["depth"]) for call in lister.calls] == [(sha("c"), 1)]
        cleared = await client.put(path, json={"anchors": []})
        assert cleared.json()["anchors"] == [] and cleared.json()["name"] == "v2"  # 没出现的键保持原值
        assert _err(await client.put(path, json={"anchors": [{"repoId": "repo-nope", "ref": "main"}]})) == (
            404,
            "repo_not_found",
        )
        assert _err(await client.put(f"{VERSIONS}/ver-missing", json={"name": "x"})) == (404, "version_not_found")


async def _parked_anchor_edit(
    client: httpx.AsyncClient, fake: GatedGit, version_id: str, body: dict[str, Any]
) -> tuple[asyncio.Task[httpx.Response], Gate]:
    """把「带 anchors 的 PUT」停在它自己的出站解析里：``body`` 的锚点换成仓库 ``web``（闸门只拦这个仓库的请求），此刻编辑已读过版本
    （进行中）、还没落库。返回 ``(请求任务, 闸门)``：另一个写入（锁定解析的是 ``api``、只改备注的保存不出网）不经闸门、先落库，
    再 ``gate.release()`` 放行编辑——顺序由闸门钉死，不靠 sleep 猜时序。"""
    gate = fake.gate("web")
    task = asyncio.create_task(client.put(f"{VERSIONS}/{version_id}", json=body))
    await gate.parked()
    return task, gate


async def test_put_losing_to_a_concurrent_lock_reports_the_state_conflict_with_its_own_wording() -> None:
    """WHTEST-568：编辑带锚点要出网解析，期间版本被锁定 → 落库的条件写入（``status = 'active' AND rev``）撞上 → 重读这一行按真实原因报：
    409 ``version_state_conflict``、文案是状态冲突自己的那句。带不带 ``rev`` 的客户端同一个码、同一句话（修前带 ``rev`` 的报
    ``version_stale``、不带的报 ``version_state_conflict`` 却复用 version_stale 的文案——提示让人「载入最新内容后再保存」，再存必 409）。
    一行不写：备注与锚点保持原值。"""
    fake = GatedGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, _):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        for suffix, extra in (("a", {}), ("b", {"rev": 0})):
            version = await _version(client, f"v-{suffix}", [(api["id"], "main")], note="opened")
            body = {"note": "mine", "anchors": [{"repoId": web["id"], "ref": "main"}], **extra}
            edit, gate = await _parked_anchor_edit(client, fake, version["id"], body)
            assert (await _post(client, version["id"], "lock")).status_code == 200  # 锁定先落库
            gate.release()
            resp = await edit
            assert _err(resp) == (409, "version_state_conflict"), (extra, resp.text)
            assert resp.json()["message"] == "版本当前状态不允许该操作", (extra, resp.text)
            current = (await _list(client))[f"v-{suffix}"]
            assert (current["status"], current["note"], _shas(current)) == ("locked", "opened", [sha("a")])


async def test_put_losing_to_someone_elses_save_during_anchor_resolution_reports_version_stale() -> None:
    """同一条路径上的另一种真实原因：出网解析期间别人改了备注（``rev`` 变了、仍在进行中）→ 409 ``version_stale``，文案是「已被别人修改」那句；
    带不带 ``rev`` 同一个码（修前不带 ``rev`` 的报 ``version_state_conflict``）。一行不写：别人的备注原样保留。"""
    fake = GatedGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, _):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        for suffix, extra in (("a", {}), ("b", {"rev": 0})):
            version = await _version(client, f"w-{suffix}", [(api["id"], "main")], note="opened")
            body = {"note": "mine", "anchors": [{"repoId": web["id"], "ref": "main"}], **extra}
            mine, gate = await _parked_anchor_edit(client, fake, version["id"], body)
            theirs = await client.put(f"{VERSIONS}/{version['id']}", json={"note": "theirs", "rev": 0})  # 只改备注不出网：先落库
            assert (theirs.status_code, theirs.json()["rev"]) == (200, 1)
            gate.release()
            edit = await mine
            assert _err(edit) == (409, "version_stale"), (extra, edit.text)
            assert edit.json()["message"] == "这个版本已被别人修改，请载入最新内容后再保存", (extra, edit.text)
            current = (await _list(client))[f"w-{suffix}"]
            assert (current["note"], current["rev"]) == ("theirs", 1)


async def test_edit_carries_the_open_time_rev_and_refuses_to_overwrite_someone_elses_save() -> None:
    """编辑保存的并发保护（WHTEST-553）：请求体带 ``rev``（打开弹窗那一刻版本项里的修订号）时，与库里当前的不一致 →
    409 ``version_stale``、一行不写、零出站（判定在解析锚点之前）；一致 → 成功且 ``rev + 1``；不带 ``rev`` 照旧（老客户端最后写入者胜）。
    版本项（列表与单个同一形状）输出 ``rev``；错误码与「状态不允许」分开，前端据此给「载入最新内容」。"""
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        api = await _repo(client)
        version = await _version(client, "v", [(api["id"], "main")], note="opened")
        path = f"{VERSIONS}/{version['id']}"
        assert version["rev"] == 0 and (await _list(client))["v"]["rev"] == 0
        # 另一个人先保存了（带正确 rev）：备注改成 theirs、rev 加一。
        theirs = await client.put(path, json={"note": "theirs", "rev": 0})
        assert (theirs.status_code, theirs.json()["note"], theirs.json()["rev"]) == (200, "theirs", 1)
        # 我用打开那一刻的 rev 保存（改名 / 改备注 / 连锚点一起）→ 409 version_stale：别人保存的内容不被静默覆盖。
        outbound = len(fake.requests)
        for body in ({"name": "mine"}, {"note": "mine"}, {"anchors": [{"repoId": api["id"], "ref": "main"}]}):
            stale = await client.put(path, json={**body, "rev": 0})
            assert _err(stale) == (409, "version_stale"), body
            assert "载入最新内容" in stale.json()["message"] and "data" not in stale.json()
        assert len(fake.requests) == outbound, "rev 不一致在解析锚点之前判定：零出站"
        current = (await _list(client))["v"]
        assert (current["name"], current["note"], current["rev"]) == ("v", "theirs", 1)
        # 载入最新内容（rev 1）再保存 → 成功且 rev 加一。
        mine = await client.put(path, json={"note": "mine", "rev": 1})
        assert (mine.status_code, mine.json()["note"], mine.json()["rev"]) == (200, "mine", 2)
        assert (await _list(client))["v"]["rev"] == 2
        # 不带 rev：照旧，最后写入者胜。
        legacy = await client.put(path, json={"note": "legacy"})
        assert (legacy.status_code, legacy.json()["note"], legacy.json()["rev"]) == (200, "legacy", 3)
        # rev 形态不对 → 400 invalid_rev（与其它字段校验同一个位置），一行不写。
        for bad in ("1", 1.5, True, -1, None):
            resp = await client.put(path, json={"note": "x", "rev": bad})
            assert (resp.status_code, resp.json()["code"], resp.json()["data"]) == (400, "invalid_rev", {"field": "rev"}), bad
        assert (await _list(client))["v"]["note"] == "legacy"


# ----------------------------------------------------------------------
# POST /versions/{id}/anchors：实时，不落库
# ----------------------------------------------------------------------
async def test_version_anchors_reports_the_remote_state_without_persisting() -> None:
    fake = FakeGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, app):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        # WHTEST-1081：已前移的行（顶端 ≠ 库存 sha）会确认库存提交仍在远端——PinnedLister 回包里有它，行保持「已前移」。
        _pin(app, PinnedLister())
        version = await _version(client, "v", [(api["id"], "main"), (web["id"], "main")])
        fake.repos["api"].advance("main", sha("c"))  # 已前移
        del fake.repos["web"].branches["main"]  # 引用已不存在（解析不到的行不出站确认）
        rows = (await client.post(f"{VERSIONS}/{version['id']}/anchors")).json()["items"]
        assert [(row["repoId"], row["ref"], row["sha"], row["ok"], row["error"]) for row in rows] == [
            (api["id"], "refs/heads/main", sha("c"), True, None),  # 实时 sha ≠ 锚点 sha → 已前移
            (web["id"], "refs/heads/main", None, False, {"code": "remote_ref_missing", "message": "引用在远端不存在"}),
        ]
        stored = app.state.runtime.core.project_config._store.get_version("t-1", PROJECT, version["id"])
        assert [anchor["sha"] for anchor in json.loads(stored["anchors_json"])] == [sha("a"), sha("a")]  # 不落库


# ----------------------------------------------------------------------
# 作用域、请求体形状、归档项目与上限
# ----------------------------------------------------------------------
async def test_version_scope_body_shape_and_archived_project() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        await create_project(client, "vp-other")
        await create_project(client, "vp-archived")
        assert (await client.post("/api/v1/projects/vp-archived/archive")).status_code == 200
        api = await _repo(client)
        version = await _version(client, "v", [(api["id"], "main")])
        outbound = len(fake.requests)
        other = f"/api/v1/projects/vp-other/versions/{version['id']}"
        for method, url, body in (
            ("put", other, {"name": "x"}),
            ("post", f"{other}/anchors", None),
            ("post", f"{other}/lock", None),
            ("delete", other, None),
        ):
            resp = await getattr(client, method)(url, **({"json": body} if body else {}))
            assert _err(resp) == (404, "version_not_found"), method
        foreign = await client.post(
            "/api/v1/projects/vp-other/versions", json={"name": "x", "anchors": [{"repoId": api["id"], "ref": "main"}]}
        )
        assert (foreign.status_code, foreign.json()["code"], foreign.json()["data"]) == (
            404,
            "repo_not_found",
            {"field": "anchors"},
        )
        assert len(fake.requests) == outbound  # 他项目的仓库 / 版本一律 404 且零出站
        assert set(await _list(client)) == {"v"}

        for body in (["v"], "v", 42):
            assert _err(await client.post(VERSIONS, json=body)) == (400, "invalid_body")
            assert _err(await client.put(f"{VERSIONS}/{version['id']}", json=body)) == (400, "invalid_body")
        assert _err(await client.put(f"{VERSIONS}/ver-missing", json=["v"])) == (404, "version_not_found")  # 404 先于形状

        archived = "/api/v1/projects/vp-archived/versions"
        writes = [
            ("post", archived, {"name": "x"}),
            ("put", f"{archived}/ver-x", {"name": "y"}),
            *[("post", f"{archived}/ver-x/{action}", None) for action in ACTIONS],
            ("delete", f"{archived}/ver-x", None),
        ]
        for method, url, body in writes:
            resp = await getattr(client, method)(url, **({"json": body} if body and method != "delete" else {}))
            assert _err(resp) == (400, "project_archived"), (method, url)
        assert (await client.get(archived)).json() == {"items": [], "total": 0}  # 归档项目照常可读


async def test_version_limit_is_enforced() -> None:
    async with setup(FakeGit()) as (client, _):
        for index in range(MAX_VERSIONS):
            assert (await client.post(VERSIONS, json={"name": f"v{index}"})).status_code == 201
        assert _err(await client.post(VERSIONS, json={"name": "overflow"})) == (400, "version_limit_reached")
        assert (await client.get(VERSIONS)).json()["total"] == MAX_VERSIONS


# ----------------------------------------------------------------------
# 权限矩阵
# ----------------------------------------------------------------------
async def test_version_permission_matrix() -> None:
    fake = FakeGit()
    fake.stub("api")
    app = make_app(fake, require_auth=True)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        viewer = await provision(admin, "vp_viewer", ["project.view"], "vp-viewer@example.com")
        repo_mgr = await provision(admin, "vp_repo", ["project.view", "project.repo.manage"], "vp-repo@example.com")
        ver_mgr = await provision(admin, "vp_ver", ["project.view", "project.version.manage"], "vp-ver@example.com")
        writer = await provision(admin, "vp_write", ["project.view", "project.write"], "vp-write@example.com")
        await provision(admin, "vp_out", ["project.view", "project.version.manage"], "vp-out@example.com")
        for name in (viewer, repo_mgr, ver_mgr, writer):
            assert (await admin.post(f"{BASE}/members", json={"name": name})).status_code == 200
        def writes_for(name: str) -> list[tuple[str, str, dict[str, Any] | None]]:
            return [
                ("post", VERSIONS, {"name": name}),
                ("put", f"{VERSIONS}/ver-x", {"name": "y"}),
                *[("post", f"{VERSIONS}/ver-x/{action}", None) for action in ACTIONS],
                ("delete", f"{VERSIONS}/ver-x", None),
            ]

        async def matrix(client: httpx.AsyncClient, name: str) -> list[tuple[str, int]]:
            result = []
            for method, url, body in writes_for(name):
                kwargs = {"json": body} if body is not None and method != "delete" else {}
                resp = await getattr(client, method)(url, **kwargs)
                result.append((str(resp.json().get("code") or ("ver-" if resp.status_code == 201 else "")), resp.status_code))
            return result

        created, missing, denied = ("ver-", 201), ("version_not_found", 404), ("permission_denied", 403)
        async with (
            new_client(app) as view,
            new_client(app) as repo_client,
            new_client(app) as ver_client,
            new_client(app) as write,
            new_client(app) as out,
        ):
            await login(view, "vp-viewer@example.com", PWD)
            await login(repo_client, "vp-repo@example.com", PWD)
            await login(ver_client, "vp-ver@example.com", PWD)
            await login(write, "vp-write@example.com", PWD)
            await login(out, "vp-out@example.com", PWD)
            count = len(writes_for("x"))
            assert await matrix(view, "v-viewer") == [denied] * count
            assert await matrix(repo_client, "v-repo") == [denied] * count  # 仓库权限不是版本权限的超集
            assert await matrix(ver_client, "v-ver") == [created] + [missing] * (count - 1)
            assert await matrix(write, "v-write") == [created] + [missing] * (count - 1)  # project.write 是超集
            assert await matrix(out, "v-out") == [("project_not_found", 404)] * count  # 非成员
            assert (await view.get(VERSIONS)).status_code == 200 and (await out.get(VERSIONS)).status_code == 404
            denied_first = await view.post("/api/v1/projects/does-not-exist/versions", json={"name": "x"})
            assert _err(denied_first) == (403, "permission_denied")
