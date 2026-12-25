"""出站解析的调用纪律（design-v2 §6.5）：专用执行器、出站名额、熔断、批内分组与去重、出站前复核。

本模块只管「怎么出站」：谁先谁后、拿不拿得到名额、失败之后多久不再重试、令牌只会发给谁。
解析结果怎么用、怎么落库由调用方（服务层）决定；密钥从哪里读、怎么解密同样由调用方注入
（``CredentialLookup``）——本模块不认识存储与密钥盒，只依赖 ``git_refs``。

- 出站一律经专用 ``ThreadPoolExecutor``，永不进 asyncio 默认执行器（那个池被操作日志落库、通知 PG IO、
  SMTP 投递共用）；内存模式也一样，不在事件循环上同步执行。
- 进程内最多 ``OUTBOUND_CONCURRENCY`` 个出站在飞，其余协程排队；排队超过 ``OUTBOUND_QUEUE_TIMEOUT_S``
  即 ``remote_busy``。
- 批内按 ``(origin, secret_id)`` 分组：组间并发、组内串行；同令牌认证失败或同主机不可达后，批内其余
  同组 / 同主机的仓库不再出站。同一仓库在批内只解析一次。
- 熔断记录挂在实例上（进程内字典），不落库、不进快照，重启即清；条目数有上限（失败的出站换组合即可登记，
  不受各模块的数量上限约束）。
- 出站前复核：每次出站前（在工作线程里）调用注入的 ``credentials``：重新读取密钥并校验它的 origin 与
  仓库地址的三元组相等，不等不出站；没通过就返回这一行的行内错误，令牌不会发出。
- ``Target.origin`` 由 ``url`` 派生、不接受传入：复核与熔断用的 origin 恒等于实际请求地址的 origin，「声明的 origin
  与 url 不一致」的目标构造不出来，令牌不会发往与声明不符的地址。
- 取提交与文件变更（``fetch_changes``，版本变更集用）是第二条出站路径：复用同一条出站前复核链与片 C 的第二档预算
  （``FETCH_DEADLINE_S``），但名额、专用执行器与熔断表都**与引用解析分开**——一次几十秒的取数不会把 ``/anchors``、
  ``/repos/refs`` 挤到排队超时，取数的失败也不会让同一组合的引用解析进冷却。取某引用最近的提交
  （``fetch_commits``）与它完全同构：同一条复核链、同一档预算，同一个名额 / 执行器 / 熔断表。
  按单条提交取改动（``fetch_commit_changes``，提交影响分析用）也是同一条车道：同一个名额 / 专用执行器 / 熔断表，
  一次取数在协议上是 2-4 个请求、共享 ``FETCH_DEADLINE_S`` 一档截止时间。
- 日志只出现错误码与 origin，绝不出现凭据。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import httpx

from .. import git_refs
from ..git_refs import (
    GIT_REMOTE_MESSAGES,
    Advertisement,
    CommitDiff,
    GitRemoteError,
    RangeChanges,
    RangeReversedError,
    RepoFileContent,
    RepoTree,
    UrlValidationError,
)

logger = logging.getLogger("wharttest.project_config.remote")

# ---- 常量（§6.3、§6.5；正文里的数字一律指这些名字）----
GIT_EXECUTOR_WORKERS = 4  # 专用 ThreadPoolExecutor 的线程数
OUTBOUND_CONCURRENCY = 4  # 服务实例上 asyncio.Semaphore 的许可数
RESOLVE_DEADLINE_S = git_refs.RESOLVE_DEADLINE_S  # 每次解析的绝对截止时间
OUTBOUND_QUEUE_TIMEOUT_S = 25.0  # 排队上限，超过即 remote_busy
SYNC_ALL_BUDGET_S = 60.0  # 「同步全部」总预算
BATCH_BUDGET_S = 25.0  # 其余批量解析（refs / anchors / 保存与锁定锚点）总预算
# 取提交与文件变更（fetch_changes）的第二档：自己的线程池、自己的名额、自己的熔断表，与引用解析互不挤占。
FETCH_EXECUTOR_WORKERS = 2
FETCH_CONCURRENCY = 2
FETCH_DEADLINE_S = git_refs.FETCH_DEADLINE_S  # 片 C 的绝对截止时间（能力通告、两次 POST 与 pack 解析共享）
COMBO_COOLDOWN_S = 60.0  # 同 (origin, secret_id) 组合的冷却
ORIGIN_AUTH_FAIL_WINDOW_S = 60.0  # origin 级认证失败统计窗口
ORIGIN_AUTH_FAIL_THRESHOLD = 6  # 窗口内达到即暂停该 origin
ORIGIN_SUSPEND_S = 300.0  # origin 暂停时长
CAS_RETRIES = 3  # 同步回写撞 rev 后的重试上限
# 熔断记录的条目上限（冷却 + 认证失败窗口 + 暂停合计）。每次失败的出站换一个 (origin, 密钥) 组合就多一条，
# 而失败的创建不落库、受不到仓库数上限的约束：表必须有界，否则有仓库写权限的用户就能撑大进程内存。
MAX_BREAKER_ENTRIES = 4096

# 「认证类失败」：组合冷却与 origin 级暂停的触发条件。
AUTH_FAILURE_CODES = frozenset({"remote_auth_failed", "remote_forbidden", "remote_rate_limited"})
# 触发组合冷却的失败：认证类 + 不可达。其余（引用不存在、404、协议错误、超限、主机被禁）是确定性答案。
COOLDOWN_CODES = AUTH_FAILURE_CODES | {"remote_unreachable"}
# 按 origin 在批内短路的失败：该 origin 上尚未出站的组一律不再出站。
ORIGIN_SHORT_CIRCUIT_CODES = frozenset({"remote_unreachable", "remote_tls_error", "remote_auth_suspended"})

COMBO_SHORT_CIRCUIT_NOTE = "同令牌已失败，未请求"
ORIGIN_SHORT_CIRCUIT_NOTE = "同主机已失败，未请求"
COOLDOWN_NOTE = "此前失败，{seconds} 秒内不再重试"
QUEUE_BUSY_NOTE = "出站排队已满"
BUDGET_BUSY_NOTE = "本次解析预算已用完，请重试"

# 行内错误与整单失败共用的静态文案；前端按 code 映射双语，这里不拼接任何请求体的值。
MESSAGES: Mapping[str, str] = {
    **GIT_REMOTE_MESSAGES,
    "secret_not_found": "密钥不存在或不属于本项目",
    "secret_origin_mismatch": "密钥的绑定地址与仓库地址不一致",
    "secret_undecryptable": "密钥无法解密，需重新录入",
    "repo_unlinked": "仓库已解除关联",
    # 版本同步的仓库行回写被并发改写丢弃（CAS 撞满 / 地址、凭据、默认分支变了）：本次结果整体没写入。
    "sync_result_discarded": "仓库刚被并发修改，这次同步结果没有写入，请重试",
    # 锚点显式指定提交时的行内错误：取到了通告但里面没有这个提交，或远端拒绝这次 want（remote_client_error）。
    "remote_commit_missing": "远端没有这个提交",
}

Resolver = Callable[..., Advertisement]
Fetcher = Callable[..., RangeChanges]
"""取提交与文件变更的库层入口（``git_refs.fetch_changes``；测试注入替身）。"""
CommitLister = Callable[..., RangeChanges]
"""取某引用最近的提交的库层入口（``git_refs.fetch_commits``；测试注入替身）。"""
CommitDiffer = Callable[..., CommitDiff]
"""按单条提交取文件改动的库层入口（``git_refs.fetch_commit_changes``；测试注入替身）。"""


def inline_error(
    code: str,
    message: str = "",
    data: Mapping[str, Any] | None = None,
    *,
    note: str = "",
) -> dict[str, Any]:
    """行内错误 ``{code, message[, data]}``；``note`` 是短路 / 冷却等说明，跟在静态文案之后。"""
    text = message or MESSAGES.get(code, code)
    if note:
        text = f"{text}（{note}）"
    error: dict[str, Any] = {"code": code, "message": text}
    if data:
        error["data"] = dict(data)
    return error


def busy_error(note: str) -> dict[str, Any]:
    return inline_error("remote_busy", note=note)


def _seconds(value: float) -> str:
    return f"{value:g}"


@dataclass(frozen=True)
class Outcome:
    """一次出站解析的结果：拿到了通告，或拿到一个行内错误。"""

    advertisement: Advertisement | None = None
    error: dict[str, Any] | None = None
    # True：因预算用尽或排队超时根本没有出站（区别于出站后失败的 remote_busy）。
    unstarted: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(frozen=True)
class CommitOutcome:
    """一次按单条提交取改动的结果：拿到了 ``CommitDiff``，或拿到一个行内错误（形状与 ``Outcome.error`` 相同）。"""

    diff: CommitDiff | None = None
    error: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(frozen=True)
class RangeOutcome:
    """一次取提交与文件变更的结果：拿到了 ``RangeChanges``，或拿到一个行内错误（形状与 ``Outcome.error`` 相同）。"""

    changes: RangeChanges | None = None
    error: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(frozen=True)
class TreeOutcome:
    """一次取仓库目录树的结果：拿到了 ``RepoTree``，或拿到一个行内错误。"""

    tree: RepoTree | None = None
    error: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(frozen=True)
class FilesOutcome:
    """一次按路径取仓库文件内容的结果：拿到了 ``tuple[RepoFileContent, ...]``，或拿到一个行内错误。"""

    files: tuple[RepoFileContent, ...] | None = None
    error: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(frozen=True)
class Target:
    """一个待解析的仓库：``key`` 在批内唯一（仓库 id 或候选地址），``url`` 是规范化后的存储值。

    ``origin`` 不接受传入，由 ``url`` 经 ``normalize_repo_url`` 派生（与密钥 origin 同一写法）：出站前复核拿它比对
    密钥的 origin，熔断与批内短路拿它当键，三者用的恒等于实际请求地址的 origin。``url`` 不合法时构造即抛
    ``UrlValidationError``（与 ``target_for`` 相同），执行器拿不到畸形地址。
    """

    key: str
    url: str
    origin: str = field(init=False)
    secret_id: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "origin", git_refs.normalize_repo_url(self.url).origin)

    @property
    def combo(self) -> tuple[str, str]:
        return self.origin, self.secret_id or ""


def target_for(key: str, url: str, secret_id: str | None) -> Target:
    """由规范化后的存储值构造目标（origin 由 url 派生，写法与密钥 origin 一致）。"""
    return Target(key=key, url=url, secret_id=secret_id)


Credentials = tuple[str, str]  # (username, secret)；两者都为空 = 匿名出站
"""出站前复核通过后交给解析器的凭据。"""

CredentialLookup = Callable[[str, str, Target], "tuple[str, str] | Outcome"]
"""出站前复核：``(tenant_id, project_id, target) → (username, secret)``，在专用执行器的工作线程里调用。

对每个目标都会调用（不带密钥的仓库也一样）：「任何出站路径都不可用」的判定（如主密钥不可用）在这里做，
抛出的异常（``ServiceError`` 等）原样上抛，由 ``resolve_batch`` 整单失败。没通过就返回一个 ``Outcome``
（``error`` 是这一行的行内错误，如 ``secret_origin_mismatch``），令牌不会发出。
"""


@dataclass
class _Cooldown:
    code: str
    message: str
    data: dict[str, Any]
    at: float
    # 显式的单仓库同步每个冷却期允许穿透一次：记下这次冷却是否已经放过一个请求。
    penetrated: bool = False


class Breaker:
    """熔断与冷却：进程内字典，按注入的 ``clock`` 判定时间；线程安全（出站在工作线程里登记）。
    表有界（``MAX_BREAKER_ENTRIES``）：过期条目在登记新条目时清扫，满了丢最旧的。"""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._cooldowns: dict[tuple[str, str], _Cooldown] = {}
        self._auth_failures: dict[str, list[float]] = {}
        self._suspended: dict[str, float] = {}

    def admit(self, target: Target, *, explicit: bool) -> dict[str, Any] | None:
        """出站前的闸门：该组合正在冷却、或该 origin 被暂停时返回短路错误，否则返回 ``None``。

        ``explicit``（显式的单仓库同步）可以穿透一次组合冷却；origin 级暂停不穿透。
        """
        now = self._clock()
        with self._lock:
            until = self._suspended.get(target.origin)
            if until is not None:
                if now < until:
                    return inline_error("remote_auth_suspended")
                del self._suspended[target.origin]
            cooldown = self._cooldowns.get(target.combo)
            if cooldown is None or now - cooldown.at >= COMBO_COOLDOWN_S:
                self._cooldowns.pop(target.combo, None)
                return None
            if explicit and not cooldown.penetrated:
                cooldown.penetrated = True
                return None
            note = COOLDOWN_NOTE.format(seconds=_seconds(COMBO_COOLDOWN_S))
            return inline_error(cooldown.code, f"{cooldown.message}（{note}）", cooldown.data)

    def cooling(self, target: Target) -> bool:
        """该组合此刻处于组合冷却期、或该 origin 被暂停。只看不改：既不出站、登记表也不动——显式同步每个冷却期
        那一次穿透（``penetrated``）不会被它消耗。给「Webhook 触发的同步」判「冷却中就不再排队」用。"""
        now = self._clock()
        with self._lock:
            until = self._suspended.get(target.origin)
            if until is not None and now < until:
                return True
            cooldown = self._cooldowns.get(target.combo)
            return cooldown is not None and now - cooldown.at < COMBO_COOLDOWN_S

    def record(
        self,
        target: Target,
        code: str,
        message: str = "",
        data: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """登记一次真实的出站失败并返回给调用方的行内错误。

        登记新条目前先腾位置（:meth:`_make_room`）：合计达到 ``MAX_BREAKER_ENTRIES`` 时先删已过窗口的条目，
        仍不足就丢时间戳最早的那条。被丢掉记录的组合至多多出站一次。
        """
        now = self._clock()
        with self._lock:
            if code in COOLDOWN_CODES:
                static = message or MESSAGES.get(code, code)
                current = self._cooldowns.get(target.combo)
                if current is not None and now - current.at < COMBO_COOLDOWN_S:
                    # 仍在同一个冷却期里（只可能是显式同步穿透后又失败）：不延长冷却，也不重置「已穿透一次」。
                    current.code, current.message, current.data = code, static, dict(data or {})
                else:
                    self._make_room(now, replacing=target.combo in self._cooldowns)
                    self._cooldowns[target.combo] = _Cooldown(code, static, dict(data or {}), now)
            if code in AUTH_FAILURE_CODES:
                window = self._auth_failures.get(target.origin, [])
                window = [at for at in window if now - at < ORIGIN_AUTH_FAIL_WINDOW_S]
                window.append(now)
                if len(window) >= ORIGIN_AUTH_FAIL_THRESHOLD:
                    # 多个不同的过期令牌在同一分钟内各失败一次，会把平台出口 IP 刷进 GitLab 的认证失败封禁。
                    self._suspended[target.origin] = now + ORIGIN_SUSPEND_S
                    self._auth_failures.pop(target.origin, None)
                    logger.warning(
                        "git outbound: origin suspended origin=%s for %ss",
                        target.origin,
                        _seconds(ORIGIN_SUSPEND_S),
                    )
                else:
                    self._make_room(now, replacing=target.origin in self._auth_failures)
                    self._auth_failures[target.origin] = window
        return inline_error(code, message, data)

    def _size(self) -> int:
        return len(self._cooldowns) + len(self._auth_failures) + len(self._suspended)

    def _make_room(self, now: float, *, replacing: bool) -> None:
        """给一条新记录腾位置（持锁调用）。合计未达上限、或只是刷新已有的键，什么都不做；达到上限先删
        已过窗口的条目，仍不足就丢时间戳最早的那条——失败记录先于暂停记录（后者的时间戳是到期时刻，
        在它的生命周期里恒大于此后任何失败的时间戳），同类里最旧的先走。
        """
        if replacing or self._size() < MAX_BREAKER_ENTRIES:
            return
        for combo, cooldown in list(self._cooldowns.items()):
            if now - cooldown.at >= COMBO_COOLDOWN_S:
                del self._cooldowns[combo]
        for origin, until in list(self._suspended.items()):
            if now >= until:
                del self._suspended[origin]
        for origin, window in list(self._auth_failures.items()):
            fresh = [at for at in window if now - at < ORIGIN_AUTH_FAIL_WINDOW_S]
            if not fresh:
                del self._auth_failures[origin]
            elif len(fresh) < len(window):
                self._auth_failures[origin] = fresh
        while self._size() >= MAX_BREAKER_ENTRIES:
            entries = self._oldest()
            if not entries:
                return
            _, table, key = min(entries, key=lambda entry: entry[0])
            del table[key]

    def _oldest(self) -> list[tuple[float, dict[Any, Any], Any]]:
        """全部记录的 ``(时间戳, 所在字典, 键)``（持锁调用；表已达上限时才遍历）。"""
        entries: list[tuple[float, dict[Any, Any], Any]] = [
            (cooldown.at, self._cooldowns, combo) for combo, cooldown in self._cooldowns.items()
        ]
        entries += [(window[-1], self._auth_failures, origin) for origin, window in self._auth_failures.items()]
        entries += [(until, self._suspended, origin) for origin, until in self._suspended.items()]
        return entries

    def resolve_succeeded(self, target: Target) -> None:
        """拿到了通告：令牌显然可用，清掉该组合的冷却。"""
        with self._lock:
            self._cooldowns.pop(target.combo, None)

    def forget_secret(self, secret_id: str) -> None:
        """密钥值被更新：清掉与它有关的全部冷却记录。"""
        with self._lock:
            for combo in [combo for combo in self._cooldowns if combo[1] == secret_id]:
                del self._cooldowns[combo]

    def clear(self) -> None:
        with self._lock:
            self._cooldowns.clear()
            self._auth_failures.clear()
            self._suspended.clear()


class _Batch:
    """一次批量解析的共享状态：预算截止时间、批内短路记录与结果表。只在事件循环线程上读写。"""

    def __init__(self, deadline: float | None) -> None:
        self.deadline = deadline
        self.results: dict[str, Outcome] = {}
        self._failed_combos: dict[tuple[str, str], dict[str, Any]] = {}
        self._failed_origins: dict[str, dict[str, Any]] = {}

    def exhausted(self, now: float) -> bool:
        return self.deadline is not None and now > self.deadline

    def short_circuit(self, target: Target) -> dict[str, Any] | None:
        """批内同主机 / 同令牌已经失败：返回带说明的同一错误，不再出站。"""
        failed = self._failed_origins.get(target.origin) or self._failed_combos.get(target.combo)
        return dict(failed) if failed is not None else None

    def note(self, target: Target, error: dict[str, Any]) -> None:
        code = error["code"]
        if code in ORIGIN_SHORT_CIRCUIT_CODES:
            self._failed_origins.setdefault(
                target.origin, inline_error(code, error["message"], error.get("data"), note=ORIGIN_SHORT_CIRCUIT_NOTE)
            )
        elif code in AUTH_FAILURE_CODES:
            self._failed_combos.setdefault(
                target.combo, inline_error(code, error["message"], error.get("data"), note=COMBO_SHORT_CIRCUIT_NOTE)
            )


class Outbound:
    """出站解析的唯一入口：批次调度、出站名额、熔断与出站前复核（注入的 ``credentials``）。

    取提交与文件变更走 :meth:`fetch_changes`、取某引用最近的提交走 :meth:`fetch_commits`：同一条出站前复核链，
    名额 / 专用执行器 / 熔断表都与引用解析分开（两条取数路径共用同一套）。
    """

    def __init__(
        self,
        *,
        credentials: CredentialLookup,
        resolver: Resolver,
        policy: git_refs.OutboundPolicy | None,
        transport: httpx.Transport | None,
        clock: Callable[[], float],
        fetcher: Fetcher | None = None,
        commit_lister: CommitLister | None = None,
        commit_differ: CommitDiffer | None = None,
        tree_fetcher: Callable[..., RepoTree] | None = None,
        file_fetcher: Callable[..., tuple[RepoFileContent, ...]] | None = None,
    ) -> None:
        # 专用执行器：实例状态，不做模块级全局；服务不在 SERVICE_NAMES，不会进快照。
        self._executor = ThreadPoolExecutor(
            max_workers=GIT_EXECUTOR_WORKERS, thread_name_prefix="wharttest-git-refs"
        )
        self._fetch_executor = ThreadPoolExecutor(
            max_workers=FETCH_EXECUTOR_WORKERS, thread_name_prefix="wharttest-git-fetch"
        )
        self._credentials = credentials
        self._resolver = resolver
        self._fetcher = fetcher if fetcher is not None else git_refs.fetch_changes
        self._commit_lister = commit_lister if commit_lister is not None else git_refs.fetch_commits
        self._commit_differ = commit_differ if commit_differ is not None else git_refs.fetch_commit_changes
        self._tree_fetcher = tree_fetcher if tree_fetcher is not None else git_refs.fetch_tree
        self._file_fetcher = file_fetcher if file_fetcher is not None else git_refs.fetch_files
        self._policy = policy
        self._transport = transport
        self._clock = clock
        self._breaker = Breaker(clock)
        self._fetch_breaker = Breaker(clock)
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: asyncio.AbstractEventLoop | None = None
        self._fetch_semaphore: asyncio.Semaphore | None = None
        self._fetch_semaphore_loop: asyncio.AbstractEventLoop | None = None

    def bind(self, *, policy: git_refs.OutboundPolicy | None = None) -> None:
        if policy is not None:
            self._policy = policy

    def reset(self) -> None:
        self._breaker.clear()
        self._fetch_breaker.clear()

    def forget_secret(self, secret_id: str) -> None:
        self._breaker.forget_secret(secret_id)
        self._fetch_breaker.forget_secret(secret_id)

    def cooling(self, target: Target) -> bool:
        """该目标此刻是否处于组合冷却 / 主机暂停（只看不改，见 ``Breaker.cooling``）。"""
        return self._breaker.cooling(target)

    def _gate(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._semaphore_loop is not loop:
            # 信号量绑定事件循环：换了一个循环（同一个应用进出多次）就重建。
            self._semaphore = asyncio.Semaphore(OUTBOUND_CONCURRENCY)
            self._semaphore_loop = loop
        return self._semaphore

    def _fetch_gate(self) -> asyncio.Semaphore:
        """取数的名额（与引用解析分开）：同样绑定事件循环。"""
        loop = asyncio.get_running_loop()
        if self._fetch_semaphore is None or self._fetch_semaphore_loop is not loop:
            self._fetch_semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)
            self._fetch_semaphore_loop = loop
        return self._fetch_semaphore

    async def resolve_batch(
        self,
        tenant_id: str,
        project_id: str,
        targets: Iterable[Target],
        *,
        budget_s: float | None,
        explicit: Iterable[str] = (),
    ) -> dict[str, Outcome]:
        """解析一批仓库，返回 ``key → Outcome``。

        组间并发、组内串行；受出站名额、熔断与预算约束。``budget_s`` 是这批的总预算（``None`` = 不设），
        到点后尚未出站的行直接 ``remote_busy``。``explicit`` 里的 key 可以穿透一次组合冷却（显式的单仓库同步）。
        任何一行在出站前遇到主密钥不可用 / 存储不可用，整批以 503 失败。
        """
        wanted = {target.key: target for target in targets}  # 同一仓库在批内只解析一次
        explicit_keys = frozenset(explicit)
        batch = _Batch(None if budget_s is None else self._clock() + budget_s)
        groups: dict[tuple[str, str], list[Target]] = {}
        for target in wanted.values():
            groups.setdefault(target.combo, []).append(target)
        tasks = [
            asyncio.ensure_future(self._run_group(batch, tenant_id, project_id, group, explicit_keys))
            for group in groups.values()
        ]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return batch.results

    async def _run_group(
        self,
        batch: _Batch,
        tenant_id: str,
        project_id: str,
        group: list[Target],
        explicit_keys: frozenset[str],
    ) -> None:
        for target in group:  # 组内串行：上一个请求返回才发下一个，首个失败之后同组直接短路
            batch.results[target.key] = await self._resolve_one(
                batch, tenant_id, project_id, target, target.key in explicit_keys
            )

    async def _resolve_one(
        self,
        batch: _Batch,
        tenant_id: str,
        project_id: str,
        target: Target,
        explicit: bool,
    ) -> Outcome:
        skipped = batch.short_circuit(target)
        if skipped is not None:
            return Outcome(error=skipped)
        try:
            await asyncio.wait_for(self._gate().acquire(), OUTBOUND_QUEUE_TIMEOUT_S)
        except TimeoutError:
            return Outcome(error=busy_error(QUEUE_BUSY_NOTE), unstarted=True)
        try:
            skipped = batch.short_circuit(target) or self._breaker.admit(target, explicit=explicit)
            if skipped is not None:
                return Outcome(error=skipped)
            if batch.exhausted(self._clock()):
                return Outcome(error=busy_error(BUDGET_BUSY_NOTE), unstarted=True)
            loop = asyncio.get_running_loop()
            outcome, attempted = await loop.run_in_executor(
                self._executor, self._fetch, tenant_id, project_id, target
            )
            if attempted and not outcome.ok:
                batch.note(target, outcome.error or inline_error("remote_unreachable"))
        finally:
            self._gate().release()
        return outcome

    def _fetch(self, tenant_id: str, project_id: str, target: Target) -> tuple[Outcome, bool]:
        """工作线程里的出站：出站前复核 → 解析 → 登记失败。返回 ``(结果, 是否真的出站过)``。

        ``ServiceError`` / 主密钥不可用 / 存储不可用原样上抛，由调用方整单失败。
        """
        ready = self._credentials(tenant_id, project_id, target)
        if isinstance(ready, Outcome):  # 复核没通过：令牌不会发出，这一行拿行内错误
            return ready, False
        username, secret = ready
        try:
            advertisement = self._resolver(
                target.url,
                username=username,
                secret=secret,
                policy=self._policy,
                transport=self._transport,
                deadline=self._clock() + RESOLVE_DEADLINE_S,
            )
        except GitRemoteError as exc:
            return Outcome(error=self._breaker.record(target, exc.code, exc.message, exc.data)), True
        except UrlValidationError as exc:
            return Outcome(error=inline_error(exc.code, exc.message, {"field": "url", "reason": exc.reason})), False
        except UnicodeError:
            # 兜底：解析器里残留的 idna / 编码错误归成本行的行内错误，不外泄成未捕获异常拖垮整批（确定性答案，不冷却）。
            return Outcome(error=inline_error("remote_protocol_error")), False
        self._breaker.resolve_succeeded(target)
        return Outcome(advertisement=advertisement), False

    async def fetch_changes(
        self,
        tenant_id: str,
        project_id: str,
        target: Target,
        *,
        have: str,
        want: str,
        explicit: bool = False,
    ) -> RangeOutcome:
        """取 ``have..want`` 之间的提交与文件变更（版本变更集用）：自己的名额（排队同样受 ``OUTBOUND_QUEUE_TIMEOUT_S``）、
        自己的熔断表，出站前复核与引用解析是同一条链；``ServiceError`` / 主密钥不可用原样上抛，由调用方整单失败。
        ``explicit``（用户点了重试）可以穿透一次组合冷却，与显式的单仓库同步同一口径。
        """
        try:
            await asyncio.wait_for(self._fetch_gate().acquire(), OUTBOUND_QUEUE_TIMEOUT_S)
        except TimeoutError:
            return RangeOutcome(error=busy_error(QUEUE_BUSY_NOTE))
        try:
            skipped = self._fetch_breaker.admit(target, explicit=explicit)
            if skipped is not None:
                return RangeOutcome(error=skipped)
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                self._fetch_executor, self._fetch_range, tenant_id, project_id, target, have, want
            )
        finally:
            self._fetch_gate().release()

    def _fetch_range(
        self, tenant_id: str, project_id: str, target: Target, have: str, want: str
    ) -> RangeOutcome:
        """取数的工作线程：出站前复核 → ``fetch_changes``（第二档截止时间）→ 登记失败。只记入取数自己的熔断表。

        反向范围（``RangeReversedError``：``want`` 在 ``have`` 的历史里）不是远端失败：回行内错误、不登记熔断。
        """
        ready = self._credentials(tenant_id, project_id, target)
        if isinstance(ready, Outcome):  # 复核没通过：令牌不会发出
            return RangeOutcome(error=ready.error)
        username, secret = ready
        try:
            changes = self._fetcher(
                target.url,
                have=have,
                want=want,
                username=username,
                secret=secret,
                policy=self._policy,
                transport=self._transport,
                deadline=self._clock() + FETCH_DEADLINE_S,
            )
        except GitRemoteError as exc:
            return RangeOutcome(error=self._fetch_breaker.record(target, exc.code, exc.message, exc.data))
        except RangeReversedError as exc:
            # 远端正常应答了（空范围包），错在比较的方向：给出可区分的码，不登记熔断
            return RangeOutcome(error=inline_error(exc.code, exc.message))
        except UrlValidationError as exc:
            return RangeOutcome(error=inline_error(exc.code, exc.message, {"field": "url", "reason": exc.reason}))
        except UnicodeError:
            return RangeOutcome(error=inline_error("remote_protocol_error"))
        self._fetch_breaker.resolve_succeeded(target)
        return RangeOutcome(changes=changes)

    async def fetch_commits(
        self,
        tenant_id: str,
        project_id: str,
        target: Target,
        *,
        want: str,
        depth: int,
        explicit: bool = False,
    ) -> RangeOutcome:
        """取 ``want`` 起最近 ``depth`` 层的提交：与 :meth:`fetch_changes` 完全同构——
        同一个取数名额（排队同样受 ``OUTBOUND_QUEUE_TIMEOUT_S``）、同一个专用执行器与取数熔断表，
        出站前复核也是同一条链；``ServiceError`` / 主密钥不可用原样上抛，由调用方整单失败。
        ``explicit=True``（用户点了重试）每个冷却期允许穿透一次，与取变更集的显式重试同口径。"""
        try:
            await asyncio.wait_for(self._fetch_gate().acquire(), OUTBOUND_QUEUE_TIMEOUT_S)
        except TimeoutError:
            return RangeOutcome(error=busy_error(QUEUE_BUSY_NOTE))
        try:
            skipped = self._fetch_breaker.admit(target, explicit=explicit)
            if skipped is not None:
                return RangeOutcome(error=skipped)
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                self._fetch_executor, self._fetch_commits, tenant_id, project_id, target, want, depth
            )
        finally:
            self._fetch_gate().release()

    def _fetch_commits(
        self, tenant_id: str, project_id: str, target: Target, want: str, depth: int
    ) -> RangeOutcome:
        """取最近提交的工作线程：出站前复核 → ``fetch_commits``（第二档截止时间）→ 登记失败。只记入取数自己的熔断表。"""
        ready = self._credentials(tenant_id, project_id, target)
        if isinstance(ready, Outcome):  # 复核没通过：令牌不会发出
            return RangeOutcome(error=ready.error)
        username, secret = ready
        try:
            changes = self._commit_lister(
                target.url,
                want=want,
                depth=depth,
                username=username,
                secret=secret,
                policy=self._policy,
                transport=self._transport,
                deadline=self._clock() + FETCH_DEADLINE_S,
            )
        except GitRemoteError as exc:
            return RangeOutcome(error=self._fetch_breaker.record(target, exc.code, exc.message, exc.data))
        except UrlValidationError as exc:
            return RangeOutcome(error=inline_error(exc.code, exc.message, {"field": "url", "reason": exc.reason}))
        except UnicodeError:
            return RangeOutcome(error=inline_error("remote_protocol_error"))
        self._fetch_breaker.resolve_succeeded(target)
        return RangeOutcome(changes=changes)

    async def fetch_commit_changes(
        self,
        tenant_id: str,
        project_id: str,
        target: Target,
        *,
        commit: str,
        explicit: bool = False,
    ) -> CommitOutcome:
        """取单条提交相对首父的文件改动：与 :meth:`fetch_changes` / :meth:`fetch_commits` 同一条取数车道——
        同一个名额（排队同样受 ``OUTBOUND_QUEUE_TIMEOUT_S``）、同一个专用执行器与取数熔断表，出站前复核也是
        同一条链；一次取数在协议上是 2-4 个请求，共享 ``FETCH_DEADLINE_S`` 一档截止时间。
        ``explicit=True``（用户点了重试）每个冷却期允许穿透一次。"""
        try:
            await asyncio.wait_for(self._fetch_gate().acquire(), OUTBOUND_QUEUE_TIMEOUT_S)
        except TimeoutError:
            return CommitOutcome(error=busy_error(QUEUE_BUSY_NOTE))
        try:
            skipped = self._fetch_breaker.admit(target, explicit=explicit)
            if skipped is not None:
                return CommitOutcome(error=skipped)
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                self._fetch_executor, self._fetch_commit_diff, tenant_id, project_id, target, commit
            )
        finally:
            self._fetch_gate().release()

    def _fetch_commit_diff(
        self, tenant_id: str, project_id: str, target: Target, commit: str
    ) -> CommitOutcome:
        """单提交取改动的工作线程：出站前复核 → ``fetch_commit_changes``（第二档截止时间）→ 登记失败。
        只记入取数自己的熔断表（与 ``fetch_commits`` 完全同构）。"""
        ready = self._credentials(tenant_id, project_id, target)
        if isinstance(ready, Outcome):  # 复核没通过：令牌不会发出
            return CommitOutcome(error=ready.error)
        username, secret = ready
        try:
            diff = self._commit_differ(
                target.url,
                commit=commit,
                username=username,
                secret=secret,
                policy=self._policy,
                transport=self._transport,
                deadline=self._clock() + FETCH_DEADLINE_S,
            )
        except GitRemoteError as exc:
            return CommitOutcome(error=self._fetch_breaker.record(target, exc.code, exc.message, exc.data))
        except UrlValidationError as exc:
            return CommitOutcome(error=inline_error(exc.code, exc.message, {"field": "url", "reason": exc.reason}))
        except UnicodeError:
            return CommitOutcome(error=inline_error("remote_protocol_error"))
        self._fetch_breaker.resolve_succeeded(target)
        return CommitOutcome(diff=diff)

    async def fetch_tree(
        self,
        tenant_id: str,
        project_id: str,
        target: Target,
        *,
        commit: str,
        explicit: bool = False,
    ) -> TreeOutcome:
        """取某次提交的完整文件路径树：复用取数名额 / 执行器 / 熔断表与出站前凭据复核。"""
        try:
            await asyncio.wait_for(self._fetch_gate().acquire(), OUTBOUND_QUEUE_TIMEOUT_S)
        except TimeoutError:
            return TreeOutcome(error=busy_error(QUEUE_BUSY_NOTE))
        try:
            skipped = self._fetch_breaker.admit(target, explicit=explicit)
            if skipped is not None:
                return TreeOutcome(error=skipped)
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                self._fetch_executor, self._fetch_tree, tenant_id, project_id, target, commit
            )
        finally:
            self._fetch_gate().release()

    def _fetch_tree(self, tenant_id: str, project_id: str, target: Target, commit: str) -> TreeOutcome:
        ready = self._credentials(tenant_id, project_id, target)
        if isinstance(ready, Outcome):
            return TreeOutcome(error=ready.error)
        username, secret = ready
        try:
            tree = self._tree_fetcher(
                target.url,
                commit=commit,
                username=username,
                secret=secret,
                policy=self._policy,
                transport=self._transport,
                deadline=self._clock() + FETCH_DEADLINE_S,
            )
        except GitRemoteError as exc:
            return TreeOutcome(error=self._fetch_breaker.record(target, exc.code, exc.message, exc.data))
        except UrlValidationError as exc:
            return TreeOutcome(error=inline_error(exc.code, exc.message, {"field": "url", "reason": exc.reason}))
        except UnicodeError:
            return TreeOutcome(error=inline_error("remote_protocol_error"))
        self._fetch_breaker.resolve_succeeded(target)
        return TreeOutcome(tree=tree)

    async def fetch_files(
        self,
        tenant_id: str,
        project_id: str,
        target: Target,
        *,
        commit: str,
        paths: tuple[str, ...],
        max_file_bytes: int = 200_000,
        explicit: bool = False,
    ) -> FilesOutcome:
        """按路径只读拉取仓库源码文件：复用取数名额 / 执行器 / 熔断表与出站前凭据复核。"""
        try:
            await asyncio.wait_for(self._fetch_gate().acquire(), OUTBOUND_QUEUE_TIMEOUT_S)
        except TimeoutError:
            return FilesOutcome(error=busy_error(QUEUE_BUSY_NOTE))
        try:
            skipped = self._fetch_breaker.admit(target, explicit=explicit)
            if skipped is not None:
                return FilesOutcome(error=skipped)
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                self._fetch_executor,
                self._fetch_files,
                tenant_id,
                project_id,
                target,
                commit,
                paths,
                max_file_bytes,
            )
        finally:
            self._fetch_gate().release()

    def _fetch_files(
        self,
        tenant_id: str,
        project_id: str,
        target: Target,
        commit: str,
        paths: tuple[str, ...],
        max_file_bytes: int,
    ) -> FilesOutcome:
        ready = self._credentials(tenant_id, project_id, target)
        if isinstance(ready, Outcome):
            return FilesOutcome(error=ready.error)
        username, secret = ready
        try:
            files = self._file_fetcher(
                target.url,
                commit=commit,
                paths=paths,
                max_file_bytes=max_file_bytes,
                username=username,
                secret=secret,
                policy=self._policy,
                transport=self._transport,
                deadline=self._clock() + FETCH_DEADLINE_S,
            )
        except GitRemoteError as exc:
            return FilesOutcome(error=self._fetch_breaker.record(target, exc.code, exc.message, exc.data))
        except UrlValidationError as exc:
            return FilesOutcome(error=inline_error(exc.code, exc.message, {"field": "url", "reason": exc.reason}))
        except UnicodeError:
            return FilesOutcome(error=inline_error("remote_protocol_error"))
        self._fetch_breaker.resolve_succeeded(target)
        return FilesOutcome(files=files)
