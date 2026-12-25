"""WHTEST-994：对话回合后台登记表（ChatTurnHub）的单元回归。

路由级用例见 test_chat_refresh_during_generation_whtest994.py；这里直接驱动登记表，钉住几条不变量：
- 订阅者断开不影响事件源，事件照常记入日志，后来的订阅者按 seq 回放；
- 显式停止才取消回合，终态事件带停止时的会话快照；没有进行中的回合时停止是空操作；
- 事件源异常落成 failed 终态（静态文案，不带异常细节），首个事件之前出错则原样上抛并关掉事件源；
- 已结束回合过宽限期后不再可续订阅。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from wharttest_server.chat_turn_hub import ChatTurnHub


class _GatedSource:
    """先吐两条事件，停在闸门上；放行后吐终态事件。记下自己是否被关闭 / 取消。"""

    def __init__(self, gate: asyncio.Event) -> None:
        self.gate = gate
        self.closed = False
        self.cancelled = False

    async def __call__(self) -> AsyncIterator[dict[str, Any]]:
        yield {"type": "start"}
        yield {"type": "delta", "content": "A"}
        try:
            await self.gate.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        yield {"type": "delta", "content": "B"}
        yield {"type": "done"}
        self.closed = True


async def _collect(aiter: AsyncIterator[Any], limit: int) -> list[Any]:
    out: list[Any] = []
    async for item in aiter:
        out.append(item)
        if len(out) >= limit:
            break
    return out


@pytest.mark.asyncio
async def test_subscriber_leaving_does_not_stop_the_turn_and_late_subscriber_replays() -> None:
    hub = ChatTurnHub()
    gate = asyncio.Event()
    source = _GatedSource(gate)
    finished: list[str] = []
    turn = await hub.start("s1", source(), on_finished=lambda t: _remember(finished, t))
    assert hub.is_running("s1") is True

    # 第一位订阅者只读了 start 就离开（等价于浏览器刷新）。
    first = hub.subscribe(turn)
    assert [evt["type"] for evt in await _collect(first, 1)] == ["start"]
    await first.aclose()
    await asyncio.sleep(0)
    assert hub.is_running("s1") is True

    # 迟到的订阅者从 seq 回放：已发生的两条一条不少，seq 连续递增。
    second = hub.subscribe(turn, from_seq=0)
    replay = await _collect(second, 2)
    assert [(evt["type"], evt["seq"]) for evt in replay] == [("start", 1), ("delta", 2)]

    gate.set()
    rest = [evt async for evt in second]
    assert [evt["type"] for evt in rest] == ["delta", "done"]
    assert [evt["seq"] for evt in rest] == [3, 4]
    await turn.task
    assert turn.terminal == "done"
    # 收尾钩子在旁路任务里跑：turn.task 完成不等它，让出几拍等快速钩子落地。
    await _wait_until(lambda: finished == ["done"])
    assert hub.is_running("s1") is False
    assert source.closed is True


@pytest.mark.asyncio
async def test_stop_cancels_turn_and_emits_stopped_with_snapshot() -> None:
    hub = ChatTurnHub()
    source = _GatedSource(asyncio.Event())
    turn = await hub.start("s1", source(), stopped_payload=lambda: {"session": {"id": "s1"}})
    viewer = hub.subscribe(turn)
    assert [evt["type"] for evt in await _collect(viewer, 2)] == ["start", "delta"]

    assert await hub.stop("s1") is True
    events = [evt async for evt in viewer]
    assert [evt["type"] for evt in events] == ["stopped"]
    assert events[0]["seq"] == 3
    assert events[0]["session"] == {"id": "s1"}
    assert source.cancelled is True
    assert turn.terminal == "stopped"
    # 刚结束的回合在宽限期内仍可回放（刷新恰好落在结束的瞬间），但已不算进行中。
    assert hub.resumable("s1") is turn
    assert hub.is_running("s1") is False
    # 已停止：再停一次是空操作。
    assert await hub.stop("s1") is False
    assert await hub.stop("never-started") is False


@pytest.mark.asyncio
async def test_source_failure_becomes_failed_terminal_without_leaking_details() -> None:
    hub = ChatTurnHub()

    async def _boom() -> AsyncIterator[dict[str, Any]]:
        yield {"type": "start"}
        raise RuntimeError("sk-secret-key https://internal.example")

    turn = await hub.start("s1", _boom())
    events = [evt async for evt in hub.subscribe(turn)]
    await turn.task
    assert turn.terminal == "failed"
    assert [evt["type"] for evt in events] == ["start", "error"]
    assert "sk-secret-key" not in str(events[-1])
    assert "internal.example" not in str(events[-1])


@pytest.mark.asyncio
async def test_error_before_first_event_propagates_and_closes_source() -> None:
    hub = ChatTurnHub()
    closed = asyncio.Event()

    async def _reject() -> AsyncIterator[dict[str, Any]]:
        try:
            raise ValueError("prepare failed")
            yield {"type": "start"}  # pragma: no cover - 让本函数成为异步生成器
        finally:
            closed.set()

    with pytest.raises(ValueError, match="prepare failed"):
        await hub.start("s1", _reject())
    assert closed.is_set()
    assert hub.resumable("s1") is None


@pytest.mark.asyncio
async def test_finished_turn_expires_after_grace_period() -> None:
    hub = ChatTurnHub(finished_ttl=0.0)

    async def _quick() -> AsyncIterator[dict[str, Any]]:
        yield {"type": "done"}

    turn = await hub.start("s1", _quick())
    await turn.task
    # 宽限期为 0：下一次查询顺手回收，此后不再可续订阅（不再 running，也不回放）。
    assert hub.resumable("s1") is None
    assert hub.is_running("s1") is False


@pytest.mark.asyncio
async def test_from_seq_past_the_end_only_streams_new_events() -> None:
    hub = ChatTurnHub()
    gate = asyncio.Event()
    turn = await hub.start("s1", _GatedSource(gate)())
    late = hub.subscribe(turn, from_seq=99)
    task = asyncio.create_task(_collect(late, 1))
    # 订阅在首次迭代时登记：先让出一拍，保证「登记」早于下一条事件，再放行模型。
    await asyncio.sleep(0)
    gate.set()
    assert [evt["seq"] for evt in await asyncio.wait_for(task, 5)] == [3]


@pytest.mark.asyncio
async def test_turn_cancelled_before_its_first_step_still_reaches_stopped() -> None:
    """回合任务还没跑第一行就被取消（登记后的同一拍被停止）：回合不能永远挂在「进行中」。

    此时 `_drive` 的 finally 根本没执行过：登记表里这条回合永不 finished，会话出站一直带
    turnInProgress、订阅者等不到终态、收尾钩子也不跑。
    """
    hub = ChatTurnHub()
    finished: list[str] = []
    turn = await hub.start(
        "s1", _GatedSource(asyncio.Event())(), on_finished=lambda t: _remember(finished, t)
    )
    viewer = hub.subscribe(turn)
    assert hub.is_running("s1") is True
    turn.task.cancel()
    await asyncio.sleep(0)

    await asyncio.sleep(0.05)
    assert turn.finished is True
    assert turn.terminal == "stopped"
    assert hub.is_running("s1") is False
    assert [evt["type"] for evt in [item async for item in viewer]] == ["start", "stopped"]
    assert finished == ["stopped"]


@pytest.mark.asyncio
async def test_stop_does_not_wait_for_a_blocked_finish_hook() -> None:
    """停止不被收尾钩子拖住：等待 turn.task 的人（插件任务 runner / 停止路由）只等终态。

    收尾钩子（回合终态落盘）要排运行时全局持久化锁，库慢或队列深时是分钟级（2026-12-23 QA
    实测：对话面板停止后批次 4 分钟以上不落终态、任务行一直「生成中」）。终态一落定
    turn.task 就完成，落盘在旁路任务里迟到完成。
    """
    hub = ChatTurnHub()
    persist_gate = asyncio.Event()
    hook_done: list[str] = []

    async def _persist(turn: Any) -> None:
        await persist_gate.wait()
        hook_done.append(str(turn.terminal))

    turn = await hub.start("s1", _GatedSource(asyncio.Event())(), on_finished=_persist)
    viewer = hub.subscribe(turn)
    assert [evt["type"] for evt in await _collect(viewer, 2)] == ["start", "delta"]

    assert await asyncio.wait_for(hub.stop("s1"), 2) is True
    assert turn.terminal == "stopped"
    assert turn.task.done() is True  # 等待者只等终态，不被旁路落盘拖住
    assert hook_done == []  # 钩子还在旁路跑（未放行）

    persist_gate.set()
    await _wait_until(lambda: hook_done == ["stopped"])
    assert [evt["type"] for evt in [item async for item in viewer]] == ["stopped"]
    assert hub.is_running("s1") is False


async def _wait_until(predicate: Any, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def _remember(bucket: list[str], turn: Any) -> None:
    bucket.append(str(turn.terminal))
