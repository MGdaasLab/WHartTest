"""单条提交改动接口（``GET /repos/{id}/commits/{sha}/changes``）：契约形状、分页取全、传输预算切页、权限矩阵、
进程内缓存、失败映射与操作日志卫生（diff 正文绝不进日志，docs/PROJECT-CONFIG.md §12）。

全部不联网：Git 侧用 ``tests/test_git_commit_changes`` 的单提交回包夹具（``httpx.MockTransport``，仓库创建的
引用解析用 ``test_project_config_contracts`` 的假 ls-refs）。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from wharttest_services.project_config import service_commit_changes

from tests.test_git_commit_changes import CommitPackServer, group
from tests.test_git_refs import ADV, RESULT, fake_dns, pkt  # noqa: F401 - autouse 的假 DNS 夹具
from tests.test_project_config_contracts import (
    ADMIN_EMAIL,
    ADMIN_PWD,
    PWD,
    RemoteRepo,
    _ls_refs,
    _v2_info,
    create_project,
    login,
    make_app,
    new_client,
    provision,
    repo_url,
)

PROJECT = "ccp"
BASE = f"/api/v1/projects/{PROJECT}"
REPOS = f"{BASE}/repos"
PATH = BASE + "/repos/{repo}/commits/{sha}/changes"
# commit-amdr 组里 readme 修改后的正文行：它必须出现在响应的补丁里、绝不出现在任何操作日志里
PATCH_MARKER = "+line two changed"


class ApiGitServer:
    """同一个 MockTransport handler：仓库创建的引用解析（ls-refs）+ 单提交 diff 的 fetch 回包 + 故障开关。"""

    def __init__(self, group: str) -> None:
        self.fetch = CommitPackServer(group)
        self.attempts = 0  # 发到 upload-pack 的 POST 总数（含故障模式下没路由到夹具的）
        self.stub = RemoteRepo(branches={"main": self.fetch.tip})
        self.broken = False  # True：POST 直接连不上（remote_unreachable，进组合冷却）
        self.err_commit = False  # True：upload-pack 回 ERR（提交在远端不存在）
        self.ls_refs = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/info/refs"):
            return httpx.Response(200, headers={"Content-Type": ADV}, content=_v2_info())
        if b"command=ls-refs" in request.content:
            self.ls_refs += 1
            return httpx.Response(200, headers={"Content-Type": RESULT}, content=_ls_refs(self.stub))
        if request.url.path.endswith("/git-upload-pack"):
            self.attempts += 1
        if self.broken:
            raise httpx.ConnectError("connection refused")
        if self.err_commit:
            return httpx.Response(200, headers={"Content-Type": RESULT}, content=pkt(b"ERR not found"))
        return self.fetch(request)


async def _setup(group: str = "commit-amdr", **overrides: Any) -> tuple[httpx.AsyncClient, ApiGitServer, dict[str, Any], Any]:
    """带登录管理员与一个仓库的应用；返回 (client, 假服务端, 仓库行, app)。"""
    server = ApiGitServer(group)
    app = make_app(server, require_auth=True, **overrides)
    client = new_client(app)
    await login(client, ADMIN_EMAIL, ADMIN_PWD)
    assert (await create_project(client, PROJECT)) == PROJECT
    created = await client.post(REPOS, json={"url": repo_url("r1")})
    assert created.status_code in (200, 201), created.text
    return client, server, created.json(), app


def _path(repo_id: str, sha: str) -> str:
    return PATH.format(repo=repo_id, sha=sha)


def _wire(diff: dict[str, Any]) -> dict[str, Any]:
    """期望的 wire 形状：契约字段一个不多一个不少（patch 只在文本文件上出现）。"""
    files = []
    for item in diff["files"]:
        entry: dict[str, Any] = {
            "path": item["path"],
            "status": item["status"],
            "additions": item["additions"],
            "deletions": item["deletions"],
            "binary": item["binary"],
            "patchTruncated": False,
        }
        if "previousPath" in item:
            entry["previousPath"] = item["previousPath"]
        if item["binary"]:
            entry["sizeBefore"] = item["sizeBefore"]
            entry["sizeAfter"] = item["sizeAfter"]
        else:
            entry["patch"] = None  # 占位：下面由调用方按需断言存在
        files.append(entry)
    return {"files": files}


async def test_contract_shape() -> None:
    client, server, repo, _app = await _setup("commit-amdr")
    resp = await client.get(_path(repo["id"], server.fetch.tip))
    assert resp.status_code == 200, resp.text
    item = resp.json()
    expected = group("commit-amdr")
    assert item["repo"] == {"id": repo["id"], "name": repo["name"]}
    assert item["commit"] == {
        "sha": expected["commit"]["sha"],
        "shortSha": expected["commit"]["sha"][:8],
        "title": expected["commit"]["title"],
        "committedAt": expected["commit"]["committedAt"],
        "parents": expected["commit"]["parents"],
        "firstParent": expected["commit"]["parents"][0],
    }
    assert item["totals"] == {"files": len(expected["files"])}
    assert item["nextOffset"] is None
    assert "truncationReason" not in item
    got = [
        {key: change[key] for key in ("path", "status", "additions", "deletions", "binary", "previousPath") if key in change}
        for change in item["files"]
    ]
    want = [
        {key: entry[key] for key in ("path", "status", "additions", "deletions", "binary", "previousPath") if key in entry}
        for entry in expected["files"]
    ]
    assert got == want
    by_path = {change["path"]: change for change in item["files"]}
    # 文本文件给完整补丁（原样、不掩码）；二进制只给路径 / 类型 / 前后大小
    assert PATCH_MARKER in by_path["docs/readme.md"]["patch"]
    assert by_path["docs/readme.md"]["patchTruncated"] is False
    binary = by_path["assets/logo.bin"]
    assert binary["binary"] is True and "patch" not in binary
    assert (binary["sizeBefore"], binary["sizeAfter"]) == (0, 1024)
    renamed = by_path["src/main.py"]
    assert renamed["previousPath"] == "src/app.py" and renamed["status"] == "R"


async def test_pagination_collects_every_file() -> None:
    """按文件分页只为传输：翻页取全不丢文件，翻到底 ``nextOffset`` 为 ``null``，越过末尾是空页。"""
    client, server, repo, _app = await _setup("commit-many")
    seen: list[str] = []
    offsets = []
    offset = 0
    for _ in range(10):
        resp = await client.get(_path(repo["id"], server.fetch.tip), params={"offset": offset, "limit": 5})
        assert resp.status_code == 200
        item = resp.json()
        assert item["totals"] == {"files": 12}
        seen += [change["path"] for change in item["files"]]
        offsets.append((offset, item["nextOffset"]))
        if item["nextOffset"] is None:
            break
        offset = item["nextOffset"]
    assert len(seen) == len(set(seen)) == 12
    assert offsets[0] == (0, 5) and offsets[-1][1] is None
    assert len(server.fetch.posts) == 4  # 只出站一次（进程内缓存），翻页不再取数
    beyond = await client.get(_path(repo["id"], server.fetch.tip), params={"offset": 99, "limit": 5})
    assert beyond.json()["files"] == [] and beyond.json()["nextOffset"] is None


async def test_transport_budget_cuts_page_without_losing_files(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """单页唯一的上限依据是传输预算：超预算切下一页并给 ``truncationReason``；继续翻页内容一个不丢。"""
    monkeypatch.setattr(service_commit_changes, "PAGE_PATCH_BUDGET_BYTES", 300)
    client, server, repo, _app = await _setup("commit-amdr")
    seen: list[str] = []
    reasons = []
    offset = 0
    for _ in range(10):
        resp = await client.get(_path(repo["id"], server.fetch.tip), params={"offset": offset, "limit": 50})
        item = resp.json()
        seen += [change["path"] for change in item["files"]]
        reasons.append(item.get("truncationReason"))
        if item["nextOffset"] is None:
            break
        offset = item["nextOffset"]
    assert len(seen) == len(set(seen)) == 5  # 一个文件都不丢
    assert "transport_limit" in reasons
    assert reasons[-1] is None  # 最后一页自然翻完
    body = await client.get(_path(repo["id"], server.fetch.tip), params={"offset": 0, "limit": 50})
    first_page = body.json()
    assert first_page["truncationReason"] == "transport_limit" and first_page["nextOffset"] is not None


async def test_commit_missing_remote_is_502_with_static_code() -> None:
    client, server, repo, _app = await _setup("commit-amdr")
    server.err_commit = True
    resp = await client.get(_path(repo["id"], "1" * 40))
    assert resp.status_code == 502
    assert resp.json()["code"] == "remote_commit_missing"


async def test_cooldown_retry_penetrates_with_refresh() -> None:
    """``?refresh=true`` 穿透一次取数路径的组合冷却（与版本变更集的显式重试同口径）。"""
    client, server, repo, _app = await _setup("commit-amdr")
    server.broken = True
    first = await client.get(_path(repo["id"], server.fetch.tip))
    assert first.status_code == 502 and first.json()["code"] == "remote_unreachable"
    server.broken = False
    cooling = await client.get(_path(repo["id"], server.fetch.tip))
    assert cooling.status_code == 502 and cooling.json()["code"] == "remote_unreachable"  # 冷却期内不再出站
    assert server.attempts == 1  # 探测失败那一次
    retried = await client.get(_path(repo["id"], server.fetch.tip), params={"refresh": "true"})
    assert retried.status_code == 200, retried.text
    assert server.attempts == 5


async def test_invalid_sha_is_400_without_outbound() -> None:
    client, server, repo, _app = await _setup("commit-amdr")
    posts, ls_refs, attempts = len(server.fetch.posts), server.ls_refs, server.attempts
    resp = await client.get(_path(repo["id"], "nothex"))
    assert resp.status_code == 400
    assert resp.json()["code"] == "invalid_commit_sha"
    assert (len(server.fetch.posts), server.ls_refs, server.attempts) == (posts, ls_refs, attempts)  # 零出站


async def test_repo_and_cross_project_are_404() -> None:
    client, server, repo, _app = await _setup("commit-amdr")
    missing = await client.get(_path("repo-nope", server.fetch.tip))
    assert missing.status_code == 404 and missing.json()["code"] == "repo_not_found"
    other_project = "ccp2"
    assert (await create_project(client, other_project)) == other_project
    other = (await client.post(f"/api/v1/projects/{other_project}/repos", json={"url": repo_url("r2")})).json()
    cross = await client.get(_path(other["id"], server.fetch.tip))  # 别的项目的仓库 id 放在本项目路径下
    assert cross.status_code == 404 and cross.json()["code"] == "repo_not_found"
    assert len(server.fetch.posts) == 0  # 404 全部零出站


async def test_unauthenticated_is_401() -> None:
    server = ApiGitServer("commit-amdr")
    app = make_app(server, require_auth=True)
    client = new_client(app)  # 不登录
    resp = await client.get(_path("repo", "1" * 40))
    assert resp.status_code == 401


async def test_permission_matrix_403_and_404() -> None:
    """成员但角色没有 ``project.view`` → 403（权限在项目可见性之前）；有 ``project.view`` 的非成员 → 404；
    都零出站（与版本变更集同一个权限点，docs/PROJECT-CONFIG.md §12）。"""
    client, server, repo, app = await _setup("commit-amdr")
    await provision(client, "ccp_blind", ["approval.view"], "ccp-blind@example.com")
    await provision(client, "ccp_out", ["project.view"], "ccp-out@example.com")
    assert (await client.post(f"{BASE}/members", json={"name": "ccp-blind"})).status_code == 200
    posts, ls_refs, attempts = len(server.fetch.posts), server.ls_refs, server.attempts
    blind = new_client(app)
    await blind.__aenter__()
    await login(blind, "ccp-blind@example.com", PWD)
    forbidden = await blind.get(_path(repo["id"], server.fetch.tip))
    await blind.__aexit__(None, None, None)
    assert forbidden.status_code == 403
    outsider = new_client(app)
    await outsider.__aenter__()
    await login(outsider, "ccp-out@example.com", PWD)
    hidden = await outsider.get(_path(repo["id"], server.fetch.tip))
    await outsider.__aexit__(None, None, None)
    assert hidden.status_code == 404 and hidden.json()["code"] == "project_not_found"
    assert (len(server.fetch.posts), server.ls_refs, server.attempts) == (posts, ls_refs, attempts)


async def test_oplog_records_once_and_never_the_diff(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """真的发起取数才记一条操作日志（命中缓存不记）；``detail`` 只有路径参数与查询串，diff 正文不进任何日志；
    这个 GET 不落 L1 快照。"""
    persisted: list[str] = []
    client, server, repo, app = await _setup("commit-amdr")
    monkeypatch.setattr(app.state.runtime, "persist_state", lambda: persisted.append("sync"))
    monkeypatch.setattr(app.state.runtime, "persist_state_async", lambda only=None: persisted.append("async"))
    good = await client.get(_path(repo["id"], server.fetch.tip))
    assert good.status_code == 200
    cached = await client.get(_path(repo["id"], server.fetch.tip))
    assert cached.status_code == 200
    failed = await client.get(_path(repo["id"], "not-a-sha"))  # 没进服务的 400 不记
    assert failed.status_code == 400
    rows = await _rows_for(client)
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "GET /api/v1/projects/{project_id}/repos/{repo_id}/commits/{sha}/changes"
    assert row["status"] == "success"
    detail = json.loads(row["detail"])
    assert detail["params"] == {"project_id": PROJECT, "repo_id": repo["id"], "sha": server.fetch.tip}
    assert "query" not in detail or set(detail.get("query") or {}) <= {"offset", "limit", "refresh"}
    assert PATCH_MARKER not in row["detail"]
    # 全表扫描：补丁正文与文件内容不出现在任何一行日志里
    everything = await client.get("/api/v1/security/oplogs", params={"size": 200})
    assert PATCH_MARKER not in everything.text
    assert persisted == []  # GET 不落 L1 快照


async def _rows_for(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    resp = await client.get("/api/v1/security/oplogs", params={"action": "/changes"})
    assert resp.status_code == 200, resp.text
    return [row for row in resp.json()["items"] if "commits" in row["path"]]


async def test_failure_is_logged_with_its_code() -> None:
    """发起过取数的失败同样留痕：结局是 failure 与错误码，正文仍然只有定位信息。"""
    client, server, repo, _app = await _setup("commit-amdr")
    server.err_commit = True
    resp = await client.get(_path(repo["id"], "2" * 40))
    assert resp.status_code == 502
    rows = await _rows_for(client)
    assert len(rows) == 1 and rows[0]["status"] == "failure"
    assert json.loads(rows[0]["detail"])["error"] == {"code": "remote_commit_missing"}
    assert "ERR" not in rows[0]["detail"]  # 远端返回的字节不进日志


async def test_archived_project_still_serves_commit_changes() -> None:
    client, server, repo, _app = await _setup("commit-amdr")
    assert (await client.post(f"{BASE}/archive")).status_code == 200
    resp = await client.get(_path(repo["id"], server.fetch.tip))
    assert resp.status_code == 200 and resp.json()["totals"]["files"] > 0
