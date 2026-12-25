"""出站纪律（``project_config.remote``）：专用执行器、出站名额与排队超时、预算、批内分组与去重、冷却与主机暂停，
以及注入的出站前复核（design-v2 §6.5）；取提交与文件变更（``Outbound.fetch_changes``）与取某引用最近的提交
（``Outbound.fetch_commits``）共用第二档名额 / 执行器 / 熔断，且都与引用解析分开。

全部不联网：解析走注入的假 resolver，或经 ``httpx.MockTransport`` 的假 Git 服务端（主机用私网 IP 字面量，不触发 DNS）。
出站前复核在这里是替身 ``FakeCredentials``（按密钥记 origin，复核 origin 三元组）；真实的复核（读密钥表 + 密钥盒解密）
由服务层实现并注入。其它测试文件只从这里导入非测试名字，不会重复收集用例。
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import threading
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from wharttest_contracts import ServiceError
from wharttest_services import git_refs
from wharttest_services.git_refs import (
    Advertisement,
    Commit,
    FileChange,
    GitRemoteError,
    OutboundPolicy,
    RangeChanges,
    UrlValidationError,
)
from wharttest_services.project_config import remote
from wharttest_services.project_config.remote import (
    MESSAGES,
    Outbound,
    Outcome,
    RangeOutcome,
    Target,
    busy_error,
    inline_error,
    target_for,
)

# ---- 共用常量与替身（同组测试文件可从这里导入非测试名字）----

# RFC1918 字面量主机：不触发 DNS 解析，出站策略默认放行私网段。
HOST = "10.0.8.7"
ORIGIN = f"https://{HOST}"
ADV = git_refs.ADVERTISEMENT_CONTENT_TYPE
RESULT = git_refs.RESULT_CONTENT_TYPE
TENANT, PROJECT = "t-1", "p-1"


def sha(digit: str) -> str:
    """40 位十六进制提交号（同一个字符重复 40 次）。"""
    assert digit in "123456789abcdef"
    return digit * 40


def repo_url(name: str, host: str = HOST, scheme: str = "https", port: int | None = None) -> str:
    netloc = host if port is None else f"{host}:{port}"
    return f"{scheme}://{netloc}/team/{name}"


def _outbound(fake: FakeGit) -> int:
    return len(fake.requests)


def _busy(note: str) -> dict[str, Any]:
    return {"code": "remote_busy", "message": f"{MESSAGES['remote_busy']}（{note}）"}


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


class KeyUnavailable(Exception):
    """主密钥不可用的替身（真实实现是 ``secretbox.SecretKeyUnavailable``）：任何出站路径都不可用。"""


class FakeCredentials:
    """出站前复核的替身（``remote.CredentialLookup``）：按密钥 id 记 ``(origin, username, token)``，复核 origin 三元组。

    与 ``Outbound`` 的契约：没通过就返回一个行内错误的 ``Outcome``（令牌不会发出）；密钥不存在、主密钥不可用则抛出。
    """

    def __init__(self) -> None:
        self.secrets: dict[str, tuple[str, str, str]] = {}
        self.undecryptable: set[str] = set()
        self.lost: set[str] = set()  # 这些密钥 id 视为不存在
        self.unavailable: Exception | None = None  # 设置后任何出站路径都不可用（主密钥 missing / invalid）
        self.calls: list[tuple[str, str, str | None]] = []
        self.threads: set[int] = set()

    def stub(self, secret_id: str, *, origin: str = ORIGIN, username: str = "git", token: str = "plain-token-value") -> str:
        self.secrets[secret_id] = (origin, username, token)
        return secret_id

    def __call__(self, tenant_id: str, project_id: str, target: Target) -> tuple[str, str] | Outcome:
        self.calls.append((tenant_id, project_id, target.secret_id))
        self.threads.add(threading.get_ident())
        if self.unavailable is not None:
            raise self.unavailable
        if target.secret_id is None:
            return "", ""
        if target.secret_id in self.lost:
            raise ServiceError(
                "secret_not_found", MESSAGES["secret_not_found"], data={"field": "secretId"}, http_status=404
            )
        origin, username, token = self.secrets[target.secret_id]
        if origin != target.origin:
            return Outcome(error=inline_error("secret_origin_mismatch"))
        if target.secret_id in self.undecryptable:
            return Outcome(error=inline_error("secret_undecryptable"))
        return username, token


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


# ---- 被测对象的装配 ----


@pytest.fixture
async def make_outbound() -> AsyncIterator[Callable[..., Outbound]]:
    """造被测 ``Outbound``：缺省用真实的 ``git_refs.resolve``（配假 Git 服务端）与测试用出站前复核。

    用例结束时关掉它的专用执行器：``Outbound`` 的生命周期属于持有它的服务，测试里不留空闲线程。
    """
    made: list[Outbound] = []

    def make(
        *,
        fake: FakeGit | None = None,
        resolver: remote.Resolver | None = None,
        fetcher: remote.Fetcher | None = None,
        commit_lister: remote.CommitLister | None = None,
        credentials: FakeCredentials | None = None,
        clock: Clock | None = None,
    ) -> Outbound:
        instance = Outbound(
            credentials=credentials if credentials is not None else FakeCredentials(),
            resolver=resolver if resolver is not None else git_refs.resolve,
            fetcher=fetcher,
            commit_lister=commit_lister,
            policy=OutboundPolicy(),
            transport=httpx.MockTransport(fake) if fake is not None else None,
            clock=clock if clock is not None else Clock(),
        )
        made.append(instance)
        return instance

    yield make
    for instance in made:
        instance._executor.shutdown(wait=False)
        instance._fetch_executor.shutdown(wait=False)


# ----------------------------------------------------------------------
# 批内分组、去重与短路
# ----------------------------------------------------------------------
async def test_same_repository_is_resolved_once_per_batch(make_outbound: Callable[..., Outbound]) -> None:
    tracking = TrackingResolver()
    outbound = make_outbound(resolver=tracking)
    a, b = target_for("a", repo_url("a"), None), target_for("b", repo_url("b"), None)

    rows = await outbound.resolve_batch(TENANT, PROJECT, [a, target_for("a", a.url, None), b, a], budget_s=None)

    assert list(rows) == ["a", "b"]  # 同一仓库（key）在批内只解析一次，结果每个 key 一行
    assert tracking.calls == 2 and all(outcome.ok for outcome in rows.values())


async def test_same_token_failure_short_circuits_and_cools_down(make_outbound: Callable[..., Outbound]) -> None:
    clock = Clock()
    fake = FakeGit()
    creds = FakeCredentials()
    secret = creds.stub("sec-1")
    targets = []
    for index in range(12):  # 12 个仓库共用同一把令牌
        fake.stub(f"r{index}")
        targets.append(target_for(f"r{index}", repo_url(f"r{index}"), secret))
    outbound = make_outbound(fake=fake, clock=clock, credentials=creds)
    for stub in fake.repos.values():
        stub.mode = "auth"  # 建完之后把远端切成 401
    before = _outbound(fake)

    first = await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=None)
    assert [outcome.ok for outcome in first.values()] == [False] * 12
    assert all(outcome.error["code"] == "remote_auth_failed" for outcome in first.values())
    assert _outbound(fake) == before + 1, "同令牌 12 个仓库，第一个 401 之后只出网 1 次"
    notes = [remote.COMBO_SHORT_CIRCUIT_NOTE in outcome.error["message"] for outcome in first.values()]
    assert notes.count(True) == 11 and notes.count(False) == 1

    second = await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=None)  # 冷却期内不再出站
    assert _outbound(fake) == before + 1 and all(outcome.error is not None for outcome in second.values())
    assert all("60 秒内不再重试" in outcome.error["message"] for outcome in second.values())

    # 显式的单仓库同步每个冷却期允许穿透一次；穿透后仍失败不延长冷却、也不重置穿透
    explicit = await outbound.resolve_batch(TENANT, PROJECT, [targets[1]], budget_s=None, explicit=["r1"])
    assert (_outbound(fake), explicit["r1"].error["code"]) == (before + 2, "remote_auth_failed")
    assert "未请求" not in explicit["r1"].error["message"]
    again = await outbound.resolve_batch(TENANT, PROJECT, [targets[1]], budget_s=None, explicit=["r1"])
    assert _outbound(fake) == before + 2 and "60 秒内不再重试" in again["r1"].error["message"]

    clock.now += remote.COMBO_COOLDOWN_S + 1  # 冷却结束：恢复出站
    await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=None)
    assert _outbound(fake) == before + 3  # 组内第一个真出站，其余 11 个又被批内短路


async def test_forget_secret_clears_its_cooldown(make_outbound: Callable[..., Outbound]) -> None:
    fake = FakeGit()
    fake.stub("api")
    creds = FakeCredentials()
    secret = creds.stub("sec-1")
    outbound = make_outbound(fake=fake, credentials=creds)
    target = target_for("api", repo_url("api"), secret)
    fake.repos["api"].mode = "auth"
    first = await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None)
    assert first["api"].error["code"] == "remote_auth_failed"
    fake.repos["api"].mode = "ok"
    before = _outbound(fake)
    assert (await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None))["api"].error is not None  # 还在冷却里
    assert _outbound(fake) == before

    outbound.forget_secret(secret)  # 密钥值被更新 / 密钥被删除时由调用方执行
    synced = (await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None))["api"]

    assert (synced.ok, _outbound(fake)) == (True, before + 2)  # 成功的解析是一次 GET + 一次 POST
    assert synced.advertisement is not None and synced.advertisement.resolve("main") == ("refs/heads/main", sha("a"))
    assert outbound._breaker._cooldowns == {}


async def test_successful_explicit_sync_clears_the_cooldown(make_outbound: Callable[..., Outbound]) -> None:
    """显式同步穿透冷却后成功：该组合的冷却随之清除（令牌显然可用），之后的批量解析不必再等冷却期。"""
    fake = FakeGit()
    fake.stub("api")
    outbound = make_outbound(fake=fake)
    target = target_for("api", repo_url("api"), None)
    fake.repos["api"].mode = "forbid"  # 403：认证类失败，进冷却
    first = (await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None))["api"]
    assert first.error["code"] == "remote_forbidden"
    fake.repos["api"].mode = "ok"

    synced = (await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None, explicit=["api"]))["api"]

    assert synced.ok and outbound._breaker._cooldowns == {}
    before = _outbound(fake)
    after = (await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None))["api"]
    assert after.ok and _outbound(fake) == before + 2


async def test_origin_is_suspended_after_repeated_auth_failures(make_outbound: Callable[..., Outbound]) -> None:
    clock = Clock()
    fake = FakeGit()
    creds = FakeCredentials()
    targets = []
    for index in range(remote.ORIGIN_AUTH_FAIL_THRESHOLD + 1):  # 7 个仓库各用一把不同的令牌
        creds.stub(f"s{index}")
        fake.stub(f"o{index}")
        targets.append(target_for(f"o{index}", repo_url(f"o{index}"), f"s{index}"))
    outbound = make_outbound(fake=fake, clock=clock, credentials=creds)
    for target in targets[: remote.ORIGIN_AUTH_FAIL_THRESHOLD]:
        fake.repos[target.key].mode = "auth"
        # 一分钟内 6 个不同的令牌各失败一次（各是独立的组合，互不短路）
        outcome = (await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None))[target.key]
        assert outcome.error["code"] == "remote_auth_failed"
    before = _outbound(fake)

    late = targets[-1]  # 全新的组合：没有冷却，但 origin 已被暂停
    fake.repos[late.key].mode = "auth"
    suspended = await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=None)
    assert (suspended[late.key].error["code"], _outbound(fake)) == ("remote_auth_suspended", before)
    explicit = await outbound.resolve_batch(TENANT, PROJECT, [late], budget_s=None, explicit=[late.key])  # origin 级暂停不穿透
    assert (explicit[late.key].error["code"], _outbound(fake)) == ("remote_auth_suspended", before)

    clock.now += remote.ORIGIN_SUSPEND_S + 1  # 暂停与组合冷却都已过期：出站恢复
    resumed = await outbound.resolve_batch(TENANT, PROJECT, [late], budget_s=None)
    assert (resumed[late.key].error["code"], _outbound(fake)) == ("remote_auth_failed", before + 1)


async def test_unreachable_host_short_circuits_the_batch_and_cools_down(
    make_outbound: Callable[..., Outbound],
) -> None:
    """§6.5：``remote_unreachable`` 按 origin 在批内短路（「同主机已失败，未请求」），并让同 (origin, 密钥) 组合
    冷却 60 秒——冷却期内批量解析零出站，显式的单仓库同步照旧每个冷却期穿透一次。"""
    clock = Clock()
    fake = FakeGit()
    for name in ("a", "b", "c"):
        fake.stub(name)
    outbound = make_outbound(fake=fake, clock=clock)
    targets = [target_for(name, repo_url(name), None) for name in ("a", "b", "c")]
    for stub in fake.repos.values():
        stub.mode = "down"
    before = _outbound(fake)
    unreachable = MESSAGES["remote_unreachable"]

    rows = await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=remote.BATCH_BUDGET_S)
    assert _outbound(fake) == before + 1, "同主机 3 个仓库：第一个连不上之后只出网 1 次"
    assert [(rows[target.key].ok, rows[target.key].error) for target in targets] == [
        (False, {"code": "remote_unreachable", "message": unreachable}),
        (False, {"code": "remote_unreachable", "message": f"{unreachable}（{remote.ORIGIN_SHORT_CIRCUIT_NOTE}）"}),
        (False, {"code": "remote_unreachable", "message": f"{unreachable}（{remote.ORIGIN_SHORT_CIRCUIT_NOTE}）"}),
    ]

    cooled = f"{unreachable}（{remote.COOLDOWN_NOTE.format(seconds='60')}）"
    rows = await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=remote.BATCH_BUDGET_S)  # 冷却期内：零出站
    assert _outbound(fake) == before + 1
    assert {outcome.error["message"] for outcome in rows.values()} == {cooled}

    explicit = await outbound.resolve_batch(TENANT, PROJECT, [targets[0]], budget_s=None, explicit=["a"])  # 穿透一次：真出站、仍失败
    assert (explicit["a"].error, _outbound(fake)) == ({"code": "remote_unreachable", "message": unreachable}, before + 2)
    clock.now += remote.COMBO_COOLDOWN_S + 1  # 冷却结束：组内第一个真出站，其余两个又被批内短路
    rows = await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=remote.BATCH_BUDGET_S)
    assert all(outcome.error is not None for outcome in rows.values())
    assert _outbound(fake) == before + 3


async def _until(condition: Callable[[], bool]) -> None:
    """等到条件成立（最多 2 秒）：用可观察的状态钉住顺序，不靠固定的 sleep。"""
    deadline = time.monotonic() + 2.0
    while not condition():
        assert time.monotonic() < deadline, "condition not reached in time"
        await asyncio.sleep(0.005)


async def test_origin_failure_while_queued_short_circuits_once_the_slot_is_granted(
    make_outbound: Callable[..., Outbound], monkeypatch: pytest.MonkeyPatch
) -> None:
    """同主机不可达后，批内其余同主机的仓库不再出站——包括排队等名额的那些：拿到名额后再查一次批内短路。"""
    monkeypatch.setattr(remote, "OUTBOUND_QUEUE_TIMEOUT_S", 5.0)
    fake = FakeGit()
    for index in range(3):
        fake.stub(f"h{index}", delay=0.4)  # 三个别的主机的慢解析先占掉 3 个出站名额
    fake.stub("a", mode="down", delay=0.15)
    fake.stub("b")
    creds = FakeCredentials()
    creds.stub("s-1")  # b 带另一把令牌：与 a 不同组，组间并发
    outbound = make_outbound(fake=fake, credentials=creds)
    holders = [
        asyncio.create_task(
            outbound.resolve_batch(TENANT, PROJECT, [target_for(f"h{index}", repo_url(f"h{index}", host=f"10.0.9.{index}"), None)], budget_s=None)
        )
        for index in range(3)
    ]
    await _until(lambda: len(fake.requests) >= 3)  # 3 个名额已被占用

    rows = await outbound.resolve_batch(  # a 拿到第 4 个名额；b 在批内排队
        TENANT, PROJECT, [target_for("a", repo_url("a"), None), target_for("b", repo_url("b"), "s-1")], budget_s=None
    )

    unreachable = MESSAGES["remote_unreachable"]
    assert rows["a"].error == {"code": "remote_unreachable", "message": unreachable}
    assert rows["b"].error == {"code": "remote_unreachable", "message": f"{unreachable}（{remote.ORIGIN_SHORT_CIRCUIT_NOTE}）"}
    assert fake.calls("b") == []  # b 一直在排队：a 失败后它拿到名额，但没有出站
    assert all(next(iter(row.values())).ok for row in await asyncio.gather(*holders))


@pytest.mark.parametrize("budget", ["BATCH_BUDGET_S", "SYNC_ALL_BUDGET_S"])
async def test_budget_exhausted_is_reported_inline_without_outbound(
    make_outbound: Callable[..., Outbound], monkeypatch: pytest.MonkeyPatch, budget: str
) -> None:
    """§6.5：到点后尚未出站的行标 ``remote_busy``（「本次解析预算已用完，请重试」），每个仓库仍有一行，不出站。"""
    tracking = TrackingResolver()
    outbound = make_outbound(resolver=tracking)
    targets = [target_for("api", repo_url("api"), None), target_for("web", "https://10.0.8.8/team/web", None)]
    assert all(outcome.ok for outcome in (await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=None)).values())
    calls = tracking.calls

    monkeypatch.setattr(remote, budget, -1.0)
    rows = await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=getattr(remote, budget))

    busy = _busy(remote.BUDGET_BUSY_NOTE)
    assert {key: (o.ok, o.advertisement, o.error, o.unstarted) for key, o in rows.items()} == {
        "api": (False, None, busy, True),
        "web": (False, None, busy, True),
    }
    assert tracking.calls == calls


# ----------------------------------------------------------------------
# 熔断表有界
# ----------------------------------------------------------------------
async def test_breaker_tables_are_bounded(
    make_outbound: Callable[..., Outbound], monkeypatch: pytest.MonkeyPatch
) -> None:
    """每次失败的出站换一个 (origin, 密钥) 组合就登记一条冷却；失败的创建不落库、受不到仓库数上限的约束。
    表必须有界：满表先清掉已过窗口的条目，仍满就丢最旧的。被丢掉记录的组合至多多出站一次。"""
    monkeypatch.setattr(remote, "MAX_BREAKER_ENTRIES", 64)
    clock = Clock()

    def unreachable(url: str, **kwargs: Any) -> Advertisement:
        raise GitRemoteError("remote_unreachable")

    outbound = make_outbound(resolver=unreachable, clock=clock)
    targets = [target_for(f"r{index}", f"https://10.0.{index // 250}.{index % 250}/team/r", None) for index in range(200)]
    rows = await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=None)  # 200 个不同主机 = 200 个组合，全部真出站
    assert [outcome.error["code"] for outcome in rows.values()] == ["remote_unreachable"] * 200
    breaker = outbound._breaker
    assert len(breaker._cooldowns) == remote.MAX_BREAKER_ENTRIES

    clock.now += remote.COMBO_COOLDOWN_S + 1  # 冷却全部过期：下一条登记先把它们清掉
    late = target_for("late", "https://10.0.8.7/team/late", None)
    outcome = (await outbound.resolve_batch(TENANT, PROJECT, [late], budget_s=None))["late"]
    assert (outcome.error["code"], len(breaker._cooldowns)) == ("remote_unreachable", 1)


def test_breaker_sweep_prunes_stale_windows_but_keeps_live_suspensions(monkeypatch: pytest.MonkeyPatch) -> None:
    """清扫是全表的：别的 origin 过了 60 秒窗口的认证失败记录一并清掉；未过期的 origin 暂停不会被挤掉
    （它防的是出口 IP 被封，丢不得），到期后照旧按 ``admit`` 惰性清理。"""
    monkeypatch.setattr(remote, "MAX_BREAKER_ENTRIES", 8)
    clock = Clock()
    breaker = remote.Breaker(clock)
    host = "https://10.0.8.7"

    def on_host(key: str, secret_id: str) -> Target:
        return target_for(key, f"{host}/team/{key}", secret_id)

    for index in range(remote.ORIGIN_AUTH_FAIL_THRESHOLD):  # 一分钟内 6 个不同令牌各失败一次 → 该 origin 暂停
        breaker.record(on_host(f"r{index}", f"s{index}"), "remote_auth_failed")
    for index in range(2):  # 另两个主机各失败一次：认证失败窗口按 origin 记
        breaker.record(target_for(f"a{index}", f"https://10.0.9.{index}/team/a", "t"), "remote_auth_failed")
    for index in range(20):  # 灌到上限：丢的是时间戳最早的失败记录
        breaker.record(target_for(f"x{index}", f"https://10.0.10.{index}/team/x", None), "remote_unreachable")
    assert breaker._size() == remote.MAX_BREAKER_ENTRIES
    assert breaker.admit(on_host("r0", "s0"), explicit=False)["code"] == "remote_auth_suspended"

    clock.now += remote.COMBO_COOLDOWN_S + 1  # 冷却与认证窗口都过期，暂停还剩约 240 秒
    breaker.record(target_for("late", "https://10.0.11.1/team/late", None), "remote_unreachable")
    assert (len(breaker._cooldowns), breaker._auth_failures, list(breaker._suspended)) == (1, {}, [host])
    assert breaker.admit(on_host("r0", "s0"), explicit=False)["code"] == "remote_auth_suspended"
    clock.now += remote.ORIGIN_SUSPEND_S
    assert breaker.admit(on_host("r0", "s0"), explicit=False) is None and breaker._suspended == {}


# ----------------------------------------------------------------------
# 出站不占事件循环、并发上限与排队超时
# ----------------------------------------------------------------------
async def test_outbound_never_runs_on_the_event_loop(make_outbound: Callable[..., Outbound]) -> None:
    finished_at: list[float] = []
    worker_threads: set[int] = set()

    def blocking(url: str, **kwargs: Any) -> Advertisement:
        time.sleep(0.25)  # 阻塞的是专用执行器的工作线程
        worker_threads.add(threading.get_ident())
        finished_at.append(time.monotonic())
        return Advertisement("main", ("HEAD", sha("a")), {"refs/heads/main": sha("a")}, "sha1")

    creds = FakeCredentials()
    outbound = make_outbound(resolver=blocking, credentials=creds)
    loop_thread = threading.get_ident()
    sync = asyncio.create_task(
        outbound.resolve_batch(TENANT, PROJECT, [target_for("api", repo_url("api"), None)], budget_s=None)
    )
    await asyncio.sleep(0.03)
    health = []
    for _ in range(5):  # 解析阻塞期间，事件循环照常周转（< 50 ms），且都早于解析结束
        began = time.perf_counter()
        await asyncio.sleep(0.01)
        health.append((time.perf_counter() - began, time.monotonic()))
    assert (await sync)["api"].ok
    assert len(finished_at) == 1 and all(done < finished_at[-1] for _, done in health)
    assert all(elapsed < 0.05 for elapsed, _ in health)
    assert len(worker_threads) == 1 and loop_thread not in worker_threads
    assert creds.threads == worker_threads  # 出站前复核同样在工作线程里，不在事件循环上


async def test_outbound_concurrency_is_capped_and_queueing_times_out(
    make_outbound: Callable[..., Outbound], monkeypatch: pytest.MonkeyPatch
) -> None:
    tracking = TrackingResolver(delay=0.05)
    outbound = make_outbound(resolver=tracking)
    targets = [target_for(f"api{index}", f"https://10.0.8.{index}/team/api", None) for index in range(1, 13)]  # 12 个不同主机 = 12 个组，互不串行
    for target in targets:
        await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None)
    assert tracking.peak == 1, "单目标批次不会并发"
    await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=remote.SYNC_ALL_BUDGET_S)
    assert tracking.peak == remote.OUTBOUND_CONCURRENCY == 4  # 进程内并发上限

    monkeypatch.setattr(remote, "OUTBOUND_QUEUE_TIMEOUT_S", 0.05)
    tracking.delay = 0.3
    slow = [asyncio.create_task(outbound.resolve_batch(TENANT, PROJECT, [t], budget_s=None)) for t in targets[:4]]  # 占满 4 个名额
    calls = tracking.calls
    for _ in range(200):  # 等到 4 个慢解析都已在飞（最多 1 秒），不靠固定的 sleep
        if tracking.calls == calls + 4:
            break
        await asyncio.sleep(0.005)
    assert tracking.calls == calls + 4
    queued = await outbound.resolve_batch(TENANT, PROJECT, [targets[4]], budget_s=None)
    assert (queued["api5"].error, queued["api5"].unstarted) == (_busy(remote.QUEUE_BUSY_NOTE), True), "排队超过上限仍拿不到出站名额"
    result = await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=remote.SYNC_ALL_BUDGET_S)
    assert [(o.ok, o.error, o.unstarted) for o in result.values()] == [(False, _busy(remote.QUEUE_BUSY_NOTE), True)] * 12
    assert tracking.calls == calls + 4  # 排队超时的行根本没出站
    done = await asyncio.gather(*slow)
    assert all(next(iter(row.values())).ok for row in done)


def test_outbound_survives_a_new_event_loop() -> None:
    """同一个应用进出多次（换了事件循环）：出站名额的信号量跟着重建，不会绑死在旧循环上。"""
    outbound = Outbound(
        credentials=FakeCredentials(), resolver=TrackingResolver(), policy=OutboundPolicy(), transport=None, clock=Clock()
    )
    try:
        for _ in range(2):
            rows = asyncio.run(outbound.resolve_batch(TENANT, PROJECT, [target_for("api", repo_url("api"), None)], budget_s=None))
            assert rows["api"].ok
    finally:
        outbound._executor.shutdown(wait=False)


# ----------------------------------------------------------------------
# 出站前复核（注入的 credentials）
# ----------------------------------------------------------------------
async def test_credentials_are_looked_up_before_every_outbound(make_outbound: Callable[..., Outbound]) -> None:
    seen: dict[str, dict[str, Any]] = {}

    def resolver(url: str, **kwargs: Any) -> Advertisement:
        seen[url] = kwargs
        return Advertisement("main", ("HEAD", sha("a")), {"refs/heads/main": sha("a")}, "sha1")

    creds = FakeCredentials()
    creds.stub("sec-1", username="alice", token="plain-token-value")
    clock = Clock()
    outbound = make_outbound(resolver=resolver, credentials=creds, clock=clock)
    plain = target_for("plain", repo_url("plain"), None)
    authed = target_for("api", repo_url("api"), "sec-1")

    rows = await outbound.resolve_batch("t-9", "p-9", [plain, authed], budget_s=None)

    assert all(outcome.ok for outcome in rows.values())
    assert sorted(creds.calls, key=lambda call: call[2] or "") == [("t-9", "p-9", None), ("t-9", "p-9", "sec-1")]  # 不带密钥的仓库也复核
    assert (seen[plain.url]["username"], seen[plain.url]["secret"]) == ("", "")  # 匿名出站
    assert (seen[authed.url]["username"], seen[authed.url]["secret"]) == ("alice", "plain-token-value")
    policy, transport = seen[authed.url]["policy"], seen[authed.url]["transport"]
    assert policy is outbound._policy and transport is outbound._transport
    assert seen[authed.url]["deadline"] == clock.now + remote.RESOLVE_DEADLINE_S


@pytest.mark.parametrize(
    ("secret_id", "code"),
    [("sec-1", "secret_origin_mismatch"), ("sec-2", "secret_undecryptable")],
)
async def test_failed_recheck_is_reported_inline_and_never_sends_the_token(
    make_outbound: Callable[..., Outbound], secret_id: str, code: str
) -> None:
    """出站前复核才是安全边界：令牌只会发往与密钥 origin 三元组完全相同的地址；复核没通过就不出站、不登记冷却。"""
    fake = FakeGit()
    fake.stub("api")
    creds = FakeCredentials()
    creds.stub("sec-1", origin="https://gitlab.example.com")  # 密钥绑在别的 origin 上
    creds.stub("sec-2")
    creds.undecryptable.add("sec-2")
    outbound = make_outbound(fake=fake, credentials=creds)

    outcome = (await outbound.resolve_batch(TENANT, PROJECT, [target_for("api", repo_url("api"), secret_id)], budget_s=None))["api"]

    assert (outcome.ok, _outbound(fake)) == (False, 0)
    assert outcome.error == {"code": code, "message": MESSAGES[code]}
    assert outbound._breaker._size() == 0


async def test_recheck_failure_fails_the_whole_batch(make_outbound: Callable[..., Outbound]) -> None:
    """主密钥不可用时全部出站路径一律失败（不带凭据的仓库也不出站）；密钥不存在原样上抛。文案不带异常文本。"""
    tracking = TrackingResolver()
    creds = FakeCredentials()
    outbound = make_outbound(resolver=tracking, credentials=creds)
    targets = [target_for("plain", repo_url("plain"), None), target_for("api", repo_url("api"), "sec-1")]
    creds.unavailable = KeyUnavailable("主密钥不可用")

    with pytest.raises(KeyUnavailable):
        await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=None)
    assert tracking.calls == 0

    creds.unavailable = None
    creds.stub("sec-1")
    creds.lost.add("sec-1")
    with pytest.raises(ServiceError) as excinfo:
        await outbound.resolve_batch(TENANT, PROJECT, [targets[1]], budget_s=None)
    assert (excinfo.value.code, excinfo.value.http_status) == ("secret_not_found", 404)
    assert outbound._breaker._size() == 0


def test_invalid_url_cannot_be_built_into_a_target() -> None:
    """绕过 ``target_for`` 直接构造也一样：``origin`` 由 ``url`` 派生，``url`` 不合法时构造即抛，执行器拿不到畸形地址。"""
    for url, code, reason in (
        ("git@github.com:team/repo.git", "repo_unsupported_url", ""),
        ("https://a..example.com/x", "repo_url_invalid", "bad_host"),
        ("https://xn--vil-qqaa.example/x", "repo_url_invalid", "bad_host"),
    ):
        with pytest.raises(UrlValidationError) as excinfo:
            Target(key="bad", url=url, secret_id=None)
        assert (excinfo.value.code, excinfo.value.reason) == (code, reason)


async def test_url_validation_errors_from_the_resolver_are_reported_inline_without_outbound(
    make_outbound: Callable[..., Outbound]
) -> None:
    """解析器抛出的地址错误归成这一行的行内错误（400 一类），不出站、不登记冷却、不拖垮整批。"""

    def resolver(url: str, **kwargs: Any) -> Advertisement:
        if url.endswith("/bad"):
            raise UrlValidationError("repo_unsupported_url", "")
        return Advertisement("main", ("HEAD", sha("a")), {"refs/heads/main": sha("a")}, "sha1")

    fake = FakeGit()
    outbound = make_outbound(fake=fake, resolver=resolver)
    targets = [target_for("bad", repo_url("bad"), None), target_for("api", repo_url("api"), None)]

    rows = await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=None)

    assert rows["bad"].error == {
        "code": "repo_unsupported_url",
        "message": "仅支持 HTTP(S) 仓库地址",
        "data": {"field": "url", "reason": ""},
    }
    assert (rows["api"].ok, _outbound(fake), outbound._breaker._size()) == (True, 0, 0)


# ----------------------------------------------------------------------
# 行内错误形状、reset 与 bind
# ----------------------------------------------------------------------
async def test_inline_errors_reset_and_bind(make_outbound: Callable[..., Outbound]) -> None:
    assert inline_error("remote_client_error", data={"status": 418}) == {
        "code": "remote_client_error",
        "message": MESSAGES["remote_client_error"],
        "data": {"status": 418},
    }
    assert inline_error("remote_unreachable", note=remote.ORIGIN_SHORT_CIRCUIT_NOTE) == {
        "code": "remote_unreachable",
        "message": f"{MESSAGES['remote_unreachable']}（{remote.ORIGIN_SHORT_CIRCUIT_NOTE}）",
    }
    assert busy_error(remote.QUEUE_BUSY_NOTE) == _busy(remote.QUEUE_BUSY_NOTE)
    assert MESSAGES.keys() >= set(git_refs.GIT_REMOTE_MESSAGES)  # remote_* 文案并进同一张表

    failing = {"now": True}

    def flaky(url: str, **kwargs: Any) -> Advertisement:
        if failing["now"]:
            raise GitRemoteError("remote_auth_failed")
        return Advertisement("main", ("HEAD", sha("a")), {"refs/heads/main": sha("a")}, "sha1")

    outbound = make_outbound(resolver=flaky)
    target = target_for("api", repo_url("api"), None)
    failed = (await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None))["api"]
    assert failed.error == {"code": "remote_auth_failed", "message": MESSAGES["remote_auth_failed"]}
    cooldown = (await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None))["api"]  # 冷却期内：不再出站
    assert cooldown.error["code"] == "remote_auth_failed" and "60 秒内不再重试" in cooldown.error["message"]

    outbound.reset()  # 重置到干净状态：熔断表清空，下一次照常出站
    assert outbound._breaker._size() == 0
    policy = OutboundPolicy(allowed_hosts=frozenset({HOST}))
    outbound.bind(policy=policy)
    outbound.bind()  # 不传就保持现状
    assert outbound._policy is policy
    failing["now"] = False
    assert (await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None))["api"].ok


def test_target_derives_origin_from_the_normalized_url() -> None:
    target = target_for("k", "https://GitLab.Example.COM.:8443/g/r.git/", "sec-1")
    assert target.origin == "https://gitlab.example.com:8443" == git_refs.normalize_origin("gitlab.example.com:8443")
    assert target.combo == ("https://gitlab.example.com:8443", "sec-1")
    assert target_for("k", "https://gitlab.example.com/g/r", None).combo == ("https://gitlab.example.com", "")


# ----------------------------------------------------------------------
# origin 由 url 派生、明文 http 不发凭据、残留 UnicodeError 不外泄（合并守护三条）
# ----------------------------------------------------------------------
def test_target_origin_is_derived_from_the_url_and_cannot_disagree() -> None:
    """``origin`` 不接受传入：由 ``url`` 经 ``normalize_repo_url`` 派生。直接构造、位置参数、``replace`` 都拿不到
    origin 与 url 不一致的目标——出站前复核与熔断用的 origin 因此恒等于实际请求地址的 origin。"""
    url = repo_url("api")
    target = Target(key="api", url=url, secret_id="s-1")
    assert target.origin == "https://10.0.8.7" == git_refs.normalize_repo_url(url).origin
    assert target == target_for("api", url, "s-1")
    assert dataclasses.replace(target, key="other").origin == target.origin
    for build in (
        lambda: Target(key="api", url=url, origin="https://gitlab.example.com", secret_id="s-1"),
        lambda: Target("api", url, "https://gitlab.example.com", "s-1"),
        lambda: dataclasses.replace(target, origin="https://gitlab.example.com"),
    ):
        with pytest.raises((TypeError, ValueError)):
            build()


async def test_token_only_goes_to_the_host_the_url_derives(make_outbound: Callable[..., Outbound]) -> None:
    fake = FakeGit()
    fake.stub("api")
    creds = FakeCredentials()
    creds.stub("s-1")  # 绑在 https://10.0.8.7：与仓库地址派生出的 origin 一致
    outbound = make_outbound(fake=fake, credentials=creds)

    outcome = (await outbound.resolve_batch(TENANT, PROJECT, [target_for("api", repo_url("api"), "s-1")], budget_s=None))["api"]

    assert outcome.ok
    assert {str(request.url.host) for request in fake.calls("api")} == {HOST}
    token = f"Basic {base64.b64encode(b'git:plain-token-value').decode()}"
    assert {request.headers["authorization"] for request in fake.calls("api")} == {token}


async def test_origin_and_url_cannot_disagree_so_tokens_never_go_to_a_declared_other_host(
    make_outbound: Callable[..., Outbound]
) -> None:
    """令牌只会发给密钥 origin 所声明的地址：拿一个「声明在 gitlab.example.com、地址却指向 10.0.8.7」的目标过一遍执行器，
    不允许有任何出站。这样的目标现在构造不出来；万一哪条构造路径漏了，这里也会红。"""
    fake = FakeGit()
    fake.stub("api")
    creds = FakeCredentials()
    creds.stub("s-1", origin="https://gitlab.example.com")  # 密钥绑在别处：按声明的 origin 复核会放行
    outbound = make_outbound(fake=fake, credentials=creds)
    url = repo_url("api")  # https://10.0.8.7/team/api
    built = 0
    for build in (
        lambda: Target(key="api", url=url, origin="https://gitlab.example.com", secret_id="s-1"),
        lambda: Target("api", url, "https://gitlab.example.com", "s-1"),
        lambda: dataclasses.replace(target_for("api", url, "s-1"), origin="https://gitlab.example.com"),
    ):
        try:
            target = build()
        except (TypeError, ValueError):
            continue
        built += 1
        outcome = (await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None))["api"]
        assert not outcome.ok and fake.calls("api") == []
    assert (built, fake.requests) == (0, [])


async def test_credentials_over_plaintext_http_are_refused_by_the_executor_without_cooldown(
    make_outbound: Callable[..., Outbound]
) -> None:
    """明文 http 不发凭据在执行器这一层的表现：带凭据的 http 目标拿行内错误、零出站、不登记冷却；匿名 http 不受影响；
    部署级开关打开之后才带着凭据出站。"""
    fake = FakeGit()
    fake.stub("api")
    fake.stub("plain")
    creds = FakeCredentials()
    creds.stub("s-1", origin="http://10.0.8.7")
    outbound = make_outbound(fake=fake, credentials=creds)
    authed = target_for("api", repo_url("api", scheme="http"), "s-1")
    plain = target_for("plain", repo_url("plain", scheme="http"), None)

    rows = await outbound.resolve_batch(TENANT, PROJECT, [authed, plain], budget_s=None)

    message = MESSAGES["remote_insecure_transport"]
    assert message == "明文 HTTP 不发送凭据，请改用 HTTPS，或由管理员显式开启"
    assert rows["api"].error == {"code": "remote_insecure_transport", "message": message, "data": {"reason": "plaintext_credentials"}}
    assert fake.calls("api") == []
    assert rows["plain"].ok and all("authorization" not in request.headers for request in fake.calls("plain"))
    assert outbound._breaker._size() == 0  # 确定性答案：不登记冷却

    outbound.bind(policy=OutboundPolicy(allow_plaintext_credentials=True))  # 管理员显式开启
    allowed = (await outbound.resolve_batch(TENANT, PROJECT, [authed], budget_s=None))["api"]

    assert allowed.ok
    assert len(fake.calls("api")) == 2  # 一次 GET + 一次 POST
    assert all(request.headers["authorization"].startswith("Basic ") for request in fake.calls("api"))


async def test_residual_unicode_error_from_the_resolver_is_inline_not_fatal(
    make_outbound: Callable[..., Outbound]
) -> None:
    """兜底：解析器里残留的 UnicodeError（idna / 编码）归成每一行的行内错误，不外泄成未捕获异常拖垮整批，也不登记冷却。"""

    def broken(url: str, **kwargs: Any) -> Advertisement:
        raise UnicodeError("idna: injected")

    outbound = make_outbound(resolver=broken)
    targets = [target_for(f"r{index}", repo_url(f"r{index}"), None) for index in range(3)]

    rows = await outbound.resolve_batch(TENANT, PROJECT, targets, budget_s=None)

    expected = {"code": "remote_protocol_error", "message": MESSAGES["remote_protocol_error"]}
    assert [rows[target.key].error for target in targets] == [expected] * 3
    assert outbound._breaker._size() == 0


# ----------------------------------------------------------------------
# 取提交与文件变更（fetch_changes）：同一条复核链、第二档预算、自己的名额 / 执行器 / 熔断表
# ----------------------------------------------------------------------
HAVE, WANT = sha("1"), sha("2")


def _changes() -> RangeChanges:
    return RangeChanges(
        (Commit(WANT, (HAVE,), "Ada", "ada@example.com", 1, 0, "Ada", "ada@example.com", 1, 0, "docs"),),
        (FileChange("README.md", "modified"),),
        False,
    )


class TrackingFetcher:
    """假的 fetcher：记录每次调用的参数与工作线程名，按 ``delay`` 阻塞，或抛 ``failure``。"""

    def __init__(self, delay: float = 0.0, failure: Exception | None = None) -> None:
        self.delay, self.failure = delay, failure
        self.calls: list[dict[str, Any]] = []
        self.threads: set[str] = set()

    def __call__(self, url: str, **kwargs: Any) -> RangeChanges:
        self.calls.append({"url": url, **kwargs})
        self.threads.add(threading.current_thread().name)
        if self.delay:
            time.sleep(self.delay)
        if self.failure is not None:
            raise self.failure
        return _changes()


async def test_fetch_changes_reuses_the_credential_chain_and_the_second_tier_deadline(
    make_outbound: Callable[..., Outbound],
) -> None:
    """取数与引用解析是同一条出站前复核链（令牌只发给 origin 相符的地址），截止时间换成片 C 的第二档预算。"""
    tracking, creds, clock = TrackingFetcher(), FakeCredentials(), Clock()
    creds.stub("sec-1", username="alice", token="plain-token-value")
    outbound = make_outbound(fetcher=tracking, credentials=creds, clock=clock)
    authed = target_for("api", repo_url("api"), "sec-1")
    plain = target_for("plain", repo_url("plain"), None)

    ok = await outbound.fetch_changes("t-9", "p-9", authed, have=HAVE, want=WANT)
    anonymous = await outbound.fetch_changes(TENANT, PROJECT, plain, have=HAVE, want=WANT)

    assert isinstance(ok, RangeOutcome) and ok.ok and ok.changes == _changes()
    assert anonymous.ok
    assert sorted(creds.calls, key=lambda call: call[2] or "") == [(TENANT, PROJECT, None), ("t-9", "p-9", "sec-1")]
    assert [(call["have"], call["want"]) for call in tracking.calls] == [(HAVE, WANT), (HAVE, WANT)]
    assert (tracking.calls[0]["username"], tracking.calls[0]["secret"]) == ("alice", "plain-token-value")
    assert (tracking.calls[1]["username"], tracking.calls[1]["secret"]) == ("", "")  # 不带密钥的仓库匿名出站
    assert all(call["deadline"] == clock.now + remote.FETCH_DEADLINE_S for call in tracking.calls)
    assert remote.FETCH_DEADLINE_S == git_refs.FETCH_DEADLINE_S > remote.RESOLVE_DEADLINE_S
    assert all(call["policy"] is outbound._policy and call["transport"] is outbound._transport for call in tracking.calls)
    assert [name.startswith("wharttest-git-fetch") for name in tracking.threads] == [True]  # 自己的专用执行器
    assert threading.current_thread().name not in tracking.threads


@pytest.mark.parametrize(
    ("secret_id", "code"),
    [("sec-1", "secret_origin_mismatch"), ("sec-2", "secret_undecryptable")],
)
async def test_failed_recheck_never_sends_the_token_on_the_fetch_path(
    make_outbound: Callable[..., Outbound], secret_id: str, code: str
) -> None:
    """复核没通过就不出站、不登记冷却：取数路径与引用解析一样，复核才是安全边界。"""
    tracking, creds = TrackingFetcher(), FakeCredentials()
    creds.stub("sec-1", origin="https://gitlab.example.com")  # 密钥绑在别的 origin 上
    creds.stub("sec-2")
    creds.undecryptable.add("sec-2")
    outbound = make_outbound(fetcher=tracking, credentials=creds)

    outcome = await outbound.fetch_changes(
        TENANT, PROJECT, target_for("api", repo_url("api"), secret_id), have=HAVE, want=WANT
    )

    assert (outcome.ok, tracking.calls) == (False, [])
    assert outcome.error == {"code": code, "message": MESSAGES[code]}
    assert outbound._fetch_breaker._size() == 0


async def test_recheck_failure_fails_the_whole_fetch(make_outbound: Callable[..., Outbound]) -> None:
    """主密钥不可用时任何出站路径一律失败；密钥不存在原样上抛（与 resolve_batch 同一口径）。"""
    tracking, creds = TrackingFetcher(), FakeCredentials()
    outbound = make_outbound(fetcher=tracking, credentials=creds)
    target = target_for("api", repo_url("api"), None)
    creds.unavailable = KeyUnavailable("主密钥不可用")

    with pytest.raises(KeyUnavailable):
        await outbound.fetch_changes(TENANT, PROJECT, target, have=HAVE, want=WANT)
    assert tracking.calls == []

    creds.unavailable = None
    creds.lost.add("sec-gone")
    with pytest.raises(ServiceError) as excinfo:
        await outbound.fetch_changes(
            TENANT, PROJECT, target_for("api", repo_url("api"), "sec-gone"), have=HAVE, want=WANT
        )
    assert (excinfo.value.code, excinfo.value.http_status) == ("secret_not_found", 404)
    assert outbound._fetch_breaker._size() == 0


async def test_fetch_failures_cool_down_only_the_fetch_path(make_outbound: Callable[..., Outbound]) -> None:
    """取数失败记进取数自己的熔断表：同一组合随后的取数被冷却短路、不再出站，但引用解析完全不受影响
    （既不进冷却、也不被短路）；冷却过期后取数成功，清掉取数路径的冷却。"""
    clock, creds = Clock(), FakeCredentials()
    fake = FakeGit()
    fake.stub("api")
    tracking = TrackingFetcher(failure=GitRemoteError("remote_unreachable"))
    outbound = make_outbound(fetcher=tracking, credentials=creds, fake=fake, clock=clock)
    target = target_for("api", repo_url("api"), None)

    failed = await outbound.fetch_changes(TENANT, PROJECT, target, have=HAVE, want=WANT)
    assert failed.error == {"code": "remote_unreachable", "message": MESSAGES["remote_unreachable"]}
    cooled = await outbound.fetch_changes(TENANT, PROJECT, target, have=HAVE, want=WANT)
    assert (cooled.ok, len(tracking.calls)) == (False, 1)  # 第二次没有出站
    assert cooled.error is not None and cooled.error["code"] == "remote_unreachable"
    note = f"（{remote.COOLDOWN_NOTE.format(seconds='60')}）"
    assert note in (cooled.error or {}).get("message", "")
    assert outbound._fetch_breaker._size() == 1 and outbound._breaker._size() == 0

    resolved = (await outbound.resolve_batch(TENANT, PROJECT, [target], budget_s=None))["api"]
    assert resolved.ok and len(fake.calls("api")) == 2  # 引用解析照常出站（GET + POST），没有被取数的失败连累

    # 显式重试每个冷却期允许穿透一次（用户点了重试）；穿透后仍失败不延长冷却，第二次显式也不再出站
    penetrated = await outbound.fetch_changes(TENANT, PROJECT, target, have=HAVE, want=WANT, explicit=True)
    assert (penetrated.ok, len(tracking.calls)) == (False, 2)
    again = await outbound.fetch_changes(TENANT, PROJECT, target, have=HAVE, want=WANT, explicit=True)
    assert (again.ok, len(tracking.calls)) == (False, 2)

    tracking.failure = None
    clock.now += remote.COMBO_COOLDOWN_S + 1  # 冷却过期
    assert (await outbound.fetch_changes(TENANT, PROJECT, target, have=HAVE, want=WANT)).ok
    assert outbound._fetch_breaker._size() == 0


async def test_reversed_range_is_an_inline_error_that_never_blames_the_remote(
    make_outbound: Callable[..., Outbound],
) -> None:
    """WHTEST-627：want 在 have 的历史里（引用被回退后再比较）——库层抛 ``RangeReversedError``，不是 ``GitRemoteError``。
    远端没有出错：给出行内错误（码可区分、文案静态），两张熔断表都不登记，同一组合随后的取数照常出站、不被冷却短路。"""
    reversed_range = git_refs.RangeReversedError()
    assert isinstance(reversed_range, ValueError) and not isinstance(reversed_range, GitRemoteError)
    assert reversed_range.code not in git_refs.GIT_REMOTE_ERROR_CODES  # 不是 remote_*：不归罪远端
    tracking = TrackingFetcher(failure=reversed_range)
    outbound = make_outbound(fetcher=tracking, credentials=FakeCredentials())
    target = target_for("api", repo_url("api"), None)

    outcome = await outbound.fetch_changes(TENANT, PROJECT, target, have=HAVE, want=WANT)

    assert (outcome.ok, outcome.changes) == (False, None)
    assert outcome.error == {"code": "changes_range_reversed", "message": reversed_range.message}
    assert outbound._fetch_breaker._size() == 0 and outbound._breaker._size() == 0

    tracking.failure = None
    recovered = await outbound.fetch_changes(TENANT, PROJECT, target, have=HAVE, want=WANT)
    assert recovered.ok and recovered.changes == _changes() and len(tracking.calls) == 2  # 没有被冷却短路


async def test_fetch_slots_and_executor_are_separate_from_reference_resolution(
    make_outbound: Callable[..., Outbound], monkeypatch: pytest.MonkeyPatch
) -> None:
    """一次几十秒的取数占着名额时，/anchors、/repos/refs 的引用解析照样立刻出站：名额与执行器都分开。"""
    monkeypatch.setattr(remote, "FETCH_CONCURRENCY", 1)
    monkeypatch.setattr(remote, "FETCH_EXECUTOR_WORKERS", 1)
    slow = TrackingFetcher(delay=0.4)
    tracking = TrackingResolver()
    outbound = make_outbound(fetcher=slow, resolver=tracking)
    fetch = asyncio.create_task(
        outbound.fetch_changes(TENANT, PROJECT, target_for("api", repo_url("api"), None), have=HAVE, want=WANT)
    )
    await _until(lambda: len(slow.calls) == 1)  # 取数已在飞，占着唯一的取数名额

    began = time.monotonic()
    rows = await outbound.resolve_batch(
        TENANT, PROJECT, [target_for("web", "https://10.0.8.8/team/web", None)], budget_s=None
    )
    assert rows["web"].ok, "取数在飞时引用解析不能被挤成 remote_busy"
    assert time.monotonic() - began < 0.3  # 没有等取数结束（它还要再睡 0.4 秒）
    assert [name.startswith("wharttest-git-fetch") for name in slow.threads] == [True]
    assert (await fetch).ok
    assert tracking.peak == 1


async def test_fetch_queue_times_out_beyond_the_limit(
    make_outbound: Callable[..., Outbound], monkeypatch: pytest.MonkeyPatch
) -> None:
    """取数名额满了排队超过上限 → remote_busy（出站排队已满），根本不出站；与引用解析的排队互不相干。"""
    monkeypatch.setattr(remote, "FETCH_CONCURRENCY", 1)
    monkeypatch.setattr(remote, "OUTBOUND_QUEUE_TIMEOUT_S", 0.05)
    slow = TrackingFetcher(delay=0.3)
    outbound = make_outbound(fetcher=slow)
    targets = [target_for(f"r{index}", f"https://10.0.{index}/team/r", None) for index in range(2)]
    first = asyncio.create_task(outbound.fetch_changes(TENANT, PROJECT, targets[0], have=HAVE, want=WANT))
    await _until(lambda: len(slow.calls) == 1)

    queued = await outbound.fetch_changes(TENANT, PROJECT, targets[1], have=HAVE, want=WANT)

    assert (queued.ok, queued.error) == (False, _busy(remote.QUEUE_BUSY_NOTE))
    assert len(slow.calls) == 1  # 排队超时的那次没有出站
    assert (await first).ok


# 取某引用最近的提交（fetch_commits）：与 fetch_changes 完全同构，共用第二档名额 / 执行器 / 熔断表
# ----------------------------------------------------------------------
async def test_fetch_commits_reuses_the_credential_chain_and_the_fetch_tier(
    make_outbound: Callable[..., Outbound],
) -> None:
    """取最近提交与取变更集走同一条出站前复核链（令牌只发给 origin 相符的地址）、同一个取数专用执行器与第二档截止时间；
    ``_commit_lister`` 注入生效，缺省是 ``git_refs.fetch_commits``。"""
    tracking, creds, clock = TrackingFetcher(), FakeCredentials(), Clock()
    creds.stub("sec-1", username="alice", token="plain-token-value")
    outbound = make_outbound(commit_lister=tracking, credentials=creds, clock=clock)
    assert outbound._commit_lister is tracking

    ok = await outbound.fetch_commits("t-9", "p-9", target_for("api", repo_url("api"), "sec-1"), want=WANT, depth=7)

    assert isinstance(ok, RangeOutcome) and ok.ok and ok.changes == _changes()
    assert creds.calls == [("t-9", "p-9", "sec-1")]  # 每次出站前都复核
    (call,) = tracking.calls
    assert (call["want"], call["depth"]) == (WANT, 7)
    assert (call["username"], call["secret"]) == ("alice", "plain-token-value")
    assert call["deadline"] == clock.now + remote.FETCH_DEADLINE_S  # 第二档截止时间，与引用解析分开
    assert call["policy"] is outbound._policy and call["transport"] is outbound._transport
    assert [name.startswith("wharttest-git-fetch") for name in tracking.threads] == [True]  # 取数专用执行器
    assert threading.current_thread().name not in tracking.threads
    assert make_outbound()._commit_lister is git_refs.fetch_commits  # 缺省注入


async def test_fetch_commits_failures_stay_on_the_fetch_breaker(
    make_outbound: Callable[..., Outbound],
) -> None:
    """复核不过：零出站、不登记、令牌不发；取数失败登记取数自己的熔断表（引用解析那张不动），同组合随后的取数被冷却短路。"""
    tracking, creds = TrackingFetcher(failure=GitRemoteError("remote_unreachable")), FakeCredentials()
    creds.stub("sec-1", origin="https://gitlab.example.com")  # 密钥绑在别的 origin 上
    outbound = make_outbound(commit_lister=tracking, credentials=creds)
    mismatched = target_for("api", repo_url("api"), "sec-1")

    mismatch = await outbound.fetch_commits(TENANT, PROJECT, mismatched, want=WANT, depth=5)
    assert (mismatch.ok, tracking.calls) == (False, [])  # 复核不过：零出站
    assert mismatch.error == {"code": "secret_origin_mismatch", "message": MESSAGES["secret_origin_mismatch"]}
    assert outbound._fetch_breaker._size() == 0

    anonymous = target_for("api", repo_url("api"), None)
    failed = await outbound.fetch_commits(TENANT, PROJECT, anonymous, want=WANT, depth=5)
    assert failed.error == {"code": "remote_unreachable", "message": MESSAGES["remote_unreachable"]}
    cooled = await outbound.fetch_commits(TENANT, PROJECT, anonymous, want=WANT, depth=5)
    assert (cooled.ok, len(tracking.calls)) == (False, 1)  # 第二次没有出站
    note = f"（{remote.COOLDOWN_NOTE.format(seconds='60')}）"
    assert note in (cooled.error or {}).get("message", "")
    # explicit=True（用户点了重试）每个冷却期穿透一次；穿透后仍失败不延长冷却，第二次显式也不再出站
    penetrated = await outbound.fetch_commits(TENANT, PROJECT, anonymous, want=WANT, depth=5, explicit=True)
    assert (penetrated.ok, len(tracking.calls)) == (False, 2)
    second = await outbound.fetch_commits(TENANT, PROJECT, anonymous, want=WANT, depth=5, explicit=True)
    assert (second.ok, len(tracking.calls)) == (False, 2)
    assert outbound._fetch_breaker._size() == 1 and outbound._breaker._size() == 0  # 只登记取数那张表
