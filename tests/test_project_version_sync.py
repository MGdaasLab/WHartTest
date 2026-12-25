"""版本级同步（``POST /versions/{id}/sync``）：只推进本版本的锚点、已是最新、逐行失败、状态与在途冲突、
冷却穿透口径、事件 payload、仓库行回写、``only_repo``、CAS 撞满（docs/PROJECT-CONFIG.md §5）。

全部不联网：出站一律走注入的 ``httpx.MockTransport`` 假 Git 服务端（复用 ``tests/test_project_config_contracts.py``
的替身与 ``tests/test_project_versions.py`` 的助手）。权限矩阵由 ``tests/test_project_versions.py`` 的 ``ACTIONS``
覆盖（``sync`` 在其中）；锁定 / 已发布等非进行中状态的 409 见 ``test_lock_freezes_the_stored_anchor_not_the_live_tip``。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from wharttest_services.project_config import remote
from wharttest_services.project_config.store import MemoryConfigStore

from tests.test_project_config_contracts import (
    Clock,
    FakeGit,
    repo_url,
    sha,
    ticking_now,
)
from tests.test_project_config_delete_race import GatedGit, _gate_io
from tests.test_project_versions import (
    PROJECT,
    REPOS,
    VERSIONS,
    _err,
    _post,
    _repo,
    _version,
    setup,
)

NOW = "2026-11-26T10:00:00+00:00"
EVENT_KEYS = {
    "tenantId",
    "projectId",
    "repoId",
    "repoName",
    "branch",
    "headSha",
    "source",
    "versionId",
    "versionName",
}


def _service(app: Any) -> Any:
    return app.state.runtime.core.project_config


def _listen(app: Any) -> list[dict[str, Any]]:
    """给服务挂旁路事件监听，返回收到的 payload 列表（多带一个 ``_type`` 键）。"""
    payloads: list[dict[str, Any]] = []
    _service(app).set_event_listener(lambda event_type, payload: payloads.append(dict(payload, _type=event_type)))
    return payloads


class VersionCasStore(MemoryConfigStore):
    """锚点回写的条件写入之前，模拟另一个请求先改了版本行（rev + 1），制造 CAS 冲突（每次都撞）。"""

    def __init__(self) -> None:
        super().__init__()
        self.hits = 0

    def update_version(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        expect_rev: int,
        expect_status: str,
        changes: dict[str, Any],
    ) -> dict[str, Any] | None:
        self.hits += 1
        super().update_version(tenant_id, project_id, version_id, expect_rev, expect_status, {"note": "touched"})
        return super().update_version(tenant_id, project_id, version_id, expect_rev, expect_status, changes)


# ----------------------------------------------------------------------
# 推进与结果行
# ----------------------------------------------------------------------
async def test_sync_moves_only_this_versions_anchors_and_writes_the_repo_row() -> None:
    fake = FakeGit()
    stub = fake.stub("api")
    async with setup(fake) as (client, _):
        api = await _repo(client)
        this = await _version(client, "v-this", [(api["id"], "main")])
        await _version(client, "v-other", [(api["id"], "main")])
        stub.advance("main", sha("b"))
        resp = await client.post(f"{VERSIONS}/{this['id']}/sync")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["failed"] == 0
        assert [
            (row["repoId"], row["ref"], row["previousSha"], row["sha"], row["moved"], row["error"])
            for row in body["results"]
        ] == [(api["id"], "refs/heads/main", sha("a"), sha("b"), True, None)]
        assert body["item"]["id"] == this["id"] and [a["sha"] for a in body["item"]["anchors"]] == [sha("b")]
        # 仓库行的同步字段照旧回写（与原手动同步同一语义）；headSha 已随默认分支下线，item 不再带它
        row = (await client.get(REPOS)).json()["items"][0]
        assert (row["syncStatus"], row["syncedAt"], row["syncError"]) == ("ok", NOW, None)
        # 只推进这一个版本：另一个进行中版本的锚点不动
        versions = {item["name"]: item for item in (await client.get(VERSIONS)).json()["items"]}
        assert [a["sha"] for a in versions["v-this"]["anchors"]] == [sha("b")]
        assert [a["sha"] for a in versions["v-other"]["anchors"]] == [sha("a")]


async def test_sync_reports_up_to_date_with_every_moved_false() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        api = await _repo(client)
        version = await _version(client, "v", [(api["id"], "main")])
        before = len(fake.requests)
        resp = await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert (body["failed"], body["item"]["rev"]) == (0, version["rev"])  # 已是最新：版本行不动
        assert [(row["previousSha"], row["sha"], row["moved"], row["error"]) for row in body["results"]] == [
            (sha("a"), sha("a"), False, None)
        ]
        assert len(fake.requests) == before + 2  # 仍出站解析了一次


async def test_sync_reports_row_errors_and_still_succeeds() -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": sha("a")})
    fake.stub("down")
    async with setup(fake) as (client, _):
        api, down = await _repo(client, "api"), await _repo(client, "down")
        version = await _version(client, "v", [(api["id"], "main"), (down["id"], "main")])
        fake.repos["api"].branches = {"develop": sha("b")}  # 通告非空而 main 没了：引用已不存在
        fake.repos["down"].mode = "down"  # 不可达
        resp = await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["failed"] == 2
        assert [(row["repoId"], row["error"]["code"]) for row in body["results"]] == [
            (api["id"], "remote_ref_missing"),
            (down["id"], "remote_unreachable"),
        ]
        assert all(row["moved"] is False and row["sha"] == row["previousSha"] == sha("a") for row in body["results"])
        assert [a["sha"] for a in body["item"]["anchors"]] == [sha("a"), sha("a")]  # 锚点都不动
        # 可达但引用没了的仓库：仓库行照常回写成功（解析成功就是 ok，没有默认分支可丢），失败只落在结果行上
        row = next(item for item in (await client.get(REPOS)).json()["items"] if item["id"] == api["id"])
        assert (row["syncStatus"], row["syncError"]) == ("ok", None)


async def test_sync_reports_repo_unlinked_for_dangling_anchor_repo_ids() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        api = await _repo(client)
        version = await _version(client, "v", [(api["id"], "main")])
        fake.repos["api"].advance("main", sha("b"))
        dangling = {
            "repoId": "repo-gone",
            "repoName": "gone",
            "repoUrl": repo_url("gone"),
            "ref": "refs/heads/main",
            "sha": sha("a"),
        }
        _service(app)._store.update_version(  # noqa: SLF001  直接往 store 写：并发残留的悬空 repoId
            "t-1", PROJECT, version["id"], 0, "active", {"anchors_json": json.dumps([dangling])}
        )
        before = len(fake.requests)
        resp = await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert (resp.status_code, resp.json()["failed"]) == (200, 1)
        row = resp.json()["results"][0]
        assert (row["repoId"], row["repoName"], row["ref"], row["error"]["code"]) == (
            None,
            "gone",
            "refs/heads/main",
            "repo_unlinked",
        )
        assert len(fake.requests) == before  # 悬空锚点零出站


async def test_sync_budget_exhausted_is_reported_inline(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, _):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        version = await _version(client, "v", [(api["id"], "main"), (web["id"], "main")])
        for stub in fake.repos.values():
            stub.advance("main", sha("b"))  # 远端前移了，但预算用尽：本次不会去解析
        before = len(fake.requests)
        monkeypatch.setattr(remote, "SYNC_ALL_BUDGET_S", -1.0)
        resp = await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["failed"] == 2
        busy = f"{remote.MESSAGES['remote_busy']}（{remote.BUDGET_BUSY_NOTE}）"
        assert [(row["repoId"], row["error"]["code"], row["error"]["message"]) for row in body["results"]] == [
            (api["id"], "remote_busy", busy),
            (web["id"], "remote_busy", busy),
        ]
        assert all(row["moved"] is False for row in body["results"])
        assert [a["sha"] for a in body["item"]["anchors"]] == [sha("a"), sha("a")]
        assert len(fake.requests) == before  # 零出站


# ----------------------------------------------------------------------
# 状态与在途
# ----------------------------------------------------------------------
async def test_sync_rejects_missing_and_non_active_versions() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        api = await _repo(client)
        version = await _version(client, "v", [(api["id"], "main")])
        assert _err(await client.post(f"{VERSIONS}/ver-missing/sync")) == (404, "version_not_found")
        await _post(client, version["id"], "lock")
        assert _err(await _post(client, version["id"], "sync")) == (409, "version_state_conflict")


async def test_sync_in_flight_is_deduplicated_before_any_await() -> None:
    fake = GatedGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        api = await _repo(client, "api")
        version = await _version(client, "v", [(api["id"], "main")])
        gate = fake.gate("api")  # 此后对该仓库的出站停在闸口
        first = asyncio.create_task(client.post(f"{VERSIONS}/{version['id']}/sync"))
        await gate.parked()
        parked_calls = len(fake.calls("api"))
        second = await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert _err(second) == (409, "sync_in_progress")
        assert len(fake.calls("api")) == parked_calls, "并发的第二条没有再出站：占位先于任何 await"
        gate.release()
        assert (await first).status_code == 200
        assert (await client.post(f"{VERSIONS}/{version['id']}/sync")).status_code == 200  # 占位已注销


# ----------------------------------------------------------------------
# 冷却穿透口径、事件与 only_repo
# ----------------------------------------------------------------------
async def test_sync_cooldown_penetration_follows_the_source() -> None:
    clock = Clock()
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake, clock=clock) as (client, app):
        api = await _repo(client, "api")
        version = await _version(client, "v", [(api["id"], "main")])
        service = _service(app)
        fake.repos["api"].mode = "down"  # 连不上 → remote_unreachable → 组合冷却 60 秒
        failed = await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert failed.json()["results"][0]["error"]["code"] == "remote_unreachable"
        before = len(fake.requests)
        # webhook 身份不穿透：冷却中零出站
        webhook = await service.sync_version("t-1", PROJECT, version["id"], source="webhook")
        assert webhook["results"][0]["error"]["code"] == "remote_unreachable"
        assert "不再重试" in webhook["results"][0]["error"]["message"]
        assert len(fake.requests) == before
        # 手动同步穿透一次：真出站、仍失败、不延长冷却
        manual = await client.post(f"{VERSIONS}/{version['id']}/sync")
        row = manual.json()["results"][0]
        assert (row["error"]["code"], "未请求" in row["error"]["message"]) == ("remote_unreachable", False)
        assert len(fake.requests) == before + 1
        # 同一冷却期内的第二次手动不再穿透
        again = await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert "不再重试" in again.json()["results"][0]["error"]["message"]
        assert len(fake.requests) == before + 1
        clock.now += remote.COMBO_COOLDOWN_S + 1  # 冷却结束：恢复出站
        fake.repos["api"].mode = "ok"
        recovered = await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert (recovered.status_code, recovered.json()["failed"]) == (200, 0)
        assert len(fake.requests) == before + 3


async def test_sync_emits_repo_sync_events_with_version_fields() -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": sha("a"), "feature": sha("b")})
    fake.stub("web", branches={"main": sha("a")})
    fake.stub("tagged", branches={"main": sha("a")}, tags={"v1": (sha("e"), sha("a"))})  # v1 是附注标签
    async with setup(fake) as (client, app):
        api, web, tagged = await _repo(client, "api"), await _repo(client, "web"), await _repo(client, "tagged")
        version = await _version(
            client, "v-rel", [(api["id"], "feature"), (web["id"], "main"), (tagged["id"], "v1")]
        )
        payloads = _listen(app)
        fake.repos["api"].advance("feature", sha("c"))
        fake.repos["tagged"].tags["v1"] = (sha("f"), sha("b"))  # 附注标签换了个对象、剥离后的提交也前移
        fake.repos["web"].advance("main", sha("d"))
        resp = await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert (resp.status_code, resp.json()["failed"]) == (200, 0)
        assert [payload.pop("_type") for payload in payloads] == ["repo_sync"] * 3
        assert [set(payload) == EVENT_KEYS for payload in payloads] == [True] * 3
        assert [(payload["repoId"], payload["branch"], payload["source"]) for payload in payloads] == [
            (api["id"], "feature", "manual"),  # branch 是这个版本里该仓库锚点引用的短名
            (web["id"], "main", "manual"),
            (tagged["id"], "v1", "manual"),  # 标签锚点同样是短名
        ]
        assert all(payload["versionId"] == version["id"] and payload["versionName"] == "v-rel" for payload in payloads)
        assert all(payload["tenantId"] == "t-1" and payload["projectId"] == PROJECT for payload in payloads)
        assert [(payload["repoId"], payload["headSha"]) for payload in payloads] == [
            (api["id"], sha("c")),  # headSha 是这个版本里该锚点同步后的新提交（引用顶端）
            (web["id"], sha("d")),
            (tagged["id"], sha("b")),  # 附注标签取剥离后的提交：与写进锚点的 sha 同源
        ]
        assert [(row["repoId"], row["moved"]) for row in resp.json()["results"]] == [
            (api["id"], True),
            (web["id"], True),
            (tagged["id"], True),
        ]


async def test_sync_only_repo_limits_the_scope() -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": sha("a")})
    fake.stub("web", branches={"main": sha("a")})
    fake.stub("third")
    async with setup(fake) as (client, app):
        api, web = await _repo(client, "api"), await _repo(client, "web")
        version = await _version(client, "v", [(api["id"], "main"), (web["id"], "main")])
        service = _service(app)
        payloads = _listen(app)
        fake.repos["api"].advance("main", sha("b"))
        fake.repos["web"].advance("main", sha("c"))
        before = len(fake.requests)
        result = await service.sync_version("t-1", PROJECT, version["id"], only_repo=api["id"])
        assert [(row["repoId"], row["moved"], row["error"]) for row in result["results"]] == [(api["id"], True, None)]
        assert [a["sha"] for a in result["item"]["anchors"]] == [sha("b"), sha("a")]  # 只有 api 的锚点前移
        assert [payload["repoId"] for payload in payloads] == [api["id"]]
        assert len(fake.requests) == before + 2  # 只解析了 api（info/refs + upload-pack）
        # 不是这个版本锚点的仓库：不产生任何结果行
        third = await _repo(client, "third")
        empty = await service.sync_version("t-1", PROJECT, version["id"], only_repo=third["id"])
        assert (empty["results"], empty["failed"]) == ([], 0)


async def test_sync_stale_when_the_anchor_cas_is_exhausted() -> None:
    """锚点回写撞满 ``CAS_RETRIES``：409 ``version_stale``、锚点没被推进；并发改版本的那一方写入原样保留。"""
    fake = FakeGit()
    stub = fake.stub("api", branches={"main": sha("a"), "develop": sha("d")})
    async with setup(fake, store=VersionCasStore(), now=ticking_now()) as (client, app):
        api = await _repo(client)
        version = await _version(client, "v", [(api["id"], "main")])
        store: VersionCasStore = app.state.runtime.core.project_config._store  # type: ignore[assignment]
        stub.advance("main", sha("b"))
        resp = await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert _err(resp) == (409, "version_stale")
        assert store.hits == remote.CAS_RETRIES
        current = {item["name"]: item for item in (await client.get(VERSIONS)).json()["items"]}["v"]
        assert [a["sha"] for a in current["anchors"]] == [sha("a")]  # 锚点没被推进
        assert current["note"] == "touched"  # 干扰者（别的写入）的修改原样保留


class RepoWriteInterference(MemoryConfigStore):
    """仓库行回写之前，模拟另一个请求先改了仓库行（rev + 1）：每次都撞，制造「回写被丢弃」。"""

    def update_repo(
        self,
        tenant_id: str,
        project_id: str,
        repo_id: str,
        changes: dict[str, Any],
        *,
        expect_rev: int | None = None,
    ) -> dict[str, Any] | None:
        super().update_repo(tenant_id, project_id, repo_id, {"description": "touched"})
        return super().update_repo(tenant_id, project_id, repo_id, changes, expect_rev=expect_rev)


async def test_sync_reports_discarded_write_as_a_row_error() -> None:
    """回写被并发改写丢弃（含 CAS 重试用尽）：该行给行内 ``sync_result_discarded``、计入 ``failed``、锚点不动——
    不冒充「已是最新」（仓库行的同步字段也没写，干扰者的改动原样保留）。"""
    fake = FakeGit()
    stub = fake.stub("api")
    async with setup(fake, store=RepoWriteInterference()) as (client, _):
        api = await _repo(client)
        version = await _version(client, "v", [(api["id"], "main")])
        stub.advance("main", sha("b"))
        resp = await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert (body["failed"], len(body["results"])) == (1, 1)
        row = body["results"][0]
        assert (row["repoId"], row["error"]["code"], row["moved"]) == (api["id"], "sync_result_discarded", False)
        assert row["sha"] == row["previousSha"] == sha("a")  # 锚点不动
        assert [a["sha"] for a in body["item"]["anchors"]] == [sha("a")]
        repo_row = (await client.get(REPOS)).json()["items"][0]
        assert (repo_row["description"], repo_row["syncedAt"]) == ("touched", NOW)  # 仓库 item 不再有 headSha（去默认分支）


def _park_repo_write(monkeypatch: pytest.MonkeyPatch, service: Any) -> Any:
    """把服务的 ``_io`` 对 ``update_repo`` 的第一次调用装闸：同步的仓库行回写停住，直到放行
    （此刻版本与仓库都已读过）。并发的锁定 / 解除关联 / 删除版本不走这道闸，可以先行落库。"""
    return _gate_io(monkeypatch, service, "update_repo")


async def test_sync_reports_repo_unlinked_mid_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """同步中仓库被解除关联（进行中版本的锚点整个被摘掉）：结果行按开始时的锚点补出 ``repo_unlinked``、
    计入 ``failed``，请求仍 200、不抛 500。"""
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        api = await _repo(client, "api")
        version = await _version(client, "v", [(api["id"], "main")])
        gate = _park_repo_write(monkeypatch, _service(app))
        sync = asyncio.create_task(client.post(f"{VERSIONS}/{version['id']}/sync"))
        await gate.parked()
        assert (await client.delete(f"{REPOS}/{api['id']}")).status_code == 200  # 锚点被解除关联摘掉
        gate.release()
        resp = await sync
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert (body["failed"], len(body["results"])) == (1, 1)
        row = body["results"][0]
        assert (row["repoId"], row["repoName"], row["error"]["code"]) == (None, "api", "repo_unlinked")
        assert body["item"]["anchors"] == []  # 解除关联把进行中版本的锚点移除了


async def test_sync_reports_state_conflict_when_locked_mid_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """同步期间版本被锁定：推进的 CAS 撞上后重读、按真实原因报 409 ``version_state_conflict``。"""
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        api = await _repo(client, "api")
        version = await _version(client, "v", [(api["id"], "main")])
        gate = _park_repo_write(monkeypatch, _service(app))
        sync = asyncio.create_task(client.post(f"{VERSIONS}/{version['id']}/sync"))
        await gate.parked()
        assert (await _post(client, version["id"], "lock")).status_code == 200  # 固化在 sha("a")
        gate.release()
        resp = await sync
        assert _err(resp) == (409, "version_state_conflict")
        current = {item["name"]: item for item in (await client.get(VERSIONS)).json()["items"]}["v"]
        assert (current["status"], [a["sha"] for a in current["anchors"]]) == ("locked", [sha("a")])


async def test_sync_reports_not_found_when_deleted_mid_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """同步期间版本被删除：重读不到这一行 → 404 ``version_not_found``，不抛 500。"""
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        api = await _repo(client, "api")
        version = await _version(client, "v", [(api["id"], "main")])
        gate = _park_repo_write(monkeypatch, _service(app))
        sync = asyncio.create_task(client.post(f"{VERSIONS}/{version['id']}/sync"))
        await gate.parked()
        assert (await client.delete(f"{VERSIONS}/{version['id']}")).status_code == 200
        gate.release()
        assert _err(await sync) == (404, "version_not_found")
        assert (await client.get(VERSIONS)).json()["total"] == 0
