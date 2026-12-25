"""代码仓库（``/repos``）：保存即解析、凭据 origin 绑定、同步与 CAS、熔断、解除关联、``/repos/refs``
（design-v2 §2.2、§2.4、§6.5、§7.2、§9.1）。默认分支已下线（2026-12-07）：入参 ``defaultBranch`` 被忽略，
item 不再有 ``defaultBranch`` / ``headSha``，``/repos/refs`` 行取远端 HEAD 的实时值。

全部不联网：出站一律走注入的 ``httpx.MockTransport`` 假 Git 服务端（或假的 resolver），主机用私网 IP 字面量。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from wharttest_contracts import ServiceError
from wharttest_services.git_refs import (
    Advertisement,
    Commit,
    GitRemoteError,
    OutboundPolicy,
    RangeChanges,
)
from wharttest_services.project_config import remote
from wharttest_services.project_config.secretbox import MasterKey, SecretBox, kid_of_key
from wharttest_services.project_config.service import CoreProjectConfigService
from wharttest_services.project_config.service_repos import MAX_REPOS, MAX_SUGGESTIONS
from wharttest_services.project_config.store import (
    MemoryConfigStore,
    StoreUnavailable,
    UniqueConflict,
)

from tests.test_project_config_contracts import (
    ADMIN_EMAIL,
    ADMIN_PWD,
    ORIGIN,
    PWD,
    Clock,
    FakeGit,
    TrackingResolver,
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

PROJECT = "rp"
BASE = f"/api/v1/projects/{PROJECT}"
REPOS = f"{BASE}/repos"
SECRETS = f"{BASE}/secrets"
VERSIONS = f"{BASE}/versions"
NOW = "2026-11-26T10:00:00+00:00"
REPO_KEYS = {
    "id",
    "url",
    "name",
    "description",
    "credential",
    "syncStatus",
    "syncError",
    "syncedAt",
    "anchoredBy",
    "createdBy",
    "createdByName",
    "createdAt",
    "updatedBy",
    "updatedByName",
    "updatedAt",
}


def _err(resp: httpx.Response) -> tuple[int, str]:
    return resp.status_code, str(resp.json().get("code"))


class InterferingStore(MemoryConfigStore):
    """同步回写之前，模拟另一个请求先改了仓库行（``rev + 1``），制造 CAS 冲突。"""

    def __init__(self, interference: dict[str, Any], *, always: bool = False) -> None:
        super().__init__()
        self.interference = interference
        self.always = always
        self.hits = 0

    def update_repo(
        self,
        tenant_id: str,
        project_id: str,
        repo_id: str,
        changes: dict[str, Any],
        *,
        expect_rev: int | None = None,
    ) -> dict[str, Any] | None:
        if expect_rev is not None and (self.always or self.hits == 0):
            self.hits += 1
            super().update_repo(tenant_id, project_id, repo_id, self.interference)
        return super().update_repo(tenant_id, project_id, repo_id, changes, expect_rev=expect_rev)


class WindowedStore(MemoryConfigStore):
    """解除关联写回之前先跑一个钩子：把别的请求的改写精确放进「读完版本快照、尚未写回」的窗口，不靠时序。"""

    def __init__(self) -> None:
        super().__init__()
        self.before_unlink: Callable[[], None] | None = None

    def unlink_repo(
        self, tenant_id: str, project_id: str, repo_id: str, version_updates: list[dict[str, Any]]
    ) -> list[str]:
        hook, self.before_unlink = self.before_unlink, None
        if hook is not None:
            hook()
        return super().unlink_repo(tenant_id, project_id, repo_id, version_updates)


@asynccontextmanager
async def setup(fake: FakeGit, **overrides: Any) -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    app = make_app(fake, **overrides)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        yield client, app


async def _create(client: httpx.AsyncClient, remote_name: str = "api", **body: Any) -> httpx.Response:
    """``remote_name`` 既是假服务端上的仓名也是地址末段；``body`` 里的 url / name 等会覆盖默认值。"""
    return await client.post(REPOS, json={"url": repo_url(remote_name), **body})


async def _created(client: httpx.AsyncClient, remote_name: str = "api", **body: Any) -> dict[str, Any]:
    resp = await _create(client, remote_name, **body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _secret(client: httpx.AsyncClient, name: str = "tok", origin: str = ORIGIN) -> dict[str, Any]:
    resp = await client.post(SECRETS, json={"name": name, "origin": origin, "secret": "plain-token-value"})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _version(client: httpx.AsyncClient, name: str, anchors: list[tuple[str, str]]) -> dict[str, Any]:
    resp = await client.post(
        VERSIONS, json={"name": name, "anchors": [{"repoId": repo, "ref": ref} for repo, ref in anchors]}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _repos(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    payload = (await client.get(REPOS)).json()
    assert payload["total"] == len(payload["items"])
    return payload["items"]


async def _versions(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in (await client.get(VERSIONS)).json()["items"]}


def _outbound(fake: FakeGit) -> int:
    return len(fake.requests)


def _commit(index: int, parent: str | None) -> Commit:
    """提交链上的一条（index 1 是最旧、编号越大越新）：``sha(str(index))``，作者时间随 index 递增。"""
    when = 1_700_000_000 + index
    return Commit(
        sha(str(index)), (parent,) if parent else (), "Ada", "ada@example.com", when, 0,
        "Ada", "ada@example.com", when, 0, f"subject {index}",
    )


class FakeCommitLister:
    """假的 ``_commit_lister``（``remote.CommitLister``）：固定回一条新到旧的提交链，或抛 ``failure``；记下每次调用。"""

    def __init__(self, count: int = 7, failure: Exception | None = None) -> None:
        self.failure = failure
        self.calls: list[dict[str, Any]] = []
        newest_first = []
        parent: str | None = None
        for index in range(count, 0, -1):  # index = count 是根提交（最旧），index = 1 的 sha 最新
            newest_first.append(_commit(index, parent))
            parent = sha(str(index))
        self.changes = RangeChanges(tuple(newest_first), (), False)

    def __call__(self, url: str, **kwargs: Any) -> RangeChanges:
        self.calls.append({"url": url, **kwargs})
        if self.failure is not None:
            raise self.failure
        return self.changes


def _lister(app: Any, lister: FakeCommitLister) -> None:
    """把假的取最近提交注入 app 的出站层（真实注入点 ``Outbound._commit_lister``）。"""
    app.state.runtime.core.project_config._outbound._commit_lister = lister


class PinnedCommitLister:
    """假的 ``_commit_lister``：无论 ``want`` 是什么都回「want 这一条提交」（``depth=1`` 的回包）——
    锁定前的库存提交确认（WHTEST-1081）只要求远端还有这个提交。"""

    def __call__(self, url: str, *, want: str, depth: int, **kwargs: Any) -> RangeChanges:
        commit = Commit(
            want, (), "Ada", "ada@example.com", 1_700_000_000, 0, "Ada", "ada@example.com", 1_700_000_000, 0, "pinned"
        )
        return RangeChanges((commit,), (), False)


class DeepCommitLister:
    """深历史的假 lister（``remote.CommitLister``）：``count`` 条提交（sha 按序号补零到 40 位十六进制）、
    新到旧，``truncated`` 可置真（更早的历史没取完）；记下每次调用。``FakeCommitLister`` 的 sha 编码只够 15 条，
    翻到协议上限的用例要上千条。"""

    def __init__(self, count: int, *, truncated: bool = True) -> None:
        self.calls: list[dict[str, Any]] = []
        newest_first = []
        parent: str | None = None
        for index in range(count, 0, -1):  # index = count 是根提交（最旧），index = 1 的 sha 最新
            current = format(index, "040x")
            newest_first.append(
                Commit(
                    current, (parent,) if parent else (), "Ada", "ada@example.com", 1_700_000_000 + index, 0,
                    "Ada", "ada@example.com", 1_700_000_000 + index, 0, f"subject {index}",
                )
            )
            parent = current
        self.changes = RangeChanges(tuple(newest_first), (), truncated)

    def __call__(self, url: str, **kwargs: Any) -> RangeChanges:
        self.calls.append({"url": url, **kwargs})
        return self.changes


# ----------------------------------------------------------------------
# 保存即解析
# ----------------------------------------------------------------------
async def test_create_repo_resolves_on_save() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        item = await _created(client, "api", description="核心库")
        assert set(item) == REPO_KEYS and item["id"].startswith("repo-")
        assert (item["url"], item["name"], item["description"]) == (repo_url("api"), "api", "核心库")
        assert (item["syncStatus"], item["syncError"], item["syncedAt"]) == ("ok", None, NOW)
        assert item["credential"] is None and item["anchoredBy"] == []
        assert item["createdBy"] == item["updatedBy"] == "u-admin"
        assert [request.method for request in fake.calls("api")] == ["GET", "POST"]
        listed = await _repos(client)
        assert [repo["id"] for repo in listed] == [item["id"]]


@pytest.mark.parametrize(
    ("mode", "code", "data"),
    [
        ("auth", "remote_auth_required", {}),
        ("forbid", "remote_forbidden", {}),
        ("missing", "remote_not_found", {}),
        ("rate", "remote_rate_limited", {"retryAfter": 7}),
        ("server", "remote_server_error", {"status": 500}),
        ("client", "remote_client_error", {"status": 418}),
        ("dumb", "remote_protocol_error", {}),
        ("redirect", "remote_redirect_rejected", {"location": "https://10.0.8.8/team/moved.git"}),
        ("down", "remote_unreachable", {}),  # 连不上：同样整单失败、不落库
    ],
)
async def test_failed_resolution_never_persists_the_repo(mode: str, code: str, data: dict[str, Any]) -> None:
    fake = FakeGit()
    fake.stub("api", mode=mode)
    async with setup(fake) as (client, _):
        resp = await _create(client)
        assert (resp.status_code, resp.json()["code"]) == (502, code)
        assert {key: resp.json()["data"][key] for key in data} == data
        assert await _repos(client) == []


@pytest.mark.parametrize(
    ("url", "code", "reason"),
    [
        ("ssh://git@10.0.8.7/team/api", "repo_unsupported_url", None),
        ("git@10.0.8.7:team/api.git", "repo_unsupported_url", None),
        ("git://10.0.8.7/team/api", "repo_unsupported_url", None),
        ("/srv/git/api", "repo_unsupported_url", None),
        ("http://10.0.8.7", "repo_url_invalid", "empty_path"),
        ("https://u:p@10.0.8.7/team/api", "repo_url_invalid", "userinfo"),
        ("https://10.0.8.7/team/api?x=1", "repo_url_invalid", "query"),
        ("https://10.0.8.7/team/api#frag", "repo_url_invalid", "fragment"),
        ("https://10.0.8.7//api", "repo_url_invalid", "double_slash"),
        ("https://10.0.8.7/team/../api", "repo_url_invalid", "dot_segment"),
        ("https://10.0.8.7/team/a%20b", "repo_url_invalid", "percent"),
        ("https://10.0.8.7/team/te\\am", "repo_url_invalid", "backslash"),
        ("https://10.0.8.7/team/仓库", "repo_url_invalid", "non_ascii"),
        ("https://10.0.8.7:70000/team/api", "repo_url_invalid", "bad_port"),
        ("https://10.0.8.7/team/api ", "repo_url_invalid", "control_chars"),
        ("https://10.0.8.7/" + "a" * 2048, "repo_url_invalid", "too_long"),
        (12345, "invalid_url", None),
        (None, "invalid_url", None),
    ],
)
async def test_invalid_urls_are_rejected_before_any_outbound(url: Any, code: str, reason: str | None) -> None:
    fake = FakeGit()
    async with setup(fake) as (client, _):
        resp = await client.post(REPOS, json={"url": url})
        assert _err(resp) == (400, code)
        expected = {"field": "url", "reason": reason} if reason else {"field": "url"}
        assert resp.json()["data"] == expected
        assert fake.requests == [] and await _repos(client) == []


async def test_non_object_bodies_are_rejected_without_echoing_them() -> None:
    async with setup(FakeGit()) as (client, _):
        for body in (["https://10.0.8.7/team/api"], "https://10.0.8.7/team/api", 42):
            resp = await client.post(REPOS, json=body)
            assert _err(resp) == (400, "invalid_body")
            assert "team/api" not in resp.text
        literal_null = await client.post(REPOS, content=b"null", headers={"content-type": "application/json"})
        assert _err(literal_null) == (400, "invalid_body")
        missing = await client.post(REPOS)  # 请求体整体缺失：沿用既有的参数校验错误（422），不回显任何内容
        assert missing.status_code == 422 and missing.json()["detail"][0]["type"] == "missing"
        # 子资源 404 先于请求体形状：非对象请求体打在不存在的仓库上也是 404
        assert _err(await client.put(f"{REPOS}/repo-missing", json=["x"])) == (404, "repo_not_found")


async def test_url_is_normalized_and_deduplicated() -> None:
    fake = FakeGit()
    fake.stub("API")
    fake.stub("plain")
    fake.stub("API.GIT")
    async with setup(fake) as (client, _):
        item = await _created(client, "API", url="HTTPS://10.0.8.7:443/team/API.git/")
        assert (item["url"], item["name"]) == ("https://10.0.8.7/team/API", "API")
        dup = await client.post(REPOS, json={"url": "https://10.0.8.7/team/API.git"})
        assert _err(dup) == (409, "repo_url_conflict")
        # 只剥小写 .git：.GIT 是路径的一部分
        upper = await _created(client, "API.GIT", name="api-upper", url="https://10.0.8.7/team/API.GIT")
        assert (upper["url"], upper["name"]) == ("https://10.0.8.7/team/API.GIT", "api-upper")
        # http 与 https 同路径是两个仓库（名字另做项目内唯一，所以要显式改名）
        insecure = await _created(client, "plain", name="api-http", url="http://10.0.8.7/team/API")
        assert insecure["url"] == "http://10.0.8.7/team/API"
        assert len(await _repos(client)) == 3


async def test_repo_name_is_editable_and_unique_per_project() -> None:
    fake = FakeGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, _):
        repo = await _created(client, "api", name="核心库")
        assert repo["name"] == "核心库"
        assert _err(await _create(client, "api")) == (409, "repo_url_conflict")
        assert _err(await _create(client, "web", name="核心库")) == (409, "repo_name_conflict")
        assert _err(await _create(client, "web", name="")) == (400, "invalid_name")
        assert _err(await _create(client, "web", name="n" * 65)) == (400, "invalid_name")
        bad = await client.post(REPOS, json={"url": "https://10.0.8.7/.git"})
        assert _err(bad) == (400, "repo_url_invalid") and bad.json()["data"]["reason"] == "empty_name"
        assert len(await _repos(client)) == 1
        path = f"{REPOS}/{repo['id']}"
        renamed = await client.put(path, json={"name": "api-core"})
        assert renamed.status_code == 200 and renamed.json()["name"] == "api-core"
        # 改地址不自动改名
        fake.stub("api2")
        moved = await client.put(path, json={"url": repo_url("api2")})
        assert (moved.status_code, moved.json()["name"], moved.json()["url"]) == (200, "api-core", repo_url("api2"))


async def test_derived_repo_name_follows_the_same_length_rule() -> None:
    """请求缺省 ``name`` 时取地址末段（§2.2）：推导值同样受「1–64 码点」约束，超长 → 400 ``invalid_name``
    （请显式给一个更短的名称），字段校验先于出站。"""
    fake = FakeGit()
    fake.stub("a" * 64)
    fake.stub("b" * 65)
    async with setup(fake) as (client, _):
        assert (await _created(client, "a" * 64))["name"] == "a" * 64
        too_long = await _create(client, "b" * 65)
        assert (_err(too_long), too_long.json()["data"]) == ((400, "invalid_name"), {"field": "name"})
        assert fake.calls("b" * 65) == [] and len(await _repos(client)) == 1
        named = await _created(client, "b" * 65, name="short")
        assert (named["name"], named["url"]) == ("short", repo_url("b" * 65))


@pytest.mark.parametrize("location", ["javascript:alert(1)", "https://xn--vil-qqaa.example/p?a=1"])
async def test_redirect_to_an_unparseable_location_never_cools_the_combination_down(location: str) -> None:
    """3xx 的 Location 畸形到 httpx 解析不了（非 http(s) scheme / 非法 punycode）：仍归 ``remote_redirect_rejected``
    （只给掩码）。按不可达归类的话，同 (origin, 密钥) 组合会被冷却 60 秒，健康路径上的创建也跟着被拦。"""
    fake = FakeGit()
    fake.stub("bad", mode="redirect", location=location)
    fake.stub("good")
    async with setup(fake) as (client, _):
        secret = await _secret(client)
        rejected = await _create(client, "bad", secretId=secret["id"])
        assert (_err(rejected), rejected.json()["data"]) == (
            (502, "remote_redirect_rejected"),
            {"location": "***"},
        )
        assert location not in rejected.text
        before = _outbound(fake)
        created = await _create(client, "good", secretId=secret["id"])  # 同组合、健康路径：照常出站
        assert (created.status_code, _outbound(fake)) == (201, before + 2)


async def test_only_url_or_secret_changes_resolve_again() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        repo = await _created(client)
        path = f"{REPOS}/{repo['id']}"
        base = _outbound(fake)
        assert (await client.put(path, json={"description": "d", "name": "renamed"})).status_code == 200
        assert _outbound(fake) == base
        assert (await client.put(path, json={"url": repo_url("api") + ".git"})).status_code == 200  # 规范化后相同
        assert _outbound(fake) == base
        # defaultBranch 已随默认分支一起下线：传了被忽略，既不校验也不触发重新解析
        ignored = await client.put(path, json={"defaultBranch": "develop"})
        assert ignored.status_code == 200 and _outbound(fake) == base
        secret = await _secret(client)
        with_secret = await client.put(path, json={"secretId": secret["id"]})
        assert with_secret.json()["credential"] == {"id": secret["id"], "name": "tok", "username": ""}
        assert _outbound(fake) == base + 2
        cleared = await client.put(path, json={"secretId": None})
        assert cleared.json()["credential"] is None and _outbound(fake) == base + 4


async def test_default_branch_input_is_ignored() -> None:
    """默认分支已下线：请求里的 ``defaultBranch``（含垃圾值 / 非字符串）一律忽略、零校验零出站；
    空仓库与 detached HEAD 也照常创建（保存即解析成功，不再有 ``invalid_default_branch``）。"""
    fake = FakeGit()
    fake.stub("api", default_branch="develop", branches={"main": sha("a"), "develop": sha("b")})
    fake.stub("empty", branches={}, default_branch=None)
    fake.stub("detached", branches={"main": sha("a")}, default_branch=None, detached=True)
    async with setup(fake) as (client, _):
        item = await _created(client, "api", defaultBranch="refs/tags/v1")
        assert item["syncStatus"] == "ok"
        empty = await _created(client, "empty", defaultBranch=123)
        assert (empty["syncStatus"], empty["syncError"]) == ("ok", None)
        detached = await _created(client, "detached")
        assert detached["syncStatus"] == "ok"


# ----------------------------------------------------------------------
# 凭据与作用域
# ----------------------------------------------------------------------
async def test_credential_must_share_the_repo_origin() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        secret = await _secret(client)  # https://10.0.8.7
        insecure = await _create(client, "api", url=repo_url("api", scheme="http"), secretId=secret["id"])
        assert _err(insecure) == (400, "secret_origin_mismatch")
        other_host = await _create(client, "api", url=repo_url("api", host="10.0.8.9"), secretId=secret["id"])
        assert _err(other_host) == (400, "secret_origin_mismatch")
        assert fake.requests == []
        repo = await _created(client, "api", secretId=secret["id"])
        assert repo["credential"] == {"id": secret["id"], "name": "tok", "username": ""}
        # https → http 改地址且 secretId 缺省：沿用原密钥 → 命中不一致，不静默摘除
        before = _outbound(fake)
        resp = await client.put(f"{REPOS}/{repo['id']}", json={"url": repo_url("api", scheme="http")})
        assert _err(resp) == (400, "secret_origin_mismatch") and _outbound(fake) == before
        assert (await _repos(client))[0]["url"] == repo_url("api")


async def test_repo_scope_is_tenant_project_and_id() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        await create_project(client, "rp-other")
        mine = await _created(client)
        for method in ("put", "delete"):
            url = f"/api/v1/projects/rp-other/repos/{mine['id']}"
            resp = await getattr(client, method)(url, **({"json": {"name": "x"}} if method == "put" else {}))
            assert _err(resp) == (404, "repo_not_found"), method
        assert len(fake.calls("api")) == 2  # 只有创建时的那一次解析
        assert [repo["id"] for repo in await _repos(client)] == [mine["id"]]


# ----------------------------------------------------------------------
# 改地址与锚点快照
# ----------------------------------------------------------------------
async def test_address_change_is_blocked_while_active_anchors_would_break() -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": sha("a"), "feature": sha("b")})
    fake.stub("api2")  # 只有 main
    async with setup(fake) as (client, app):
        repo = await _created(client)
        active = await _version(client, "v-active", [(repo["id"], "feature")])
        path = f"{REPOS}/{repo['id']}"
        resp = await client.put(path, json={"url": repo_url("api2")})
        assert _err(resp) == (409, "repo_in_use")
        assert resp.json()["data"] == {"anchoredBy": [{"versionId": active["id"], "versionName": "v-active"}]}
        assert len(fake.calls("api2")) == 2  # 只有那一次解析，没有额外出站
        assert (await _repos(client))[0]["url"] == repo_url("api")

        fake.repos["api2"].branches["feature"] = sha("c")
        moved = await client.put(path, json={"url": repo_url("api2")})
        assert (moved.status_code, moved.json()["url"]) == (200, repo_url("api2"))
        # 进行中版本读时用新地址；anchoredBy 含全部状态
        assert (await _versions(client))["v-active"]["anchors"][0]["repoUrl"] == repo_url("api2")
        assert (await _repos(client))[0]["anchoredBy"] == [
            {"versionId": active["id"], "versionName": "v-active", "status": "active"}
        ]
        # 离开进行中后冻结：仓库改名不影响已锁定版本；PUT 的响应与列表同一行一致（anchoredBy 含已锁定的版本）
        app.state.runtime.core.project_config._outbound._commit_lister = PinnedCommitLister()  # 锁定前的库存提交确认（WHTEST-1081）
        assert (await client.post(f"{VERSIONS}/{active['id']}/lock")).status_code == 200
        renamed = await client.put(path, json={"name": "renamed"})
        assert (renamed.status_code, renamed.json()["anchoredBy"]) == (
            200,
            [{"versionId": active["id"], "versionName": "v-active", "status": "locked"}],
        )
        locked = (await _versions(client))["v-active"]
        assert (locked["status"], locked["anchors"][0]["repoName"]) == ("locked", "api")
        assert (await _repos(client))[0]["anchoredBy"] == renamed.json()["anchoredBy"]


async def test_put_response_lists_anchoring_versions_whatever_changed() -> None:
    """PUT 的响应 item 与列表里的同一行一致：``anchoredBy`` 含全部状态的版本（§4）。只改名 / 描述 / 传了已忽略的
    ``defaultBranch``（不出站）、换凭据（出站但地址不变）、改地址（锚点守卫）三类编辑都一样——它取自落库那一刻的版本表。"""
    fake = FakeGit()
    fake.stub("api", branches={"main": sha("a"), "develop": sha("d")})
    fake.stub("moved", branches={"main": sha("a"), "develop": sha("d")})
    async with setup(fake, now=ticking_now()) as (client, _):
        repo = await _created(client)
        active = await _version(client, "v-active", [(repo["id"], "main")])
        frozen = await _version(client, "v-frozen", [(repo["id"], "main")])
        assert (await client.post(f"{VERSIONS}/{frozen['id']}/lock")).status_code == 200
        secret = await _secret(client)
        anchored = [  # 版本顺序：最新在前
            {"versionId": frozen["id"], "versionName": "v-frozen", "status": "locked"},
            {"versionId": active["id"], "versionName": "v-active", "status": "active"},
        ]
        path = f"{REPOS}/{repo['id']}"
        for body in (
            {"name": "renamed"},
            {"description": "核心库"},
            {"secretId": secret["id"]},
            {"defaultBranch": "develop"},
            {"url": repo_url("moved")},
        ):
            resp = await client.put(path, json=body)
            assert resp.status_code == 200, (body, resp.text)
            assert resp.json()["anchoredBy"] == anchored, body
            assert resp.json()["anchoredBy"] == (await _repos(client))[0]["anchoredBy"], body


@pytest.mark.parametrize("other", [repo_url("b"), "https://10.0.8.7:443/team/b", repo_url("b") + "/"])
async def test_put_to_another_repos_url_conflicts(other: str) -> None:
    """§9.1：PUT 把地址改成与另一仓库相同（含规范化后相同的写法）→ 409 ``repo_url_conflict``；两行都不变、不出站。
    写成自己地址的别种写法（.git / 尾斜杠）不冲突。"""
    fake = FakeGit()
    fake.stub("a")
    fake.stub("b")
    async with setup(fake, now=ticking_now()) as (client, _):
        a, b = await _created(client, "a"), await _created(client, "b")
        before = _outbound(fake)
        assert _err(await client.put(f"{REPOS}/{a['id']}", json={"url": other})) == (409, "repo_url_conflict")
        assert _outbound(fake) == before
        assert [(repo["id"], repo["url"]) for repo in await _repos(client)] == [
            (a["id"], repo_url("a")),
            (b["id"], repo_url("b")),
        ]
        same = await client.put(f"{REPOS}/{a['id']}", json={"url": repo_url("a") + ".git/"})
        assert (same.status_code, same.json()["url"], _outbound(fake)) == (200, repo_url("a"), before)


# ----------------------------------------------------------------------
# 同步回写（仓库行与锚点）：入口在版本级 ``sync_version``（手动路由与 Webhook 都走它）
# ----------------------------------------------------------------------
def _service(app: Any) -> CoreProjectConfigService:
    return app.state.runtime.core.project_config


async def _service_error(coro: Any) -> ServiceError:
    """调服务方法并接住它的 ``ServiceError``（手动路由删除后按服务的错误契约断言）。"""
    with pytest.raises(ServiceError) as excinfo:
        await coro
    return excinfo.value


async def test_sync_reports_success_and_failure_on_the_row() -> None:
    fake = FakeGit()
    stub = fake.stub("api")
    async with setup(fake) as (client, app):
        repo = await _created(client)
        version = await _version(client, "v1", [(repo["id"], "main")])
        service = _service(app)
        stub.advance("main", sha("b"))
        assert (await service.sync_version("t-1", PROJECT, version["id"]))["failed"] == 0
        row = (await _repos(client))[0]
        assert (row["syncedAt"], row["syncStatus"], row["syncError"]) == (NOW, "ok", None)

        stub.mode = "auth"  # 解析失败不算请求失败
        failed = await service.sync_version("t-1", PROJECT, version["id"])
        assert failed["results"][0]["error"]["code"] == "remote_auth_required"
        row = (await _repos(client))[0]
        assert (row["syncStatus"], row["syncError"]) == (
            "failed",
            {"code": "remote_auth_required", "message": "仓库需要认证，请选择密钥"},  # 没带凭据的 401
        )
        assert row["syncedAt"] == NOW  # 失败不写 synced_at

        stub.mode, stub.branches, stub.default_branch = "ok", {"develop": sha("c")}, "develop"  # main 没了
        gone = await service.sync_version("t-1", PROJECT, version["id"])
        assert gone["results"][0]["error"]["code"] == "remote_ref_missing"  # 行内错误：锚点不动
        row = (await _repos(client))[0]
        assert row["syncStatus"] == "ok"  # 解析成功行就是 ok：仓库行照常回写成功
        missing = await _service_error(service.sync_version("t-1", PROJECT, "ver-missing"))
        assert (missing.code, missing.http_status) == ("version_not_found", 404)


async def test_sync_advances_active_anchors_only() -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": sha("a")})
    fake.stub("feat", branches={"main": sha("a"), "feature": sha("b")})
    async with setup(fake) as (client, app):
        service = _service(app)
        api, feat = await _created(client, "api"), await _created(client, "feat")
        anchors = [(api["id"], "main"), (feat["id"], "feature")]
        active = await _version(client, "v-active", anchors)
        locked = await _version(client, "v-locked", anchors)
        assert (await client.post(f"{VERSIONS}/{locked['id']}/lock")).status_code == 200

        fake.repos["api"].advance("main", sha("c"))
        del fake.repos["feat"].branches["feature"]  # 引用已不存在：保持原值
        assert (await service.sync_version("t-1", PROJECT, active["id"]))["failed"] == 1

        versions = await _versions(client)
        assert [(a["repoName"], a["ref"], a["sha"]) for a in versions["v-active"]["anchors"]] == [
            ("api", "refs/heads/main", sha("c")),
            ("feat", "refs/heads/feature", sha("b")),
        ]
        assert [a["sha"] for a in versions["v-locked"]["anchors"]] == [sha("a"), sha("b")]


async def test_sync_in_flight_is_deduplicated() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        repo = await _created(client)
        version = await _version(client, "v1", [(repo["id"], "main")])
        fake.repos["api"].delay = 0.5
        service = _service(app)
        first = asyncio.create_task(service.sync_version("t-1", PROJECT, version["id"]))
        await asyncio.sleep(0.1)
        inflight = await _service_error(service.sync_version("t-1", PROJECT, version["id"]))
        assert (inflight.code, inflight.http_status) == ("sync_in_progress", 409)
        assert (await first)["failed"] == 0
        fake.repos["api"].delay = 0.0
        assert (await service.sync_version("t-1", PROJECT, version["id"]))["failed"] == 0


async def test_sync_write_uses_cas_and_discards_when_the_repo_changed() -> None:
    """同步回写撞 rev 后重读：地址 / 凭据任一变了就**整体**丢弃本次结果——仓库行与进行中版本的
    锚点都不动（§4.2）；两者没变才以新的 rev 重写；一直撞则至多重试 ``CAS_RETRIES`` 次后放弃，同样不推进锚点。"""
    fake = FakeGit()
    fake.stub("api", branches={"main": sha("a"), "develop": sha("d")})
    fake.stub("api2")

    async def attempt(
        interference: dict[str, Any] | None = None, *, always: bool = False
    ) -> tuple[dict[str, Any], InterferingStore, dict[str, Any]]:
        store = InterferingStore({}, always=always)
        async with setup(fake, store=store) as (client, app):
            repo = await _created(client)
            version = await _version(client, "v1", [(repo["id"], "main")])  # 进行中版本锚定在 main = a
            if interference is None:
                # 凭据这档：干扰写入指向一把真实存在的密钥（store 对 secret_id 校验外键）
                secret = await _secret(client)
                store.interference = {"secret_id": secret["id"]}
            else:
                store.interference = interference
            fake.repos["api"].advance("main", sha("b"))
            await _service(app).sync_version("t-1", PROJECT, version["id"])
            fake.repos["api"].branches["main"] = sha("a")
            return (await _repos(client))[0], store, (await _versions(client))["v1"]

    # 撞 rev 后重读：两者没变 → 以新的 rev 重写，本次结果不丢（锚点跟着前移）
    retried, store, version = await attempt({"description": "touched"})
    assert (retried["syncStatus"], retried["description"], store.hits) == ("ok", "touched", 1)
    assert [a["sha"] for a in version["anchors"]] == [sha("b")]
    # 两者之一变了（绑定的密钥被别人换了）→ 丢弃本次结果：仓库行与锚点都不动
    discarded, store, version = await attempt()
    assert (discarded["syncStatus"], store.hits) == ("ok", 1)
    assert [a["sha"] for a in version["anchors"]] == [sha("a")]
    # 同步在途期间地址被改到另一个仓库：旧地址上的通告不能把锚点推到新仓库里不存在的提交
    moved, store, version = await attempt({"url": repo_url("api2")})
    assert (moved["url"], store.hits) == (repo_url("api2"), 1)
    assert [a["sha"] for a in version["anchors"]] == [sha("a")]
    # 一直撞：至多重试 CAS_RETRIES 次后放弃，仓库行与锚点都不动
    exhausted, store, version = await attempt({"description": "touch"}, always=True)
    assert (exhausted["syncStatus"], store.hits) == ("ok", remote.CAS_RETRIES)
    assert [a["sha"] for a in version["anchors"]] == [sha("a")]


async def test_put_repo_does_not_use_cas() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        repo = await _created(client)
        version = await _version(client, "v1", [(repo["id"], "main")])
        fake.repos["api"].delay = 0.4
        sync = asyncio.create_task(_service(app).sync_version("t-1", PROJECT, version["id"]))
        await asyncio.sleep(0.1)
        edited = await client.put(f"{REPOS}/{repo['id']}", json={"description": "edited during sync"})
        assert edited.status_code == 200
        assert (await sync)["failed"] == 0
        row = (await _repos(client))[0]
        assert (row["description"], row["syncStatus"]) == ("edited during sync", "ok")


# ----------------------------------------------------------------------
# 熔断、冷却与出站纪律
# ----------------------------------------------------------------------
async def test_same_token_failure_short_circuits_and_cools_down() -> None:
    clock = Clock()
    fake = FakeGit()
    async with setup(fake, clock=clock) as (client, app):
        secret = await _secret(client)
        ids = []
        for index in range(12):
            fake.stub(f"r{index}")
            repo = await _created(client, f"r{index}", secretId=secret["id"])
            ids.append(repo["id"])
        # 显式同步的入口在版本上：先把要同步的仓库锚进一个进行中版本（此刻远端还正常）
        version = await _version(client, "v1", [(ids[1], "main")])
        for index in range(12):
            fake.repos[f"r{index}"].mode = "auth"
        before = _outbound(fake)
        first = (await client.post(f"{REPOS}/refs")).json()["items"]
        assert _outbound(fake) == before + 1, "同令牌 12 个仓库，第一个 401 之后只出网 1 次"
        notes = ["同令牌已失败，未请求" in row["error"]["message"] for row in first]
        assert notes.count(True) == 11 and notes.count(False) == 1

        second = (await client.post(f"{REPOS}/refs")).json()["items"]  # 冷却期内不再出站
        assert _outbound(fake) == before + 1
        assert all("60 秒内不再重试" in row["error"]["message"] for row in second)

        # 显式的同步（版本级、手动身份）每个冷却期允许穿透一次；穿透后仍失败不延长冷却、也不重置穿透
        service = _service(app)
        explicit = await service.sync_version("t-1", PROJECT, version["id"])
        row = explicit["results"][0]
        assert ("未请求" in row["error"]["message"], _outbound(fake)) == (False, before + 2)
        again = await service.sync_version("t-1", PROJECT, version["id"])
        assert _outbound(fake) == before + 2 and "60 秒内不再重试" in again["results"][0]["error"]["message"]

        clock.now += remote.COMBO_COOLDOWN_S + 1  # 冷却结束：恢复出站
        await client.post(f"{REPOS}/refs")
        assert _outbound(fake) == before + 3


async def test_rotating_the_secret_clears_its_cooldown() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        secret = await _secret(client)
        repo = await _created(client, "api", secretId=secret["id"])
        version = await _version(client, "v1", [(repo["id"], "main")])
        service = _service(app)
        fake.repos["api"].mode = "auth"
        failed = await service.sync_version("t-1", PROJECT, version["id"])
        assert failed["results"][0]["error"]["code"] == "remote_auth_failed"  # 带凭据的 401：组合冷却
        fake.repos["api"].mode = "ok"
        before = _outbound(fake)
        assert (await client.post(f"{REPOS}/refs")).json()["items"][0]["ok"] is False  # 还在冷却里
        assert _outbound(fake) == before
        assert (await client.put(f"{SECRETS}/{secret['id']}", json={"secret": "rotated-token"})).status_code == 200
        assert (await client.post(f"{REPOS}/refs")).json()["items"][0]["ok"] is True
        assert _outbound(fake) == before + 2


async def test_origin_is_suspended_after_repeated_auth_failures() -> None:
    clock = Clock()
    fake = FakeGit()
    async with setup(fake, clock=clock) as (client, app):
        repos = []
        versions = []
        for index in range(remote.ORIGIN_AUTH_FAIL_THRESHOLD + 1):  # 7 个仓库各用一把不同的令牌
            secret = await _secret(client, name=f"s{index}")
            fake.stub(f"o{index}")
            repo = await _created(client, f"o{index}", secretId=secret["id"])
            repos.append(repo)
            versions.append(await _version(client, f"v{index}", [(repo["id"], "main")]))
        service = _service(app)
        hot = repos[: remote.ORIGIN_AUTH_FAIL_THRESHOLD]
        for repo in hot:
            fake.repos[repo["name"]].mode = "auth"
        for _repo, version in zip(hot, versions[: len(hot)], strict=True):
            # 一分钟内 6 个不同的令牌各失败一次（各是独立的组合，互不短路）
            failed = await service.sync_version("t-1", PROJECT, version["id"])
            assert failed["results"][0]["error"]["code"] == "remote_auth_failed"
        before = _outbound(fake)

        late, late_version = repos[-1], versions[-1]  # 全新的组合：没有冷却，但 origin 已被暂停
        fake.repos["o6"].mode = "auth"
        suspended = (await client.post(f"{REPOS}/refs")).json()["items"]
        row = next(item for item in suspended if item["repoId"] == late["id"])
        assert (row["error"]["code"], _outbound(fake)) == ("remote_auth_suspended", before)
        explicit = await service.sync_version("t-1", PROJECT, late_version["id"])  # origin 级暂停不穿透
        assert (explicit["results"][0]["error"]["code"], _outbound(fake)) == ("remote_auth_suspended", before)

        clock.now += remote.ORIGIN_SUSPEND_S + 1  # 暂停与组合冷却都已过期：出站恢复
        resumed = await service.sync_version("t-1", PROJECT, late_version["id"])
        assert (resumed["results"][0]["error"]["code"], _outbound(fake)) == ("remote_auth_failed", before + 1)


async def test_breaker_tables_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """每次失败的出站换一个 (origin, 密钥) 组合就登记一条冷却；失败的创建不落库、受不到仓库数上限的约束。
    表必须有界：满表先清掉已过窗口的条目，仍满就丢最旧的。被丢掉记录的组合至多多出站一次。"""
    monkeypatch.setattr(remote, "MAX_BREAKER_ENTRIES", 64)
    clock = Clock()

    def unreachable(url: str, **kwargs: Any) -> Advertisement:
        raise GitRemoteError("remote_unreachable")

    async with setup(FakeGit(), resolver=unreachable, clock=clock) as (client, app):
        breaker = app.state.runtime.core.project_config._outbound._breaker
        for index in range(200):
            resp = await client.post(REPOS, json={"url": f"https://10.0.{index // 250}.{index % 250}/team/r"})
            assert _err(resp) == (502, "remote_unreachable")
        assert len(breaker._cooldowns) == remote.MAX_BREAKER_ENTRIES
        assert await _repos(client) == []

        clock.now += remote.COMBO_COOLDOWN_S + 1  # 冷却全部过期：下一条登记先把它们清掉
        assert _err(await client.post(REPOS, json={"url": "https://10.0.8.7/team/late"})) == (502, "remote_unreachable")
        assert len(breaker._cooldowns) == 1


def test_breaker_sweep_prunes_stale_windows_but_keeps_live_suspensions(monkeypatch: pytest.MonkeyPatch) -> None:
    """清扫是全表的：别的 origin 过了 60 秒窗口的认证失败记录一并清掉；未过期的 origin 暂停不会被挤掉
    （它防的是出口 IP 被封，丢不得），到期后照旧按 ``admit`` 惰性清理。"""
    monkeypatch.setattr(remote, "MAX_BREAKER_ENTRIES", 8)
    clock = Clock()
    breaker = remote.Breaker(clock)
    host = "https://10.0.8.7"

    def on_host(key: str, secret_id: str) -> Any:
        return remote.target_for(key, f"{host}/team/{key}", secret_id)

    for index in range(remote.ORIGIN_AUTH_FAIL_THRESHOLD):  # 一分钟内 6 个不同令牌各失败一次 → 该 origin 暂停
        breaker.record(on_host(f"r{index}", f"s{index}"), "remote_auth_failed")
    for index in range(2):  # 另两个主机各失败一次：认证失败窗口按 origin 记
        breaker.record(remote.target_for(f"a{index}", f"https://10.0.9.{index}/team/a", "t"), "remote_auth_failed")
    for index in range(20):  # 灌到上限：丢的是时间戳最早的失败记录
        breaker.record(remote.target_for(f"x{index}", f"https://10.0.10.{index}/team/x", None), "remote_unreachable")
    assert breaker._size() == remote.MAX_BREAKER_ENTRIES
    assert breaker.admit(on_host("r0", "s0"), explicit=False)["code"] == "remote_auth_suspended"

    clock.now += remote.COMBO_COOLDOWN_S + 1  # 冷却与认证窗口都过期，暂停还剩约 240 秒
    breaker.record(remote.target_for("late", "https://10.0.11.1/team/late", None), "remote_unreachable")
    assert (len(breaker._cooldowns), breaker._auth_failures, list(breaker._suspended)) == (1, {}, [host])
    assert breaker.admit(on_host("r0", "s0"), explicit=False)["code"] == "remote_auth_suspended"
    clock.now += remote.ORIGIN_SUSPEND_S
    assert breaker.admit(on_host("r0", "s0"), explicit=False) is None and breaker._suspended == {}


async def test_undecryptable_secret_is_reported_inline() -> None:
    box = SecretBox()
    fake = FakeGit()
    fake.stub("api")
    fake.stub("api2")
    async with setup(fake, secret_box=box) as (client, app):
        secret = await _secret(client)
        repo = await _created(client, "api", secretId=secret["id"])
        version = await _version(client, "v1", [(repo["id"], "main")])
        key = bytes([1]) * 32  # 换了主密钥：旧密文打不开
        box.bind(lambda: MasterKey(key, kid_of_key(key), "memory"))
        synced = await _service(app).sync_version("t-1", PROJECT, version["id"])
        assert synced["results"][0]["error"]["code"] == "secret_undecryptable"
        refs = (await client.post(f"{REPOS}/refs")).json()["items"][0]
        assert (refs["ok"], refs["error"]["code"]) == (False, "secret_undecryptable")
        created = await _create(client, "api2", secretId=secret["id"])
        assert _err(created) == (502, "secret_undecryptable")
        assert "plain-token-value" not in json.dumps(synced) + created.text


async def test_unusable_master_key_fails_the_whole_outbound_request() -> None:
    box = SecretBox()
    fake = FakeGit()
    fake.stub("api")
    fake.stub("plain")
    async with setup(fake, secret_box=box) as (client, app):
        secret = await _secret(client)
        repo = await _created(client, "api", secretId=secret["id"])
        version = await _version(client, "v1", [(repo["id"], "main")])
        plain = await _created(client, "plain")
        plain_version = await _version(client, "v2", [(plain["id"], "main")])
        box.bind(lambda: MasterKey(b"", "", "invalid"))
        service = _service(app)
        key_error = await _service_error(service.sync_version("t-1", PROJECT, version["id"]))
        assert (key_error.code, key_error.http_status) == ("secret_key_unavailable", 503)
        assert _err(await client.post(f"{REPOS}/refs")) == (503, "secret_key_unavailable")
        assert _err(await _create(client, "api2", secretId=secret["id"])) == (503, "secret_key_unavailable")
        # 全部出站路径一律 503：不带凭据的仓库也不出站（主密钥不可用时整个功能都该停，而不是悄悄少一半）
        plain_error = await _service_error(service.sync_version("t-1", PROJECT, plain_version["id"]))
        assert (plain_error.code, plain_error.http_status) == ("secret_key_unavailable", 503)
        assert (await client.get(REPOS)).status_code == 200  # 纯存储读取不受影响


async def test_unreachable_host_short_circuits_the_batch_and_cools_down() -> None:
    """§6.5：``remote_unreachable`` 按 origin 在批内短路（「同主机已失败，未请求」），并让同 (origin, 密钥) 组合
    冷却 60 秒——冷却期内 refs 零出站，显式的同步（版本级、手动身份）照旧每个冷却期穿透一次。"""
    clock = Clock()
    fake = FakeGit()
    for name in ("a", "b", "c"):
        fake.stub(name)
    async with setup(fake, clock=clock, now=ticking_now()) as (client, app):
        ids = {name: (await _created(client, name))["id"] for name in ("a", "b", "c")}
        version_a = await _version(client, "v-a", [(ids["a"], "main")])
        for stub in fake.repos.values():
            stub.mode = "down"
        before = _outbound(fake)
        unreachable = remote.MESSAGES["remote_unreachable"]

        rows = (await client.post(f"{REPOS}/refs")).json()["items"]
        assert _outbound(fake) == before + 1, "同主机 3 个仓库：第一个连不上之后只出网 1 次"
        assert [(row["repoName"], row["ok"], row["error"]["code"], row["error"]["message"]) for row in rows] == [
            ("a", False, "remote_unreachable", unreachable),
            ("b", False, "remote_unreachable", f"{unreachable}（{remote.ORIGIN_SHORT_CIRCUIT_NOTE}）"),
            ("c", False, "remote_unreachable", f"{unreachable}（{remote.ORIGIN_SHORT_CIRCUIT_NOTE}）"),
        ]

        cooled = f"{unreachable}（{remote.COOLDOWN_NOTE.format(seconds='60')}）"
        rows = (await client.post(f"{REPOS}/refs")).json()["items"]  # 冷却期内：零出站
        assert _outbound(fake) == before + 1 and {row["error"]["message"] for row in rows} == {cooled}

        explicit = await _service(app).sync_version("t-1", PROJECT, version_a["id"])  # 显式同步穿透一次：真出站、仍失败
        row = explicit["results"][0]
        assert (row["error"], _outbound(fake)) == (
            {"code": "remote_unreachable", "message": unreachable},
            before + 2,
        )
        clock.now += remote.COMBO_COOLDOWN_S + 1  # 冷却结束：组内第一个真出站，其余两个又被批内短路
        rows = (await client.post(f"{REPOS}/refs")).json()["items"]
        assert _outbound(fake) == before + 3
        assert [row["error"]["message"] for row in rows] == [
            unreachable,
            f"{unreachable}（{remote.ORIGIN_SHORT_CIRCUIT_NOTE}）",
            f"{unreachable}（{remote.ORIGIN_SHORT_CIRCUIT_NOTE}）",
        ]


# ----------------------------------------------------------------------
# /repos/refs
# ----------------------------------------------------------------------
async def test_repo_refs_returns_one_row_per_repo() -> None:
    fake = FakeGit()
    fake.stub(
        "api",
        branches={"main": sha("a"), "develop": sha("b")},
        tags={"v1": (sha("c"), sha("a")), "v2": (sha("d"), None)},  # v1 是附注标签
    )
    fake.stub("down")
    async with setup(fake) as (client, _):
        empty = await client.post(f"{REPOS}/refs")
        assert (empty.status_code, empty.json()) == (200, {"items": []})
        api = await _created(client, "api")
        down = await _created(client, "down")
        fake.repos["down"].mode = "auth"
        rows = (await client.post(f"{REPOS}/refs")).json()["items"]
        assert sorted(row["repoId"] for row in rows) == sorted([api["id"], down["id"]])
        by_id = {row["repoId"]: row for row in rows}
        good, bad = by_id[api["id"]], by_id[down["id"]]
        assert (good["ok"], good["sha"], good["headSha"], good["ref"], good["defaultBranch"], good["error"]) == (
            True,
            sha("a"),
            sha("a"),
            "refs/heads/main",
            "main",
            None,
        )
        assert (good["branches"], good["tags"], good["truncated"]) == (["develop", "main"], ["v1", "v2"], False)
        # 每个建议引用在远端的当前提交（新建 / 编辑弹窗的「当前提交」列按所选引用取）：附注标签 v1 取剥离后的提交，轻量标签 v2 取标签对象；
        # 顺序同 branches / tags（分支在前、各自字典序）。
        assert good["commits"] == [
            {"ref": "refs/heads/develop", "sha": sha("b")},
            {"ref": "refs/heads/main", "sha": sha("a")},
            {"ref": "refs/tags/v1", "sha": sha("a")},
            {"ref": "refs/tags/v2", "sha": sha("d")},
        ]
        keys = {"repoId", "repoName", "ref", "sha", "ok", "error", "defaultBranch", "headSha", "branches", "tags", "truncated", "commits"}
        assert set(good) == set(bad) == keys
        assert (bad["ok"], bad["sha"], bad["error"]["code"], bad["branches"], bad["tags"], bad["truncated"], bad["commits"]) == (
            False,
            None,
            "remote_auth_required",
            [],
            [],
            False,
            [],
        )


async def test_batch_budget_exhausted_is_reported_inline(monkeypatch: pytest.MonkeyPatch) -> None:
    """§6.5：refs / anchors / 保存与锁定锚点的批量解析共用 ``BATCH_BUDGET_S``：到点后尚未出站的行标 ``remote_busy``
    （「本次解析预算已用完，请重试」），每个仓库仍有一行，不出站、不落库。"""
    fake = FakeGit()
    for name in ("api", "web"):
        fake.stub(name)
    async with setup(fake, now=ticking_now()) as (client, _):
        api, web = await _created(client, "api"), await _created(client, "web")
        before = _outbound(fake)
        monkeypatch.setattr(remote, "BATCH_BUDGET_S", -1.0)
        rows = (await client.post(f"{REPOS}/refs")).json()["items"]
        assert [row["repoId"] for row in rows] == [api["id"], web["id"]]
        busy = {"code": "remote_busy", "message": f"{remote.MESSAGES['remote_busy']}（{remote.BUDGET_BUSY_NOTE}）"}
        assert [(row["ok"], row["sha"], row["error"]) for row in rows] == [(False, None, busy), (False, None, busy)]
        assert _outbound(fake) == before


async def test_repo_refs_truncates_suggestions() -> None:
    fake = FakeGit()
    branches = {f"b{index:03d}": sha("a") for index in range(MAX_SUGGESTIONS + 5)}
    branches["main"] = sha("a")
    fake.stub("api", branches=branches, tags={f"t{index:03d}": (sha("b"), None) for index in range(3)})
    async with setup(fake) as (client, _):
        await _created(client, "api")
        row = (await client.post(f"{REPOS}/refs")).json()["items"][0]
        assert (row["ok"], len(row["branches"]), row["tags"], row["truncated"]) == (
            True,
            MAX_SUGGESTIONS,
            ["t000", "t001", "t002"],
            True,
        )
        assert len(row["commits"]) == MAX_SUGGESTIONS + 3, "每个建议引用一条当前提交，与 branches / tags 同上限"


async def test_repo_refs_is_logged_as_a_success() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        await _created(client)
        assert (await client.post(f"{REPOS}/refs")).status_code == 200
        rows = (await client.get("/api/v1/security/oplogs")).json()["items"]
        hits = [row for row in rows if row["action"] == "POST /api/v1/projects/{project_id}/repos/refs"]
        assert hits and hits[0]["status"] == "success" and hits[0]["path"] == f"{REPOS}/refs"


# ----------------------------------------------------------------------
# /repos/commits：某仓库某引用最近的提交（出网读，分页）
# ----------------------------------------------------------------------
async def test_repo_commits_paginates_from_the_tip() -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": sha("a"), "dev": sha("b")})
    lister = FakeCommitLister(count=7)
    async with setup(fake) as (client, app):
        repo = await _created(client, "api")
        _lister(app, lister)

        first = await client.post(f"{REPOS}/commits", json={"repoId": repo["id"], "ref": "main", "limit": 3})
        assert first.status_code == 200, first.text
        page = first.json()
        assert (page["repoId"], page["ref"], page["tipSha"]) == (repo["id"], "refs/heads/main", sha("a"))
        assert [item["sha"] for item in page["items"]] == [sha("7"), sha("6"), sha("5")]  # 新到旧
        assert page["items"][0] == {
            "sha": sha("7"), "summary": "subject 7", "authorName": "Ada", "authorTime": 1_700_000_007,
        }
        assert page["nextOffset"] == 3

        second = await client.post(
            f"{REPOS}/commits", json={"repoId": repo["id"], "ref": "refs/heads/main", "offset": 3, "limit": 3}
        )
        assert [item["sha"] for item in second.json()["items"]] == [sha("4"), sha("3"), sha("2")]
        assert second.json()["nextOffset"] == 6

        last = await client.post(f"{REPOS}/commits", json={"repoId": repo["id"], "ref": "main", "offset": 6, "limit": 3})
        assert [item["sha"] for item in last.json()["items"]] == [sha("1")]
        assert last.json()["nextOffset"] is None  # 历史取尽：没有下一页

        edge = await client.post(
            f"{REPOS}/commits", json={"repoId": repo["id"], "ref": "main", "offset": 950, "limit": 50}
        )
        assert edge.status_code == 200  # 边界：950 + 50 恰好等于协议层 deepen 上限

    assert [(call["want"], call["depth"]) for call in lister.calls] == [
        (sha("a"), 3),
        (sha("a"), 6),
        (sha("a"), 9),
        (sha("a"), 1000),  # 每次翻页按 offset + limit 重新出站，各自只取自己窗口需要的那段历史
    ]


async def test_repo_commits_next_offset_stops_at_the_protocol_ceiling() -> None:
    """WHTEST-1057：offset + limit 触到 deepen 上限（offset 950 / limit 50）这一页之后仍有历史时，不能把
    ``nextOffset = 1000`` 发出去——下一页的 offset 超过入口校验的上限（``MAX_COMMIT_OFFSET`` = 950），
    按它翻页必是 400 ``invalid_commit_page``。上一页（下一页 offset 恰为 950）照常给 nextOffset。"""
    fake = FakeGit()
    fake.stub("api")
    lister = DeepCommitLister(1001, truncated=True)  # 1001 条且仍有更早的历史
    async with setup(fake) as (client, app):
        repo = await _created(client, "api")
        _lister(app, lister)
        before = format(101, "040x")  # offset 900 那一页的第一条（1001 - 900）
        page = await client.post(f"{REPOS}/commits", json={"repoId": repo["id"], "ref": "main", "offset": 900, "limit": 50})
        assert page.status_code == 200, page.text
        body = page.json()
        assert [item["sha"] for item in body["items"]][0] == before
        assert body["nextOffset"] == 950  # 下一页 offset 恰好在上限内：照常翻页

        edge = await client.post(f"{REPOS}/commits", json={"repoId": repo["id"], "ref": "main", "offset": 950, "limit": 50})
        assert edge.status_code == 200, edge.text
        body = edge.json()
        assert len(body["items"]) == 50  # 到上限这一页的 items 照常返回
        assert body["items"][0]["sha"] == format(51, "040x") and body["items"][-1]["sha"] == format(2, "040x")
        assert body["nextOffset"] is None  # 不再给出构造不出来的下一页
        assert (lister.calls[-1]["want"], lister.calls[-1]["depth"]) == (sha("a"), 1000)


async def test_repo_commits_rejects_missing_repos_without_outbound() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        await _created(client, "api")
        before = _outbound(fake)
        assert _err(await client.post(f"{REPOS}/commits", json={"repoId": "repo-nope", "ref": "main"})) == (
            404,
            "repo_not_found",
        )
        assert _err(await client.post(f"{REPOS}/commits", json={"ref": "main"})) == (404, "repo_not_found")  # 缺 repoId
        assert _err(await client.post(f"{REPOS}/commits", json={"repoId": 123, "ref": "main"})) == (404, "repo_not_found")
        # 形态不合法的 id（含 NUL）不进存储：直接 404
        assert _err(await client.post(f"{REPOS}/commits", json={"repoId": "repo\x00x", "ref": "main"})) == (
            404,
            "repo_not_found",
        )
        assert _outbound(fake) == before  # 全部零出站


async def test_repo_commits_rejects_bad_refs_and_pagination_without_outbound() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _):
        repo = await _created(client, "api")
        before = _outbound(fake)
        for ref in ("refs/other/x", "refs/heads//x", "refs/tags/", "..", "x~y", "", "  "):
            assert _err(await client.post(f"{REPOS}/commits", json={"repoId": repo["id"], "ref": ref})) == (
                400,
                "invalid_ref",
            ), ref
        bad_pages: list[dict[str, Any]] = [
            {"offset": -1},
            {"offset": 951},
            {"limit": 0},
            {"limit": 101},
            {"offset": 950, "limit": 51},  # 950 + 51 > 1000
            {"offset": "1"},
            {"offset": True},
            {"limit": True},
            {"offset": 0.5},
            {"limit": None},
        ]
        for extra in bad_pages:
            resp = await client.post(f"{REPOS}/commits", json={"repoId": repo["id"], "ref": "main", **extra})
            assert _err(resp) == (400, "invalid_commit_page"), extra
        assert _err(await client.post(f"{REPOS}/commits", json=["not-an-object"])) == (400, "invalid_body")
        assert _outbound(fake) == before  # 校验全部在出站之前


async def test_repo_commits_maps_remote_failures() -> None:
    fake = FakeGit()
    fake.stub("api", branches={"main": sha("a")})
    fake.stub("auth", branches={"main": sha("a")})
    clock = Clock()
    async with setup(fake, clock=clock) as (client, app):
        api, authed = await _created(client, "api"), await _created(client, "auth")
        fake.repos["auth"].mode = "auth"
        idle = FakeCommitLister()
        _lister(app, idle)
        # 引用在远端不存在：解析成功后 resolve 为 None → 502
        assert _err(await client.post(f"{REPOS}/commits", json={"repoId": api["id"], "ref": "ghost"})) == (
            502,
            "remote_ref_missing",
        )
        # 解析失败：整单 502 + 对应的 remote_* 码
        assert _err(await client.post(f"{REPOS}/commits", json={"repoId": authed["id"], "ref": "main"})) == (
            502,
            "remote_auth_required",
        )
        assert idle.calls == []  # 解析失败 / 引用不存在：一次都没取数

        failing = FakeCommitLister(failure=GitRemoteError("remote_unreachable"))
        _lister(app, failing)
        assert _err(await client.post(f"{REPOS}/commits", json={"repoId": api["id"], "ref": "main"})) == (
            502,
            "remote_unreachable",
        )
        # 取数失败进取数自己的熔断表：同组合随后的请求被冷却短路（不出站、错误码与说明不变）
        cooled = await client.post(f"{REPOS}/commits", json={"repoId": api["id"], "ref": "main"})
        assert (cooled.status_code, cooled.json()["code"]) == (502, "remote_unreachable")
        assert "不再重试" in cooled.json()["message"]
        assert len(failing.calls) == 1
        # refresh=true 穿透一次组合冷却（给重试用）：出站了一次、仍失败不延长冷却；同一冷却期的第二次 refresh 不再出站
        retry = await client.post(f"{REPOS}/commits", json={"repoId": api["id"], "ref": "main", "refresh": True})
        assert (retry.status_code, len(failing.calls)) == (502, 2)
        again = await client.post(f"{REPOS}/commits", json={"repoId": api["id"], "ref": "main", "refresh": True})
        assert (again.status_code, len(failing.calls)) == (502, 2)
        # 非布尔的 refresh 按缺省 False（不单开错误码）：照常被冷却短路
        stray = await client.post(f"{REPOS}/commits", json={"repoId": api["id"], "ref": "main", "refresh": "yes"})
        assert (stray.status_code, stray.json()["code"]) == (502, "remote_unreachable")
        # 冷却过期后 refresh 照常出站成功（成功会清掉该组合在取数熔断表里的冷却）
        clock.now += remote.COMBO_COOLDOWN_S + 1
        failing.failure = None
        recovered = await client.post(f"{REPOS}/commits", json={"repoId": api["id"], "ref": "main", "refresh": True})
        assert (recovered.status_code, len(failing.calls)) == (200, 3)
        assert [item["sha"] for item in recovered.json()["items"]]


# ----------------------------------------------------------------------
# 解除关联
# ----------------------------------------------------------------------
async def test_unlink_removes_active_anchors_and_nulls_the_others() -> None:
    fake = FakeGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake, now=ticking_now()) as (client, _):
        api, web = await _created(client, "api"), await _created(client, "web")
        anchors = [(api["id"], "main"), (web["id"], "main")]
        await _version(client, "v-older", anchors)
        frozen = await _version(client, "v-frozen", anchors)
        assert (await client.post(f"{VERSIONS}/{frozen['id']}/lock")).status_code == 200
        older_id = (await _versions(client))["v-older"]["id"]
        assert (await _repos(client))[0]["anchoredBy"] == [  # 含全部状态，按版本顺序（最新在前）
            {"versionId": frozen["id"], "versionName": "v-frozen", "status": "locked"},
            {"versionId": older_id, "versionName": "v-older", "status": "active"},
        ]

        fake.stub("moved")
        assert (await client.put(f"{REPOS}/{api['id']}", json={"url": repo_url("moved")})).status_code == 200
        result = await client.delete(f"{REPOS}/{api['id']}")
        assert (result.status_code, result.json()) == (
            200,
            {"deleted": api["id"], "name": "api", "affectedVersions": [{"versionId": older_id, "versionName": "v-older"}]},
        )
        assert _err(await client.delete(f"{REPOS}/{api['id']}")) == (404, "repo_not_found")
        versions = await _versions(client)
        assert [a["repoId"] for a in versions["v-older"]["anchors"]] == [web["id"]]  # 进行中：锚点被移除
        stale = versions["v-frozen"]["anchors"][0]
        assert (stale["repoId"], stale["repoName"], stale["repoUrl"]) == (None, "api", repo_url("api"))  # 冻结值不变
        live = (await client.post(f"{VERSIONS}/{frozen['id']}/anchors")).json()["items"][0]
        assert (live["repoId"], live["ok"], live["error"]["code"]) == (None, False, "repo_unlinked")
        remaining = await _repos(client)
        assert [repo["id"] for repo in remaining] == [web["id"]] and len(remaining[0]["anchoredBy"]) == 2


async def test_unlink_does_not_overwrite_a_version_edited_after_its_snapshot() -> None:
    """解除关联按「读版本快照 → 写回」更新锚点，每项带快照里的 ``rev``：读完快照之后被别的请求改写的版本
    （带 anchors 的 PUT、锁定）那一项 0 行即跳过——对方的写入原样保留，也不进 ``affectedVersions``；没被动过的
    版本照常更新。这里用 store 层的钩子把两次改写精确放进窗口，不靠时序。"""
    fake = FakeGit()
    for name in ("alpha", "beta", "gamma"):
        fake.stub(name)
    store = WindowedStore()
    async with setup(fake, store=store, now=ticking_now()) as (client, _):
        alpha, beta, gamma = [await _created(client, name) for name in ("alpha", "beta", "gamma")]
        pair = [(alpha["id"], "main"), (beta["id"], "main")]
        draft = await _version(client, "v-draft", pair)
        edited = await _version(client, "v-edited", pair)
        to_lock = await _version(client, "v-lock", pair)
        fake.repos["alpha"].advance("main", sha("b"))  # 对方锁定时固化的实时值，与锚点里缓存的 a 不同

        def anchor(repo: dict[str, Any], commit: str) -> dict[str, Any]:
            return {"repoId": repo["id"], "repoName": repo["name"], "repoUrl": repo["url"], "ref": "refs/heads/main", "sha": commit}

        def concurrent_writes() -> None:
            # 落进窗口的两次写：带 anchors 的 PUT 给 v-edited 换成 alpha + gamma；锁定把 v-lock 固化成实时值
            store.update_version(
                "t-1", PROJECT, edited["id"], 0, "active",
                {"anchors_json": json.dumps([anchor(alpha, sha("a")), anchor(gamma, sha("a"))]), "note": "edited", "updated_at": NOW},
            )
            store.update_version(
                "t-1", PROJECT, to_lock["id"], 0, "active",
                {"status": "locked", "anchors_json": json.dumps([anchor(alpha, sha("b")), anchor(beta, sha("a"))]),
                 "locked_at": NOW, "locked_by_name": "段先生", "updated_at": NOW},
            )

        store.before_unlink = concurrent_writes
        result = await client.delete(f"{REPOS}/{beta['id']}")
        assert (result.status_code, result.json()) == (
            200,
            {"deleted": beta["id"], "name": "beta", "affectedVersions": [{"versionId": draft["id"], "versionName": "v-draft"}]},
        )
        versions = await _versions(client)
        assert [a["repoId"] for a in versions["v-draft"]["anchors"]] == [alpha["id"]]  # 没被动过：锚点照常移除
        # 对方的写入原样保留：PUT 换上的 gamma 没丢；锁定冻结的是实时值，它里面的 beta 锚点没被改写成旧快照
        assert (versions["v-edited"]["status"], versions["v-edited"]["note"]) == ("active", "edited")
        assert [(a["repoId"], a["repoName"]) for a in versions["v-edited"]["anchors"]] == [
            (alpha["id"], "alpha"),
            (gamma["id"], "gamma"),
        ]
        assert (versions["v-lock"]["status"], versions["v-lock"]["lockedByName"]) == ("locked", "段先生")
        assert [(a["repoId"], a["sha"]) for a in versions["v-lock"]["anchors"]] == [(alpha["id"], sha("b")), (None, sha("a"))]
        # 被跳过的版本里留下悬空 repoId：读时输出 null（§2.4 已接受的残留路径）
        live = (await client.post(f"{VERSIONS}/{to_lock['id']}/anchors")).json()["items"]
        assert [(row["repoId"], row["ok"], row["error"] and row["error"]["code"]) for row in live] == [
            (alpha["id"], True, None),
            (None, False, "repo_unlinked"),
        ]


# ----------------------------------------------------------------------
# 权限矩阵
# ----------------------------------------------------------------------
async def _matrix(client: httpx.AsyncClient, calls: list[tuple[str, str, dict[str, Any] | None]]) -> list[tuple[str, int]]:
    result = []
    for method, url, body in calls:
        kwargs: dict[str, Any] = {"json": body} if body is not None and method != "delete" else {}
        resp = await getattr(client, method)(url, **kwargs)
        code = str(resp.json().get("code") or ("repo-" if resp.status_code == 201 else ""))
        result.append((code, resp.status_code))
    return result


async def test_repo_permission_matrix() -> None:
    fake = FakeGit()
    for name in ("w-viewer", "w-repo", "w-ver", "w-write", "w-out", "w-archived", "matrix"):
        fake.stub(name)
    app = make_app(fake, require_auth=True)
    # /repos/commits 的取数不依赖真回包：注入假的 _commit_lister，矩阵只判权限与项目可见性
    app.state.runtime.core.project_config._outbound._commit_lister = FakeCommitLister()
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        await create_project(admin, "rp-archived")
        matrix_repo = await _created(admin, "matrix")  # commits 调用要指到一个本项目真实存在的仓库
        viewer = await provision(admin, "rp_viewer", ["project.view"], "rp-viewer@example.com")
        repo_mgr = await provision(admin, "rp_repo", ["project.view", "project.repo.manage"], "rp-repo@example.com")
        ver_mgr = await provision(admin, "rp_ver", ["project.view", "project.version.manage"], "rp-ver@example.com")
        writer = await provision(admin, "rp_write", ["project.view", "project.write"], "rp-write@example.com")
        await provision(admin, "rp_out", ["project.view", "project.repo.manage"], "rp-out@example.com")
        for name in (viewer, repo_mgr, ver_mgr, writer):
            assert (await admin.post(f"{BASE}/members", json={"name": name})).status_code == 200
        assert (await admin.post("/api/v1/projects/rp-archived/members", json={"name": writer})).status_code == 200
        assert (await admin.post("/api/v1/projects/rp-archived/archive")).status_code == 200

        def writes_for(remote_name: str) -> list[tuple[str, str, dict[str, Any] | None]]:
            return [
                ("post", REPOS, {"url": repo_url(remote_name)}),
                ("post", f"{REPOS}/refs", None),
                ("post", f"{REPOS}/commits", {"repoId": matrix_repo["id"], "ref": "main"}),
                ("put", f"{REPOS}/repo-x", {"name": "x"}),
                ("delete", f"{REPOS}/repo-x", None),
            ]

        created, ok, denied, missing = ("repo-", 201), ("", 200), ("permission_denied", 403), ("repo_not_found", 404)
        archived = [("project_archived", 400)] * 5
        async with (
            new_client(app) as view,
            new_client(app) as repo_client,
            new_client(app) as ver_client,
            new_client(app) as write,
            new_client(app) as out,
        ):
            await login(view, "rp-viewer@example.com", PWD)
            await login(repo_client, "rp-repo@example.com", PWD)
            await login(ver_client, "rp-ver@example.com", PWD)
            await login(write, "rp-write@example.com", PWD)
            await login(out, "rp-out@example.com", PWD)
            assert await _matrix(view, writes_for("w-viewer")) == [denied] * 5  # 只有 project.view：写全拒（列表读同样要管理点，WHTEST-728，见下方 GET 断言）
            assert await _matrix(repo_client, writes_for("w-repo")) == [
                created, denied, denied, missing, missing,
            ]
            # /repos/refs 与 /repos/commits 是出网读：按版本写权限（version.manage 或超集 write）放行
            assert await _matrix(ver_client, writes_for("w-ver")) == [
                denied, ok, ok, denied, denied,
            ]
            assert await _matrix(write, writes_for("w-write")) == [
                created, ok, ok, missing, missing,
            ]  # 超集
            # 非成员：有权限的写 → 项目不可见 404；没有 version.manage / project.write 的出网读 → 403（权限在前）
            assert await _matrix(out, writes_for("w-out")) == [
                ("project_not_found", 404),
                ("permission_denied", 403),
                ("permission_denied", 403),
                ("project_not_found", 404),
                ("project_not_found", 404),
            ]
            # 列表读也要管理点（WHTEST-728：不再随 project.view 放开，REPO_READ = repo.manage ∪ write ∪ version.manage）：
            # 只有 project.view 的 viewer 读列表是 403；有管理点的非成员过了权限、卡在项目可见性上，仍是 404。
            assert (await view.get(REPOS)).status_code == 403 and (await out.get(REPOS)).status_code == 404
            in_archived = [(m, u.replace("/rp/", "/rp-archived/"), b) for m, u, b in writes_for("w-archived")]
            assert await _matrix(write, in_archived) == archived  # 归档项目：含出网读在内一律 400
            no_such = await view.post("/api/v1/projects/does-not-exist/repos", json={"url": repo_url("x")})
            assert _err(no_such) == (403, "permission_denied")  # 权限先于项目是否存在


# ----------------------------------------------------------------------
# 上限与查询次数
# ----------------------------------------------------------------------
async def test_repo_limit_is_enforced() -> None:
    fake = FakeGit()
    async with setup(fake) as (client, _):
        for index in range(MAX_REPOS):
            fake.stub(f"r{index}")
            assert (await _create(client, f"r{index}")).status_code == 201
        fake.stub("overflow")
        assert _err(await _create(client, "overflow")) == (400, "repo_limit_reached")
        assert len(await _repos(client)) == MAX_REPOS


async def test_list_endpoints_read_each_table_at_most_once(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        api = await _created(client, "api")
        await _version(client, "v1", [(api["id"], "main")])
        await _secret(client)
        store = app.state.runtime.core.project_config._store
        counts: Counter[str] = Counter()
        for name in ("list_secrets", "list_repos", "list_versions"):
            original = getattr(store, name)

            def counted(*args: Any, _name: str = name, _fn: Callable[..., Any] = original) -> Any:
                counts[_name] += 1
                return _fn(*args)

            monkeypatch.setattr(store, name, counted)
        assert len((await client.get(REPOS)).json()["items"]) == 1
        assert counts == {"list_secrets": 1, "list_repos": 1, "list_versions": 1}
        counts.clear()
        await client.post(f"{REPOS}/refs")
        assert counts == {"list_repos": 1}


# ----------------------------------------------------------------------
# 出站不占事件循环、并发上限与排队超时
# ----------------------------------------------------------------------
async def test_outbound_never_runs_on_the_event_loop() -> None:
    finished_at: list[float] = []

    def blocking(url: str, **kwargs: Any) -> Advertisement:
        time.sleep(0.25)  # 阻塞的是专用执行器的工作线程
        finished_at.append(time.monotonic())
        return Advertisement("main", ("HEAD", sha("a")), {"refs/heads/main": sha("a")}, "sha1")

    async with setup(FakeGit(), resolver=blocking) as (client, app):
        repo = await _created(client)
        version = await _version(client, "v1", [(repo["id"], "main")])
        sync = asyncio.create_task(_service(app).sync_version("t-1", PROJECT, version["id"]))
        await asyncio.sleep(0.03)
        health = []
        for _ in range(5):  # 解析阻塞期间，健康检查照常往返（< 50 ms），且都早于解析结束
            began = time.perf_counter()
            assert (await client.get("/api/health")).status_code == 200
            health.append((time.perf_counter() - began, time.monotonic()))
        assert (await sync)["failed"] == 0
        assert len(finished_at) == 3 and all(done < finished_at[-1] for _, done in health)  # 建仓库 / 建版本 / 同步各一次解析
        assert all(elapsed < 0.05 for elapsed, _ in health)


async def test_outbound_concurrency_is_capped_and_queueing_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    tracking = TrackingResolver(delay=0.05)
    async with setup(FakeGit(), resolver=tracking, now=ticking_now()) as (client, app):
        ids = []
        for index in range(1, 13):  # 12 个不同主机的仓库 = 12 个组，互不串行
            resp = await client.post(REPOS, json={"url": f"https://10.0.8.{index}/team/api", "name": f"api{index}"})
            assert resp.status_code == 201, resp.text
            ids.append(resp.json()["id"])
        assert tracking.peak == 1, "创建是单目标批次，不会并发"
        version = await _version(client, "v-all", [(repo_id, "main") for repo_id in ids])
        await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert tracking.peak == remote.OUTBOUND_CONCURRENCY == 4  # 进程内并发上限（批量解析）

        # 5 个各自锚定一个仓库的版本：前 4 个占满名额，第 5 个排队超时
        singletons = []
        for index in range(5):
            singletons.append(await _version(client, f"v-one-{index}", [(ids[index], "main")]))
        monkeypatch.setattr(remote, "OUTBOUND_QUEUE_TIMEOUT_S", 0.05)
        tracking.delay = 0.3
        service = _service(app)
        slow = [asyncio.create_task(service.sync_version("t-1", PROJECT, v["id"])) for v in singletons[:4]]  # 占满 4 个名额
        await asyncio.sleep(0.02)
        busy = await service.sync_version("t-1", PROJECT, singletons[4]["id"])
        assert all(row["error"]["code"] == "remote_busy" for row in busy["results"]), "排队超过上限拿不到出站名额"
        result = await client.post(f"{VERSIONS}/{version['id']}/sync")
        assert result.status_code == 200
        rows = result.json()["results"]
        assert len(rows) == 12 and all(row["error"]["code"] == "remote_busy" for row in rows)  # 名额被占：全部排队超时
        assert all(row["moved"] is False and row["sha"] == row["previousSha"] for row in rows)
        assert all(item["failed"] == 0 for item in await asyncio.gather(*slow))


# ----------------------------------------------------------------------
# 存储与主密钥异常的错误契约
# ----------------------------------------------------------------------
SECRET_ROW = {
    "id": "sec-1",
    "name": "k",
    "description": "",
    "origin": ORIGIN,
    "username": "",
    "secret_enc": "v1:0123abcd:AAAA:BBBB",
    "expires_on": None,
    "created_by": "u",
    "created_by_name": "n",
    "created_at": "",
    "updated_by": "",
    "updated_by_name": "",
    "updated_at": "",
}


async def test_store_and_key_failures_map_to_the_error_contract() -> None:
    """存储连接类失败 → 503；唯一冲突 → 409；主密钥不可用 → 503。文案是静态的，不带异常文本（它会进操作日志）。"""

    class Broken(MemoryConfigStore):
        def list_repos(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
            raise StoreUnavailable("pg echo with row data: token=hunter2")

        def list_secrets(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
            return [dict(SECRET_ROW)]

        def insert_secret(self, *_: Any, **__: Any) -> dict[str, Any]:
            raise UniqueConflict("secret", "name")

    class NoKey(Broken):
        def list_repos(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
            return []

    class Conflicting(NoKey):
        def list_secrets(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
            return []

    def service(store: MemoryConfigStore, *, unusable_key: bool = True) -> CoreProjectConfigService:
        box = SecretBox()
        if unusable_key:
            box.bind(lambda: MasterKey(b"", "", "invalid"))
        else:
            # 未绑定的 SecretBox 不再回落随机密钥（M2 守护修复）：需要可用密钥的分支显式绑定一把固定的。
            key = b"\x01" * 32
            box.bind(lambda: MasterKey(key, kid_of_key(key), "memory"))
        return CoreProjectConfigService(store=store, secret_box=box, resolver=TrackingResolver(), policy=OutboundPolicy())

    def body() -> dict[str, Any]:
        return {"name": "k", "origin": ORIGIN, "secret": "v"}

    broken = service(Broken())
    checks = [
        (broken.list_repos("t-1", "p-1"), ("project_config_unavailable", 503)),
        (broken.list_secrets("t-1", "p-1"), ("project_config_unavailable", 503)),  # 先读仓库表
        (service(NoKey()).create_secret("t-1", "p-1", ("u", "n"), body() | {"name": "other"}), ("secret_key_unavailable", 503)),
        (service(Conflicting(), unusable_key=False).create_secret("t-1", "p-1", ("u", "n"), body()), ("secret_name_conflict", 409)),
    ]
    for coro, (code, status) in checks:
        with pytest.raises(ServiceError) as excinfo:
            await coro
        assert (excinfo.value.code, excinfo.value.http_status) == (code, status)
        assert "hunter2" not in excinfo.value.message
    # 主密钥不可用时读列表不报错：密文的 kid 对不上，列表项如实标成「无法解密」。
    items = await service(NoKey()).list_secrets("t-1", "p-1")
    assert [item["decryptable"] for item in items] == [False]
