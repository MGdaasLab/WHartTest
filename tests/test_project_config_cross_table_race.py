"""跨表不变量在互斥区内按新索引复核（MR !64 合并守护修复；ONES WHTEST-503 / 504）。

「入口读索引 →（出站）→ 落库」的写路径之间，同一把锁的两端原本没有对上：

- 改地址 ↔ 版本落库：``update_repo`` 的锚点守卫按入口快照判定且不在互斥区里；版本落库只复核「仓库仍在」，不看地址。
  两种交错（改地址先落库 / 版本先落库）都会存下新地址上不存在的锚点。现在两侧都在互斥区内按新索引判定：
  后到的那一侧一定看得到先落库的结果（409 ``repo_in_use`` / 409 ``repo_address_changed``，一行不写）。
- 密钥 ↔ 仓库：改 origin / 删除密钥的引用判定、关联仓库时的 origin 校验都是「读快照 → 判定 → 落库」。出站前
  ``Outbound`` 会复核 origin，所以不会漏发令牌，但可能存下 origin 对不上的引用。判定与落库现在同在互斥区内；密钥的编辑
  更是「读行 → 合并 → 加密 → 写库」整段在互斥区内（``tests/test_project_secrets_edit_race.py``），所以关联它的仓库插不进
  「判定 → 写回」之间、只能等编辑落库后再按新 origin 复核（D）。
- 空仓库在 ``POST /repos/refs`` 被报成 ``remote_ref_missing``，与创建 / 同步的成功语义相反（WHTEST-504）。
- 仓库编辑落库前的两处复核（E）：换凭据的编辑停在出站解析里而地址被别人改了 → 落库前复核到此刻的地址
  与入口读到的不同（409 ``repo_address_changed``，与版本落库那一侧对称），不会存下旧地址上解析出来的同步字段；互斥区内的
  查重只看本次真正要写的列，没改的那一列即使此刻被别的仓库占用也不误报 409。

闸门沿用 ``tests/test_project_config_delete_race.py`` 的 ``GatedGit`` / ``IoGate`` 与 ``tests/test_project_config_write_race.py``
的 ``Harness``：请求停在出站解析里 / 入口读表途中（进互斥区之前）/ 存储调用「已交出去、尚未执行」，交错顺序钉死，不靠 sleep
猜时序。内存模式、不联网。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tests.test_project_config_contracts import (
    ORIGIN,
    create_project,
    make_app,
    new_client,
    repo_url,
    sha,
)
from tests.test_project_config_delete_race import (
    BASE,
    PLAIN,
    PROJECT,
    GatedGit,
    IoGate,
    _gate_io,
    _service,
    _settled,
)
from tests.test_project_config_write_race import Harness, _blocked

REPOS = f"{BASE}/repos"
SECRETS = f"{BASE}/secrets"
VERSIONS = f"{BASE}/versions"
OTHER_ORIGIN = "https://10.0.8.9"
ROTATED = "rotated-token-value"


def _err(resp: Any) -> tuple[int, str]:
    return resp.status_code, str(resp.json().get("code"))


def _anchor(repo_id: str, ref: str = "main") -> dict[str, str]:
    return {"repoId": repo_id, "ref": ref}


def _harness(monkeypatch: pytest.MonkeyPatch, app: Any) -> Harness:
    service = _service(app)
    return Harness(service, _blocked, lambda name: _gate_io(monkeypatch, service, name))


async def _secret(client: Any, name: str = "tok") -> dict[str, Any]:
    resp = await client.post(SECRETS, json={"name": name, "origin": ORIGIN, "secret": PLAIN})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _repo(client: Any, name: str = "api", **body: Any) -> dict[str, Any]:
    resp = await client.post(REPOS, json={"url": repo_url(name), **body})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _repo_by_id(client: Any, repo_id: str) -> dict[str, Any]:
    return next(item for item in (await client.get(REPOS)).json()["items"] if item["id"] == repo_id)


async def _version(client: Any, name: str, anchors: list[dict[str, str]]) -> dict[str, Any]:
    resp = await client.post(VERSIONS, json={"name": name, "anchors": anchors})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _refs_row(client: Any, repo_id: str) -> dict[str, Any]:
    return next(row for row in (await client.post(f"{REPOS}/refs")).json()["items"] if row["repoId"] == repo_id)


# ======================================================================
# A. 改地址 ↔ 版本落库：改地址先停在出站解析里，版本先落库
# ======================================================================


async def test_address_change_sees_a_version_landed_during_its_resolve() -> None:
    """改地址停在出站解析里，一个锚定在「旧地址有、新地址没有」的分支上的版本先落库：放行后 409，地址不变。"""
    fake = GatedGit()
    fake.stub("api", branches={"main": sha("a"), "feature": sha("b")})
    gate = fake.gate("api2")  # 只有 main
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        repo = await _repo(client)
        moving = asyncio.create_task(client.put(f"{REPOS}/{repo['id']}", json={"url": repo_url("api2")}))
        await gate.parked()

        landed = await _version(client, "v-new", [_anchor(repo["id"], "feature")])
        gate.release()

        moved = await _settled(moving)
        assert _err(moved) == (409, "repo_in_use"), moved.text
        assert moved.json()["data"] == {"anchoredBy": [{"versionId": landed["id"], "versionName": "v-new"}]}
        assert (await _repo_by_id(client, repo["id"]))["url"] == repo_url("api")
        assert [a["ref"] for a in (await client.get(VERSIONS)).json()["items"][0]["anchors"]] == [
            "refs/heads/feature"
        ]


# ======================================================================
# B. 版本落库 ↔ 改地址：版本停在解析锚点里，改地址先落库
# ======================================================================


@pytest.mark.parametrize("operation", ["create", "edit"])
async def test_version_landing_rejects_an_address_changed_during_its_resolve(operation: str) -> None:
    """新建 / 编辑版本停在解析锚点里（锚点按旧地址解析成功），改地址先落库：放行后 409 ``repo_address_changed``，
    新建一行不写、编辑不改锚点。"""
    fake = GatedGit()
    fake.stub("api")
    fake.stub("api2")  # 只有 main
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        repo = await _repo(client)
        editee = await _version(client, "v1", [_anchor(repo["id"], "main")]) if operation == "edit" else None
        gate = fake.gate("api")
        fake.repos["api"].branches["feature"] = sha("b")  # gate() 重建了默认 stub，补回 feature
        request = (
            client.post(VERSIONS, json={"name": "v-new", "anchors": [_anchor(repo["id"], "feature")]})
            if operation == "create"
            else client.put(
                f"{VERSIONS}/{editee['id']}", json={"note": "edited", "anchors": [_anchor(repo["id"], "feature")]}
            )
        )
        landing = asyncio.create_task(request)
        await gate.parked()

        moved = await client.put(f"{REPOS}/{repo['id']}", json={"url": repo_url("api2")})
        assert moved.status_code == 200, moved.text
        gate.release()

        landed = await _settled(landing)
        assert _err(landed) == (409, "repo_address_changed"), landed.text
        items = (await client.get(VERSIONS)).json()["items"]
        if operation == "create":
            assert items == []
        else:
            assert editee is not None
            assert [(item["id"], item["note"], [a["ref"] for a in item["anchors"]]) for item in items] == [
                (editee["id"], "", ["refs/heads/main"])
            ]


async def test_version_landing_tolerates_unrelated_repo_changes_during_its_resolve() -> None:
    """对照：解析锚点期间仓库只是改了名（地址没变）→ 正常落库，读时取仓库当前的名称。"""
    fake = GatedGit()
    fake.stub("api")
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        repo = await _repo(client)
        gate = fake.gate("api")
        landing = asyncio.create_task(
            client.post(VERSIONS, json={"name": "v-new", "anchors": [_anchor(repo["id"], "main")]})
        )
        await gate.parked()

        assert (await client.put(f"{REPOS}/{repo['id']}", json={"name": "renamed"})).status_code == 200
        gate.release()

        landed = await _settled(landing)
        assert (landed.status_code, landed.json()["anchors"]) == (
            201,
            [
                {
                    "repoId": repo["id"],
                    "repoName": "renamed",
                    "repoUrl": repo_url("api"),
                    "ref": "refs/heads/main",
                    "sha": sha("a"),
                    "hookEnabled": False,
                    "hookUrl": None,
                }
            ],
        ), landed.text


# ======================================================================
# C. 空仓库：创建 / 同步 / 实时引用三处语义一致
# ======================================================================


async def test_repo_refs_reports_an_empty_repo_as_ok_without_a_sha() -> None:
    """空仓库：创建是成功（保存即解析 ok，不再要求默认分支），``/repos/refs`` 同样 ``ok: true``、`sha` 为 null、建议为空；
    锚点指向空仓库里不存在的分支，在保存 / 实时解析 / 锁定三处仍是「找不到引用」。"""
    fake = GatedGit()
    fake.stub("empty", branches={}, default_branch=None)
    fake.stub("api")
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        empty = await _repo(client, "empty", defaultBranch="main")  # defaultBranch 传了被忽略
        assert empty["syncStatus"] == "ok"
        row = await _refs_row(client, empty["id"])
        assert (row["ok"], row["sha"], row["headSha"], row["error"], row["branches"], row["tags"]) == (
            True,
            None,
            None,
            None,
            [],
            [],
        )
        assert row["truncated"] is False
        # 锚点指向空仓库里不存在的分支：保存时找不到引用，整单不落库
        unresolved = await client.post(VERSIONS, json={"name": "v", "anchors": [_anchor(empty["id"], "main")]})
        assert _err(unresolved) == (400, "version_anchors_unresolved")
        assert unresolved.json()["data"]["unresolved"][0]["error"]["code"] == "remote_ref_missing"

        # 已锚定在非空仓库上的版本，仓库随后被清空：实时解析与锁定同样报找不到引用
        repo = await _repo(client, "api")
        version = await _version(client, "v1", [_anchor(repo["id"], "main")])
        fake.repos["api"].branches, fake.repos["api"].default_branch = {}, None
        live = (await client.post(f"{VERSIONS}/{version['id']}/anchors")).json()["items"][0]
        assert (live["ok"], live["error"]["code"]) == (False, "remote_ref_missing")
        locked = await client.post(f"{VERSIONS}/{version['id']}/lock")
        assert _err(locked) == (400, "version_lock_unresolved")
        assert locked.json()["data"]["unresolved"][0]["error"]["code"] == "remote_ref_missing"


async def test_repo_refs_row_has_no_default_branch_when_head_points_nowhere() -> None:
    """对照：通告非空而 HEAD 不指向分支（stub 的 HEAD 指向已删除的 main，HEAD 行不在通告里）→ 行照常 ``ok``，
    只是没有默认引用（``defaultBranch`` / ``ref`` / ``sha`` 都是 null）；行内错误在别处（refs / anchors / commits）。"""
    fake = GatedGit()
    fake.stub("api")
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        repo = await _repo(client)
        fake.repos["api"].branches = {"develop": sha("b")}  # main 被删了，仓库非空
        row = await _refs_row(client, repo["id"])
        assert (row["ok"], row["sha"], row["ref"], row["defaultBranch"], row["error"], row["branches"]) == (
            True,
            None,
            None,
            None,
            None,
            ["develop"],
        )


# ======================================================================
# D. 密钥 ↔ 仓库：引用判定与关联仓库的 origin 校验同在互斥区内
# ======================================================================


def _park_before_method(monkeypatch: pytest.MonkeyPatch, service: Any, name: str) -> IoGate:
    """把一个请求停在某个服务方法进正文之前。密钥的编辑是「读行 → 合并 → 加密 → 写库」整段在互斥区内，要停在互斥区之前
    只能停在这里（``park_store`` 停的都是互斥区内的存储调用）。"""
    gate = IoGate()
    original = getattr(service, name)

    async def method(*args: Any, **kwargs: Any) -> Any:
        await gate.hold()
        return await original(*args, **kwargs)

    monkeypatch.setattr(service, name, method)
    return gate


async def test_secret_origin_change_sees_a_repo_landed_before_it_enters_the_mutex(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """改密钥 origin 的请求停在进互斥区之前，引用它的仓库先落库：放行后编辑在互斥区内按此刻的仓库表判到引用 →
    409 ``secret_in_use``，origin 没变。"""
    fake = GatedGit()
    fake.stub("api")
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        secret = await _secret(client)
        gate = _park_before_method(monkeypatch, _service(app), "update_secret")
        rotating = asyncio.create_task(
            client.put(f"{SECRETS}/{secret['id']}", json={"origin": OTHER_ORIGIN, "secret": ROTATED})
        )
        await gate.parked()

        repo = await _repo(client, secretId=secret["id"])
        gate.release()

        rotated = await _settled(rotating)
        referenced = [{"repoId": repo["id"], "repoName": "api"}]
        assert _err(rotated) == (409, "secret_in_use"), rotated.text
        assert rotated.json()["data"] == {"referencedBy": referenced}
        listed = (await client.get(SECRETS)).json()["items"][0]
        assert (listed["origin"], listed["referencedBy"]) == (ORIGIN, referenced)
        assert (await _refs_row(client, repo["id"]))["ok"] is True  # 仓库照常可用：令牌仍只发往原 origin


async def test_secret_origin_change_holds_the_mutex_so_a_linking_repo_cannot_slip_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """改 origin 的编辑停在互斥区内（加密处：判定之后、写回之前），关联它的仓库要等——判定到写回之间插不进一个引用它的
    仓库。编辑先落库（origin 已换），随后的关联在互斥区内复核到 origin 变了 → 400 ``secret_origin_mismatch``、一行不写。"""
    fake = GatedGit()
    fake.stub("api")
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        secret = await _secret(client)
        harness = _harness(monkeypatch, app)
        gate = harness.park_store("encrypt")
        rotating = asyncio.create_task(
            client.put(f"{SECRETS}/{secret['id']}", json={"origin": OTHER_ORIGIN, "secret": ROTATED})
        )
        await gate.parked()

        linking = asyncio.create_task(client.post(REPOS, json={"url": repo_url("api"), "secretId": secret["id"]}))
        assert await harness.blocked(linking), "关联仓库越过了改 origin 的编辑落库了"
        gate.release()

        rotated = await _settled(rotating)
        linked = await _settled(linking)
        assert (rotated.status_code, _err(linked)) == (200, (400, "secret_origin_mismatch")), linked.text
        listed = (await client.get(SECRETS)).json()["items"][0]
        assert (listed["origin"], listed["referencedBy"]) == (OTHER_ORIGIN, [])
        assert (await client.get(REPOS)).json()["total"] == 0


@pytest.mark.parametrize("operation", ["create", "edit"])
async def test_repo_landing_rejects_a_secret_whose_origin_changed_during_its_resolve(operation: str) -> None:
    """镜像的一侧：关联 / 改凭据的仓库停在出站解析里，所绑定密钥的 origin 先被改掉：放行后 400 ``secret_origin_mismatch``，
    不存下 origin 对不上的引用。"""
    fake = GatedGit()
    fake.stub("api")
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        target = await _secret(client, "target")
        repo = None
        if operation == "edit":
            bound = await _secret(client, "bound")
            repo = await _repo(client, secretId=bound["id"])
        gate = fake.gate("api")
        request = (
            client.post(REPOS, json={"url": repo_url("api"), "secretId": target["id"]})
            if operation == "create"
            else client.put(f"{REPOS}/{repo['id']}", json={"secretId": target["id"]})
        )
        landing = asyncio.create_task(request)
        await gate.parked()

        moved = await client.put(f"{SECRETS}/{target['id']}", json={"origin": OTHER_ORIGIN, "secret": ROTATED})
        assert moved.status_code == 200, moved.text  # 此刻还没有仓库引用它
        gate.release()

        landed = await _settled(landing)
        assert _err(landed) == (400, "secret_origin_mismatch"), landed.text
        if operation == "create":
            assert (await client.get(REPOS)).json()["total"] == 0
        else:
            assert repo is not None
            assert (await _repo_by_id(client, repo["id"]))["credential"]["id"] != target["id"]


async def test_secret_delete_holds_the_mutex_so_a_landing_repo_cannot_reference_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """删除密钥的判定与删除同在互斥区内：停在写回之前时，关联它的仓库要等；删除先完成，随后的关联 404、一行不写。"""
    fake = GatedGit()
    fake.stub("api")
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        secret = await _secret(client)
        harness = _harness(monkeypatch, app)
        gate = harness.park_store("delete_secret")
        deleting = asyncio.create_task(client.delete(f"{SECRETS}/{secret['id']}"))
        await gate.parked()

        linking = asyncio.create_task(client.post(REPOS, json={"url": repo_url("api"), "secretId": secret["id"]}))
        assert await harness.blocked(linking), "关联仓库越过删除密钥落库了"
        gate.release()

        deleted = await _settled(deleting)
        linked = await _settled(linking)
        assert (deleted.status_code, _err(linked)) == (200, (404, "secret_not_found")), linked.text
        assert ((await client.get(REPOS)).json()["total"], (await client.get(SECRETS)).json()["total"]) == (0, 0)


# ======================================================================
# E. 仓库编辑落库前的两处复核（与版本落库对称）：地址没变、只查本次真正要写的列
# ======================================================================


async def test_repo_edit_landing_rejects_an_address_changed_during_its_resolve() -> None:
    """换凭据的编辑停在出站解析里（本次的同步字段是在入口那个地址上解析出来的），改地址先落库：
    放行后 409 ``repo_address_changed``、一行不写。"""
    fake = GatedGit()
    fake.stub("api", branches={"main": sha("a"), "develop": sha("b")})
    fake.stub("api2")  # 只有 main
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        repo = await _repo(client)
        body = {"secretId": (await _secret(client))["id"]}
        gate = fake.gate("api")
        editing = asyncio.create_task(client.put(f"{REPOS}/{repo['id']}", json=body))
        await gate.parked()

        moved = await client.put(f"{REPOS}/{repo['id']}", json={"url": repo_url("api2")})
        assert (moved.status_code, moved.json()["url"]) == (200, repo_url("api2")), moved.text
        gate.release()

        edited = await _settled(editing)
        assert _err(edited) == (409, "repo_address_changed"), edited.text
        row = await _repo_by_id(client, repo["id"])
        assert (row["url"], row["credential"]) == (repo_url("api2"), None), edited.text


async def test_repo_edit_landing_tolerates_unrelated_repo_changes_during_its_resolve() -> None:
    """对照：解析期间仓库只是改了名（地址没变）→ 编辑照常落库。"""
    fake = GatedGit()
    fake.stub("api")
    async with new_client(make_app(fake)) as client:
        await create_project(client, PROJECT)
        repo = await _repo(client)
        secret = await _secret(client)
        gate = fake.gate("api")
        editing = asyncio.create_task(client.put(f"{REPOS}/{repo['id']}", json={"secretId": secret["id"]}))
        await gate.parked()

        assert (await client.put(f"{REPOS}/{repo['id']}", json={"name": "renamed"})).status_code == 200
        gate.release()

        edited = await _settled(editing)
        row = await _repo_by_id(client, repo["id"])
        assert (edited.status_code, row["url"], row["name"], row["credential"]["id"]) == (
            200,
            repo_url("api"),
            "renamed",
            secret["id"],
        ), edited.text


async def _parked_edit_before_the_mutex(
    monkeypatch: pytest.MonkeyPatch, client: Any, app: Any, repo: dict[str, Any], body: dict[str, Any]
) -> tuple[asyncio.Task[Any], Any]:
    """把一次仓库编辑停在进互斥区之前：入口读表读到版本表时停住（密钥表、仓库表已是停之前的快照）。"""
    gate = _harness(monkeypatch, app).park_store("list_versions")
    task = asyncio.create_task(client.put(f"{REPOS}/{repo['id']}", json=body))
    await gate.parked()
    return task, gate


@pytest.mark.parametrize(
    ("editing", "landed", "newcomer"),
    [
        ({"name": "renamed"}, {"url": repo_url("api2")}, {"url": repo_url("api"), "name": "fresh"}),
        ({"description": "核心库"}, {"name": "renamed"}, {"url": repo_url("other"), "name": "api"}),
    ],
    ids=["url", "name"],
)
async def test_repo_edit_landing_ignores_a_duplication_of_a_column_it_does_not_write(
    monkeypatch: pytest.MonkeyPatch,
    editing: dict[str, Any],
    landed: dict[str, Any],
    newcomer: dict[str, Any],
) -> None:
    """只改名称 / 描述的编辑停在进互斥区之前：期间仓库的另一列被改掉，它原来的地址 / 名称被别的仓库占用。放行后照常落库——
    这次写入不碰那一列，互斥区内的查重只看本次真正要写的列。"""
    fake = GatedGit()
    for name in ("api", "api2", "other"):
        fake.stub(name)
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        repo = await _repo(client)
        editing_task, gate = await _parked_edit_before_the_mutex(monkeypatch, client, app, repo, editing)

        assert (await client.put(f"{REPOS}/{repo['id']}", json=landed)).status_code == 200
        assert (await client.post(REPOS, json=newcomer)).status_code == 201
        gate.release()

        edited = await _settled(editing_task)
        assert edited.status_code == 200, edited.text
        row = await _repo_by_id(client, repo["id"])
        # url：先落库的是改地址，名称由这次编辑改；name：先落库的是改名，这次编辑只改描述
        assert (row["url"], row["name"], row["description"]) == (
            landed.get("url", repo_url("api")),
            "renamed",
            editing.get("description", ""),
        ), edited.text
        assert sorted(item["name"] for item in (await client.get(REPOS)).json()["items"]) == sorted(
            ["renamed", newcomer["name"]]
        )


@pytest.mark.parametrize(
    ("editing", "newcomer", "code"),
    [
        ({"url": repo_url("api3")}, {"url": repo_url("api3"), "name": "taker"}, "repo_url_conflict"),
        ({"name": "taken"}, {"url": repo_url("other"), "name": "taken"}, "repo_name_conflict"),
    ],
    ids=["url", "name"],
)
async def test_repo_edit_landing_still_rejects_a_duplication_of_a_column_it_writes(
    monkeypatch: pytest.MonkeyPatch, editing: dict[str, Any], newcomer: dict[str, Any], code: str
) -> None:
    """对照：改地址 / 改名的编辑停在进互斥区之前，它要写的那一列随后被别的仓库占用：入口那次查重看的是停之前的仓库表，
    互斥区内按此刻的表查到 → 409，一行不写。"""
    fake = GatedGit()
    for name in ("api", "api3", "other"):
        fake.stub(name)
    app = make_app(fake)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        repo = await _repo(client)
        editing_task, gate = await _parked_edit_before_the_mutex(monkeypatch, client, app, repo, editing)

        assert (await client.post(REPOS, json=newcomer)).status_code == 201
        gate.release()

        edited = await _settled(editing_task)
        assert _err(edited) == (409, code), edited.text
        row = await _repo_by_id(client, repo["id"])
        assert (row["url"], row["name"]) == (repo_url("api"), "api"), edited.text
