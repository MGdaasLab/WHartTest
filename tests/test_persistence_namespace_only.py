"""L1 快照的「只落一个命名空间」入口：``DatabasePersistenceManager.save_from_runtime(only=…)`` 与运行时的两个落盘入口。

背景：版本 Webhook 公开入口（``POST /api/v1/hooks/versions/{hook_id}``）的 202 不该每次都整份落盘，但中间件为写请求记的
``core.audit`` 审计事件只靠 L1 快照落库——整份免掉就丢审计。于是持久化层加 ``only``：只写那一个命名空间那一行、
其余命名空间与规范化表都不碰；不给 ``only`` 时行为逐字节不变。这里在假连接上看 SQL，不连库；经 app 的真实落盘
与重启恢复在 ``tests/test_project_config_app_pg.py``（Webhook 入口 202 之后审计事件能从快照恢复）。
"""

from __future__ import annotations

import pickle
import re
from typing import Any

import pytest
from wharttest_server import PlatformRuntime
from wharttest_services.persistence import DatabasePersistenceManager

NOW = "2026-11-29T00:00:00+00:00"
HOOK_URL = "/api/v1/hooks/versions/0123456789abcdef0123456789abcdef"
_TABLE_RE = re.compile(r"^\s*(?:INSERT\s+INTO|DELETE\s+FROM|UPDATE)\s+([a-z_]+)", re.IGNORECASE)


class _FakeConn:
    """只记 SQL 与参数的连接替身。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        self.calls.append((sql, params))
        return []

    def __enter__(self) -> _FakeConn:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    @property
    def snapshot_namespaces(self) -> list[str]:
        """``core_domain_snapshots`` 上写过的 namespace，按顺序。"""
        return [params[0] for sql, params in self.calls if "core_domain_snapshots" in sql]

    @property
    def touched_tables(self) -> set[str]:
        tables: set[str] = set()
        for sql, _params in self.calls:
            matched = _TABLE_RE.match(sql)
            if matched:
                tables.add(matched.group(1).lower())
        return tables


def test_only_audit_writes_exactly_one_row_and_nothing_else() -> None:
    rt = PlatformRuntime()
    rt.core.audit.record(action=f"POST {HOOK_URL}", resource=HOOK_URL, reason="status=202")
    conn = _FakeConn()
    DatabasePersistenceManager(database_url=":memory:")._save_all(
        conn, rt, "t-1", NOW, only="audit"
    )
    assert conn.snapshot_namespaces == ["audit"]
    assert len(conn.calls) == 1, "只有这一条 SQL：__runtime__ 与规范化表一条都不写"
    sql, params = conn.calls[0]
    assert "core_domain_snapshots" in sql and params[0] == "audit"
    assert (params[1], params[4]) == ("t-1", NOW)
    assert pickle.loads(params[2])["_events"][-1].resource == HOOK_URL, "落的就是刚记的那条审计事件"


def test_without_only_every_namespace_and_the_relational_tables_are_written() -> None:
    """默认调用逐字节不变：``__runtime__`` + 全部 SERVICE_NAMES + 规范化表。"""
    conn = _FakeConn()
    DatabasePersistenceManager(database_url=":memory:")._save_all(
        conn, PlatformRuntime(), "t-1", NOW
    )
    assert conn.snapshot_namespaces == ["__runtime__", *DatabasePersistenceManager.SERVICE_NAMES]
    assert {"core_projects", "core_users"} <= conn.touched_tables


def test_only_rejects_a_name_that_is_not_a_snapshot_namespace() -> None:
    """名字写错会一行都不写、调用方却以为已落盘：连接之前就拒绝，且不看 enabled。"""
    manager = DatabasePersistenceManager(database_url=":memory:")
    assert manager.enabled is False
    with pytest.raises(ValueError, match="'audits'"):
        manager.save_from_runtime(PlatformRuntime(), only="audits")


async def test_runtime_persist_entry_points_forward_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """``persist_state`` / ``persist_state_async`` 把 ``only`` 原样交给 ``save_from_runtime``；不带就是 None。

    两个入口都看：中间件走的是异步入口，同步入口是流式路由 ``finally`` 里的那一个，签名须对称。
    """
    rt = PlatformRuntime()
    seen: list[str | None] = []
    monkeypatch.setattr(rt.persistence, "enabled", True)

    def _capture(_rt: Any, *, only: str | None = None) -> None:
        seen.append(only)

    monkeypatch.setattr(rt.persistence, "save_from_runtime", _capture)
    rt.persist_state(only="audit")
    await rt.persist_state_async(only="audit")
    await rt.persist_state_async()
    assert seen == ["audit", "audit", None]
