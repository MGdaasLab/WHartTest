"""第二波切片 E「落盘失败不伤主流程」链路回归（WHTEST-1002 / 998 / 1003 / 1059）。

- WHTEST-1002：中间件成功路径的 persist_state_async 抛 ServiceError(503) 时，业务响应保持 2xx，
  只记降级 warning（修复前：异常穿透中间件，写请求变 5xx / ASGI 异常）。
- WHTEST-1003：非流式对话 / 审批重签 / 审批决定路由处理成功后落盘失败不得回 503；
  approval_session_expired 的过期错误不得被落盘 503 掩盖（修复前：客户端重试产生重复消息）。
- WHTEST-998：整份 L1 快照的采集（pickle + list_users）与写库都在工作线程执行，不在事件循环
  线程上同步执行；同步 / 异步两条落盘入口共享同一线程临界区，采集顺序 == 提交顺序（WHTEST-995）。
- WHTEST-1059：启动期历史「项目共享记忆」迁回作者个人名下（INSERT…SELECT + ON CONFLICT DO NOTHING），
  同名冲突保留作者个人版本，无法归属作者的残余行才物理删除；幂等。

全部用例不连开发库：app 用例显式内存模式 + tmp_path；PG 用例走 postgres_test_dsn 一次性库。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import ServiceError
from wharttest_server import PlatformRuntime
from wharttest_server.app import create_app
from wharttest_services.memory import CoreAgentMemoryService
from wharttest_services.persistence import DatabasePersistenceManager


def _persist_boom() -> ServiceError:
    return ServiceError(
        "persistence_write_failed",
        "持久化状态写入失败，请检查数据库连接后重试",
        http_status=503,
    )


def _memory_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    return create_app(database_url=":memory:", require_auth=False)


def _patch_persist_failure(monkeypatch: pytest.MonkeyPatch, rt: Any) -> None:
    async def _boom(*, only: str | None = None) -> None:
        raise _persist_boom()

    monkeypatch.setattr(rt, "persist_state_async", _boom)


# ---------------------------------------------------------------------------
# WHTEST-1002：中间件成功路径
# ---------------------------------------------------------------------------


def test_middleware_write_success_survives_persist_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = _memory_app(tmp_path, monkeypatch)
    rt = app.state.runtime
    _patch_persist_failure(monkeypatch, rt)
    with caplog.at_level(logging.WARNING):
        with TestClient(app) as client:
            resp = client.post("/api/v1/chat/sessions", json={"title": "WHTEST-1002"})
    assert resp.status_code == 200, "PG 瞬断不得把已成功的写请求变成 5xx"
    assert resp.json()["id"], "业务结果必须原样返回"
    assert any("落盘失败" in rec.message for rec in caplog.records), "必须留下可排查的降级 warning"


# ---------------------------------------------------------------------------
# WHTEST-1003：非流式对话与审批路由
# ---------------------------------------------------------------------------


def test_non_stream_send_success_survives_persist_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _memory_app(tmp_path, monkeypatch)
    rt = app.state.runtime
    with TestClient(app) as client:
        sid = client.post("/api/v1/chat/sessions", json={"title": "WHTEST-1003"}).json()["id"]

        async def _send(*_a: Any, **_k: Any) -> dict[str, Any]:
            return {"id": "m-done", "role": "assistant", "content": "处理完成", "messages": []}

        monkeypatch.setattr(rt.core.chat, "send_message", _send)
        _patch_persist_failure(monkeypatch, rt)
        resp = client.post(f"/api/v1/chat/sessions/{sid}/messages", json={"content": "你好"})
    assert resp.status_code == 200, "消息已处理成功，落盘失败不得回 503 引发客户端重试重复消息"
    assert resp.json()["content"] == "处理完成"


def test_reissue_approval_success_survives_persist_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _memory_app(tmp_path, monkeypatch)
    rt = app.state.runtime
    with TestClient(app) as client:
        sid = client.post("/api/v1/chat/sessions", json={"title": "WHTEST-1003"}).json()["id"]

        async def _reissue(*_a: Any, **_k: Any) -> dict[str, Any]:
            return {"approval": {"requestId": "apr-new", "status": "pending_approval"}}

        monkeypatch.setattr(rt.core.chat, "reissue_approval", _reissue)
        _patch_persist_failure(monkeypatch, rt)
        resp = client.post(f"/api/v1/chat/sessions/{sid}/approvals/apr-old/reissue")
    assert resp.status_code == 200, "审批已重签成功，落盘失败不得回 503 引发重复重签"
    assert resp.json()["approval"]["requestId"] == "apr-new"


def test_approval_expired_error_not_masked_by_persist_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _memory_app(tmp_path, monkeypatch)
    rt = app.state.runtime
    with TestClient(app) as client:
        sid = client.post("/api/v1/chat/sessions", json={"title": "WHTEST-1003"}).json()["id"]

        async def _resume(*_a: Any, **_k: Any) -> dict[str, Any]:
            raise ServiceError(
                "approval_session_expired", "工具审批已超时或已被新审批单替换", http_status=409
            )

        async def _resume_stream(*_a: Any, **_k: Any) -> Any:
            raise ServiceError(
                "approval_session_expired", "工具审批已超时或已被新审批单替换", http_status=409
            )
            yield {}  # pragma: no cover - 仅为构成异步生成器

        monkeypatch.setattr(rt.core.chat, "resume_approval", _resume)
        monkeypatch.setattr(rt.core.chat, "resume_approval_stream", _resume_stream)
        _patch_persist_failure(monkeypatch, rt)
        resp = client.post(
            f"/api/v1/chat/sessions/{sid}/approvals/apr-old", json={"decision": "deny"}
        )
        assert resp.status_code == 409, "过期错误不得被落盘 503 掩盖"
        assert resp.json()["code"] == "approval_session_expired"
        resp_stream = client.post(
            f"/api/v1/chat/sessions/{sid}/approvals/apr-old/stream", json={"decision": "deny"}
        )
        assert resp_stream.status_code == 409
        assert resp_stream.json()["code"] == "approval_session_expired"


# ---------------------------------------------------------------------------
# WHTEST-998：采集 + 写库离开事件循环，且同步 / 异步入口共享线程临界区
# ---------------------------------------------------------------------------


async def test_persist_capture_and_write_run_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = PlatformRuntime()
    monkeypatch.setattr(rt.persistence, "enabled", True)
    loop_thread = threading.current_thread()
    seen: dict[str, threading.Thread] = {}
    real_capture = rt.persistence.capture_runtime_snapshot

    def _capture(_rt: Any, *, only: str | None = None, **kw: Any) -> dict[str, Any]:
        seen["capture"] = threading.current_thread()
        return real_capture(_rt, only=only, **kw)

    def _write(_captured: dict[str, Any]) -> None:
        seen["write"] = threading.current_thread()

    monkeypatch.setattr(rt.persistence, "capture_runtime_snapshot", _capture)
    monkeypatch.setattr(rt.persistence, "write_captured_snapshot", _write)
    await rt.persist_state_async()
    assert seen["capture"] is not loop_thread, "整份 L1 快照采集（pickle）不得在事件循环线程上同步执行"
    assert seen["write"] is not loop_thread


async def test_sync_persist_waits_for_async_write_critical_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同步 persist_state 与异步 persist_state_async 必须互斥：旧快照不得晚提交覆盖新快照。"""
    rt = PlatformRuntime()
    monkeypatch.setattr(rt.persistence, "enabled", True)
    real_capture = rt.persistence.capture_runtime_snapshot
    capture_tags: list[int] = []
    write_tags: list[int] = []
    counter = 0
    release_first_write = threading.Event()
    overlap_during_blocked_write = threading.Event()

    def _tagged_capture(_rt: Any, *, only: str | None = None, **kw: Any) -> dict[str, Any]:
        nonlocal counter
        counter += 1
        if counter >= 2 and not release_first_write.is_set():
            overlap_during_blocked_write.set()
        captured = real_capture(_rt, only=only, **kw)
        captured["_test_tag"] = counter
        capture_tags.append(counter)
        return captured

    def _recording_write(captured: dict[str, Any]) -> None:
        tag = captured["_test_tag"]
        write_tags.append(tag)
        if tag == 1:
            release_first_write.wait(timeout=10)

    monkeypatch.setattr(rt.persistence, "capture_runtime_snapshot", _tagged_capture)
    monkeypatch.setattr(rt.persistence, "write_captured_snapshot", _recording_write)

    task1 = asyncio.create_task(rt.persist_state_async())
    for _ in range(500):
        if write_tags:
            break
        await asyncio.sleep(0.01)
    assert capture_tags == [1], "第一个 persist 应已完成采集并进入写库"

    sync_thread = threading.Thread(
        target=rt.persist_state, kwargs={"only": "audit"}, daemon=True
    )
    sync_thread.start()
    # 只让出调度权给同步线程充分的抢跑窗口（竞态窗口验证，非固定时长断言）：
    # 无线程临界区时它会立刻开始第二次采集，由 overlap 标志确定性判定。
    for _ in range(20):
        await asyncio.sleep(0.01)
    assert not overlap_during_blocked_write.is_set(), (
        "异步写库未完成时同步落盘就开始采集：缺少线程临界区会让旧快照晚提交（WHTEST-995/998）"
    )
    assert capture_tags == [1]

    release_first_write.set()
    await task1
    sync_thread.join(timeout=10)
    assert not sync_thread.is_alive()
    assert capture_tags == [1, 2], "采集顺序必须与提交顺序一致"
    assert write_tags == [1, 2], "写库必须串行且按采集顺序提交"


# ---------------------------------------------------------------------------
# WHTEST-1059：历史项目共享记忆迁回作者个人名下
# ---------------------------------------------------------------------------


def _legacy_project_row(
    mem_id: str, project_id: str, filename: str, author: str, *, content: str = "旧的项目共享记忆正文"
) -> dict[str, Any]:
    return {
        "id": mem_id,
        "tenant_id": "t-1",
        "scope_type": "project",
        "scope_id": project_id,
        "filename": filename,
        "mem_type": "project",
        "title": "历史项目共享",
        "description": "",
        "content": content,
        "source": "项目记忆",
        "pinned": 1,
        "recalls": 0,
        "expires_at": None,
        "created_by": author,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }


def test_rehome_migrates_to_authors_and_skips_conflicts() -> None:
    svc = CoreAgentMemoryService()
    svc.upsert_memory(
        tenant_id="t-1", user_id="u-a", content="个人版本正文", filename="shared.md"
    )
    store = svc._store
    store.upsert_row(_legacy_project_row("mem-p1", "p-1", "shared.md", "u-a"))  # 同名冲突 → 跳过
    store.upsert_row(_legacy_project_row("mem-p2", "p-1", "notes.md", "u-a"))  # 迁回 u-a
    store.upsert_row(_legacy_project_row("mem-p3", "p-2", "notes.md", "u-b"))  # 迁回 u-b
    store.upsert_row(_legacy_project_row("mem-p4", "p-2", "orphan.md", ""))  # 无作者 → 清理

    assert svc.migrate_project_scope_to_authors() == 2
    assert svc.purge_non_user_scope() == 4, "迁移后原 project 行（含无作者行）全部清理"
    assert svc.migrate_project_scope_to_authors() == 0, "幂等"
    assert svc.purge_non_user_scope() == 0

    a_items = svc.list_memories(tenant_id="t-1", user_id="u-a")["items"]
    assert {i["filename"] for i in a_items} == {"shared.md", "notes.md"}
    shared = next(i for i in a_items if i["filename"] == "shared.md")
    assert shared["content"] == "个人版本正文", "同名冲突必须保留作者已有个人版本"
    notes_a = next(i for i in a_items if i["filename"] == "notes.md")
    assert notes_a["content"] == "旧的项目共享记忆正文", "迁移必须保留原内容"
    assert notes_a["pinned"] is True
    b_items = svc.list_memories(tenant_id="t-1", user_id="u-b")["items"]
    assert [i["filename"] for i in b_items] == ["notes.md"]
    assert all(i["filename"] != "orphan.md" for i in a_items + b_items)


def test_rehome_pg_insert_select_on_conflict(postgres_test_dsn: str) -> None:
    """真实 PG16 上验证 INSERT…SELECT + ON CONFLICT DO NOTHING 的迁移 SQL。"""
    pm = DatabasePersistenceManager(database_url=postgres_test_dsn)
    svc = CoreAgentMemoryService()
    svc.bind_persistence(pm)
    svc.upsert_memory(
        tenant_id="t-1", user_id="u-pg", content="个人版本正文", filename="shared.md"
    )
    store = svc._store
    store.upsert_row(_legacy_project_row("mem-pg-1", "p-1", "shared.md", "u-pg"))
    store.upsert_row(_legacy_project_row("mem-pg-2", "p-1", "notes.md", "u-pg"))
    store.upsert_row(_legacy_project_row("mem-pg-3", "p-2", "orphan.md", ""))

    assert svc.migrate_project_scope_to_authors() == 1
    assert svc.purge_non_user_scope() == 3
    assert svc.migrate_project_scope_to_authors() == 0, "幂等"

    svc2 = CoreAgentMemoryService()
    svc2.bind_persistence(pm)
    items = svc2.list_memories(tenant_id="t-1", user_id="u-pg")["items"]
    assert {i["filename"] for i in items} == {"shared.md", "notes.md"}
    shared = next(i for i in items if i["filename"] == "shared.md")
    assert shared["content"] == "个人版本正文"
    notes = next(i for i in items if i["filename"] == "notes.md")
    assert notes["content"] == "旧的项目共享记忆正文"
    assert notes["id"] != "mem-pg-2", "迁移生成新 id，原 project 行已删除"
