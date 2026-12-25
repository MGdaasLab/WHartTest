"""WHTEST-1164 回归：Plugin Studio 草稿限流器的桶字典必须有界。

根因：``_DraftTokenBudgetLimiter._buckets``（以及同模式的 ``_DraftSlidingLimiter``）以
(tenant, plugin|*, user) 为键，只 `setdefault` 从不删——出窗的记录只在「同一个键再次被调用」时才被剔除，
来过一次就不再来的 (租户 × 用户) 组合会永久留一只桶，字典随组合数只增不减。
修复后：判定后已空的桶当场删键；每过一个窗口全表清扫一次，删掉最后一条记录已出窗的桶。
限流 / 预算语义（准入、拒绝、窗口过期释放）保持不变。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from wharttest_contracts import ServiceError
from wharttest_server import plugin_studio_routes
from wharttest_server.plugin_studio_routes import (
    _DRAFT_AI_USER_TOKEN_BUDGET,
    _DraftSlidingLimiter,
    _DraftTokenBudgetLimiter,
)

_RATE_LIMITED = "plugin_ai_rate_limited"
_USER_KEY: tuple[str, str, str] = ("t-1", "*", "u-admin")


class _Clock:
    """可手动拨动的单调时钟。"""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    # 限流器在每次判定时读 time.monotonic()（与 test_whtest_1087 同一种注入方式）。
    monkeypatch.setattr(plugin_studio_routes.time, "monotonic", fake)
    return fake


def _buckets(limiter: Any) -> dict[Any, Any]:
    return limiter._buckets  # noqa: SLF001 - 直接核对桶表是否真的被回收


def _hit(limiter: Any, key: tuple[str, str, str] = _USER_KEY, **extra: Any) -> None:
    limiter.check_or_raise(key, code=_RATE_LIMITED, message="x", **extra)


def test_over_budget_rejection_leaves_no_empty_bucket(clock: _Clock) -> None:
    """单次 charge 超预算的调用永远被拒、从未入账：不得给这个用户留下空壳桶。"""
    limiter = _DraftTokenBudgetLimiter(_DRAFT_AI_USER_TOKEN_BUDGET)
    with pytest.raises(ServiceError) as exc_info:
        _hit(limiter, charge=_DRAFT_AI_USER_TOKEN_BUDGET + 1)
    assert exc_info.value.http_status == 429
    assert _buckets(limiter) == {}
    # 另一个用户被拒同样不留桶；两个限流器共用的清扫不依赖对方的状态。
    with pytest.raises(ServiceError):
        _hit(limiter, ("t-1", "*", "u-other"), charge=_DRAFT_AI_USER_TOKEN_BUDGET + 1)
    assert _buckets(limiter) == {}


def test_sliding_rejection_on_empty_bucket_leaves_no_bucket(clock: _Clock) -> None:
    """限流为 0 的退化配置下每次都被拒且桶恒空：同样不得留桶。"""
    limiter = _DraftSlidingLimiter(0)
    with pytest.raises(ServiceError):
        _hit(limiter)
    assert _buckets(limiter) == {}


def test_rejected_call_keeps_the_still_live_reservations(clock: _Clock) -> None:
    """被拒时桶里仍有窗口内的记录：必须保留（额度照旧被占着），不能误删。"""
    limiter = _DraftTokenBudgetLimiter(1000)
    _hit(limiter, charge=800)
    with pytest.raises(ServiceError):
        _hit(limiter, charge=400)
    assert list(_buckets(limiter)) == [_USER_KEY]
    assert len(_buckets(limiter)[_USER_KEY]) == 1
    # 800 仍占着额度：再来的 300 放行、再加就不行。
    _hit(limiter, charge=200)
    with pytest.raises(ServiceError):
        _hit(limiter, charge=1)
    assert len(_buckets(limiter)[_USER_KEY]) == 2


def test_sliding_bucket_of_a_user_who_never_returns_is_swept(clock: _Clock) -> None:
    """来过一次就不再来的用户：下一个窗口的全表清扫必须回收他的桶（原缺陷：永久残留）。"""
    limiter = _DraftSlidingLimiter(6)
    _hit(limiter)
    assert list(_buckets(limiter)) == [_USER_KEY]

    clock.advance(61.0)
    # 任何一次调用都会触发到期的清扫：这里换一个用户来调用。
    _hit(limiter, ("t-1", "*", "u-other"))
    assert list(_buckets(limiter)) == [("t-1", "*", "u-other")]


def test_token_budget_bucket_of_a_user_who_never_returns_is_swept(clock: _Clock) -> None:
    limiter = _DraftTokenBudgetLimiter(128_000)
    _hit(limiter, charge=60_000)
    assert list(_buckets(limiter)) == [_USER_KEY]

    clock.advance(61.0)
    _hit(limiter, ("t-1", "*", "u-other"), charge=1)
    assert list(_buckets(limiter)) == [("t-1", "*", "u-other")]


_LIMITER_FACTORIES: tuple[Callable[[], Any], ...] = (
    lambda: _DraftSlidingLimiter(6),
    lambda: _DraftTokenBudgetLimiter(128_000),
)


def _charge_for(limiter: Any) -> dict[str, Any]:
    return {"charge": 1} if isinstance(limiter, _DraftTokenBudgetLimiter) else {}


@pytest.mark.parametrize("make_limiter", _LIMITER_FACTORIES)
def test_dictionary_stays_bounded_by_recent_users(clock: _Clock, make_limiter: Any) -> None:
    """1000 个 (租户 × 用户) 组合各来一次：桶表只随「最近一个窗口内来过的组合」增长。"""
    limiter = make_limiter()
    charge = _charge_for(limiter)
    users = [(f"t-{idx // 50}", "*", f"u-{idx}") for idx in range(1000)]
    for key in users:
        _hit(limiter, key, **charge)
    assert len(_buckets(limiter)) == 1000

    # 还在窗口内：旧桶保留（清扫只回收「最后一条记录已出窗」的桶）。
    clock.advance(30.0)
    _hit(limiter, ("t-x", "*", "u-new"), **charge)
    assert len(_buckets(limiter)) == 1001

    # 过了一个窗口：1000 个旧键全部回收，只剩刚刚还在活动的那个。
    clock.advance(31.0)
    _hit(limiter, ("t-x", "*", "u-new"), **charge)
    assert list(_buckets(limiter)) == [("t-x", "*", "u-new")]

    # 用户 A 的桶被回收后再次到来是全新的额度（不继承出窗前的记录）。
    clock.advance(0.0)
    first = users[0]
    if isinstance(limiter, _DraftTokenBudgetLimiter):
        for _ in range(2):
            _hit(limiter, first, charge=64_000)
        with pytest.raises(ServiceError):
            _hit(limiter, first, charge=1)
    else:
        for _ in range(6):
            _hit(limiter, first)
        with pytest.raises(ServiceError):
            _hit(limiter, first)


def test_admission_and_window_semantics_are_unchanged(clock: _Clock) -> None:
    """有界化不改限流语义：到上限即 429、被拒不占额度、出窗后额度恢复、用户间独立。"""
    sliding = _DraftSlidingLimiter(2)
    for _ in range(2):
        _hit(sliding)
    with pytest.raises(ServiceError) as exc_info:
        _hit(sliding)
    assert exc_info.value.code == _RATE_LIMITED and exc_info.value.http_status == 429
    clock.advance(61.0)
    _hit(sliding)  # 出窗后恢复

    budget = _DraftTokenBudgetLimiter(1000)
    _hit(budget, charge=600)
    _hit(budget, charge=400)  # 恰好用满
    with pytest.raises(ServiceError):
        _hit(budget, charge=1)
    _hit(budget, ("t-1", "*", "u-fresh"), charge=1000)  # 用户间独立
