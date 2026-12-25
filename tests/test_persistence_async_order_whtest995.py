"""WHTEST-995 回归：并发 ``persist_state_async`` 必须把「采集 → 写库」串成同一临界区。

根因：锁内只采集、锁外各自用独立事务写库时，两个并发落盘的提交顺序可与采集顺序相反，
``ON CONFLICT`` 按最后提交者获胜——先采集的旧快照会覆盖后采集的新快照；``only="audit"``
与全量快照交错时，刚记录的审计事件也会被采集更早的整份快照回滚。修复后采集与写库都在
``self.lock`` 临界区内，上一次写库完成前，下一次 persist 连采集都不会开始，因此不存在
「旧快照晚提交」的窗口。本测试用假写库确定性地验证串行与顺序（不连 PG）。
"""

from __future__ import annotations

import asyncio
import threading

import pytest
from wharttest_server import PlatformRuntime


async def test_concurrent_persist_state_async_serializes_capture_and_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = PlatformRuntime()
    monkeypatch.setattr(rt.persistence, "enabled", True)

    real_capture = rt.persistence.capture_runtime_snapshot
    capture_tags: list[int] = []
    write_tags: list[int] = []
    counter = 0
    # 第一次写库进入工作线程后先阻塞，给第二个 persist 制造并发窗口；
    # 若修复前（锁外写库）的代码存在，第二个采集必然在这个窗口内抢先执行。
    release_first_write = threading.Event()
    overlap_during_blocked_write = threading.Event()

    def _tagged_capture(_rt: object, *, only: str | None = None) -> dict[str, object]:
        nonlocal counter
        counter += 1
        if counter >= 2 and not release_first_write.is_set():
            overlap_during_blocked_write.set()
        captured = real_capture(_rt, only=only)  # type: ignore[arg-type]
        captured["_test_tag"] = counter
        capture_tags.append(counter)
        return captured

    def _recording_write(captured: dict[str, object]) -> None:
        tag = captured["_test_tag"]
        assert isinstance(tag, int)
        write_tags.append(tag)
        if tag == 1:
            release_first_write.wait(timeout=10)

    monkeypatch.setattr(rt.persistence, "capture_runtime_snapshot", _tagged_capture)
    monkeypatch.setattr(rt.persistence, "write_captured_snapshot", _recording_write)

    task1 = asyncio.create_task(rt.persist_state_async())
    # 让出调度，确保 task1 已采集并进入写库（写库在工作线程里阻塞在 release 上）。
    for _ in range(500):
        if write_tags:
            break
        await asyncio.sleep(0.01)
    assert capture_tags == [1], "第一个 persist 应已完成采集并进入写库"

    task2 = asyncio.create_task(rt.persist_state_async(only="audit"))
    # 只让出调度权（不依赖固定时长断言）：修复后的代码里 task2 会阻塞在锁上，
    # 修复前的代码里 task2 会在第一次写库完成前抢先采集——由 overlap 标志确定性判定。
    for _ in range(5):
        await asyncio.sleep(0)

    release_first_write.set()
    await asyncio.gather(task1, task2)

    assert not overlap_during_blocked_write.is_set(), (
        "第一次写库未完成时第二次 persist 就开始采集：锁外写库会让旧快照晚提交覆盖新快照（WHTEST-995）"
    )
    assert capture_tags == [1, 2], "采集顺序必须与提交顺序一致"
    assert write_tags == [1, 2], "写库必须串行且按采集顺序提交"