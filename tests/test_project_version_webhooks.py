"""版本 Webhook 主动同步（「版本 × 仓库」各一条）：管理接口（开 / 重新生成 / 关）、公开入口的令牌认证、
后台同步与合并、留痕与清理。

全部不联网：出站走注入的 ``httpx.MockTransport`` 假 Git 服务端；后台同步用闸门（``GatedGit`` / ``_gate_io``）
钉死顺序、不靠 sleep。内存模式；Webhook 表在 PG 上的 upsert / purge / unlink 在
``tests/test_project_config_store_pg.py``。仓库级的 Webhook（``/api/v1/hooks/repos``、``/repos/{id}/hook``）
已下线：公开前缀只认 ``/api/v1/hooks/versions``，管理路由在 ``/versions/{id}/hooks/{repo_id}``。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from wharttest_contracts import AuditEventRecord, ServiceError
from wharttest_server.app import _PUBLIC_API_PREFIXES
from wharttest_services.git_refs import Commit
from wharttest_services.oplogs import derive_module, is_body_omitted_path
from wharttest_services.project_config import remote, service_hooks
from wharttest_services.project_config.service import CoreProjectConfigService
from wharttest_services.project_config.store import StoreUnavailable

from tests.test_project_config_contracts import (
    ADMIN_EMAIL,
    ADMIN_PWD,
    PWD,
    Clock,
    FakeGit,
    app_routes,
    create_project,
    fixed_now,
    login,
    make_app,
    new_client,
    provision,
    repo_url,
    running,
    sha,
)
from tests.test_project_config_delete_race import GatedGit, _gate_io

PROJECT = "hook"
BASE = f"/api/v1/projects/{PROJECT}"
REPOS = f"{BASE}/repos"
VERSIONS = f"{BASE}/versions"
HOOKS = "/api/v1/hooks/versions"
HOOK_TEMPLATE = "/api/v1/projects/{project_id}/versions/{version_id}/hooks/{repo_id}"
ACTION = "version.webhook.received"
NOW = "2026-11-26T10:00:00+00:00"  # fixed_now() 的时间戳（make_service 默认注入）
SECRET_RE = re.compile(r"^[0-9a-f]{64}$")
HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
MIB = 1024 * 1024


@asynccontextmanager
async def setup(fake: FakeGit, **overrides: Any) -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    app = make_app(fake, **overrides)
    async with new_client(app) as client:
        await create_project(client, PROJECT)
        yield client, app


class PinnedCommitLister:
    """假的 ``_commit_lister``：无论 ``want`` 是什么都回「want 这一条提交」（``depth=1`` 的回包）——
    锁定前的库存提交确认（WHTEST-1081）只要求远端还有这个提交。"""

    def __call__(self, url: str, *, want: str, depth: int, **kwargs: Any) -> Any:
        commit = Commit(
            want, (), "Ada", "ada@example.com", 1_700_000_000, 0, "Ada", "ada@example.com", 1_700_000_000, 0, "pinned"
        )
        return remote.RangeChanges((commit,), (), False)


def _service(app: Any) -> CoreProjectConfigService:
    return app.state.runtime.core.project_config


async def _drain(app: Any) -> None:
    """等全部 Webhook 后台任务结束：直接 gather 任务集合，不靠 sleep。"""
    tasks = [task for task in _service(app)._background if not task.done()]  # noqa: SLF001
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks), 15)


async def _created(client: httpx.AsyncClient, name: str = "api", **body: Any) -> dict[str, Any]:
    resp = await client.post(REPOS, json={"url": repo_url(name), **body})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _anchored(
    client: httpx.AsyncClient, name: str = "api", version_name: str = "v1", ref: str = "main"
) -> tuple[dict[str, Any], dict[str, Any]]:
    """一个仓库 + 锚定它的进行中版本（Webhook 只对「版本里的锚点仓库」开放）。"""
    repo = await _created(client, name)
    resp = await client.post(VERSIONS, json={"name": version_name, "anchors": [{"repoId": repo["id"], "ref": ref}]})
    assert resp.status_code == 201, resp.text
    return repo, resp.json()


async def _enable(client: httpx.AsyncClient, version_id: str, repo_id: str) -> tuple[dict[str, Any], str]:
    resp = await client.post(f"{VERSIONS}/{version_id}/hooks/{repo_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body["hook"], body["secret"]


def _hook_id(hook: dict[str, Any]) -> str:
    return hook["url"].rsplit("/", 1)[1]


def _outbound(fake: FakeGit) -> int:
    return len(fake.requests)


# ----------------------------------------------------------------------
# 管理接口
# ----------------------------------------------------------------------


async def test_hook_management_lifecycle_and_the_plaintext_appears_once() -> None:
    fake = FakeGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, app):
        store = _service(app)._store
        repo, version = await _anchored(client)
        path = f"{VERSIONS}/{version['id']}/hooks/{repo['id']}"
        assert (version["anchors"][0]["hookEnabled"], version["anchors"][0]["hookUrl"]) == (False, None)
        assert (await client.delete(path)).status_code == 200  # 没开过也能关：幂等

        first = await client.post(path)
        assert first.status_code == 200, first.text
        hook, secret = first.json()["hook"], first.json()["secret"]
        assert set(first.json()) == {"hook", "secret"} and set(hook) == {"enabled", "url", "createdAt"}
        assert (hook["enabled"], hook["createdAt"]) == (True, NOW)
        hook_id = hook["url"].removeprefix(f"{HOOKS}/")
        assert hook["url"] == f"{HOOKS}/{hook_id}" and HEX32_RE.match(hook_id)
        assert SECRET_RE.match(secret)
        stored = store.find_hook(hook_id)
        assert stored is not None and stored["secret_hash"] == hashlib.sha256(secret.encode()).hexdigest()
        assert stored["secret_hash"] != secret and stored["created_by"] == "u-admin"
        assert (stored["version_id"], stored["repo_id"], stored["last_received_at"]) == (version["id"], repo["id"], None)
        anchors = (await client.get(VERSIONS)).json()["items"][0]["anchors"]
        assert [item["hookUrl"] for item in anchors] == [hook["url"]]

        # 重新生成：新地址、新令牌；旧地址立刻失效；仍然只有一行
        second = await client.post(path)
        secret2, hook2 = second.json()["secret"], second.json()["hook"]
        assert hook2["url"] != hook["url"] and secret2 != secret
        assert store.find_hook(hook_id) is None and len(store.list_hooks("t-1", PROJECT)) == 1
        anchors = (await client.get(VERSIONS)).json()["items"][0]["anchors"]
        assert (anchors[0]["hookEnabled"], anchors[0]["hookUrl"]) == (True, hook2["url"])
        old = await client.post(hook["url"], headers={"X-Webhook-Token": secret})
        assert (old.status_code, old.json()["code"]) == (401, "webhook_unauthorized")

        # 另一个仓库（同为锚点）可以各开一条：互不影响
        other = await _created(client, "web")
        await client.put(f"{VERSIONS}/{version['id']}", json={"anchors": [
            {"repoId": repo["id"], "ref": "main"}, {"repoId": other["id"], "ref": "main"},
        ]})
        hook_web, secret_web = await _enable(client, version["id"], other["id"])
        assert hook_web["url"] != hook2["url"] and secret_web != secret2
        assert len(store.list_hooks("t-1", PROJECT)) == 2

        assert (await client.delete(path)).json() == {"enabled": False}
        anchors = (await client.get(VERSIONS)).json()["items"][0]["anchors"]
        assert [(a["repoId"], a["hookEnabled"], a["hookUrl"]) for a in anchors] == [
            (repo["id"], False, None),
            (other["id"], True, hook_web["url"]),
        ]
        assert (await client.delete(path)).status_code == 200

        # 明文只在开 / 重新生成的响应里出现一次：操作日志的任何一行都不含它们
        rows = (await client.get("/api/v1/security/oplogs")).json()["items"]
        text = json.dumps(rows, ensure_ascii=False)
        for plain in (secret, secret2, secret_web):
            assert plain not in text
        assert {row["action"] for row in rows if row["path"] == path} == {
            f"POST {HOOK_TEMPLATE}",
            f"DELETE {HOOK_TEMPLATE}",
        }


async def test_enable_requires_an_active_version_and_an_anchored_repo() -> None:
    fake = FakeGit()
    fake.stub("api")
    fake.stub("api2")
    fake.stub("web")
    async with setup(fake) as (client, _app):
        repo, version = await _anchored(client)
        other = await _created(client, "api2")  # 在项目里、不是这个版本的锚点
        # 版本不存在 → 404
        missing = await client.post(f"{VERSIONS}/ver-missing/hooks/{repo['id']}")
        assert (missing.status_code, missing.json()["code"]) == (404, "version_not_found")
        # 仓库不在项目里 → 404
        gone = await client.post(f"{VERSIONS}/{version['id']}/hooks/repo-missing")
        assert (gone.status_code, gone.json()["code"]) == (404, "repo_not_found")
        # 在项目里但不是这个版本的锚点 → 400（静态文案）
        stray = await client.post(f"{VERSIONS}/{version['id']}/hooks/{other['id']}")
        assert (stray.status_code, stray.json()["code"]) == (400, "hook_repo_not_anchored")
        assert stray.json()["message"] == "这个仓库不是该版本的锚点"
        # 边界：仓库是别的版本的锚点、不是这个版本的——同一个 400
        repo2, v2 = await _anchored(client, "web", "v2")
        stray2 = await client.post(f"{VERSIONS}/{version['id']}/hooks/{repo2['id']}")
        assert (stray2.status_code, stray2.json()["code"]) == (400, "hook_repo_not_anchored")
        # 只对进行中的版本开放：锁定后 409
        assert (await client.post(f"{VERSIONS}/{version['id']}/lock")).status_code == 200
        locked = await client.post(f"{VERSIONS}/{version['id']}/hooks/{repo['id']}")
        assert (locked.status_code, locked.json()["code"]) == (409, "version_state_conflict")
        delete_locked = await client.delete(f"{VERSIONS}/{version['id']}/hooks/{repo['id']}")
        assert (delete_locked.status_code, delete_locked.json()) == (200, {"enabled": False})
        # 形态不合法的 id：404，不进存储
        for method in ("post", "delete"):
            resp = await getattr(client, method)(f"{VERSIONS}/ver%00x/hooks/{repo['id']}")
            assert (resp.status_code, resp.json()["code"]) == (404, "version_not_found")
            resp = await getattr(client, method)(f"{VERSIONS}/{version['id']}/hooks/repo%00x")
            assert (resp.status_code, resp.json()["code"]) == (404, "repo_not_found")
        assert _service(_app)._store.list_hooks("t-1", PROJECT) == []


async def test_hook_management_permission_matrix() -> None:
    fake = FakeGit()
    for name in ("h-viewer", "h-repo", "h-ver", "h-write", "h-out", "h-archived"):
        fake.stub(name)
    app = make_app(fake, require_auth=True)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        await create_project(admin, "hook-archived")
        viewer = await provision(admin, "hook_viewer", ["project.view"], "hook-viewer@example.com")
        repo_mgr = await provision(admin, "hook_repo", ["project.view", "project.repo.manage"], "hook-repo@example.com")
        ver_mgr = await provision(admin, "hook_ver", ["project.view", "project.version.manage"], "hook-ver@example.com")
        writer = await provision(admin, "hook_write", ["project.view", "project.write"], "hook-write@example.com")
        await provision(admin, "hook_out", ["project.view", "project.version.manage"], "hook-out@example.com")
        for name in (viewer, repo_mgr, ver_mgr, writer):
            assert (await admin.post(f"{BASE}/members", json={"name": name})).status_code == 200
        assert (await admin.post("/api/v1/projects/hook-archived/members", json={"name": writer})).status_code == 200
        await _created(admin, "h-archived")
        archived_version = (await admin.post(
            "/api/v1/projects/hook-archived/versions", json={"name": "v-arch"}
        )).json()
        assert (await admin.post("/api/v1/projects/hook-archived/archive")).status_code == 200
        repo = await _created(admin, "h-repo")
        version = (await admin.post(
            f"{VERSIONS}", json={"name": "v1", "anchors": [{"repoId": repo["id"], "ref": "main"}]}
        )).json()

        async def calls(client: httpx.AsyncClient, base: str, version_id: str, repo_id: str) -> list[tuple[int, str]]:
            out = []
            for method in ("post", "delete"):
                resp = await getattr(client, method)(f"{base}/versions/{version_id}/hooks/{repo_id}")
                code = str(resp.json().get("code") or ("ok-" if resp.status_code == 200 else ""))
                out.append((resp.status_code, code))
            return out

        denied, ok, missing = (403, "permission_denied"), (200, "ok-"), (404, "repo_not_found")
        async with (
            new_client(app) as view,
            new_client(app) as repo_client,
            new_client(app) as ver_client,
            new_client(app) as write,
            new_client(app) as out,
        ):
            await login(view, "hook-viewer@example.com", PWD)
            await login(repo_client, "hook-repo@example.com", PWD)
            await login(ver_client, "hook-ver@example.com", PWD)
            await login(write, "hook-write@example.com", PWD)
            await login(out, "hook-out@example.com", PWD)
            assert await calls(view, BASE, version["id"], repo["id"]) == [denied] * 2  # 只读
            assert await calls(repo_client, BASE, version["id"], repo["id"]) == [denied] * 2  # 仓库权限不含版本
            assert await calls(ver_client, BASE, version["id"], repo["id"]) == [ok, ok]
            assert await calls(write, BASE, version["id"], repo["id"]) == [ok, ok]  # project.write 是超集
            assert await calls(out, BASE, version["id"], repo["id"]) == [(404, "project_not_found")] * 2  # 非成员
            assert await calls(write, "/api/v1/projects/hook-archived", archived_version["id"], repo["id"]) == [
                (400, "project_archived")
            ] * 2
            # 仓库不存在 / 形态不合法：404 repo_not_found，不进存储
            assert await calls(ver_client, BASE, version["id"], "repo-missing") == [missing] * 2
            for method in ("post", "delete"):
                resp = await getattr(ver_client, method)(f"{VERSIONS}/{version['id']}/hooks/repo%00x")
                assert (resp.status_code, resp.json()["code"]) == missing
        # ver_client 的两次开 / 关最后留在关闭态
        assert _service(app)._store.list_hooks("t-1", PROJECT) == []


# ----------------------------------------------------------------------
# 公开入口：认证
# ----------------------------------------------------------------------


async def test_webhook_auth_matrix() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        repo, version = await _anchored(client)
        hook, secret = await _enable(client, version["id"], repo["id"])
        url = hook["url"]
        async with new_client(app) as caller:
            # 两种头各自单独正确都放行（两次之间等上一次的后台同步结束，否则第二次按在途合并）
            for header in ("X-Webhook-Token", "X-Gitlab-Token"):
                await _drain(app)
                resp = await caller.post(url, headers={header: secret})
                assert (resp.status_code, resp.json()) == (202, {"accepted": True, "coalesced": False}), resp.text
            await _drain(app)
            both = await caller.post(url, headers={"X-Webhook-Token": "wrong", "X-Gitlab-Token": secret})
            assert (both.status_code, both.json()["accepted"]) == (202, True)  # 任一匹配即可
            payload = json.dumps({"object_kind": "push", "ref": "refs/heads/main", "secret": "leak-me"}).encode()
            gitlab = await caller.post(url, content=payload, headers={"Content-Type": "application/json", "X-Gitlab-Token": secret})
            assert gitlab.status_code == 202  # 不解析报文也能触发
            await _drain(app)
            assert _service(app)._store.get_repo("t-1", PROJECT, repo["id"])["sync_status"] == "ok"  # noqa: SLF001

            unauthorized = (401, "webhook_unauthorized", "Webhook 令牌无效")
            for resp in (
                await caller.post(url, headers={"X-Webhook-Token": "wrong-token-value"}),
                await caller.post(url),  # 两种头都没带
                await caller.post(url, headers={"X-Webhook-Token": ""}, content=payload),  # 空头等于没带
                await caller.post(f"{HOOKS}/{'0' * 32}", headers={"X-Webhook-Token": "whatever"}),  # 不存在的 hook id
                await caller.post(f"{HOOKS}/not-an-id", headers={"X-Gitlab-Token": "whatever"}),
                await caller.post(f"{HOOKS}/with%00nul", headers={"X-Webhook-Token": secret}),  # 形态不合法
            ):
                assert (resp.status_code, resp.json()["code"], resp.json()["message"]) == unauthorized, resp.text
                assert "wrong-token-value" not in resp.text and "whatever" not in resp.text
            # 令牌对、报文超过 1 MiB：413，静态文案；恰好 1 MiB 放行
            too_big = await caller.post(url, content=b"x" * (MIB + 1), headers={"X-Webhook-Token": secret})
            assert (too_big.status_code, too_big.json()["code"], too_big.json()["message"]) == (
                413,
                "webhook_too_large",
                "请求体超过 1 MiB",
            )
            assert (await caller.post(url, content=b"x" * MIB, headers={"X-Webhook-Token": secret})).status_code == 202
            # 令牌不对时不读正文：巨大的报文也只回 401
            bad = await caller.post(url, content=b"x" * (MIB + 1), headers={"X-Webhook-Token": "no"})
            assert bad.status_code == 401
        await _drain(app)
        # 非 POST：没有路由（SPA 兜底按 /api 回 404，或 405），不会触发同步
        before = _outbound(fake)
        async with new_client(app) as caller:
            for method in ("get", "put", "delete", "patch"):
                resp = await getattr(caller, method)(url, headers={"X-Webhook-Token": secret})
                assert resp.status_code in (404, 405), (method, resp.status_code)
            assert (await caller.get(f"{url}/x")).status_code == 404
        await _drain(app)
        assert _outbound(fake) == before


async def test_public_allowlist_admits_only_the_hook_post() -> None:
    fake = FakeGit()
    fake.stub("api")
    app = make_app(fake, require_auth=True)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        repo = await _created(admin)
        version = (await admin.post(
            f"{VERSIONS}", json={"name": "v1", "anchors": [{"repoId": repo["id"], "ref": "main"}]}
        )).json()
        hook, secret = await _enable(admin, version["id"], repo["id"])
    assert "/api/v1/hooks/" in _PUBLIC_API_PREFIXES
    assert sorted(
        (method, route.path)
        for route in app_routes(app)
        if getattr(route, "path", "").startswith("/api/v1/hooks")
        for method in getattr(route, "methods", None) or ()
        if method not in ("HEAD", "OPTIONS")
    ) == [("POST", "/api/v1/hooks/versions/{hook_id}")]
    assert derive_module("/api/v1/hooks/versions/x") == "projects"
    # 没有登录态、没有会话 Cookie：令牌对了照样 202；别的路径 / 别的 method 没有路由
    async with new_client(app) as anonymous:
        before = _outbound(fake)
        resp = await anonymous.post(hook["url"], headers={"X-Webhook-Token": secret})
        assert (resp.status_code, resp.json()) == (202, {"accepted": True, "coalesced": False}), resp.text
        await _drain(app)
        assert _outbound(fake) == before + 2 and _service(app)._store.get_repo("t-1", PROJECT, repo["id"])[  # noqa: SLF001
            "sync_status"
        ] == "ok"
        assert (await anonymous.get(hook["url"])).status_code in (404, 405)  # 只注册了 POST：GET 不触发任何东西
        # 子路径 / 上一级没有路由：SPA 兜底只接 GET，POST 落到它就是 405——同样什么都不触发
        assert (await anonymous.post(f"{HOOKS}/{_hook_id(hook)}/x", headers={"X-Webhook-Token": secret})).status_code in (404, 405)
        assert (await anonymous.post("/api/v1/hooks/versions", headers={"X-Webhook-Token": secret})).status_code in (404, 405)
        await _drain(app)
        assert _outbound(fake) == before + 2


# ----------------------------------------------------------------------
# 留痕
# ----------------------------------------------------------------------


async def test_webhook_calls_are_logged_anonymously_without_token_or_body(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        repo, version = await _anchored(client)
        hook, secret = await _enable(client, version["id"], repo["id"])
        recorded: list[dict[str, Any]] = []
        original = app.state.runtime.core.oplogs.record_async

        async def spy(**kwargs: Any) -> None:
            if kwargs.get("action") == ACTION:
                recorded.append(kwargs)
            await original(**kwargs)

        monkeypatch.setattr(app.state.runtime.core.oplogs, "record_async", spy)
        payload = json.dumps({"object_kind": "push", "secret": "leak-me-body", "message": "pushed"}).encode()
        async with new_client(app) as caller:
            ok = await caller.post(
                hook["url"],
                content=payload,
                headers={"Content-Type": "application/json", "X-Gitlab-Token": secret},
            )
            assert ok.status_code == 202
            denied = await caller.post(
                hook["url"], content=payload, headers={"Content-Type": "application/json", "X-Webhook-Token": "bad"}
            )
            assert denied.status_code == 401
            assert (await caller.post(hook["url"], content=b"x" * (MIB + 1), headers={"X-Webhook-Token": secret})).status_code == 413
        await _drain(app)
        assert is_body_omitted_path(hook["url"]) and is_body_omitted_path("/api/v1/hooks/versions/abc")
        assert [(row["status"], row["status_code"]) for row in recorded] == [("success", 202), ("failure", 401), ("failure", 413)]
        for row in recorded:
            assert row["anonymous"] is True and row["actor"] == "anonymous" and row["module"] == "projects"
            assert row["action"] == ACTION and row["path"] == hook["url"]
            assert secret not in json.dumps(row["detail"]) and "leak-me-body" not in json.dumps(row["detail"])
            assert "request" not in row["detail"]
        assert recorded[0]["tenant_id"] == "t-1"
        assert recorded[0]["detail"] == {"versionId": version["id"], "repoId": repo["id"], "result": "queued"}
        assert recorded[1]["detail"] == {"error": {"code": "webhook_unauthorized"}}  # 认证没过：没有定位可记
        assert recorded[2]["detail"] == {
            "error": {"code": "webhook_too_large"},
            "versionId": version["id"],
            "repoId": repo["id"],
        }
        rows = (await client.get("/api/v1/security/oplogs")).json()["items"]
        logged = [row for row in rows if row["action"] == ACTION]  # 列表最新在前
        assert [row["status"] for row in logged] == ["failure", "failure", "success"]
        assert logged[-1]["actor"] == "anonymous" and logged[-1]["module"] == "projects"
        text = json.dumps(rows, ensure_ascii=False)
        assert secret not in text and "leak-me-body" not in text and "pushed" not in text


async def test_every_outcome_after_auth_is_logged_including_the_503_from_queueing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """留痕的完整性：认证通过之后排队阶段抛出的 ``ServiceError``（这里是读表不可用的 503）与「版本已不在 /
    仓库已解除」的 202 ``skipped`` 都要写匿名操作日志；503 之后在途占位必须交还，下一次通知照常排队。"""
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        repo, version = await _anchored(client)
        hook, secret = await _enable(client, version["id"], repo["id"])
        service = _service(app)
        # 仓库已解除、hook 没清掉的残留（降级状态下删项目的那条路径）：版本行已不在 → skipped
        ghost_token = "ghost-token"
        ghost_id = "f" * 32
        service._store.put_hook(  # noqa: SLF001
            {
                "id": ghost_id,
                "tenant_id": "t-1",
                "project_id": PROJECT,
                "version_id": "ghost-ver",
                "repo_id": "ghost",
                "secret_hash": hashlib.sha256(ghost_token.encode()).hexdigest(),
                "created_by": "u-1",
                "created_at": NOW,
                "last_received_at": None,
            }
        )
        recorded: list[dict[str, Any]] = []
        original_record = app.state.runtime.core.oplogs.record_async

        async def spy(**kwargs: Any) -> None:
            if kwargs.get("action") == ACTION:
                recorded.append(kwargs)
            await original_record(**kwargs)

        monkeypatch.setattr(app.state.runtime.core.oplogs, "record_async", spy)
        original_io = service._io  # noqa: SLF001

        async def broken_io(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
            if getattr(fn, "__name__", "") == "get_version":
                raise StoreUnavailable("connection refused")  # _guarded → 503 project_config_unavailable
            return await original_io(fn, *args, **kwargs)

        monkeypatch.setattr(service, "_io", broken_io)
        async with new_client(app) as caller:
            unavailable = await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            assert (unavailable.status_code, unavailable.json()["code"]) == (503, "project_config_unavailable")
            assert service._hook_syncing == set() and service._background == set(), "503：占位交还、没有排上队"  # noqa: SLF001
            monkeypatch.setattr(service, "_io", original_io)
            skipped = await caller.post(f"{HOOKS}/{ghost_id}", headers={"X-Webhook-Token": ghost_token})
            assert (skipped.status_code, skipped.json()) == (202, {"accepted": True, "coalesced": False}), skipped.text
            queued = await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            assert (queued.status_code, queued.json()) == (202, {"accepted": True, "coalesced": False}), queued.text
            await _drain(app)
        assert [(row["status"], row["status_code"], row["detail"]) for row in recorded] == [
            (
                "failure",
                503,
                {"error": {"code": "project_config_unavailable"}, "versionId": version["id"], "repoId": repo["id"]},
            ),
            ("success", 202, {"versionId": "ghost-ver", "repoId": "ghost", "result": "skipped"}),
            ("success", 202, {"versionId": version["id"], "repoId": repo["id"], "result": "queued"}),
        ]
        for row in recorded:
            assert row["anonymous"] is True and row["actor"] == "anonymous" and row["tenant_id"] == "t-1"
            assert secret not in json.dumps(row["detail"]) and ghost_token not in json.dumps(row["detail"])
            assert "connection refused" not in json.dumps(row["detail"])


async def test_webhook_success_persists_only_the_audit_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """公开入口的 202 不落整份 L1 快照：路由只写操作日志、触发的同步直写 core_project_* 表，都不是 L1 服务状态，高频
    通知下每次成功都整份落盘是纯浪费；但中间件为写请求记的 core.audit 审计事件只靠快照落库，所以成功后只落 audit
    这一个命名空间（``persist_state_async(only="audit")``）。判定独立于只读出网 POST 的那组后缀（锁在
    tests/test_project_config_contracts.py），按 Webhook 前缀；审计与路由显式的留痕照常。真实落盘与重启恢复在
    tests/test_project_config_app_pg.py。"""
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        persisted: list[str] = []

        async def _persist_async(*, only: str | None = None) -> None:
            persisted.append(only or "all")

        # 同步入口一并换成探针：不论中间件走哪个入口，「普通写请求整份落一次、Webhook 的 202 只落 audit」都必须成立。
        monkeypatch.setattr(
            app.state.runtime, "persist_state", lambda *, only=None: persisted.append(only or "all")
        )
        monkeypatch.setattr(app.state.runtime, "persist_state_async", _persist_async)
        repo, version = await _anchored(client)
        hook, secret = await _enable(client, version["id"], repo["id"])
        assert persisted == ["all", "all", "all"], "探针有效：建仓库 / 建版本 / 开 Webhook 三次普通写请求各整份落一次盘"
        persisted.clear()
        async with new_client(app) as caller:
            resp = await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            assert resp.status_code == 202, resp.text
            await _drain(app)
            assert persisted == ["audit"], "Webhook 的 202 只落 audit、不整份落盘（后台同步跑完也没有）"
        audited = [
            e.resource
            for e in app.state.runtime.core.audit.list_events()
            if e.resource == hook["url"]
        ]
        assert audited == [hook["url"]], "审计照常记一条"
        rows = (await client.get("/api/v1/security/oplogs")).json()["items"]
        assert [(row["action"], row["status"]) for row in rows if row["path"] == hook["url"]] == [
            (ACTION, "success")
        ]


async def test_webhook_audit_events_are_anonymous_and_belong_to_the_hook_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """中间件为写请求记的 ``core.audit`` 审计事件不能记到回落出来的默认管理员名下：公开入口没有请求级身份上下文，
    ``current_user_id`` / ``current_tenant_id`` 读到的是 ``u-admin`` / ``t-1``，外部匿名探测在安全审计里就成了管理员的操作。
    actor 一律 ``anonymous``；租户取 hook 行的（认证通过后由路由写进请求级 state），认证失败 / 没进处理器时没有可归属的
    租户，用默认租户。处理器里未捕获的崩溃走中间件的异常分支，口径相同。"""
    fake = FakeGit()
    fake.stub("api")
    app = make_app(fake, require_auth=True)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, PROJECT)
        repo, version = await _anchored(admin)
        hook, secret = await _enable(admin, version["id"], repo["id"])
        url = hook["url"]
        # 别的租户的 hook 行（版本已不在的残留）：令牌对了照样 202，审计事件归它自己的租户
        other_token, other_id = "other-tenant-token", "e" * 32
        _service(app)._store.put_hook(  # noqa: SLF001
            {
                "id": other_id,
                "tenant_id": "t-9",
                "project_id": PROJECT,
                "version_id": "ghost-ver",
                "repo_id": "ghost",
                "secret_hash": hashlib.sha256(other_token.encode()).hexdigest(),
                "created_by": "u-1",
                "created_at": NOW,
                "last_received_at": None,
            }
        )
        other_url = f"{HOOKS}/{other_id}"

        def audited() -> list[AuditEventRecord]:
            return [
                e
                for e in app.state.runtime.core.audit.list_events(limit=1000)
                if e.resource in (url, other_url)
            ]

        async with new_client(app) as caller:
            denied = await caller.post(url, headers={"X-Webhook-Token": "wrong"})
            accepted = await caller.post(url, headers={"X-Webhook-Token": secret})
            too_big = await caller.post(url, content=b"x" * (MIB + 1), headers={"X-Webhook-Token": secret})
            other = await caller.post(other_url, headers={"X-Webhook-Token": other_token})
            probe = await caller.put(url, headers={"X-Webhook-Token": secret})
            assert (denied.status_code, accepted.status_code, too_big.status_code, other.status_code) == (
                401,
                202,
                413,
                202,
            )
            assert probe.status_code in (404, 405)

            def exploded(*args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("hook handler exploded")

            monkeypatch.setattr(_service(app), "trigger_webhook_sync", exploded)
            with pytest.raises(RuntimeError, match="hook handler exploded"):
                await caller.post(url, headers={"X-Webhook-Token": secret})
            await _drain(app)
        assert [(e.action, e.actor, e.tenant_id, e.decision, e.reason) for e in audited()] == [
            (f"POST {url}", "anonymous", "t-1", "deny", "status=401"),  # 认证失败：没有可归属的租户
            (f"POST {url}", "anonymous", "t-1", "allow", "status=202"),
            (f"POST {url}", "anonymous", "t-1", "deny", "status=413"),
            (f"POST {other_url}", "anonymous", "t-9", "allow", "status=202"),
            (f"PUT {url}", "anonymous", "t-1", "deny", f"status={probe.status_code}"),
            (f"POST {url}", "anonymous", "t-1", "deny", "status=500"),
        ]
        dumped = json.dumps([e.model_dump() for e in audited()], ensure_ascii=False)
        assert secret not in dumped and other_token not in dumped and "wrong" not in dumped


async def test_unrouted_probes_on_the_hook_prefix_are_logged_anonymously_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Webhook 前缀上没进处理器的探测（GET 回 404、别的 method 回 405）由中间件各补一条匿名 failure；进了处理器的
    结局（401 / 202）只由路由记一次、中间件不双记。404 / 405 只在这个前缀上补：别处公开路径的 404 可能是处理器抛的
    且路由内已留痕（SSO 登录，见 tests/test_operation_logs.py）。"""
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        repo, version = await _anchored(client)
        hook, secret = await _enable(client, version["id"], repo["id"])
        recorded: list[dict[str, Any]] = []
        original = app.state.runtime.core.oplogs.record_async

        async def spy(**kwargs: Any) -> None:
            if str(kwargs.get("path", "")).startswith(HOOKS):
                recorded.append(kwargs)
            await original(**kwargs)

        monkeypatch.setattr(app.state.runtime.core.oplogs, "record_async", spy)
        async with new_client(app) as caller:
            # 进了处理器：路由自己记（action = version.webhook.received），中间件不再补
            denied = await caller.post(hook["url"], headers={"X-Webhook-Token": "wrong"})
            assert denied.status_code == 401
            accepted = await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            assert accepted.status_code == 202
            await _drain(app)
            before = _outbound(fake)
            # 没进处理器：中间件补匿名记录（action = 方法 + 路由模板），每个结局恰好一条
            probes: list[tuple[str, str, int]] = []
            for method in ("get", "put", "delete", "patch"):
                resp = await getattr(caller, method)(
                    hook["url"], headers={"X-Webhook-Token": secret}
                )
                assert resp.status_code in (404, 405), (method, resp.status_code)
                probes.append((method.upper(), hook["url"], resp.status_code))
            sub = await caller.get(f"{hook['url']}/x")
            assert sub.status_code == 404
            probes.append(("GET", f"{hook['url']}/x", sub.status_code))
            bare = await caller.post(HOOKS, headers={"X-Webhook-Token": secret})
            assert bare.status_code in (404, 405)
            probes.append(("POST", HOOKS, bare.status_code))
        await _drain(app)
        assert _outbound(fake) == before, "探测不触发任何出站"
        by_route = [row for row in recorded if row["action"] == ACTION]
        by_middleware = [row for row in recorded if row["action"] != ACTION]
        assert [(row["status_code"], row["anonymous"]) for row in by_route] == [
            (401, True),
            (202, True),
        ]
        logged = [
            (row["action"].split(" ", 1)[0], row["path"], row["status_code"])
            for row in by_middleware
        ]
        assert logged == probes
        for row in by_middleware:
            assert row["anonymous"] is True and row["actor"] == "anonymous"
            assert row["status"] == "failure" and row["module"] == "projects"
            assert secret not in json.dumps(row["detail"])


# ----------------------------------------------------------------------
# 后台同步：恰好一次、合并、冷却、丢弃
# ----------------------------------------------------------------------


async def test_webhook_sync_runs_exactly_once_in_the_background() -> None:
    fake = GatedGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, app):
        repo, version = await _anchored(client)
        # 另一个仓库锚在别的版本里：这条 hook 只同步自己版本的仓库
        sibling, sibling_version = await _anchored(client, "web", "v-sib")
        gate = fake.gate("api")  # 此后对该仓库的出站停在闸口
        fake.repos["api"].advance("main", sha("b"))
        hook, secret = await _enable(client, version["id"], repo["id"])
        sibling_before = {a["sha"] for a in sibling_version["anchors"]}
        async with new_client(app) as caller:
            first = await caller.post(hook["url"], headers={"X-Webhook-Token": secret}, content=b"{}")
            assert (first.status_code, first.json()) == (202, {"accepted": True, "coalesced": False}), first.text
            await gate.parked()  # 后台任务已停在 sync_version 的出站解析里
            # 在途（Webhook 自己）：合并，不重复排队；再次触发的同步撞上同一个在途登记：409
            before = _outbound(fake)
            second = await caller.post(hook["url"], headers={"X-Gitlab-Token": secret})
            assert (second.status_code, second.json()) == (202, {"accepted": True, "coalesced": True})
            with pytest.raises(ServiceError) as excinfo:
                await _service(app).sync_version("t-1", PROJECT, version["id"])
            assert (excinfo.value.code, excinfo.value.http_status) == ("sync_in_progress", 409)
            gate.release()
            await _drain(app)
            assert _outbound(fake) == before + 2, "恰好一次解析（info/refs + upload-pack），且只有本版本的仓库"
        row = (await client.get(REPOS)).json()["items"]
        assert next(item for item in row if item["id"] == repo["id"])["syncStatus"] == "ok"
        anchors = {item["name"]: item for item in (await client.get(VERSIONS)).json()["items"]}
        assert [(a["ref"], a["sha"]) for a in anchors["v1"]["anchors"]] == [("refs/heads/main", sha("b"))]
        assert {a["sha"] for a in anchors["v-sib"]["anchors"]} == sibling_before, "别的版本不受影响"
        assert version["anchors"][0]["sha"] == sha("a")
        rows = (await client.get("/api/v1/security/oplogs")).json()["items"]
        results = [json.loads(row["detail"])["result"] for row in rows if row["action"] == ACTION]  # 最新在前
        assert results == ["coalesced", "queued"]
        # 冷却中：不排队（显式同步的穿透不被消耗）。远端连不上 → remote_unreachable → 组合冷却 60 秒
        fake.repos["api"].mode = "down"
        failed = await _service(app).sync_version("t-1", PROJECT, version["id"])
        assert failed["results"][0]["error"]["code"] == "remote_unreachable"
        before = _outbound(fake)
        async with new_client(app) as caller:
            cooling = await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            assert (cooling.status_code, cooling.json()) == (202, {"accepted": True, "coalesced": True})
            await _drain(app)
            assert _outbound(fake) == before, "冷却中零出站"
        recovered = await _service(app).sync_version("t-1", PROJECT, version["id"])
        assert recovered["results"][0]["error"]["code"] == "remote_unreachable", "显式身份才穿透；Webhook 没有消耗它"
        assert _outbound(fake) == before + 1, "连不上的解析只有一次 GET"


async def test_webhook_is_skipped_when_the_version_leaves_active() -> None:
    """版本锁定（离开进行中）后到来的通知：仍算收到、仍回 202，但不排队、零出站。"""
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        repo, version = await _anchored(client)
        hook, secret = await _enable(client, version["id"], repo["id"])
        fake.repos["api"].advance("main", sha("b"))
        _service(app)._outbound._commit_lister = PinnedCommitLister()  # 锁定前的库存提交确认（WHTEST-1081）
        assert (await client.post(f"{VERSIONS}/{version['id']}/lock")).status_code == 200
        before = _outbound(fake)
        async with new_client(app) as caller:
            resp = await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            assert (resp.status_code, resp.json()) == (202, {"accepted": True, "coalesced": False})
        await _drain(app)
        assert _outbound(fake) == before, "非进行中：不排队、零出站"
        rows = (await client.get("/api/v1/security/oplogs")).json()["items"]
        detail = next(json.loads(row["detail"]) for row in rows if row["action"] == ACTION)
        assert detail["result"] == "skipped"
        assert _service(app)._syncing == set() and _service(app)._hook_syncing == set()  # noqa: SLF001


async def test_webhook_resumes_after_the_cooldown_expires() -> None:
    clock = Clock()
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake, clock=clock) as (client, app):
        repo, version = await _anchored(client)
        hook, secret = await _enable(client, version["id"], repo["id"])
        fake.repos["api"].mode = "down"  # 连不上 → remote_unreachable → 组合冷却（没带凭据的 401 是确定性答案，不冷却）
        failed = await _service(app).sync_version("t-1", PROJECT, version["id"])
        assert failed["results"][0]["error"]["code"] == "remote_unreachable"
        before = _outbound(fake)
        async with new_client(app) as caller:
            parked = await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            assert parked.json() == {"accepted": True, "coalesced": True}
            await _drain(app)
            assert _outbound(fake) == before
            clock.now += remote.COMBO_COOLDOWN_S + 1
            fake.repos["api"].mode = "ok"
            resumed = await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            assert resumed.json() == {"accepted": True, "coalesced": False}
            await _drain(app)
            assert _outbound(fake) == before + 2
        row = next(item for item in (await client.get(REPOS)).json()["items"] if item["id"] == repo["id"])
        assert row["syncStatus"] == "ok"


def test_breaker_cooling_peeks_without_consuming_the_explicit_penetration() -> None:
    clock = Clock()
    breaker = remote.Breaker(clock)
    target = remote.target_for("k", repo_url("api"), None)
    assert breaker.cooling(target) is False
    breaker.record(target, "remote_unreachable")
    assert breaker.cooling(target) is True
    assert breaker.admit(target, explicit=True) is None, "cooling() 只看不改：显式同步的穿透仍在"
    assert breaker.admit(target, explicit=True) is not None, "穿透只有一次"
    assert breaker.admit(target, explicit=False) is not None
    clock.now += remote.COMBO_COOLDOWN_S + 1
    assert breaker.cooling(target) is False
    # 冷却按 (origin, 密钥) 组合记：别的组合 / 别的主机不受影响
    assert breaker.cooling(remote.target_for("k", repo_url("api"), "sec-1")) is False
    assert breaker.cooling(remote.target_for("k", repo_url("api", host="10.0.8.9"), None)) is False
    # origin 级暂停：同样算冷却中（该主机上任何密钥都算），且显式同步不穿透
    for _ in range(remote.ORIGIN_AUTH_FAIL_THRESHOLD):
        breaker.record(target, "remote_auth_failed")
    assert breaker.cooling(target) is True
    assert breaker.cooling(remote.target_for("k", repo_url("api"), "sec-1")) is True
    assert breaker.admit(target, explicit=True)["code"] == "remote_auth_suspended"  # type: ignore[index]
    assert breaker.cooling(remote.target_for("k", repo_url("api", host="10.0.8.9"), None)) is False


async def test_concurrent_notifications_for_one_version_queue_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """合并的竞态：第一条通知停在排队前的读表上（已让出事件循环）时，同一版本的第二条通知必须看到「在途」、
    回 ``coalesced``；两条都落定后只排了一个后台任务、只出站一次。"""
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        repo, version = await _anchored(client)
        hook, secret = await _enable(client, version["id"], repo["id"])
        service = _service(app)
        gate = _gate_io(monkeypatch, service, "get_version")  # trigger_webhook_sync 里让出事件循环的那一步
        spawns: list[tuple[str, str, str, str]] = []
        original_spawn = service._spawn_webhook_sync  # noqa: SLF001

        def spy(key: tuple[str, str, str, str], repo_id: str, recheck: Any) -> None:
            spawns.append(key)
            original_spawn(key, repo_id, recheck)

        monkeypatch.setattr(service, "_spawn_webhook_sync", spy)
        before = _outbound(fake)
        async with new_client(app) as caller:
            first = asyncio.create_task(caller.post(hook["url"], headers={"X-Webhook-Token": secret}))
            await gate.parked()  # 第一条已过在途检查、停在 get_version 上
            second = await caller.post(hook["url"], headers={"X-Gitlab-Token": secret})
            assert (second.status_code, second.json()) == (202, {"accepted": True, "coalesced": True}), second.text
            gate.release()
            done = await first
            assert (done.status_code, done.json()) == (202, {"accepted": True, "coalesced": False}), done.text
            await _drain(app)
        key = ("t-1", PROJECT, f"version:{version['id']}", repo["id"])
        assert spawns == [key], "只排了一个后台任务（在途登记按「版本 × 仓库」）"
        assert _outbound(fake) == before + 2, "恰好一次解析（info/refs + upload-pack）"
        assert service._hook_syncing == set() and service._syncing == set()  # noqa: SLF001


async def test_webhook_does_not_swallow_another_repo_of_the_same_version() -> None:
    """WHTEST-1084：在途登记按「版本 × 仓库」。同一个版本里仓库 X 的同步停在出站解析里时，Y 的通知不能被按
    版本合并丢弃：Y 照常排队，两个仓库的锚点最终都前移，两边留痕都不是 ``coalesced``。"""
    fake = GatedGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, app):
        api, version = await _anchored(client, "api")
        web = await _created(client, "web")
        anchored = await client.put(
            f"{VERSIONS}/{version['id']}",
            json={"anchors": [{"repoId": api["id"], "ref": "main"}, {"repoId": web["id"], "ref": "main"}]},
        )
        assert anchored.status_code == 200, anchored.text
        hook_api, secret_api = await _enable(client, version["id"], api["id"])
        hook_web, secret_web = await _enable(client, version["id"], web["id"])
        gate = fake.gate("api")  # api 的同步停在出站解析里，直到放行
        fake.repos["api"].advance("main", sha("b"))
        fake.repos["web"].advance("main", sha("c"))
        before = _outbound(fake)
        async with new_client(app) as caller:
            first = await caller.post(hook_api["url"], headers={"X-Webhook-Token": secret_api})
            assert (first.status_code, first.json()) == (202, {"accepted": True, "coalesced": False}), first.text
            await gate.parked()  # api 的后台同步已登记在途、停在这个仓库的出站解析里
            second = await caller.post(hook_web["url"], headers={"X-Webhook-Token": secret_web})
            assert (second.status_code, second.json()) == (202, {"accepted": True, "coalesced": False}), second.text
            gate.release()
            await _drain(app)
        assert _outbound(fake) == before + 4, "两个仓库各解析一次（info/refs + upload-pack）"
        anchors = {item["name"]: item for item in (await client.get(VERSIONS)).json()["items"]}
        assert [(a["repoId"], a["sha"]) for a in anchors["v1"]["anchors"]] == [
            (api["id"], sha("b")),
            (web["id"], sha("c")),
        ]
        rows = (await client.get("/api/v1/security/oplogs")).json()["items"]
        results = [json.loads(row["detail"])["result"] for row in rows if row["action"] == ACTION]
        assert results == ["queued", "queued"], "同版本里另一个仓库的通知不被合并丢弃"


async def test_editing_anchors_prunes_the_hook_and_the_stale_address_never_revives() -> None:
    """WHTEST-1085：编辑版本把仓库移出锚点 → 这个仓库在这个版本上的 Webhook 与版本更新同一次落库删掉：
    旧地址 / 旧令牌立刻 401；排队前还复核仓库仍是锚点，残留行（升级前的旧行 / 降级状态下的残留）→ ``skipped``、
    零出站；把仓库加回锚点后旧令牌也不会复活（要重新开启）。"""
    fake = FakeGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, app):
        store = _service(app)._store
        api, version = await _anchored(client, "api")
        web = await _created(client, "web")
        assert (
            await client.put(
                f"{VERSIONS}/{version['id']}",
                json={"anchors": [{"repoId": api["id"], "ref": "main"}, {"repoId": web["id"], "ref": "main"}]},
            )
        ).status_code == 200
        hook, secret = await _enable(client, version["id"], api["id"])
        # 移出锚点：钩子行与版本更新同一次落库删掉，锚点字段随即不再显示它
        edited = await client.put(
            f"{VERSIONS}/{version['id']}", json={"anchors": [{"repoId": web["id"], "ref": "main"}]}
        )
        assert edited.status_code == 200, edited.text
        assert store.find_hook(_hook_id(hook)) is None
        assert [(a["repoId"], a["hookEnabled"], a["hookUrl"]) for a in edited.json()["anchors"]] == [
            (web["id"], False, None)
        ]
        before = _outbound(fake)
        async with new_client(app) as caller:
            gone = await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            assert (gone.status_code, gone.json()["code"]) == (401, "webhook_unauthorized")
            # 残留行：指向项目里真实存在的仓库、但仓库此刻不是这个版本的锚点（升级前的旧行 / 降级状态下的残留）
            ghost_id, ghost_token = "b" * 32, "ghost-anchor-token"
            store.put_hook(
                {
                    "id": ghost_id,
                    "tenant_id": "t-1",
                    "project_id": PROJECT,
                    "version_id": version["id"],
                    "repo_id": api["id"],
                    "secret_hash": hashlib.sha256(ghost_token.encode()).hexdigest(),
                    "created_by": "u-1",
                    "created_at": NOW,
                    "last_received_at": None,
                }
            )
            residual = await caller.post(f"{HOOKS}/{ghost_id}", headers={"X-Webhook-Token": ghost_token})
            assert (residual.status_code, residual.json()) == (202, {"accepted": True, "coalesced": False}), residual.text
            await _drain(app)
            assert _outbound(fake) == before, "旧地址 401 / 残留行 skipped：都零出站"
            # 加回锚点：旧地址与旧令牌不会复活（行已随编辑删掉，要重新开启）
            assert (
                await client.put(
                    f"{VERSIONS}/{version['id']}",
                    json={
                        "anchors": [{"repoId": api["id"], "ref": "main"}, {"repoId": web["id"], "ref": "main"}]
                    },
                )
            ).status_code == 200
            revived = await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            assert (revived.status_code, revived.json()["code"]) == (401, "webhook_unauthorized")
        await _drain(app)
        rows = (await client.get("/api/v1/security/oplogs")).json()["items"]
        skipped = [
            json.loads(row["detail"])
            for row in rows
            if row["action"] == ACTION and "result" in json.loads(row["detail"])
        ]
        assert [(detail["versionId"], detail["repoId"], detail["result"]) for detail in skipped] == [
            (version["id"], api["id"], "skipped")
        ]


async def test_webhook_sync_never_penetrates_a_cooldown_started_after_queueing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检之后才进入的冷却：后台任务出站前必须被闸门短路（不穿透、不出站），也不消耗手动同步那一次穿透。
    把后台任务停在 ``sync_version`` 的 ``resolve_batch`` 之前，再用同一冷却组合的另一个仓库把组合打进冷却。"""
    fake = FakeGit()
    fake.stub("api")
    fake.stub("api2")
    async with setup(fake) as (client, app):
        tracked, version = await _anchored(client, "api")
        sibling, sibling_version = await _anchored(client, "api2", "v-sib")  # 同 origin、同（无）凭据 → 同一冷却组合
        hook, secret = await _enable(client, version["id"], tracked["id"])
        service = _service(app)
        gate = _gate_io(monkeypatch, service, "list_repos")  # sync_version 里 resolve_batch 之前的最后一次读
        fake.repos["api"].advance("main", sha("b"))
        before = _outbound(fake)
        api_before = len(fake.calls("api"))  # 创建仓库与锚点时已解析过一次（info/refs + upload-pack）
        async with new_client(app) as caller:
            queued = await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            assert queued.json() == {"accepted": True, "coalesced": False}
            await gate.parked()  # 后台任务已登记在途、停在出站之前
            fake.repos["api2"].mode = "down"
            failed = await _service(app).sync_version("t-1", PROJECT, sibling_version["id"])
            assert failed["results"][0]["error"]["code"] == "remote_unreachable"  # 组合自此冷却，尚未被穿透
            assert service._outbound.cooling(remote.target_for(tracked["id"], tracked["url"], None)) is True  # noqa: SLF001
            gate.release()
            await _drain(app)
            assert len(fake.calls("api")) == api_before, "冷却中：Webhook 的后台同步零出站"
            assert _outbound(fake) == before + 1, "只有兄弟仓库那一次失败的 GET"
        row = next(item for item in (await client.get(REPOS)).json()["items"] if item["id"] == tracked["id"])
        assert (row["syncStatus"], row["syncError"]["code"]) == ("failed", "remote_unreachable")  # 与同步遇冷却同一口径
        manual = await _service(app).sync_version("t-1", PROJECT, version["id"])
        assert manual["results"][0]["error"] is None and manual["results"][0]["moved"] is True
        assert _outbound(fake) == before + 3, "显式同步仍能穿透那一次（info/refs + upload-pack）"


async def test_webhook_is_dropped_silently_when_the_project_is_archived(caplog: pytest.LogCaptureFixture) -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, app):
        repo, version = await _anchored(client)
        hook, secret = await _enable(client, version["id"], repo["id"])
        assert (await client.post(f"{BASE}/archive")).status_code == 200
        before = _outbound(fake)
        caplog.set_level(logging.DEBUG, logger="wharttest.project_config.service")
        async with new_client(app) as caller:
            resp = await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            assert (resp.status_code, resp.json()) == (202, {"accepted": True, "coalesced": False})
        await _drain(app)
        assert _outbound(fake) == before
        service_log = [r for r in caplog.records if r.name == "wharttest.project_config.service" and r.levelno >= logging.WARNING]
        assert service_log == [], "归档项目：静默丢弃"
        # 收到的时间照记（与是否真的同步无关）
        assert _service(app)._store.find_hook(_hook_id(hook))["last_received_at"] == NOW  # noqa: SLF001


async def test_unlink_version_delete_and_project_delete_remove_the_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGit()
    fake.stub("api")
    fake.stub("web")
    async with setup(fake) as (client, app):
        store = _service(app)._store
        api, v_api = await _anchored(client, "api")
        web, v_web = await _anchored(client, "web", "v-web")
        hook_api, secret_api = await _enable(client, v_api["id"], api["id"])
        hook_web, _secret_web = await _enable(client, v_web["id"], web["id"])
        # 删除版本：它的 Webhook 随级联一起删掉，旧地址随即 401
        assert (await client.delete(f"{VERSIONS}/{v_api['id']}")).status_code == 200
        assert store.find_hook(_hook_id(hook_api)) is None
        async with new_client(app) as caller:
            gone = await caller.post(hook_api["url"], headers={"X-Webhook-Token": secret_api})
            assert (gone.status_code, gone.json()["code"]) == (401, "webhook_unauthorized")
        await _drain(app)
        assert len(store.list_hooks("t-1", PROJECT)) == 1
        # 解除关联：仓库在各版本上的 Webhook 一并删掉
        assert (await client.delete(f"{REPOS}/{web['id']}")).status_code == 200
        assert store.list_hooks("t-1", PROJECT) == []
        # 删项目：身份项目删除失败时行原样写回（补偿）；真删掉之后一行不剩
        ghost_id, ghost_token = "d" * 32, "ghost-2"
        store.put_hook(  # 降级状态下删项目清不掉的残留也要随 purge 一起走
            {
                "id": ghost_id,
                "tenant_id": "t-1",
                "project_id": PROJECT,
                "version_id": "ghost-ver",
                "repo_id": "ghost",
                "secret_hash": hashlib.sha256(ghost_token.encode()).hexdigest(),
                "created_by": "u-1",
                "created_at": NOW,
                "last_received_at": None,
            }
        )
        identity = app.state.runtime.core.identity

        def exploded(project_id: str) -> dict[str, Any]:
            raise RuntimeError("identity exploded")

        monkeypatch.setattr(identity, "delete_project", exploded)
        failed = await client.delete(BASE)
        assert (failed.status_code, failed.json()["data"]) == (503, {"configRestored": True}), failed.text
        assert len(store.list_hooks("t-1", PROJECT)) == 1
        monkeypatch.undo()
        assert (await client.delete(BASE)).status_code == 200
        assert store.list_hooks("t-1", PROJECT) == []


# ----------------------------------------------------------------------
# item 字段与节流回写
# ----------------------------------------------------------------------


async def test_version_anchors_carry_the_hook_fields_everywhere() -> None:
    fake = FakeGit()
    fake.stub("api")
    async with setup(fake) as (client, _app):
        repo, version = await _anchored(client)
        hook, _secret = await _enable(client, version["id"], repo["id"])
        listed = (await client.get(VERSIONS)).json()["items"]
        assert [(a["hookEnabled"], a["hookUrl"]) for item in listed for a in item["anchors"]] == [(True, hook["url"])]
        synced = await _service(_app).sync_version("t-1", PROJECT, version["id"])
        assert [(a["hookEnabled"], a["hookUrl"]) for a in synced["item"]["anchors"]] == [(True, hook["url"])]
        edited = await client.put(f"{VERSIONS}/{version['id']}", json={"note": "d"})
        assert [(a["hookEnabled"], a["hookUrl"]) for a in edited.json()["anchors"]] == [(True, hook["url"])]
        locked = await client.post(f"{VERSIONS}/{version['id']}/lock")
        assert [(a["hookEnabled"], a["hookUrl"]) for a in locked.json()["anchors"]] == [(True, hook["url"])]
        # 另一个版本锚着同一个仓库：Webhook 按「版本 × 仓库」各一条，互不影响
        other_version = (await client.post(
            f"{VERSIONS}", json={"name": "v2", "anchors": [{"repoId": repo["id"], "ref": "main"}]}
        )).json()
        assert [(a["hookEnabled"], a["hookUrl"]) for a in other_version["anchors"]] == [(False, None)]
        assert (await client.delete(f"{VERSIONS}/{version['id']}/hooks/{repo['id']}")).status_code == 200
        listed = (await client.get(VERSIONS)).json()["items"]
        assert sorted((item["name"], item["anchors"][0]["hookEnabled"], item["anchors"][0]["hookUrl"]) for item in listed) == [
            ("v1", False, None),
            ("v2", False, None),
        ]


async def test_last_received_at_is_written_at_most_once_per_throttle_window(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGit()
    fake.stub("api")
    now = [fixed_now()()]
    async with setup(fake, now=lambda: now[0]) as (client, app):
        repo, version = await _anchored(client)
        hook, secret = await _enable(client, version["id"], repo["id"])
        hook_id = _hook_id(hook)
        store = _service(app)._store
        touches: list[str] = []
        original = store.touch_hook

        def spy(hook_id: str, received_at: str) -> bool:
            touches.append(received_at)
            return original(hook_id, received_at)

        monkeypatch.setattr(store, "touch_hook", spy)
        async with new_client(app) as caller:
            await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            await _drain(app)
            assert touches == [NOW] and store.find_hook(hook_id)["last_received_at"] == NOW
            now[0] = now[0].replace(second=30)  # 30 秒后：窗口内，不回写
            await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            await _drain(app)
            assert touches == [NOW]
            now[0] = now[0].replace(hour=now[0].hour + 1)  # 过了节流窗口
            later = now[0].isoformat()
            await caller.post(hook["url"], headers={"X-Webhook-Token": secret})
            await _drain(app)
            assert touches == [NOW, later] and store.find_hook(hook_id)["last_received_at"] == later
            # 重新生成令牌会把它清空
            await _enable(client, version["id"], repo["id"])
            assert store.find_hook(hook_id) is None
            assert service_hooks.RECEIVED_THROTTLE_S == 60.0
