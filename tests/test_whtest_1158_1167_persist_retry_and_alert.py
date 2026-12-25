"""WHTEST-1158 / WHTEST-1167 回归：快照落盘的重试范围与落盘失败的告警接入。

WHTEST-1158（根因）：``PlatformRuntime._persist_snapshot_locked`` 对任何 `RuntimeError` 整体重试 3 次且没有
退避。重试本来只为「pickle 采集期间 L1 容器被并发改动」这一类竞态；程序错误原样重试只会多失败两次，
持锁空转。修复：只重试竞态类 RuntimeError（`… changed size during iteration` / `… mutated during iteration`），
每次重试前短暂退避；其余异常一次即抛。PG 写失败是 `ServiceError`，本来就不重试（这里钉住）。

WHTEST-1167（根因）：对话等入口把落盘失败按「不伤主流程」降级为 warning（WHTEST-1002/1003 有意取舍），
但降级后状态只留在内存、进程重启即丢（审批重签需用户重做），除了一条 warning 之外没有任何告警：
`/api/health` 的 `persistenceError` 会被之后任意一次成功写入清掉，探针也只看 HTTP 状态。
修复：所有落盘路径汇合的 `_persist_snapshot_locked` 在失败时按「未落盘范围」登记并告警——
首次失败 ERROR（稳定码 `[persistence.state_unsaved]`）+ 运行时事件（`rt.events`，即 `/api/state` 的
events 诊断流）；同一范围仍未落盘时只留带次数的 warning，避免 PG 故障期日志风暴；
覆盖该范围的成功写入到来时清账并记恢复。告警不携带异常原文（防凭据进日志）。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_server import PlatformRuntime
from wharttest_server.app import create_app

ALERT_CODE = "[persistence.state_unsaved]"
RECOVERY_CODE = "[persistence.state_saved]"
RACE_MESSAGE = "dictionary changed size during iteration"
_SECRET = "s3cret-pg-password-9f1e"


def _pg_down() -> ServiceError:
    return ServiceError(
        "persistence_write_failed", "持久化状态写入失败，请检查数据库连接后重试", http_status=503
    )


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch) -> Any:
    """显式内存模式的运行时（不连开发库、不碰 data/），落盘入口打开。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.delenv("WHARTTEST_STORAGE_DIR", raising=False)
    return PlatformRuntime(database_url=":memory:")


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """截获重试退避的 sleep（不真的等待），用于断言退避次数与时长。"""
    taken: list[float] = []
    monkeypatch.setattr(time, "sleep", taken.append)
    return taken


def _arm(
    monkeypatch: pytest.MonkeyPatch, rt: Any, script: list[BaseException | None]
) -> list[str | None]:
    """打开落盘入口并按脚本逐次替换 save_from_runtime：脚本用完后一律成功；返回每次尝试收到的 only。"""
    calls: list[str | None] = []
    steps = list(script)
    monkeypatch.setattr(rt.persistence, "enabled", True)

    def _save(_runtime: Any, *, only: str | None = None) -> None:
        calls.append(only)
        step = steps.pop(0) if steps else None
        if step is not None:
            raise step

    monkeypatch.setattr(rt.persistence, "save_from_runtime", _save)
    return calls


def _messages(caplog: pytest.LogCaptureFixture, level: int, code: str) -> list[str]:
    return [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == level and code in rec.getMessage()
    ]


def _events(rt: Any, name: str) -> list[dict[str, Any]]:
    return [e for e in rt.events if isinstance(e, dict) and e.get("event") == name]


# ---------------------------------------------------------------------------
# WHTEST-1158：重试只针对采集竞态，且有短暂退避
# ---------------------------------------------------------------------------


def test_program_error_runtime_error_is_not_retried(
    runtime: Any, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    """非竞态的 RuntimeError 是程序错误：原缺陷下也会被重试 3 次（原样多失败两次）。"""
    calls = _arm(monkeypatch, runtime, [RuntimeError("bug: not a race")])
    with pytest.raises(RuntimeError, match="not a race"):
        runtime.persist_state()
    assert calls == [None], "程序错误只应尝试一次"
    assert sleeps == [], "不重试就没有退避"


def test_pg_write_failure_is_not_retried(
    runtime: Any, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    """PG 故障的写失败是 ServiceError：不在重试范围里，PG 故障期间不放大写压力。"""
    calls = _arm(monkeypatch, runtime, [_pg_down(), _pg_down(), _pg_down()])
    with pytest.raises(ServiceError) as exc_info:
        runtime.persist_state(only="chat")
    assert exc_info.value.code == "persistence_write_failed"
    assert calls == ["chat"]
    assert sleeps == []


def test_iteration_race_is_retried_with_backoff_until_it_succeeds(
    runtime: Any, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    """采集撞并发改容器：重采即恢复；每次重试前有短暂退避，让改容器的一侧先做完。"""
    calls = _arm(
        monkeypatch,
        runtime,
        [RuntimeError(RACE_MESSAGE), RuntimeError("deque mutated during iteration")],
    )
    runtime.persist_state(only="chat")
    assert calls == ["chat", "chat", "chat"]
    assert len(sleeps) == 2, "两次重试各退避一次"
    assert all(delay > 0 for delay in sleeps), "退避必须是真实等待，而不是 0"
    assert sum(sleeps) <= 0.25, f"退避总时长必须很短（持锁等待）：{sum(sleeps):.3f}s"
    assert sleeps == sorted(sleeps), "退避递增，不瞬间连打"


def test_persistent_iteration_race_gives_up_after_three_attempts(
    runtime: Any, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    calls = _arm(monkeypatch, runtime, [RuntimeError(RACE_MESSAGE)] * 3)
    with pytest.raises(RuntimeError, match=RACE_MESSAGE):
        runtime.persist_state()
    assert len(calls) == 3, "竞态最多重采两次（共 3 次）"
    assert len(sleeps) == 2


@pytest.mark.asyncio
async def test_async_persist_path_shares_the_same_retry_rule(
    runtime: Any, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    """异步入口（对话 / 中间件都走它）与同步入口同一条重试规则。"""
    calls = _arm(
        monkeypatch, runtime, [RuntimeError(RACE_MESSAGE), None, RuntimeError("bug: not a race")]
    )
    await runtime.persist_state_async(only="audit")
    assert calls == ["audit", "audit"]
    assert len(sleeps) == 1

    calls.clear()
    with pytest.raises(RuntimeError, match="not a race"):
        await runtime.persist_state_async()
    assert calls == [None], "非竞态 RuntimeError 在异步路径同样不重试"
    assert len(sleeps) == 1, "不重试就没有新的退避"


# ---------------------------------------------------------------------------
# WHTEST-1167：降级不等于静默——按未落盘范围告警一次，恢复时清账
# ---------------------------------------------------------------------------


def test_first_failure_of_a_scope_alerts_once_then_warns_with_count(
    runtime: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _arm(monkeypatch, runtime, [_pg_down(), _pg_down(), _pg_down()])
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            with pytest.raises(ServiceError):
                runtime.persist_state()

    alerts = _messages(caplog, logging.ERROR, ALERT_CODE)
    assert len(alerts) == 1, "同一范围首次失败告警一次，不随失败次数刷屏"
    assert "重启" in alerts[0] and "all" in alerts[0]
    repeats = _messages(caplog, logging.WARNING, ALERT_CODE)
    assert len(repeats) == 2, "之后仍未落盘只留 warning"
    assert "2" in repeats[0] and "3" in repeats[1], "warning 带连续失败次数"
    unsaved = _events(runtime, "persistence.state_unsaved")
    assert len(unsaved) == 1
    assert unsaved[0]["scope"] == "all"
    assert unsaved[0]["code"] == "persistence_write_failed"


def test_scopes_are_tracked_independently_and_a_narrow_write_cannot_clear_others(
    runtime: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """audit-only 成功不代表 chat / 全量快照已落盘：只有覆盖该范围的成功写入才清账。"""
    _arm(monkeypatch, runtime, [_pg_down(), _pg_down(), None, _pg_down(), None, _pg_down()])
    with caplog.at_level(logging.INFO):
        with pytest.raises(ServiceError):
            runtime.persist_state()  # 全量：失败
        with pytest.raises(ServiceError):
            runtime.persist_state(only="chat")  # chat：失败
        runtime.persist_state(only="audit")  # audit：成功——不覆盖 all / chat
        assert not _messages(caplog, logging.INFO, RECOVERY_CODE)
        with pytest.raises(ServiceError):
            runtime.persist_state(only="chat")  # chat 仍未落盘：不重复告警

        assert len(_messages(caplog, logging.ERROR, ALERT_CODE)) == 2  # all + chat 各一次
        assert [e["scope"] for e in _events(runtime, "persistence.state_unsaved")] == [
            "all",
            "chat",
        ]

        runtime.persist_state()  # 全量成功：一次性补齐
        recovered = _events(runtime, "persistence.state_saved")
        assert len(recovered) == 1
        assert sorted(recovered[0]["scopes"]) == ["all", "chat"]
        assert len(_messages(caplog, logging.INFO, RECOVERY_CODE)) == 1

        with pytest.raises(ServiceError):
            runtime.persist_state(only="chat")  # 清账后的新失败重新告警
        assert len(_messages(caplog, logging.ERROR, ALERT_CODE)) == 3


def test_scope_recovered_by_its_own_narrow_write(
    runtime: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _arm(monkeypatch, runtime, [_pg_down(), None, None])
    with caplog.at_level(logging.INFO):
        with pytest.raises(ServiceError):
            runtime.persist_state(only="chat")
        runtime.persist_state(only="chat")
    assert _events(runtime, "persistence.state_saved")[-1]["scopes"] == ["chat"]
    # 之后的全量成功没有待清账的范围：不产生空的恢复记录
    runtime.persist_state()
    assert len(_events(runtime, "persistence.state_saved")) == 1
    assert len(_messages(caplog, logging.INFO, RECOVERY_CODE)) == 1


def test_alert_never_carries_raw_exception_text(
    runtime: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """告警会进日志聚合与 /api/state 诊断流：只带异常类型与稳定码，不带异常原文（防凭据外泄）。"""
    _arm(monkeypatch, runtime, [RuntimeError(f"boom password={_SECRET}")])
    with caplog.at_level(logging.INFO):
        with pytest.raises(RuntimeError):
            runtime.persist_state()
    alerts = _messages(caplog, logging.ERROR, ALERT_CODE)
    assert len(alerts) == 1
    assert "RuntimeError" in alerts[0]
    dumped = repr(runtime.events)
    assert _SECRET not in alerts[0] and _SECRET not in dumped


def test_memory_only_runtime_does_not_alert(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """显式内存模式本来就不落盘（启动时已有专门告警）：不产生「未落盘」告警。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    rt = PlatformRuntime(database_url=":memory:")
    with caplog.at_level(logging.INFO):
        rt.persist_state()
    assert not _messages(caplog, logging.ERROR, ALERT_CODE)
    assert rt.events == []


def test_reissue_approval_whose_state_cannot_be_persisted_is_alerted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """端到端（缺陷现象）：审批重签成功但落盘失败——响应仍 2xx（WHTEST-1003）且不再只有一条 warning。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime

    async def _reissue(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"approval": {"requestId": "apr-new", "status": "pending_approval"}}

    monkeypatch.setattr(rt.core.chat, "reissue_approval", _reissue)
    with TestClient(app) as client:
        sid = client.post("/api/v1/chat/sessions", json={"title": "WHTEST-1167"}).json()["id"]
        persist_attempts = _arm(monkeypatch, rt, [_pg_down()] * 8)
        with caplog.at_level(logging.INFO):
            resp = client.post(f"/api/v1/chat/sessions/{sid}/approvals/apr-old/reissue")
        assert resp.status_code == 200, "审批已重签成功，落盘失败不得回 503 引发重复重签"
        assert resp.json()["approval"]["requestId"] == "apr-new"
        # 路由与中间件的落盘都失败（真实落盘汇合点，未替换 persist_state_async）……
        assert len(persist_attempts) >= 2, persist_attempts
        # ……但全量范围只告警一次，不按失败次数刷屏。
        assert len(_messages(caplog, logging.ERROR, ALERT_CODE)) == 1
        assert len(_events(rt, "persistence.state_unsaved")) == 1
        # 路由级 warning 照旧保留（WHTEST-1003），告警是额外的通道。
        assert any("审批重签后状态落盘失败" in rec.getMessage() for rec in caplog.records)
