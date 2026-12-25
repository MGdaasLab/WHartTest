"""WHTEST-980 回归：旧智能团队数据（_agent_teams/_default_team_id）恢复后不得随每次落盘永久回写。

根因：ai_gateway 快照恢复对键无过滤 setattr 全量挂回服务对象，团队功能删除后旧快照里的
_agent_teams/_default_team_id（含成员 systemPrompt）仍被挂回，并在之后每次落盘按 vars(svc)
全量 dump 原样写回，永不清理。
修复：恢复分支跳过这两个废弃键并标记 state_sanitized，本轮恢复立即重写快照
（与 identity 的 legacy_current_project_id 就地清洗同模式）；正常键照常恢复。

测试在假连接上驱动真实 load_into_runtime / save_from_runtime，不连库、不污染 data/。
"""

from __future__ import annotations

import pickle
from typing import Any

import pytest
from wharttest_server import PlatformRuntime
from wharttest_services.persistence import DatabasePersistenceManager


class _FakeConn:
    """只记 SQL 与参数的连接替身；快照查询返回预置的旧版本行。"""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        self.calls.append((sql, params))
        if "SELECT namespace, state_blob FROM core_domain_snapshots" in sql:
            return self.rows
        return []

    def __enter__(self) -> _FakeConn:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def written_snapshot(self, namespace: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for sql, params in self.calls:
            if sql.lstrip().upper().startswith("INSERT INTO CORE_DOMAIN_SNAPSHOTS") and params[0] == namespace:
                out.append(pickle.loads(params[2]))
        return out


def _manager_with_legacy_snapshot(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]
) -> tuple[DatabasePersistenceManager, _FakeConn]:
    conn = _FakeConn([{"namespace": "ai_gateway", "state_blob": pickle.dumps(state)}])
    manager = DatabasePersistenceManager(database_url=":memory:")
    monkeypatch.setattr(manager, "enabled", True)
    monkeypatch.setattr(manager, "_connect_pg", lambda: conn)
    return manager, conn


def test_whtest_980_legacy_agent_team_keys_dropped_and_snapshot_rewritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = PlatformRuntime(database_url=":memory:")
    legacy_state = {
        "_agent_teams": {
            "team-1": {"name": "旧团队", "members": [{"systemPrompt": "旧成员提示词"}]}
        },
        "_default_team_id": "team-1",
        "_platform_mcp": {"rateLimitPerMin": 60},
    }
    manager, conn = _manager_with_legacy_snapshot(monkeypatch, legacy_state)

    assert manager.load_into_runtime(rt) is True
    svc = rt.core.ai_gateway
    # 缺陷复现点 1：废弃键不得挂回服务对象（否则每次 vars(svc) 落盘都会原样写回）。
    assert not hasattr(svc, "_agent_teams"), "旧智能团队数据被挂回服务对象"
    assert not hasattr(svc, "_default_team_id"), "旧默认团队 id 被挂回服务对象"
    # 正常键照常恢复，清洗不误伤其余状态。
    assert svc._platform_mcp == {"rateLimitPerMin": 60}

    # 缺陷复现点 2：清洗触发立即回写，新快照不再含废弃键（存量行一次性清掉）。
    written = conn.written_snapshot("ai_gateway")
    assert written, "state_sanitized 未触发快照立即重写"
    for state in written:
        assert "_agent_teams" not in state
        assert "_default_team_id" not in state
        assert state.get("_platform_mcp") == {"rateLimitPerMin": 60}


def test_whtest_980_rewritten_snapshot_round_trips_without_team_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用清洗后重写的快照再次恢复：仍然干净，且不再触发强制回写之外的副作用。"""
    rt = PlatformRuntime(database_url=":memory:")
    legacy_state = {
        "_agent_teams": {"team-1": {"members": []}},
        "_default_team_id": "team-1",
    }
    manager, conn = _manager_with_legacy_snapshot(monkeypatch, legacy_state)
    assert manager.load_into_runtime(rt) is True
    written = conn.written_snapshot("ai_gateway")
    assert written

    rt2 = PlatformRuntime(database_url=":memory:")
    manager2, conn2 = _manager_with_legacy_snapshot(monkeypatch, written[-1])
    assert manager2.load_into_runtime(rt2) is True
    assert not hasattr(rt2.core.ai_gateway, "_agent_teams")
    assert not hasattr(rt2.core.ai_gateway, "_default_team_id")
