"""WHTEST-1172 / WHTEST-1185 回归：对话调用执行节点失败后默认重试 3 次。

修复后：可自动重试的只有「不会把节点上的副作用打两遍」的失败——未发出的
node_offline（网关 get_node 阶段失败，envelope 未发送）任何方法都重试；断连
（node_disconnected）语义是「请求已下发后在途失败」，命令可能已在节点执行完毕（WHTEST-1185），
只对幂等的 fs.* 方法重试，exec.run 一律不自动重跑、立即报错并引导模型先复查节点实际状态
再决定是否重跑。超时 / 节点侧错误 / 权限错误不重试（超时的命令可能仍在节点上运行；其余是
确定性失败）。

WHTEST-1186：重试只为「还回得来」的节点服务——节点记录被吊销 / 删除后凭证随之失效、不可能
重连，node_offline / node_disconnected 都不再退避重试，只下发一次就以同一错误立即失败；
只是掉线（记录仍在）的节点照常重试。
"""

from __future__ import annotations

from typing import Any

import pytest
from wharttest_ai import node_backend
from wharttest_ai.node_backend import NodeTunnelBackend
from wharttest_contracts import ServiceError


class _FlakyGateway:
    """按脚本逐次抛错 / 返回的桩网关，记录每次 call_node 的方法与次数。

    故意不带 find_node_async：代表旧网关 / 其它桩，退避行为必须保持原样（兼容路径）。
    """

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.calls: list[str] = []
        self.ensure_calls = 0

    def ensure_node_callable(self, node_id: str, *, tenant_id: str | None = None, user_id: str | None = None) -> None:
        self.ensure_calls += 1

    async def call_node(
        self,
        node_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        _ = node_id, params
        self.calls.append(method)
        step = self.script.pop(0) if self.script else None
        if isinstance(step, ServiceError):
            raise step
        if step is not None:
            return step
        return {"cwd": "/srv/app"}


class _LookupGateway(_FlakyGateway):
    """带节点记录查询（find_node_async）的桩：`record` 为 None 表示节点已被吊销 / 删除。

    `lookup_error` 非空时查询自身抛错；`lookups` 记录被探测的次数。用例用子类覆盖类属性。
    """

    record: Any = {"nodeId": "node-retry", "status": "offline"}
    lookup_error: Exception | None = None

    def __init__(self, script: list[Any]) -> None:
        super().__init__(script)
        self.lookups = 0

    async def find_node_async(self, node_id: str, *, tenant_id: str | None = None) -> Any:
        _ = node_id, tenant_id
        self.lookups += 1
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.record


def _backend(gw: _FlakyGateway) -> NodeTunnelBackend:
    return NodeTunnelBackend(
        node_gateway=gw,
        node_id="node-retry",
        tenant_id="t-1",
        os_name="posix",
        user_id="u-1",
    )


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """退避只在生产路径生效；单测把延迟清零，避免 1+2+4 秒的真实等待。"""
    monkeypatch.setattr(node_backend, "NODE_RPC_RETRY_DELAYS", ())


@pytest.fixture
def recorded_delays(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """换回生产退避表，但把等待换成记录（不真睡）：既能断言真实退避节奏，用例又保持瞬时。"""
    delays: list[float] = []

    async def _record(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(node_backend.asyncio, "sleep", _record)
    monkeypatch.setattr(node_backend, "NODE_RPC_RETRY_DELAYS", (1.0, 2.0, 4.0))
    return delays


async def test_transient_offline_retried_then_succeeds() -> None:
    """节点短暂掉线（前两次 node_offline）→ 自动重试后成功，任务不再中断。"""
    gw = _FlakyGateway([
        ServiceError("node_offline", "节点不在线", http_status=503),
        ServiceError("node_offline", "节点不在线", http_status=503),
        {"cwd": "/srv/app"},
    ])
    assert await _backend(gw).getcwd() == "/srv/app"
    assert len(gw.calls) == 3  # 首次 + 2 次重试


async def test_disconnected_retried_for_idempotent_fs_methods() -> None:
    """断连（node_disconnected）只对幂等 fs.* 方法安全重试：读 / 覆盖写重放不改变节点状态。"""
    gw = _FlakyGateway([
        ServiceError("node_disconnected", "Node disconnected", http_status=503),
        {"cwd": "/srv/app"},
    ])
    assert await _backend(gw).getcwd() == "/srv/app"
    assert len(gw.calls) == 2

    gw_write = _FlakyGateway([
        ServiceError("node_disconnected", "Node disconnected", http_status=503),
        {"path": "/srv/app/f.txt"},
    ])
    await _backend(gw_write).write_file("/srv/app/f.txt", b"payload")
    assert len(gw_write.calls) == 2


async def test_exec_run_not_retried_after_disconnect_asks_for_recheck() -> None:
    """WHTEST-1185：exec.run 断连绝不自动重试——命令可能已在节点执行完毕，重跑会重复副作用。

    报错保留 node_disconnected 契约码，并把「先复查节点实际状态、确认效果后再决定是否
    重跑」写进错误信息引导模型，而不是盲目原样重发。
    """
    gw = _FlakyGateway([
        ServiceError("node_disconnected", "Node disconnected", http_status=503),
        {"exitCode": 0, "stdoutB64": "", "stderrB64": ""},
    ])
    with pytest.raises(ServiceError) as exc_info:
        await _backend(gw).exec_shell(["git", "push"])
    assert exc_info.value.code == "node_disconnected"
    assert exc_info.value.http_status == 503
    assert "复查" in (exc_info.value.message or "")
    assert len(gw.calls) == 1  # 已下发的命令绝不重发


async def test_default_retry_budget_is_three_attempts() -> None:
    """默认重试 3 次（首次 + 3 次重试 = 4 次调用），耗尽后抛最后一次 node_offline。"""
    assert node_backend.NODE_RPC_MAX_RETRIES == 3
    offline = ServiceError("node_offline", "节点不在线", http_status=503)
    gw = _FlakyGateway([offline] * 10)
    with pytest.raises(ServiceError) as exc_info:
        await _backend(gw).getcwd()
    assert exc_info.value.code == "node_offline"
    assert len(gw.calls) == 1 + node_backend.NODE_RPC_MAX_RETRIES


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("node_rpc_timeout", 504),
        ("node_rpc_error", 502),
        ("node_exec_error", 502),
        ("node_policy_denied", 403),
        ("node_not_found", 404),
    ],
)
async def test_non_transient_errors_fail_fast_without_retry(code: str, status: int) -> None:
    """超时 / 节点侧错误 / 权限错误不重试：一次失败立即抛出，绝不重复执行命令。"""
    gw = _FlakyGateway([ServiceError(code, f"err:{code}", http_status=status)] * 10)
    with pytest.raises(ServiceError) as exc_info:
        await _backend(gw).getcwd()
    assert exc_info.value.code == code
    assert len(gw.calls) == 1


async def test_visibility_recheck_runs_once_per_rpc_not_per_retry() -> None:
    """使用点可见性复核保持在重试循环外：每次 RPC 语义上复核一次，不随重试放大。"""
    gw = _FlakyGateway([
        ServiceError("node_offline", "节点不在线", http_status=503),
        {"cwd": "/srv/app"},
    ])
    assert await _backend(gw).getcwd() == "/srv/app"
    assert gw.ensure_calls == 1


async def test_backoff_delays_applied_between_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    """重试之间按退避表等待（1s / 2s / 4s），最后一次重试前也等待。"""
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(node_backend.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(node_backend, "NODE_RPC_RETRY_DELAYS", (1.0, 2.0, 4.0))
    gw = _FlakyGateway([ServiceError("node_offline", "节点不在线", http_status=503)] * 10)
    with pytest.raises(ServiceError):
        await _backend(gw).getcwd()
    assert sleeps == [1.0, 2.0, 4.0]


# ---------- WHTEST-1186：吊销后的离线不重试 ----------


def _offline() -> ServiceError:
    """一次「节点不在线」失败（网关 get_node 阶段失败，envelope 未发出）；每个用例各建新实例。"""
    return ServiceError("node_offline", "节点不在线", http_status=503)


async def test_revoked_node_fails_fast_without_backoff(recorded_delays: list[float]) -> None:
    """吊销会删掉节点记录、凭证随之失效，节点不可能重连：node_offline 不再退避重试，
    只下发一次就以同一错误立即失败。"""

    class Revoked(_LookupGateway):
        record = None

    gw = Revoked([_offline()] * 10)
    with pytest.raises(ServiceError) as exc_info:
        await _backend(gw).read_file("/srv/app/f.txt")
    assert exc_info.value.code == "node_offline" and exc_info.value.http_status == 503
    assert len(gw.calls) == 1
    assert gw.lookups == 1
    assert recorded_delays == []


async def test_revoked_mid_request_skips_the_idempotent_replay(recorded_delays: list[float]) -> None:
    """请求在途时被吊销：在途调用以 node_disconnected 失败，幂等方法也不再重放（记录已删，
    重放只会再撞一次 node_offline），保留网关给的错误码立即失败。"""

    class Revoked(_LookupGateway):
        record = None

    revoked = ServiceError("node_disconnected", "Node revoked by administrator", http_status=503)
    gw = Revoked([revoked] * 10)
    with pytest.raises(ServiceError) as exc_info:
        await _backend(gw).read_file("/srv/app/f.txt")
    assert exc_info.value.code == "node_disconnected"
    assert len(gw.calls) == 1
    assert recorded_delays == []


async def test_disconnected_but_registered_node_is_still_retried(recorded_delays: list[float]) -> None:
    """对照：只是掉线（记录仍在、节点可能重连）的节点照常按 1/2/4 秒退避重试，耗尽后才报 node_offline。"""

    gw = _LookupGateway([_offline()] * 10)
    with pytest.raises(ServiceError) as exc_info:
        await _backend(gw).getcwd()
    assert exc_info.value.code == "node_offline"
    assert len(gw.calls) == 1 + node_backend.NODE_RPC_MAX_RETRIES
    assert recorded_delays == [1.0, 2.0, 4.0]


async def test_reconnected_node_is_reached_by_the_retry(recorded_delays: list[float]) -> None:
    """掉线的节点在退避期间重连：记录仍在，重试照常生效。"""
    gw = _LookupGateway([_offline(), {"cwd": "/srv/app"}])
    assert await _backend(gw).getcwd() == "/srv/app"
    assert recorded_delays == [1.0]


async def test_lookup_failure_keeps_the_retry_behaviour(
    recorded_delays: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    """探测自身出错不得改变错误契约：按「记录仍在」退回原有重试；日志只留异常类型。"""

    class Broken(_LookupGateway):
        lookup_error = RuntimeError("pg down: password=hunter2")

    gw = Broken([_offline()] * 10)
    with pytest.raises(ServiceError) as exc_info:
        await _backend(gw).getcwd()
    assert exc_info.value.code == "node_offline"
    assert len(gw.calls) == 1 + node_backend.NODE_RPC_MAX_RETRIES
    assert recorded_delays == [1.0, 2.0, 4.0]
    assert "hunter2" not in caplog.text and "pg down" not in caplog.text
    assert "RuntimeError" in caplog.text
