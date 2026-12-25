"""WHTEST-1152 回归：外部 MCP refresh / test 并发执行后，网关握手按 server 串行化。

根因：WHTEST-1000 把 list_external_mcp_tools(refresh=True) 与 test_external_mcp 从事件循环
改到工作线程（asyncio.to_thread）并发执行，而网关没有任何锁：并发 refresh 同一 server 时
两个线程各建一次连接、交错回写同一条记录（工具清单 / 状态 / 计数来自不同次握手），
延迟样本窗口也在无锁下并发追加裁剪。
修复：握手入口按 server_id 单飞——同一 server 同一时刻最多一个在途握手，后到者采用它的
结果；记录回写一次 update 成型，延迟样本在互斥区内追加 / 裁剪 / 取样。

锁与在途登记表按网关实例弱引用挂在模块级：persistence 把服务的 vars() 整体 pickle 进 L1
快照，threading.Lock 不可 pickle，混进实例属性会让每次落盘都失败。
"""

from __future__ import annotations

import gc
import pickle
import threading
import time
import weakref
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

import pytest
from wharttest_services.ai_gateway import CoreAiGatewayService
from wharttest_services.ai_gateway import external_mcp as external_mcp_module
from wharttest_services.persistence import _SNAPSHOT_EXCLUDED_ATTRS

SID = "probe-1152"
# IP 字面量地址：不触发 DNS，握手被替身接管，测试不联网。
URL = "https://93.184.216.34/mcp"
CALL = dict(user_id="u-admin", can_manage=True)


def _result(idx: int) -> dict[str, Any]:
    """每次握手返回彼此可区分的结果：序号写进工具名与延迟，记录里留下的是谁一看便知。"""
    return {
        "serverInfo": {"name": f"probe-{idx}"},
        "protocolVersion": "2025-03-26",
        "tools": [{"name": f"tool-{idx}", "description": "d", "inputSchema": {"type": "object"}}],
        "latencyMs": 10 + idx,
    }


class _Handshake:
    """替身握手（替代 RemoteMcpClient）：统计握手次数与在途并发数，on_call 在「在途」期间执行。"""

    def __init__(self, on_call: Callable[[int], None]) -> None:
        self._on_call = on_call
        self._lock = threading.Lock()
        self.calls = 0
        self.active = 0
        self.max_active = 0
        self.entered = threading.Event()

    def discover_tools(self) -> dict[str, Any]:
        with self._lock:
            idx = self.calls
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            self.entered.set()
            self._on_call(idx)
            return _result(idx)
        finally:
            with self._lock:
                self.active -= 1


def _gateway(
    monkeypatch: pytest.MonkeyPatch, on_call: Callable[[int], None]
) -> tuple[CoreAiGatewayService, _Handshake]:
    gw = CoreAiGatewayService()
    gw.add_external_mcp({"id": SID, "name": "probe", "url": URL, "transport": "HTTP"}, **CALL)
    handshake = _Handshake(on_call)
    monkeypatch.setattr(gw, "_build_remote_mcp_client", lambda srv, **kwargs: handshake)
    return gw, handshake


def _tool_names(items: list[dict[str, Any]]) -> list[str]:
    return [str(t.get("name") or "") for t in items]


def test_concurrent_refresh_of_same_server_handshakes_once_and_shares_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原缺陷复现：握手进行中另一请求并发 refresh 同一 server，旧实现各自再握手一次、各写各的。"""
    second: dict[str, Any] = {}
    holder: dict[str, Any] = {}

    def on_call(idx: int) -> None:
        if idx != 0:
            return
        # 首个握手仍在途时，从另一线程对同一 server 发起并发 refresh（连点 / 两人同时刷新）。
        def run_second() -> None:
            second["result"] = holder["gw"].list_external_mcp_tools(SID, refresh=True, **CALL)

        thread = threading.Thread(target=run_second)
        thread.start()
        # 修复后后到者只能等在途结果：这段时间里不会有第二次握手。窗口只用于给对方线程
        # 一个运行机会（被测行为就是这个并发窗口本身），断言不依赖它的长短。
        thread.join(0.5)
        second["handshakes_in_flight"] = holder["sink"].calls
        second["thread"] = thread

    gw, sink = _gateway(monkeypatch, on_call)
    holder["gw"], holder["sink"] = gw, sink

    first = gw.test_external_mcp(SID, **CALL)
    second["thread"].join(10)
    assert not second["thread"].is_alive()
    assert second["handshakes_in_flight"] == 1
    assert sink.calls == 1
    assert first["ok"] is True
    assert _tool_names(first["tools"]) == ["tool-0"]
    # 后到者拿到的是在途握手的结果，而不是自己再测一次。
    assert _tool_names(second["result"]["tools"]) == ["tool-0"]
    assert second["result"]["status"] == "已连接"
    srv = gw._external_mcp[SID]
    assert _tool_names(srv["tools"]) == ["tool-0"]
    assert srv["toolsCount"] == 1 and srv["status"] == "已连接"


def test_concurrent_refreshes_never_overlap_or_write_the_record_interleaved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """多个 refresh 同时到达：任意时刻最多一个握手在途，记录不会是几次握手的拼接。"""
    # 旧实现下四个握手同时在途、都能在超时前到齐；修复后其余请求在等在途结果，栅栏等不齐即放行。
    barrier = threading.Barrier(4)

    def on_call(idx: int) -> None:
        try:
            barrier.wait(1.0)
        except threading.BrokenBarrierError:
            pass

    gw, sink = _gateway(monkeypatch, on_call)
    errors: list[BaseException] = []

    def run() -> None:
        try:
            gw.test_external_mcp(SID, **CALL)
        except BaseException as exc:  # noqa: BLE001 - 线程内的异常要带回主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not any(t.is_alive() for t in threads)
    assert errors == []
    assert sink.max_active == 1
    assert sink.calls == 1
    srv = gw._external_mcp[SID]
    assert _tool_names(srv["tools"]) == ["tool-0"]
    assert srv["toolsCount"] == 1 and srv["status"] == "已连接"
    assert srv["serverInfo"] == {"name": "probe-0"}


def test_post_oauth_probe_waits_out_inflight_probe_then_handshakes_on_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """授权后重测不采用授权前那次握手的结果：等它收尾，再基于刚落库的令牌自己握手。"""
    release = threading.Event()

    def on_call(idx: int) -> None:
        if idx == 0:
            # 授权前发起的 refresh 还在握手；授权后重测启动 0.2s 后它才收尾（模拟慢握手）。
            assert release.wait(5)

    gw, sink = _gateway(monkeypatch, on_call)
    refresh: dict[str, Any] = {}
    stale = threading.Thread(
        target=lambda: refresh.update(gw.test_external_mcp(SID, **CALL))
    )
    stale.start()
    assert sink.entered.wait(5)

    def release_later() -> None:
        time.sleep(0.2)  # 被测行为：在途握手晚于授权后重测的启动才结束
        release.set()

    threading.Thread(target=release_later, daemon=True).start()
    gw._refresh_mcp_status_after_oauth(gw._external_mcp[SID])
    stale.join(5)
    assert not stale.is_alive()

    assert refresh["ok"] is True
    # 授权后重测返回时，授权前的握手已经不在途（旧实现此刻它仍在跑，稍后会把旧结果写回）。
    assert sink.active == 0
    assert sink.calls == 2
    srv = gw._external_mcp[SID]
    assert _tool_names(srv["tools"]) == ["tool-1"]
    assert srv["serverInfo"] == {"name": "probe-1"}


def test_on_lead_failure_releases_the_flight_so_later_probes_never_hang(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-1205 原缺陷复现：on_lead 在 try/except 之外抛出，finish / set_result 都不执行，
    该 server 的 Future 永久留在在途表——之后再调 refresh / test 全部卡死在 flight.result()。"""
    gw, sink = _gateway(monkeypatch, lambda idx: None)
    srv = gw._external_mcp[SID]

    def boom() -> None:
        raise RuntimeError("取样失败")

    # 1) on_lead 抛出：异常照常上抛，不被吞成一次「成功 / 失败」的握手结果。
    with pytest.raises(RuntimeError, match="取样失败"):
        gw._probe_external_mcp_serialized(srv, on_lead=boom)
    assert sink.calls == 0
    # 登记已确定性收尾：在途表里不再有该 server。
    assert SID not in gw._mcp_probe_flights()._flights

    # 2) 之后再调两次都不挂起：旧实现第一次就永远等在已登记的 Future 上。
    outcomes: dict[str, Any] = {}
    errors: list[BaseException] = []

    def run() -> None:
        try:
            outcomes.setdefault("ok", []).append(gw.test_external_mcp(SID, **CALL)["ok"])
        except BaseException as exc:  # noqa: BLE001 - 线程内的异常要带回主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=run, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert outcomes["ok"] == [True, True]
    assert sink.calls == 2


def test_follower_of_a_leader_whose_on_lead_failed_gets_the_error_instead_of_hanging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """授权后重测（执行者）的 on_lead 抛出时，正等在途握手的后到者也必须被唤醒并拿到同一个异常。"""
    gw, sink = _gateway(monkeypatch, lambda idx: None)
    srv = gw._external_mcp[SID]
    leader_entered = threading.Event()
    follower_registered = threading.Event()

    class _RecordingFlights(external_mcp_module._McpProbeFlights):
        def start(self, server_id: str) -> tuple[Future[dict[str, Any]], bool]:
            flight, leader = super().start(server_id)
            if not leader:
                follower_registered.set()
            return flight, leader

    # 只换掉在途登记表（记录每次 start 是不是执行者），握手与串行化逻辑都还是真实的。
    flights = _RecordingFlights()
    monkeypatch.setattr(gw, "_mcp_probe_flights", lambda: flights)

    def on_lead() -> None:
        leader_entered.set()
        # 等后到者真的挂到在途 Future 上再抛：被测行为就是这个等待窗口本身。
        assert follower_registered.wait(5)
        raise RuntimeError("取样失败")

    errors: dict[str, BaseException] = {}

    def run(name: str, call: Callable[[], Any]) -> None:
        try:
            call()
        except BaseException as exc:  # noqa: BLE001 - 线程内的异常要带回主线程断言
            errors[name] = exc

    # 守护线程：回归（后到者永远等下去）时由 join 超时断言报出来，而不是拖住整个测试进程退出。
    leader = threading.Thread(
        target=run,
        args=("leader", lambda: gw._probe_external_mcp_serialized(srv, on_lead=on_lead)),
        daemon=True,
    )
    leader.start()
    assert leader_entered.wait(5)
    follower = threading.Thread(
        target=run,
        args=("follower", lambda: gw.test_external_mcp(SID, **CALL)),
        daemon=True,
    )
    follower.start()
    leader.join(10)
    follower.join(10)
    assert not leader.is_alive() and not follower.is_alive()
    assert isinstance(errors["leader"], RuntimeError)
    # 后到者采用在途握手的结果：执行者没握手成功，它拿到的就是同一个异常，而不是永远等下去。
    assert isinstance(errors.get("follower"), RuntimeError)
    assert sink.calls == 0
    # 在途表已清：之后的调用照常成为新的执行者。
    assert SID not in gw._mcp_probe_flights()._flights
    assert gw.test_external_mcp(SID, **CALL)["ok"] is True
    assert sink.calls == 1


def test_latency_samples_survive_concurrent_writers() -> None:
    """延迟样本窗口：多线程并发写入不丢样本，平均值与样本数取自同一份快照。"""
    gw = CoreAiGatewayService()
    gw.add_external_mcp({"id": SID, "name": "probe", "url": URL, "transport": "HTTP"}, **CALL)

    def run() -> None:
        for i in range(25):
            gw.record_external_mcp_call(SID, latency_ms=100 + i)

    threads = [threading.Thread(target=run) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not any(t.is_alive() for t in threads)
    summary = gw.list_external_mcp(user_id="u-admin")["summary"]
    # 8 × 25 = 200，恰好是窗口上限：一个样本都不丢。
    assert summary["latencySampleCount"] == 200
    assert summary["avgLatencyMs"] == 112
    assert gw._mcp_average_latency() == 112


def test_sync_primitives_never_enter_the_pickled_l1_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """握手与延迟记录都跑过之后，persistence 的快照采集（pickle 服务的 vars()）仍然成功。"""
    gw, _ = _gateway(monkeypatch, lambda idx: None)
    assert gw.test_external_mcp(SID, **CALL)["ok"] is True
    gw.record_external_mcp_call(SID, latency_ms=5)
    assert gw.list_external_mcp(user_id="u-admin")["summary"]["latencySampleCount"] == 2

    # _build_remote_mcp_client 是本测试注入的替身（带闭包与 Event），不属于被测的快照范围。
    snapshot = {
        k: v
        for k, v in vars(gw).items()
        if k not in _SNAPSHOT_EXCLUDED_ATTRS and k != "_build_remote_mcp_client"
    }
    # 锁只存在于模块级的弱引用登记表里，不在实例上：混进来这一步就会抛 TypeError。
    assert isinstance(pickle.loads(pickle.dumps(snapshot)), dict)


def test_sync_state_is_released_with_the_gateway_instance() -> None:
    """登记表弱引用网关实例：实例回收后它那份同步状态一并清掉，不随多实例累积。"""
    gw = CoreAiGatewayService()
    gw.add_external_mcp({"id": SID, "name": "probe", "url": URL, "transport": "HTTP"}, **CALL)
    gw.record_external_mcp_call(SID, latency_ms=1)
    state = external_mcp_module._mcp_sync_state(gw)
    assert state.latency_lock is external_mcp_module._mcp_sync_state(gw).latency_lock
    assert state in list(external_mcp_module._MCP_SYNC_STATES.values())

    alive = weakref.ref(gw)
    del gw
    gc.collect()
    assert alive() is None
    # 同进程里其他网关实例（别的测试留下的）不受影响，只清掉这一份。
    assert state not in list(external_mcp_module._MCP_SYNC_STATES.values())
