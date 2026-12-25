"""项目配置三模块的契约断言，以及同组测试文件共用的测试替身。

- 契约：``project_config`` 不进 pickle 快照；三个权限点的注册表顺序、菜单归属与能力位发布规则（§3）；
  项目可见性整体跟随身份服务的成员判定（不另写一套）；密钥请求体的字段名必须是 ``secret``（命中既有键名脱敏的「双保险」）；每条密钥路由模板都命中
  ``oplogs`` 的请求体省略规则；``/api/health`` 暴露 ``projectConfig``；三个只读的出网 POST 照常留痕
  但不触发 L1 快照落盘；每个错误码都有静态文案。
- 共用替身：``FakeGit`` 按 Smart HTTP 的线上格式应答（不联网，``httpx.MockTransport``），
  ``make_app`` 把它注入真实控制面并像启动期那样绑定持久化，``provision`` / ``login`` 用来造权限矩阵里的角色。
  其它测试文件只从这里导入非测试名字，不会重复收集用例。
"""

from __future__ import annotations

import ast
import itertools
import json
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import load_permission_registry
from wharttest_server import AsgiTestClient, create_app
from wharttest_server.runtime import PlatformRuntime
from wharttest_services import CoreProjectConfigService, DatabasePersistenceManager, git_refs
from wharttest_services.git_refs import Advertisement, OutboundPolicy, RangeChanges
from wharttest_services.identity import GRANULAR_WRITE_CAPABILITIES, CoreIdentityService
from wharttest_services.oplogs import (
    _SENSITIVE_KEY_MARKS,
    _body_omitted,
    _redact_detail,
    is_body_omitted_path,
)
from wharttest_services.project_config import service_base

# ---- 共用常量 ----
ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
PWD = "Config#2026"
# RFC1918 字面量主机：不触发 DNS 解析，出站策略默认放行私网段。
HOST = "10.0.8.7"
ORIGIN = f"https://{HOST}"
TODAY = datetime(2026, 11, 26, 10, tzinfo=UTC)
ADV = git_refs.ADVERTISEMENT_CONTENT_TYPE
RESULT = git_refs.RESULT_CONTENT_TYPE


def sha(digit: str) -> str:
    """40 位十六进制提交号（同一个字符重复 40 次）。"""
    assert digit in "123456789abcdef"
    return digit * 40


def repo_url(name: str, host: str = HOST, scheme: str = "https", port: int | None = None) -> str:
    netloc = host if port is None else f"{host}:{port}"
    return f"{scheme}://{netloc}/team/{name}"


def fixed_now() -> Any:
    """时间戳恒为 2026-11-26T10:00:00+00:00（服务层的 ``now`` 注入点）。"""
    return lambda: TODAY


def ticking_now() -> Any:
    """每次调用前进 1 微秒：创建顺序等于 createdAt 顺序。"""
    ticks = itertools.count()
    return lambda: TODAY + timedelta(microseconds=next(ticks))


class Clock:
    """可推进的 ``time.monotonic`` 替身（冷却 / 熔断 / 预算 / 截止时间都按它计时）。"""

    def __init__(self) -> None:
        # 以真实的 time.monotonic() 为基线：解析器拿到的截止时间要与它自己的计时同源。
        self.now = time.monotonic()

    def __call__(self) -> float:
        return self.now


class TrackingResolver:
    """假的 resolver：记录调用次数与在飞峰值，按 ``delay`` 阻塞（在专用执行器的工作线程里）。"""

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.finished_at = 0.0
        self.active = 0
        self.peak = 0
        self.calls = 0
        self._lock = threading.Lock()

    def __call__(self, url: str, **kwargs: Any) -> Advertisement:
        with self._lock:
            self.calls += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.delay)
            return Advertisement("main", ("HEAD", sha("a")), {"refs/heads/main": sha("a")}, "sha1")
        finally:
            with self._lock:
                self.active -= 1
                self.finished_at = time.monotonic()


# ---- 假 Git 服务端（Smart HTTP：v2 通告 + ls-refs；不带 Git-Protocol 时按 v0 回退）----


def pkt(payload: bytes) -> bytes:
    return f"{len(payload) + 4:04x}".encode("ascii") + payload


def _v2_info() -> bytes:
    lines = [b"version 2\n", b"ls-refs=unborn\n", b"fetch=shallow filter\n", b"object-format=sha1\n"]
    head = pkt(b"# service=git-upload-pack\n") + b"0000"
    return head + b"".join(pkt(line) for line in lines) + b"0000"


@dataclass
class RemoteRepo:
    """一个远端仓库的状态：分支 → 提交、标签 → (标签对象, 剥离后的提交)、HEAD 指向与故障模式。"""

    branches: dict[str, str] = field(default_factory=lambda: {"main": sha("a")})
    tags: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    default_branch: str | None = "main"  # 远端 HEAD 指向的分支；None = 空仓库或 detached
    detached: bool = False  # HEAD 有提交但不是分支
    # ok | auth(401) | forbid(403) | missing(404) | rate(429) | redirect(301) | dumb(text/plain)
    # | server(5xx) | client(其它 4xx) | empty(零引用) | detached | down(连不上)
    mode: str = "ok"
    delay: float = 0.0  # 应答前的延迟（秒）：制造「同步在途」的窗口
    location: str = "https://10.0.8.8/team/moved.git"  # redirect 模式回的 Location（可以是畸形的）

    def advance(self, branch: str, commit: str) -> None:
        self.branches[branch] = commit


class FakeGit:
    """``httpx.MockTransport`` 的 handler：按路径末段找仓库，按模式应答，并记录每个请求。"""

    def __init__(self) -> None:
        self.repos: dict[str, RemoteRepo] = {}
        self.requests: list[httpx.Request] = []
        self._lock = threading.Lock()

    def stub(self, name: str, **overrides: Any) -> RemoteRepo:
        stub = RemoteRepo(**overrides)
        self.repos[name] = stub
        return stub

    def calls(self, name: str) -> list[httpx.Request]:
        """某个仓库收到的请求（GET 与 POST 都算）。"""
        return [request for request in self.requests if f"/{name}.git/" in request.url.path]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        # 请求地址形如 /<任意路径>/<仓库>.git/info/refs 或 /<任意路径>/<仓库>.git/git-upload-pack
        name = next((part.removesuffix(".git") for part in request.url.path.split("/") if part.endswith(".git")), "")
        with self._lock:
            self.requests.append(request)
            stub = self.repos.get(name)
        if stub is None:
            return httpx.Response(404)
        if stub.delay:
            time.sleep(stub.delay)
        if stub.mode == "down":  # 连接被拒：git_refs 归类 remote_unreachable（请求已记下，出站次数照算）
            raise httpx.ConnectError("connection refused")
        if stub.mode == "auth":
            return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="git"'})
        if stub.mode == "forbid":
            return httpx.Response(403)
        if stub.mode == "missing":
            return httpx.Response(404)
        if stub.mode == "rate":
            return httpx.Response(429, headers={"Retry-After": "7"})
        if stub.mode == "redirect":
            return httpx.Response(301, headers={"Location": stub.location})
        if stub.mode == "dumb":
            return httpx.Response(200, headers={"Content-Type": "text/plain"}, content=b"not a git repo")
        if stub.mode == "server":
            return httpx.Response(500)
        if stub.mode == "client":
            return httpx.Response(418)
        if request.url.path.endswith("/info/refs"):
            if request.headers.get("git-protocol") == "version=2":
                return httpx.Response(200, headers={"Content-Type": ADV}, content=_v2_info())
            return httpx.Response(200, headers={"Content-Type": ADV}, content=_v0(stub))
        return httpx.Response(200, headers={"Content-Type": RESULT}, content=_ls_refs(stub))


def _head(stub: RemoteRepo) -> str | None:
    if stub.default_branch is not None:
        return stub.branches.get(stub.default_branch)
    if stub.detached and stub.branches:
        return next(iter(stub.branches.values()))
    return None


def _ls_refs(stub: RemoteRepo) -> bytes:
    rows: list[bytes] = []
    head = _head(stub)
    if head is not None:
        target = b"" if stub.default_branch is None else f" symref-target:refs/heads/{stub.default_branch}".encode()
        rows.append(f"{head} HEAD".encode() + target)
    for name, commit in stub.branches.items():
        rows.append(f"{commit} refs/heads/{name}".encode())
    for name, (tag_oid, peeled) in stub.tags.items():
        rows.append(f"{tag_oid} refs/tags/{name}".encode() + (f" peeled:{peeled}".encode() if peeled else b""))
    return b"".join(pkt(row + b"\n") for row in rows) + b"0000"


def _v0(stub: RemoteRepo) -> bytes:
    head = _head(stub)
    caps = b"\0symref=HEAD:refs/heads/" + stub.default_branch.encode() if stub.default_branch else b"\0"
    rows: list[bytes] = []
    if head is not None:
        rows.append(f"{head} HEAD".encode() + caps + b" object-format=sha1")
    for name, commit in stub.branches.items():
        rows.append(f"{commit} refs/heads/{name}".encode())
    for name, (tag_oid, peeled) in stub.tags.items():
        rows.append(f"{tag_oid} refs/tags/{name}".encode())
        if peeled:
            rows.append(f"{peeled} refs/tags/{name}^{{}}".encode())
    return pkt(b"# service=git-upload-pack\n") + b"0000" + b"".join(pkt(row) + b"\n" for row in rows) + b"0000"


# ---- 应用装配 ----


def make_service(fake: FakeGit | None = None, **overrides: Any) -> CoreProjectConfigService:
    """注入假 Git 服务端（``httpx.MockTransport``）与固定时钟；``fake`` 为空时不出站策略之外的差异。"""
    options: dict[str, Any] = {"now": fixed_now()}
    if fake is not None:
        options.update({"transport": httpx.MockTransport(fake), "policy": OutboundPolicy()})
    options.update(overrides)
    return CoreProjectConfigService(**options)


def make_app(fake: FakeGit | None = None, *, require_auth: bool = False, **overrides: Any) -> Any:
    """真实控制面 + 注入假 Git 服务端的项目配置服务，并像启动期那样把它绑定到运行时的持久化管理器（内存模式：
    主密钥来源在绑定时登记，未绑定的 SecretBox 拒绝加解密）。"""
    app = create_app(require_auth=require_auth)
    injected = make_service(fake, **overrides)
    app.state.runtime.core.project_config = injected
    injected.bind_persistence(app.state.runtime.persistence)
    return app


def new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@asynccontextmanager
async def running(app: Any) -> AsyncIterator[Any]:
    """异步用例没有 lifespan：显式起停运行时（``/api/ui/composition`` 需要内核 host）。"""
    await app.state.runtime.start()
    try:
        yield app
    finally:
        await app.state.runtime.stop()


async def login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def provision(admin: AsyncClient, code: str, permissions: list[str], email: str) -> str:
    """建角色并邀请一个绑定该角色的成员；返回成员显示名（项目成员按显示名匹配）。"""
    created = await admin.post(
        "/api/v1/roles", json={"name": code, "code": code, "permissions": permissions, "assignable": True}
    )
    assert created.status_code == 200, created.text
    display_name = email.split("@")[0]
    invited = await admin.post(
        "/api/v1/users/invite",
        json={"email": email, "displayName": display_name, "role": code, "initialPassword": PWD},
    )
    assert invited.status_code == 200, invited.text
    return display_name


async def create_project(admin: AsyncClient, key: str, name: str | None = None) -> str:
    resp = await admin.post("/api/v1/projects", json={"name": name or key, "key": key})
    assert resp.status_code == 200, resp.text
    return key


def app_routes(app: Any) -> list[Any]:
    """展开 ``app.routes``：``include_router`` 进来的路由在当前 FastAPI 里是惰性的 ``_IncludedRouter``，
    经 ``effective_candidates()`` 才是带 ``path`` / ``methods`` 的单个路由。"""
    for route in app.routes:
        candidates = getattr(route, "effective_candidates", None)
        if callable(candidates):
            yield from app_routes(SimpleNamespace(routes=candidates()))
            continue
        yield route


def config_routes(app: Any) -> dict[tuple[str, str], Any]:
    """项目配置的路由：``(方法, 模板) → 路由``。"""
    found: dict[tuple[str, str], Any] = {}
    for route in app_routes(app):
        template = getattr(route, "path", "")
        parts = template.split("/")
        # /api/v1/projects/{project_id}/<secrets|repos|versions>[/…]
        if len(parts) >= 6 and parts[:5] == ["", "api", "v1", "projects", "{project_id}"] and parts[5] in (
            "secrets",
            "repos",
            "versions",
        ):
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):  # type: ignore[operator]
                found[(method, template)] = route
    return found


# ======================================================================
# 契约：服务装配
# ======================================================================


def test_project_config_service_is_never_pickled_and_resets_with_the_container(monkeypatch: pytest.MonkeyPatch) -> None:
    # 服务持有互斥锁、在途登记与主密钥对象：进了 SERVICE_NAMES 就会被 ForcedAuditMiddleware 的落盘 pickle 到。
    assert "project_config" not in DatabasePersistenceManager.SERVICE_NAMES
    app = create_app()
    rt = app.state.runtime
    calls: list[str] = []
    monkeypatch.setattr(rt.core.project_config, "reset", lambda: calls.append("reset"))
    rt.core.reset_to_clean_state()
    assert calls == ["reset"]
    assert isinstance(rt.core.project_config, CoreProjectConfigService)
    assert isinstance(rt.core.project_config, type(PlatformRuntime().core.project_config))


def test_health_reports_project_config_state() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        # 未用过密钥功能：主密钥尚未确定，健康检查读不到 kid 也不会触发确定。
        assert client.get("/api/health").json()["projectConfig"] == {
            "backend": "memory",
            "secretKeySource": "pending",
            "secretKeyId": None,
        }
        assert client.post("/api/v1/projects", json={"name": "Cfg", "key": "cfg-health"}).status_code == 200
        assert client.get("/api/v1/projects/cfg-health/secrets").status_code == 200
        assert client.get("/api/health").json()["projectConfig"]["secretKeySource"] == "pending"
        created = client.post(
            "/api/v1/projects/cfg-health/secrets",
            json={"name": "k", "origin": ORIGIN, "secret": "plain-token-value"},
        )
        assert created.status_code == 201
        state = client.get("/api/health").json()["projectConfig"]
        assert state["backend"] == "memory" and state["secretKeySource"] == "memory"
        assert len(str(state["secretKeyId"])) == 8
        assert "plain-token-value" not in client.get("/api/health").text


# ======================================================================
# 契约：权限点与能力位（§3）
# ======================================================================


def test_registry_declares_three_points_right_after_project_delete() -> None:
    points = [entry.point for entry in load_permission_registry().permissions]
    index = points.index("project.delete")
    assert points[index + 1 : index + 4] == ["project.repo.manage", "project.secret.manage", "project.version.manage"]
    by_point = {entry.point: entry for entry in load_permission_registry().permissions}
    for point in ("project.repo.manage", "project.secret.manage", "project.version.manage"):
        entry = by_point[point]
        assert (entry.domain, entry.menu, entry.owner, entry.deprecated) == (
            "project",
            "project-management",
            "wharttest.core.identity",
            False,
        )
    assert "project.write" in by_point["project.repo.manage"].description
    assert "project.write" in by_point["project.version.manage"].description
    assert "无超集" in by_point["project.secret.manage"].description


def test_capabilities_follow_the_superset_rules() -> None:
    assert not {"project.repo.manage", "project.secret.manage", "project.version.manage"} & set(
        GRANULAR_WRITE_CAPABILITIES
    )
    identity = CoreIdentityService()

    def caps_for(code: str, permissions: list[str]) -> set[str]:
        identity._roles[code] = identity._roles["admin"].model_copy(
            update={"id": code, "code": code, "name": code, "permissions": permissions}
        )
        identity.set_role(code)
        return set(identity.ui_capabilities())

    watched = {"project.repo.manage", "project.secret.manage", "project.version.manage"}
    assert caps_for("plugin_only", ["plugin.manage"]) & watched == set(), "三点不进 GRANULAR，plugin.manage 不隐含"
    assert caps_for("writer", ["project.write"]) & watched == {"project.repo.manage", "project.version.manage"}
    assert caps_for("repo_only", ["project.view", "project.repo.manage"]) & watched == {"project.repo.manage"}
    assert caps_for("version_only", ["project.view", "project.version.manage"]) & watched == {
        "project.version.manage"
    }
    assert caps_for("secret_only", ["project.view", "project.secret.manage"]) & watched == {
        "project.secret.manage"
    }
    identity.set_role("admin")
    assert watched <= set(identity.ui_capabilities())


async def test_composition_publishes_capabilities_per_role() -> None:
    fake = FakeGit()
    app = make_app(fake, require_auth=True)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, "cfg-caps")
        assert {"project.repo.manage", "project.secret.manage", "project.version.manage"} <= set(
            (await admin.get("/api/ui/composition")).json()["uiCapabilities"]
        )
        watcher = await provision(admin, "caps_plugin", ["project.view", "plugin.manage"], "caps-plugin@example.com")
        writer = await provision(admin, "caps_write", ["project.view", "project.write"], "caps-write@example.com")
        for name in (watcher, writer):
            assert (
                await admin.post("/api/v1/projects/cfg-caps/members", json={"name": name})
            ).status_code == 200
        async with new_client(app) as plugin_client, new_client(app) as write_client:
            await login(plugin_client, "caps-plugin@example.com", PWD)
            await login(write_client, "caps-write@example.com", PWD)
            plugin_caps = set((await plugin_client.get("/api/ui/composition")).json()["uiCapabilities"])
            write_caps = set((await write_client.get("/api/ui/composition")).json()["uiCapabilities"])
    watched = {"project.repo.manage", "project.secret.manage", "project.version.manage"}
    assert plugin_caps & watched == set()
    assert write_caps & watched == {"project.repo.manage", "project.version.manage"}


# ======================================================================
# 契约：密钥请求体的留痕（§7.4）
# ======================================================================


def test_secret_route_templates_all_omit_the_request_body() -> None:
    routes = config_routes(create_app())
    secrets = sorted({template for _method, template in routes if "/secrets" in template})
    assert secrets == [
        "/api/v1/projects/{project_id}/secrets",
        "/api/v1/projects/{project_id}/secrets/{secret_id}",
    ]
    for method, template in routes:
        omitted = template in secrets
        assert is_body_omitted_path(template) is omitted, (method, template)
        assert _body_omitted(template) is omitted
    for path in ("/api/v1/projects", "/api/v1/projects/p1", "/api/v1/projects/p1/secrets/a/b"):
        assert not is_body_omitted_path(path)
    assert is_body_omitted_path("/api/v1/projects/p-1/secrets/sec-1")


def test_secret_field_name_is_the_one_masked_by_the_operation_log() -> None:
    assert "secret" in _SENSITIVE_KEY_MARKS
    masked = _redact_detail({"request": {"name": "k", "secret": "plain-token-value"}})
    assert masked == {"request": {"name": "k", "secret": "***"}}
    app = create_app()
    with AsgiTestClient(app) as client:
        assert client.post("/api/v1/projects", json={"name": "Cfg", "key": "cfg-field"}).status_code == 200
        # 值字段只能叫 secret：换个键名就是一个未知的可选字段，不会把它当成令牌存下来。
        renamed = client.post(
            "/api/v1/projects/cfg-field/secrets", json={"name": "k", "origin": ORIGIN, "token": "plain-token-value"}
        )
        assert (renamed.status_code, renamed.json()["code"]) == (400, "invalid_secret")
        assert client.get("/api/v1/projects/cfg-field/secrets").json()["total"] == 0


async def test_middleware_omits_secret_bodies_but_still_counts_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app()
    async with new_client(app) as admin:
        await create_project(admin, "cfg-omit")
        body = {"name": "k", "origin": ORIGIN, "secret": "plain-token-value", "description": "d" * 50}
        created = await admin.post("/api/v1/projects/cfg-omit/secrets", json=body)
        assert created.status_code == 201, created.text
        secret_id = created.json()["id"]
        assert (
            await admin.put(
                f"/api/v1/projects/cfg-omit/secrets/{secret_id}", json={"name": "k2", "secret": "rotated-token"}
            )
        ).status_code == 200
        # 非 dict 请求体：400 invalid_body，日志里同样没有明文。
        bad = await admin.post("/api/v1/projects/cfg-omit/secrets", json=["plain-token-value"])
        assert (bad.status_code, bad.json()["code"]) == (400, "invalid_body")
        # 键值对类：省略规则按路径整包生效，不看字段名——items[].value 同样不进日志（第二道保险不认 value 这个键名，靠的就是第一道）。
        kv_body = {"name": "db", "kind": "kv", "items": [{"key": "password", "value": "kv-plain-value"}]}
        kv = await admin.post("/api/v1/projects/cfg-omit/secrets", json=kv_body)
        assert kv.status_code == 201, kv.text
        kv_edit = {"items": [{"key": "port", "value": "5432"}], "removeKeys": ["password"]}
        assert (await admin.put(f"/api/v1/projects/cfg-omit/secrets/{kv.json()['id']}", json=kv_edit)).status_code == 200

        # 通知旁路拿到的是空 body（即使有人给密钥路由登记了规则，模板也带不出明文）。
        service = app.state.runtime.core.notifications
        monkeypatch.setattr(service, "cares_about", lambda method, template: template.endswith("/secrets"))
        seen: list[Any] = []
        original = service.observe_operation

        async def spy(payload: dict[str, Any]) -> None:
            seen.append(payload)
            await original(payload)

        monkeypatch.setattr(service, "observe_operation", spy)
        assert (
            await admin.post(
                "/api/v1/projects/cfg-omit/secrets",
                json={"name": "k3", "origin": ORIGIN, "secret": "another-plain-token"},
            )
        ).status_code == 201
        assert seen and seen[-1]["body"] == {}

        rows = (await admin.get("/api/v1/security/oplogs")).json()["items"]
        writes = [
            row
            for row in rows
            if row["path"].startswith("/api/v1/projects/cfg-omit/secrets") and row["action"].startswith(("POST", "PUT"))
        ]
        assert len(writes) == 6
        sizes = {json.loads(row["detail"])["request"]["bytes"] for row in writes}
        for row in writes:
            request = json.loads(row["detail"])["request"]
            assert request == {"_omitted": True, "bytes": request["bytes"]} and request["bytes"] > 0
        # 体积取自 body_total：等于 httpx 实际发出的请求体长度（紧凑分隔符）。
        sent = [
            body,
            {"name": "k2", "secret": "rotated-token"},
            ["plain-token-value"],
            kv_body,
            kv_edit,
            {"name": "k3", "origin": ORIGIN, "secret": "another-plain-token"},
        ]
        assert sizes == {len(json.dumps(item, separators=(",", ":")).encode()) for item in sent}
        for plaintext in ("plain-token-value", "rotated-token", "another-plain-token", "kv-plain-value", "5432"):
            assert all(plaintext not in row["detail"] for row in rows), plaintext
        # 审计事件同样不含值：整条记录（动作 / 资源 / 原因）里都没有
        audit_dump = json.dumps([event.model_dump() for event in app.state.runtime.core.audit.list_events()], default=str)
        assert "kv-plain-value" not in audit_dump and "5432" not in audit_dump and "plain-token-value" not in audit_dump


# ======================================================================
# 契约：路由集合（三组路由恰好这些，新增 / 改名要有意识地改这里）
# ======================================================================


def test_config_route_set_is_locked() -> None:
    """项目配置三组路由的 ``(方法, 模板)`` 集合：恰好 4 + 6 + 16 条。新增一条以 ``/repos/refs``、``/repos/commits`` 或
    ``/anchors`` 结尾的写路由会被审计中间件免除落盘（见下一条用例）；新增 ``/api/v1/projects/`` 下恰好一段的静态路径会被
    ``{project_id}`` 抢走——都要先过这里。公开的 Webhook 入口 ``/api/v1/hooks/versions/{hook_id}`` 不在这个命名空间，
    由 ``tests/test_project_version_webhooks.py`` 单独锁。仓库级的手动同步与仓库 Webhook（``/repos/{id}/hook``）
    已删除（版本级同步在 ``POST /versions/{version_id}/sync``，Webhook 挂在
    ``POST|DELETE /versions/{version_id}/hooks/{repo_id}``）。"""
    routes = config_routes(create_app())
    assert sorted(routes) == [
        ("DELETE", "/api/v1/projects/{project_id}/repos/{repo_id}"),
        ("DELETE", "/api/v1/projects/{project_id}/secrets/{secret_id}"),
        ("DELETE", "/api/v1/projects/{project_id}/versions/{version_id}"),
        ("DELETE", "/api/v1/projects/{project_id}/versions/{version_id}/hooks/{repo_id}"),
        ("GET", "/api/v1/projects/{project_id}/repos"),
        ("GET", "/api/v1/projects/{project_id}/repos/{repo_id}/commits/{sha}/changes"),
        ("GET", "/api/v1/projects/{project_id}/secrets"),
        ("GET", "/api/v1/projects/{project_id}/versions"),
        ("GET", "/api/v1/projects/{project_id}/versions/{version_id}/changeset"),
        ("GET", "/api/v1/projects/{project_id}/versions/{version_id}/changeset/doc"),
        ("POST", "/api/v1/projects/{project_id}/repos"),
        ("POST", "/api/v1/projects/{project_id}/repos/commits"),
        ("POST", "/api/v1/projects/{project_id}/repos/refs"),
        ("POST", "/api/v1/projects/{project_id}/secrets"),
        ("POST", "/api/v1/projects/{project_id}/versions"),
        ("POST", "/api/v1/projects/{project_id}/versions/{version_id}/anchors"),
        ("POST", "/api/v1/projects/{project_id}/versions/{version_id}/archive"),
        ("POST", "/api/v1/projects/{project_id}/versions/{version_id}/changeset/doc"),
        ("POST", "/api/v1/projects/{project_id}/versions/{version_id}/hooks/{repo_id}"),
        ("POST", "/api/v1/projects/{project_id}/versions/{version_id}/lock"),
        ("POST", "/api/v1/projects/{project_id}/versions/{version_id}/release"),
        ("POST", "/api/v1/projects/{project_id}/versions/{version_id}/sync"),
        ("POST", "/api/v1/projects/{project_id}/versions/{version_id}/unlock"),
        ("PUT", "/api/v1/projects/{project_id}/repos/{repo_id}"),
        ("PUT", "/api/v1/projects/{project_id}/secrets/{secret_id}"),
        ("PUT", "/api/v1/projects/{project_id}/versions/{version_id}"),
    ]
    # 三组路由至少两段，不会与 /api/v1/projects/{project_id}（恰好一段）及其既有一段子路径互相抢占。
    # 按 Starlette 的分发口径取第一个完全匹配的路由（SPA 兜底 ``/{spa_path:path}`` 注册在所有 API 路由之后，排在最后）。
    from starlette.routing import Match

    def handler(method: str, path: str) -> str | None:
        scope = {"type": "http", "method": method, "path": path, "headers": [], "query_string": b""}
        return next(
            (route.path for route in app_routes(create_app()) if route.matches(scope)[0] == Match.FULL),  # type: ignore[attr-defined]
            None,
        )

    assert handler("GET", "/api/v1/projects/p1/repos") == "/api/v1/projects/{project_id}/repos"
    assert handler("GET", "/api/v1/projects/p1") == "/api/v1/projects/{project_id}"
    assert handler("POST", "/api/v1/projects/p1/repos/commits") == "/api/v1/projects/{project_id}/repos/commits"
    assert handler("POST", "/api/v1/projects/p1/versions/v1/anchors") == (
        "/api/v1/projects/{project_id}/versions/{version_id}/anchors"
    )
    assert handler("POST", "/api/v1/projects/p1/versions/v1/sync") == (
        "/api/v1/projects/{project_id}/versions/{version_id}/sync"
    )
    assert handler("POST", "/api/v1/projects/p1/versions") == "/api/v1/projects/{project_id}/versions"
    assert handler("GET", "/api/v1/projects/p1/versions/v1/changeset") == (
        "/api/v1/projects/{project_id}/versions/{version_id}/changeset"
    )
    # 差异说明挂在变更集的下一层：不会被变更集那条路由（只吃一段的 {version_id}）抢走
    assert handler("POST", "/api/v1/projects/p1/versions/v1/changeset/doc") == (
        "/api/v1/projects/{project_id}/versions/{version_id}/changeset/doc"
    )
    # 对照：/api/v1/projects/ 下恰好一段的静态路径才会被 {project_id} 抢走——本片没有新增这种路径。
    assert handler("GET", "/api/v1/projects/repos") == "/api/v1/projects/{project_id}"


# ======================================================================
# 契约：只读的出网 POST 不落 L1 快照
# ======================================================================


async def test_read_only_outbound_posts_are_logged_but_skip_the_l1_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /repos/refs、POST /repos/commits、POST /versions/{id}/anchors 与环境「测试连接」（POST /environments/database/test）
    不改任何 L1 服务状态：审计与操作日志照常，落盘免掉。

    ForcedAuditMiddleware 在成功的写请求后落一份整份 L1 快照（``rt.persist_state_async()``）；这几个 POST 只为沿用留痕才用
    POST，版本弹窗每开一次（refs / anchors）、环境弹窗每点一次「测试连接」就触发一次。判定按**原始路径后缀**、与路由归属无关，
    所以这里枚举全部 ``app.routes``（不只是项目配置命名空间）：全应用以这四个后缀结尾的路由必须只有这四条——别的模块将来
    加一条同后缀的写路由会同样被免除落盘，这条断言会先红。
    """
    assert sorted(
        (method, route.path)
        for route in app_routes(create_app())
        if getattr(route, "path", "").endswith(("/repos/refs", "/repos/commits", "/anchors", "/database/test"))
        for method in getattr(route, "methods", None) or ()
        if method not in ("HEAD", "OPTIONS")
    ) == [
        ("POST", "/api/v1/projects/{project_id}/environments/database/test"),
        ("POST", "/api/v1/projects/{project_id}/repos/commits"),
        ("POST", "/api/v1/projects/{project_id}/repos/refs"),
        ("POST", "/api/v1/projects/{project_id}/versions/{version_id}/anchors"),
    ]

    fake = FakeGit()
    fake.stub("alpha")
    app = make_app(fake)
    persisted: list[str] = []

    async def _persist_async() -> None:
        persisted.append("async")

    # 中间件成功后调用的是异步入口 rt.persist_state_async()；同步入口 rt.persist_state() 一并换成探针。
    # 两个入口都记数：不论中间件走哪个入口，「普通写请求恰好落一次、只读的出网 POST 一次都不落」都必须成立。
    monkeypatch.setattr(app.state.runtime, "persist_state", lambda: persisted.append("sync"))
    monkeypatch.setattr(app.state.runtime, "persist_state_async", _persist_async)
    async with new_client(app) as admin:
        assert (await admin.post("/api/v1/projects", json={"name": "Cfg", "key": "cfg-snap"})).status_code == 200
        assert len(persisted) == 1, "普通写请求照旧落盘"
        created = await admin.post(
            "/api/v1/projects/cfg-snap/repos", json={"url": repo_url("alpha"), "name": "alpha"}
        )
        assert created.status_code == 201, created.text
        assert len(persisted) == 2

        persisted.clear()
        refs = await admin.post("/api/v1/projects/cfg-snap/repos/refs")
        assert refs.status_code == 200 and refs.json()["items"][0]["ok"] is True, refs.text
        assert persisted == [], "只读的出网 POST 不落盘"

        monkeypatch.setattr(
            app.state.runtime.core.project_config._outbound,
            "_commit_lister",
            lambda url, **kwargs: RangeChanges((), (), False),
        )
        commits = await admin.post(
            "/api/v1/projects/cfg-snap/repos/commits", json={"repoId": created.json()["id"], "ref": "main"}
        )
        assert commits.status_code == 200 and commits.json()["items"] == [], commits.text
        assert persisted == [], "只读的出网 POST 不落盘"

        version = await admin.post(
            "/api/v1/projects/cfg-snap/versions",
            json={"name": "v1", "anchors": [{"repoId": created.json()["id"], "ref": "main"}]},
        )
        assert version.status_code == 201, version.text
        assert len(persisted) == 1

        persisted.clear()
        anchors = await admin.post(f"/api/v1/projects/cfg-snap/versions/{version.json()['id']}/anchors")
        assert anchors.status_code == 200 and anchors.json()["items"][0]["ok"] is True, anchors.text
        assert persisted == [], "只读的出网 POST 不落盘"

        # 留痕不受影响：操作日志按路由模板记一条 success，审计事件照常 allow。
        rows = (await admin.get("/api/v1/security/oplogs")).json()["items"]
        logged = {row["action"]: row["status"] for row in rows if "/cfg-snap/" in row["path"]}
        assert logged["POST /api/v1/projects/{project_id}/repos/refs"] == "success"
        assert logged["POST /api/v1/projects/{project_id}/repos/commits"] == "success"
        assert logged["POST /api/v1/projects/{project_id}/versions/{version_id}/anchors"] == "success"
        audited = {
            event.resource: event.decision
            for event in app.state.runtime.core.audit.list_events()
            if "/cfg-snap/" in event.resource
        }
        assert audited["/api/v1/projects/cfg-snap/repos/refs"] == "allow"
        assert audited["/api/v1/projects/cfg-snap/repos/commits"] == "allow"
        assert audited[f"/api/v1/projects/cfg-snap/versions/{version.json()['id']}/anchors"] == "allow"


# ======================================================================
# 契约：每个错误码都有静态文案
# ======================================================================


def test_every_error_code_has_a_static_message() -> None:
    """不带 ``message=`` 的 ``_fail(code)`` / ``inline_error(code)`` 取静态表里的文案。

    表里没有这个码时 message 会退化成码本身：接口、操作日志的 ``error.message`` 与前端的未知码回退
    都会显示 ``repo_not_found: repo_not_found``（真实后端冒烟撞到过；本用例随即又抓到 ``invalid_origin``）。
    """
    package = Path(service_base.__file__).resolve().parent
    assert set(service_base._MESSAGES) >= set(git_refs.GIT_REMOTE_MESSAGES), "_MESSAGES 应并进 remote_* 文案"
    for name in (
        "service_base.py",
        "service_secrets.py",
        "service_repos.py",
        "service_versions.py",
        "service_overview.py",
        "service_hooks.py",
        "service_changesets.py",
        "service_change_docs.py",
        "service_sync.py",
        "service.py",
        "remote.py",
    ):
        tree = ast.parse((package / name).read_text(encoding="utf-8"), filename=name)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"_fail", "inline_error"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                continue
            if any(keyword.arg == "message" for keyword in node.keywords):
                continue
            code = node.args[0].value
            assert code in service_base._MESSAGES, f"{name}:{node.lineno} 的 {code} 没有静态文案"

    app = create_app()
    with AsgiTestClient(app) as client:
        assert client.post("/api/v1/projects", json={"name": "Cfg", "key": "cfg-msg"}).status_code == 200
        missing = client.put("/api/v1/projects/cfg-msg/repos/repo-missing", json={"description": "d"})
        assert missing.status_code == 404
        body = missing.json()
        assert (body["code"], body["message"]) == ("repo_not_found", "仓库不存在或不属于本项目")
        assert body["detail"] != "repo_not_found: repo_not_found"
        bad_origin = client.post(
            "/api/v1/projects/cfg-msg/secrets", json={"name": "k", "origin": "ftp://git.example.com", "secret": "v"}
        )
        assert bad_origin.status_code == 400
        body = bad_origin.json()
        assert (body["code"], body["data"]) == ("invalid_origin", {"field": "origin", "reason": "unsupported_scheme"})
        assert body["message"] == "仅支持 HTTP(S)", "格式不合法的 origin 用 git_url 按原因给出的文案"


# ======================================================================
# 契约：路径里的子资源 id 先过形态校验（含 NUL 的 id 一律 404，不是 500）
# ======================================================================


async def test_unprintable_path_ids_are_plain_404s(monkeypatch: pytest.MonkeyPatch) -> None:
    """``%00`` 解码出的 NUL 等不可打印字符：服务层按 id 取行之前先判形态，一律 404 ``<entity>_not_found``、不进存储、
    不出站。否则两个 store 不一致——内存实现 404，PG 实现在建连前抛 ``ValueError`` 变成 500 ``internal_error``，
    审计多一条 5xx、服务端日志打堆栈。"""
    fake = FakeGit()
    fake.stub("api")
    app = make_app(fake)
    async with new_client(app) as admin:
        await create_project(admin, "cfg-nul")
        base = "/api/v1/projects/cfg-nul"
        assert (await admin.post(f"{base}/repos", json={"url": repo_url("api")})).status_code == 201
        outbound = len(fake.requests)
        store = app.state.runtime.core.project_config._store
        reached: list[Any] = []
        for name in ("get_secret", "delete_secret", "get_repo", "get_version"):
            original = getattr(store, name)

            def spy(*args: Any, _original: Any = original) -> Any:
                reached.extend(args)
                return _original(*args)

            monkeypatch.setattr(store, name, spy)
        probes = [
            ("DELETE", f"{base}/repos/repo%00x", "repo_not_found"),
            ("PUT", f"{base}/repos/repo%00x", "repo_not_found"),
            ("DELETE", f"{base}/versions/ver%00x", "version_not_found"),
            ("POST", f"{base}/versions/ver%00x/lock", "version_not_found"),
            ("POST", f"{base}/versions/ver%00x/sync", "version_not_found"),
            ("POST", f"{base}/versions/ver%00x/anchors", "version_not_found"),
            ("PUT", f"{base}/versions/ver%00x", "version_not_found"),
            ("DELETE", f"{base}/secrets/sec%00x", "secret_not_found"),
            ("PUT", f"{base}/secrets/sec%00x", "secret_not_found"),
        ]
        for method, path, code in probes:
            resp = await admin.request(method, path, json={"name": "x"} if method == "PUT" else None)
            assert (resp.status_code, resp.json().get("code")) == (404, code), (method, path)
        assert reached == [] and len(fake.requests) == outbound
        denied = [event.reason for event in app.state.runtime.core.audit.list_events() if "\x00" in event.resource]
        assert len(denied) == len(probes) and all("status=404" in reason for reason in denied), denied
        # 对照：不存在但形态正常的 id 走到存储，结果相同
        assert (await admin.delete(f"{base}/repos/repo-missing")).status_code == 404
        assert reached


# ======================================================================
# 契约：容器部署透传项目配置的环境变量
# ======================================================================


def test_compose_forwards_project_config_settings() -> None:
    """密钥主密钥、Git 出站白名单、CA 文件与明文凭据开关四个变量由 compose 透传进容器（留空即默认值 / 关）。"""
    compose = yaml.safe_load((Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text(encoding="utf-8"))
    environment = compose["services"]["control-plane"]["environment"]
    assert environment["WHARTTEST_SECRET_KEY"] == "${WHARTTEST_SECRET_KEY:-}"
    assert environment["WHARTTEST_GIT_ALLOWED_HOSTS"] == "${WHARTTEST_GIT_ALLOWED_HOSTS:-}"
    assert environment["WHARTTEST_GIT_CA_FILE"] == "${WHARTTEST_GIT_CA_FILE:-}"
    assert environment["WHARTTEST_GIT_ALLOW_PLAINTEXT_CREDENTIALS"] == "${WHARTTEST_GIT_ALLOW_PLAINTEXT_CREDENTIALS:-}"


# ======================================================================
# 契约：项目可见性整体跟随身份服务（成员带 userId 时只按 userId 判定）
# ======================================================================


async def _invite(admin: AsyncClient, code: str, permissions: list[str], email: str) -> dict[str, Any]:
    """同 ``provision``（建角色并邀请一个绑定该角色的成员），但返回邀请响应（带用户 id）。"""
    created = await admin.post(
        "/api/v1/roles", json={"name": code, "code": code, "permissions": permissions, "assignable": True}
    )
    assert created.status_code == 200, created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={"email": email, "displayName": email.split("@")[0], "role": code, "initialPassword": PWD},
    )
    assert invited.status_code == 200, invited.text
    return invited.json()


async def test_config_endpoints_inherit_user_id_based_member_visibility() -> None:
    """三个模块不另写一套「谁是成员」：项目可见与否整体交给 ``identity.get_project``（入口、写库前复查、删除前的确认
    都是它）。身份服务收口后，成员行带 ``userId`` 就只按 ``userId`` 判定，显示名相同不算成员——合并 main 的治理改动时
    用这条锁住：成员行的 ``name`` 是甲的显示名、``userId`` 却是乙，甲对三个模块一律 404 ``project_not_found``
    （带着仓库 / 版本权限也一样，写与出网读一次都不出站），乙读得到。"""
    fake = FakeGit()
    fake.stub("api")
    app = make_app(fake, require_auth=True)
    async with running(app), new_client(app) as admin:
        await login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await create_project(admin, "cfg-visible")
        named = await _invite(
            admin,
            "cfg_named",
            ["project.view", "project.repo.manage", "project.version.manage"],
            "cfg-named@example.com",
        )
        holder = await _invite(
            admin,
            "cfg_holder",
            # WHTEST-728 后配置模块的列表读按各自管理点放行：可见性用例给 holder 配齐管理点，
            # 让断言聚焦「成员可见性按 userId 判定」（仅 project.view 拿不到配置读已由颗粒度用例锁定）。
            ["project.view", "project.repo.manage", "project.version.manage", "project.secret.manage"],
            "cfg-holder@example.com",
        )
        added = await admin.post(
            "/api/v1/projects/cfg-visible/members", json={"name": named["displayName"], "userId": holder["id"]}
        )
        assert added.status_code == 200, added.text
        base = "/api/v1/projects/cfg-visible"
        async with new_client(app) as named_client, new_client(app) as holder_client:
            await login(named_client, "cfg-named@example.com", PWD)
            await login(holder_client, "cfg-holder@example.com", PWD)
            for path in ("/secrets", "/repos", "/versions"):
                resp = await named_client.get(base + path)
                assert (resp.status_code, resp.json().get("code")) == (404, "project_not_found"), path
                assert (await holder_client.get(base + path)).status_code == 200, path
            for method, path in (("POST", "/repos"), ("POST", "/repos/refs"), ("POST", "/versions")):
                resp = await named_client.request(method, base + path, json={"url": repo_url("api")})
                assert (resp.status_code, resp.json().get("code")) == (404, "project_not_found"), (method, path)
    assert fake.requests == [], "项目不可见：一次都不该出站"
    assert app.state.runtime.core.project_config._store.list_secrets("t-1", "cfg-visible") == []
    assert app.state.runtime.core.project_config._store.list_repos("t-1", "cfg-visible") == []
    assert app.state.runtime.core.project_config._store.list_versions("t-1", "cfg-visible") == []
