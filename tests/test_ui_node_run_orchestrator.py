"""节点 UI 执行编排循环（t-1014 切片A ui_node_run）的状态机单测。

fake node gateway + fake worker invoke（按切片B契约）：健康预检 fail-fast、正常两用例、
取消 / 失败即停（worker 经 node-next done:true 决定）、每步重查 node.exec 与节点可见性、
单例超时映射、worker 载荷形状破坏 fail-closed、截图分块导入（≤600KB base64/块）、
通道中断收尾、身份上下文整轮重绑。不发真实 WS RPC，也不 spawn worker。
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any

import pytest
from wharttest_contracts import ServiceError
from wharttest_server.runtime import plugin_host_nodes, ui_steps_node_runner
from wharttest_server.runtime.ui_node_run import (
    IMPORT_CHUNK_B64_LIMIT,
    _chunk_base64,
    execute_ui_node_run,
    t1_worker_invoker,
)
from wharttest_services.identity import RequestIdentityContext, current_request_context

TENANT = "t-1"
PROJECT = "p-ui"
USER = "u-1"
NODE_ID = "node-1"
NODE = {
    "tenantId": TENANT,
    "nodeId": NODE_ID,
    "name": "CI 测试机",
    "status": "online",
    "osName": "posix",
    "arch": "amd64",
    "scope": "public",
    "ownerUserId": "",
}
CWD = "/home/u/work"
IDENTITY = RequestIdentityContext(
    user_id=USER,
    tenant_id=TENANT,
    role="member",
    display_name="测试员",
    email="u-1@example.com",
)


def _manifest() -> SimpleNamespace:
    return SimpleNamespace(
        capabilities=["node:exec"],
        client=SimpleNamespace(scope="project"),
    )


def _case(case_id: str = "c1", **overrides: Any) -> dict[str, Any]:
    case = {
        "caseId": case_id,
        "code": f"TC-{case_id}",
        "name": "登录",
        "goal": f"目标-{case_id}",
        "headed": False,
        "timeoutMs": 600_000,
        "url": "https://demo.example.com/login",
    }
    case.update(overrides)
    return case


class _FakeGateway:
    """节点网关桩：exec.run 按脚本回放（第一发=health，其后=probe/用例），fs 方法可编程。"""

    def __init__(
        self,
        *,
        exec_results: list[dict[str, Any]] | None = None,
        exec_error: ServiceError | None = None,
        env_probe: dict[str, Any] | None = None,
    ) -> None:
        self.exec_results = list(exec_results or [])
        self.exec_error = exec_error
        self.env_probe = env_probe
        self.files: dict[str, str] = {}
        self.lists: dict[str, list[dict[str, Any]]] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.context_at_calls: list[Any] = []
        self.find_calls = 0

    async def find_node_async(self, node_id: str, *, tenant_id: str | None = None) -> dict[str, Any] | None:
        self.find_calls += 1
        self.context_at_calls.append(current_request_context())
        if node_id == NODE_ID and tenant_id == TENANT:
            return dict(NODE)
        return None

    async def call_node(
        self,
        node_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        tenant_id: str | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        assert params is not None
        self.calls.append((node_id, method, dict(params)))
        self.context_at_calls.append(current_request_context())
        if method == "fs.getcwd":
            return {"cwd": CWD}
        if method == "env.probe":
            if self.env_probe is None:
                return {"components": []}
            return dict(self.env_probe)
        if method == "exec.run":
            if self.exec_error is not None:
                raise self.exec_error
            if self.exec_results:
                return dict(self.exec_results.pop(0))
            return {"exitCode": 0, "timedOut": False, "stdoutB64": "", "stderrB64": ""}
        if method == "fs.write":
            return {"ok": True, "path": params["path"]}
        if method == "fs.read":
            content = self.files.get(params["path"])
            if content is None:
                raise ServiceError("node_rpc_error", "文件不存在", http_status=502)
            return {"contentB64": content}
        if method == "fs.list":
            return {"entries": self.lists.get(params["path"], [])}
        if method == "fs.delete":
            return {"ok": True}
        raise AssertionError(f"unexpected method {method}")


class _FakeRuntime:
    """rt 桩：node.exec 权限可随时收走（验证每步重查），身份快照随网关调用记录。"""

    def __init__(self, gateway: _FakeGateway, *, revoke_after_allowed_calls: int | None = None) -> None:
        self.permissions = {"node.exec"}
        self.node_gateway = gateway
        self.manifest = _manifest()
        self.allowed_calls = 0
        # 达到次数后 node.exec 视为被收走：验证运行中权限撤销的 fail-closed。
        self.revoke_after_allowed_calls = revoke_after_allowed_calls

    def allowed(self, permission: str | None) -> bool:
        self.allowed_calls += 1
        if self.revoke_after_allowed_calls is not None and self.allowed_calls > self.revoke_after_allowed_calls:
            return False
        return permission in self.permissions


class _FakeWorker:
    """按契约 fake 的 worker 侧：node-next 脚本派发、import-chunk 重组、result/finalize 记录。"""

    def __init__(self, next_responses: list[dict[str, Any]]) -> None:
        self.next_responses = list(next_responses)
        self.invocations: list[tuple[str, dict[str, Any]]] = []
        self.result_payloads: list[dict[str, Any]] = []
        self.finalize_payloads: list[dict[str, Any]] = []
        self.chunk_payloads: list[dict[str, Any]] = []
        self.import_counter = 0
        self.fail_import_for: set[str] = set()
        self.hosts: list[dict[str, Any]] = []

    async def handle(self, action: str, payload: dict[str, Any], *, tenant: str = "t-1") -> dict[str, Any]:
        self.invocations.append((action, dict(payload)))
        host = payload.get("_host")
        assert isinstance(host, dict)
        self.hosts.append(dict(host))
        if action == "runs/node-next":
            assert tenant == TENANT
            response = self.next_responses.pop(0)
            return dict(response) if isinstance(response, dict) else response
        if action == "runs/node-result":
            self.result_payloads.append(dict(payload))
            return {"ok": True}
        if action == "runs/node-finalize":
            self.finalize_payloads.append(dict(payload))
            return {"ok": True}
        if action == "artifacts/import-chunk":
            self.chunk_payloads.append(dict(payload))
            if payload.get("name") in self.fail_import_for and payload.get("seq") == payload.get("total"):
                raise ServiceError("import_failed", "组装失败", http_status=502)
            self.import_counter += 1
            if payload.get("seq") == payload.get("total"):
                return {"artifactId": f"art-{self.import_counter}"}
            return {"ok": True}
        raise AssertionError(f"unexpected action {action}")


class _FakeT1Client:
    """最小 T1 client 桩：invoke 直通 fake worker（信封 tenant 原样传递）。"""

    def __init__(self, worker: _FakeWorker) -> None:
        self.worker = worker

    async def invoke(self, action: str, payload: dict[str, Any], *, tenant: str = "t-1", timeout: float = 5.0) -> dict[str, Any]:
        return await self.worker.handle(action, payload, tenant=tenant)


@pytest.fixture(autouse=True)
def _reset_state():
    """探测缓存 / 后台任务表 / 顶层身份上下文按用例复位。"""
    plugin_host_nodes._RUN_PROBE_CACHE.clear()
    plugin_host_nodes._RUN_ORCHESTRATION_TASKS.clear()
    ui_steps_node_runner._PLAYWRIGHT_PROBE_CACHE.clear()
    yield
    plugin_host_nodes._RUN_PROBE_CACHE.clear()
    plugin_host_nodes._RUN_ORCHESTRATION_TASKS.clear()
    ui_steps_node_runner._PLAYWRIGHT_PROBE_CACHE.clear()


def _result_for(worker: _FakeWorker, case_id: str) -> dict[str, Any]:
    return next(
        p for p in worker.result_payloads if p.get("caseId") == case_id
    )


async def _execute(
    rt: _FakeRuntime,
    worker: _FakeWorker,
    *,
    run_id: str = "r-1",
    identity_ctx: Any = IDENTITY,
    allow_hosts: tuple[str, ...] = ("demo.example.com",),
) -> dict[str, Any]:
    return await execute_ui_node_run(
        rt,
        manifest=rt.manifest,
        run_id=run_id,
        node_id=NODE_ID,
        tenant_id=TENANT,
        user_id=USER,
        project_id=PROJECT,
        invoke=t1_worker_invoker(
            _FakeT1Client(worker),
            tenant_id=TENANT,
            project_id=PROJECT,
            user_id=USER,
            user_display_name="测试员",
        ),
        identity_ctx=identity_ctx,
        allow_hosts=allow_hosts,
    )


def _help_exec() -> dict[str, Any]:
    help_text = "\n".join(
        ["usage: whart-ui", "--goal-file <f>", "--screenshot-dir <d>", "--max-goal-chars <n>", "--allow-host <h>"]
    )
    return {"exitCode": 0, "timedOut": False, "stdoutB64": base64.b64encode(help_text.encode()).decode(), "stderrB64": ""}


def _steps_help_exec() -> dict[str, Any]:
    """--help 探测回执：在 _help_exec 基础上追加 --steps-file（steps 契约能力位）。"""
    base = _help_exec()
    text = base64.b64decode(base["stdoutB64"]).decode() + "\n--steps-file <f>"
    return {**base, "stdoutB64": base64.b64encode(text.encode()).decode()}


def _success_exec() -> dict[str, Any]:
    return {"exitCode": 0, "timedOut": False, "stdoutB64": base64.b64encode(b"done").decode(), "stderrB64": ""}


# ---------- 正常轮：健康预检 → 逐用例 → finalize ----------


async def test_normal_round_two_cases_finish() -> None:
    worker = _FakeWorker([
        {"done": False, "case": _case("c1")},
        {"done": False, "case": _case("c2", timeoutMs=45_000)},
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway(exec_results=[_success_exec(), _help_exec(), _success_exec(), _success_exec()])
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker)
    assert summary["status"] == "finished" and summary["cases"] == 2 and summary["error"] == ""
    assert summary["finalized"] is True
    # worker 载荷严格按契约字段（不含 goal 明文；_host 携带 runs/start 上下文）。
    # 切片E：caseStatus=桥侧 case 级判定，screenshots=截图引用（artifactId+srcName 映射）。
    for payload in worker.result_payloads:
        assert set(payload) == {
            "runId",
            "caseId",
            "exitCode",
            "timedOut",
            "message",
            "outRecord",
            "durationMs",
            "screenshotArtifactIds",
            "caseStatus",
            "screenshots",
            "_host",
        }
        assert payload["caseStatus"] == "passed"
        assert payload["screenshots"] == []
        goal_text = payload["caseId"].replace("c", "目标-")
        assert goal_text not in payload["message"]
        assert payload["exitCode"] == 0 and payload["timedOut"] is False
    finalize = worker.finalize_payloads[0]
    assert "error" not in finalize
    # 健康预检 = 一次 whart-ui health；能力探测 = 一次 --help；两用例各一次 exec.run。
    exec_commands = [params["command"] for _n, method, params in gateway.calls if method == "exec.run"]
    assert exec_commands[0] == ["whart-ui", "health"]
    assert exec_commands[1][:2] == ["whart-ui", "--help"]
    assert exec_commands[2][:2] == ["whart-ui", "run"]
    assert exec_commands[3][:2] == ["whart-ui", "run"]
    # 第二条用例的 timeoutMs 覆盖默认值。
    run_params = [params for _n, method, params in gateway.calls if method == "exec.run"][2:]
    assert run_params[0]["timeoutMs"] == 600_000 and run_params[1]["timeoutMs"] == 45_000


async def test_worker_channel_carries_runs_start_context() -> None:
    worker = _FakeWorker([
        {"done": False, "case": _case("c1")},
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway(exec_results=[_success_exec(), _success_exec()])
    rt = _FakeRuntime(gateway)
    await _execute(rt, worker)
    for host in worker.hosts:
        assert host.get("tenantId") == TENANT and host.get("projectId") == PROJECT
        assert host.get("userId") == USER and host.get("userDisplayName") == "测试员"


# ---------- 取消 / 失败即停：由 worker 状态机经 done:true 决定 ----------


async def test_cancelled_round_reports_worker_status() -> None:
    worker = _FakeWorker([
        {"done": False, "case": _case("c1")},
        {"done": True, "status": "cancelled"},
    ])
    gateway = _FakeGateway(exec_results=[_success_exec()])
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker)
    assert summary["status"] == "cancelled" and summary["cases"] == 1
    assert len(worker.finalize_payloads) == 1 and "error" not in worker.finalize_payloads[0]


async def test_halted_after_failed_case_still_reports_result() -> None:
    worker = _FakeWorker([
        {"done": False, "case": _case("c1")},
        {"done": True, "status": "halted"},
    ])
    failed = {"exitCode": 2, "timedOut": False, "stdoutB64": "", "stderrB64": base64.b64encode(b"boom").decode()}
    gateway = _FakeGateway(exec_results=[_success_exec(), _help_exec(), failed])
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker)
    assert summary["status"] == "halted" and summary["cases"] == 1
    payload = _result_for(worker, "c1")
    assert payload["exitCode"] == 2 and payload["timedOut"] is False
    assert payload["message"].startswith("节点 whart-ui 执行失败（exit 2）。")


# ---------- 健康预检 fail-fast：整轮失败落可读原因 ----------


async def test_health_precheck_failure_fail_fasts_whole_round() -> None:
    """t-1030：health 探针延迟到首个 goal 用例前——探针失败仍整轮 fail-fast、不执行用例。"""
    worker = _FakeWorker([
        {"done": False, "case": _case("c1")},  # kind 缺省按 goal 口径
        {"done": True, "status": "finished"},
    ])
    hint = "whart-ui 模型端点不可用"
    gateway = _FakeGateway(exec_results=[{"exitCode": 1, "timedOut": False, "stdoutB64": "", "stderrB64": base64.b64encode(hint.encode()).decode()}])
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker)
    assert summary["status"] == "failed" and "模型端点不可用" in summary["error"]
    # 探针失败即收尾：worker 只收到 node-next + finalize(error)，无任何用例结果。
    actions = [action for action, _p in worker.invocations]
    assert actions == ["runs/node-next", "runs/node-finalize"]
    assert worker.result_payloads == []
    assert "模型端点不可用" in worker.finalize_payloads[0].get("error", "")


async def test_node_offline_at_precheck_fail_fasts() -> None:
    worker = _FakeWorker([
        {"done": False, "case": _case("c1")},  # goal 轮次：health 探针在首个用例前执行
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway(exec_error=ServiceError("node_offline", "目标宿主机节点 'node-1' 当前不在线。", http_status=503))
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker)
    assert summary["status"] == "failed" and "不在线" in summary["error"]
    assert worker.finalize_payloads[0].get("error", "").startswith("目标宿主机节点")


# ---------- 预检按 plan 分派（t-1030）：纯 steps 轮次不做模型健康预检 ----------


def _steps_case(case_id: str = "c1", **overrides: Any) -> dict[str, Any]:
    return _case(case_id, kind="steps", stepsSpec={"steps": [{"no": 1, "action": "goto", "value": "/login"}]}, **overrides)


async def test_pure_steps_round_skips_model_health_probe() -> None:
    """确定性 steps 轮次不依赖模型端点：整轮不执行 whart-ui health，CLI 可用性由 --help 探测兜底。"""
    worker = _FakeWorker([
        {"done": False, "case": _steps_case("c1")},
        {"done": False, "case": _steps_case("c2", timeoutMs=45_000)},
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway(exec_results=[_steps_help_exec(), _success_exec(), _success_exec()])
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker)
    assert summary["status"] == "finished" and summary["cases"] == 2 and summary["finalized"] is True
    exec_commands = [params["command"] for _n, method, params in gateway.calls if method == "exec.run"]
    # 整轮没有任何 whart-ui health argv；首个用例前的 --help 探测是唯一的 CLI 可用性依据。
    assert all(cmd[:2] != ["whart-ui", "health"] for cmd in exec_commands)
    assert exec_commands[0][:2] == ["whart-ui", "--help"]
    assert exec_commands[1][:2] == ["whart-ui", "steps"]  # steps 契约走 steps 子命令
    assert exec_commands[2][:2] == ["whart-ui", "steps"]


async def test_pure_steps_round_uses_managed_playwright_without_whart_ui() -> None:
    """具备 Node.js 的节点跑纯 steps 轮次：零 whart-ui 调用（不跑 health 也不跑 --help），env.probe 缓存复用。"""
    worker = _FakeWorker([
        {"done": False, "case": _steps_case("c1")},
        {"done": False, "case": _steps_case("c2", timeoutMs=45_000)},
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway(
        env_probe={"components": [{"name": "nodejs", "status": "ok", "path": "/usr/bin/node"}]},
        exec_results=[_success_exec(), _success_exec()],
    )
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker)
    assert summary["status"] == "finished" and summary["cases"] == 2 and summary["finalized"] is True
    exec_commands = [params["command"] for _n, method, params in gateway.calls if method == "exec.run"]
    assert all(cmd[0] == "/usr/bin/node" and cmd[1].endswith("/runner.mjs") for cmd in exec_commands)
    assert len(exec_commands) == 2
    probe_calls = [m for _n, m, _p in gateway.calls if m == "env.probe"]
    assert len(probe_calls) == 1  # 节点 env.probe 成功后按 (tenant, node) 缓存，不重复探测


async def test_goal_round_still_probes_health_and_fail_fasts_on_failure() -> None:
    """含 goal 用例的轮次保留模型健康预检：延迟到首个 goal 用例前，失败整轮 fail-fast。"""
    worker = _FakeWorker([
        {"done": False, "case": _steps_case("c1")},
        {"done": False, "case": _case("c2")},  # kind 缺省按 goal 口径
        {"done": True, "status": "finished"},
    ])
    hint = "whart-ui 模型端点不可用（fetch failed）"
    gateway = _FakeGateway(
        exec_results=[
            _steps_help_exec(),
            _success_exec(),
            {"exitCode": 1, "timedOut": False, "stdoutB64": "", "stderrB64": base64.b64encode(hint.encode()).decode()},
        ]
    )
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker)
    assert summary["status"] == "failed" and "模型端点不可用" in summary["error"]
    assert summary["finalized"] is True
    # steps 用例先跑（health 延迟到首个 goal 用例前），探针失败即 fail-fast：不再有 whart-ui run。
    exec_commands = [params["command"] for _n, method, params in gateway.calls if method == "exec.run"]
    assert exec_commands[0][:2] == ["whart-ui", "--help"]
    assert exec_commands[1][:2] == ["whart-ui", "steps"]  # steps 契约走 steps 子命令
    assert exec_commands[2][:2] == ["whart-ui", "health"]
    # 探针失败即 fail-fast：后续不再有任何用例执行（steps / run 皆无）。
    assert all(cmd[:2] != ["whart-ui", "steps"] for cmd in exec_commands[3:])
    assert all(cmd[:2] != ["whart-ui", "run"] for cmd in exec_commands[3:])
    assert len(worker.result_payloads) == 1 and worker.result_payloads[0]["caseId"] == "c1"
    assert "模型端点不可用" in worker.finalize_payloads[0].get("error", "")


# ---------- 每步重查 node.exec 与节点可见性 ----------


async def test_rbac_revoked_mid_run_fails_remaining_cases() -> None:
    worker = _FakeWorker([
        {"done": False, "case": _case("c1")},
        {"done": False, "case": _case("c2")},
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway(exec_results=[_success_exec(), _help_exec(), _success_exec()])
    # allowed() 调用序：预检(1) → 用例1(2) → 用例2(3)：第 3 次起 node.exec 视为被收走。
    rt = _FakeRuntime(gateway, revoke_after_allowed_calls=2)
    summary = await _execute(rt, worker)
    assert summary["status"] == "finished" and summary["cases"] == 2
    payload_c2 = _result_for(worker, "c2")
    assert payload_c2["exitCode"] == -1 and payload_c2["timedOut"] is False
    assert "Missing permission: node.exec" in payload_c2["message"]
    # 第二例被拒后不再触碰节点：exec.run 只有 health/probe/用例1 三发。
    exec_count = sum(1 for _n, method, _p in gateway.calls if method == "exec.run")
    assert exec_count == 3


async def test_visibility_recheck_uses_run_user_every_case() -> None:
    worker = _FakeWorker([
        {"done": False, "case": _case("c1")},
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway(exec_results=[_success_exec(), _success_exec()])
    rt = _FakeRuntime(gateway)
    await _execute(rt, worker)
    # find_node_async（可见性）在预检与每条用例各查一次（每步重查）。
    assert gateway.find_calls >= 2


# ---------- 单例超时 / worker 形状破坏 / 通道中断 ----------


async def test_case_timeout_maps_to_failed_result_with_readable_message() -> None:
    worker = _FakeWorker([
        {"done": False, "case": _case("c1", timeoutMs=30_000)},
        {"done": True, "status": "finished"},
    ])
    timed_out = {"exitCode": -1, "timedOut": True, "stdoutB64": "", "stderrB64": ""}
    gateway = _FakeGateway(exec_results=[_success_exec(), _help_exec(), timed_out])
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker)
    assert summary["status"] == "finished" and summary["cases"] == 1
    payload = _result_for(worker, "c1")
    assert payload["timedOut"] is True and payload["exitCode"] == -1
    assert "执行超时（单用例上限 30 秒）" in payload["message"]
    run_calls = [
        params
        for _n, method, params in gateway.calls
        if method == "exec.run" and params["command"][:2] == ["whart-ui", "run"]
    ]
    assert run_calls[0]["timeoutMs"] == 30_000


async def test_malformed_worker_payload_fails_closed() -> None:
    worker = _FakeWorker(["not-a-dict"])
    gateway = _FakeGateway(exec_results=[_success_exec()])
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker)
    assert summary["status"] == "failed" and "不是对象" in summary["error"]
    assert "不是对象" in worker.finalize_payloads[0].get("error", "")

    worker2 = _FakeWorker([{
        "done": False,
        "case": {"caseId": "", "goal": "g", "headed": False, "timeoutMs": 600_000, "url": "https://demo.example.com"},
    }])
    rt2 = _FakeRuntime(_FakeGateway(exec_results=[_success_exec()]))
    summary2 = await _execute(rt2, worker2)
    assert summary2["status"] == "failed" and "缺少 caseId" in summary2["error"]

    worker3 = _FakeWorker([
        {"done": False, "case": _case("c1")},
        {"done": True, "status": "surprise"},
    ])
    rt3 = _FakeRuntime(_FakeGateway(exec_results=[_success_exec(), _success_exec()]))
    summary3 = await _execute(rt3, worker3)
    assert summary3["status"] == "failed" and "未知" in summary3["error"]


async def test_worker_channel_break_maps_to_readable_finalize() -> None:
    worker = _FakeWorker([
        {"done": False, "case": _case("c1")},
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway(exec_results=[_success_exec(), _help_exec()])
    rt = _FakeRuntime(gateway)
    async def broken_invoke(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "runs/node-result":
            raise ServiceError("t1_worker_down", "worker 通道已断开", http_status=502)
        return await t1_worker_invoker(
            _FakeT1Client(worker),
            tenant_id=TENANT,
            project_id=PROJECT,
            user_id=USER,
        )(action, payload)
    summary = await execute_ui_node_run(
        rt,
        manifest=rt.manifest,
        run_id="r-1",
        node_id=NODE_ID,
        tenant_id=TENANT,
        user_id=USER,
        project_id=PROJECT,
        invoke=broken_invoke,
        identity_ctx=IDENTITY,
    )
    assert summary["status"] == "failed" and summary["finalized"] is True
    assert "error" in worker.finalize_payloads[0]


# ---------- 截图分块导入 ----------


async def test_screenshot_chunked_import_uses_600kb_chunks() -> None:
    big_png = base64.b64encode(b"x" * 900_000).decode("ascii")  # 1.2M base64 字符 → 2 块
    small_png = base64.b64encode(b"y").decode("ascii")
    worker = _FakeWorker([
        {"done": False, "case": _case("c1")},
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway(
        exec_results=[_success_exec(), _help_exec(), _success_exec()],
    )
    # 截图经 fs.list/fs.read：给网关补可编程响应（这里直接 monkeypatch call_node 的 fs 分支）。
    original_call_node = gateway.call_node
    async def call_node_with_files(node_id: str, method: str, params: dict[str, Any] | None = None, *, tenant_id: str | None = None, timeout: float = 120.0) -> dict[str, Any]:
        if method == "fs.list":
            return {"entries": [{"name": "big.png", "isDir": False}, {"name": "small.jpg", "isDir": False}]}
        if method == "fs.read":
            if params["path"].endswith("big.png"):
                return {"contentB64": big_png}
            return {"contentB64": small_png}
        return await original_call_node(node_id, method, params, tenant_id=tenant_id, timeout=timeout)
    gateway.call_node = call_node_with_files  # type: ignore[method-assign]
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker)
    assert summary["status"] == "finished"
    payload = _result_for(worker, "c1")
    assert payload["screenshotArtifactIds"] == ["art-2", "art-3"]
    # 每块 ≤600KB base64；seq 从 1 起、total 为总块数；末块返回 artifactId。
    big_chunks = [p for p in worker.chunk_payloads if p.get("name") == "whart-ui-01-big.png"]
    assert len(big_chunks) == 2 and all(len(p["contentB64"]) <= IMPORT_CHUNK_B64_LIMIT for p in big_chunks)
    assert [p["seq"] for p in big_chunks] == [1, 2] and big_chunks[0]["total"] == 2
    small_chunks = [p for p in worker.chunk_payloads if p.get("name") == "whart-ui-02-small.jpg"]
    assert len(small_chunks) == 1 and small_chunks[0]["mime"] == "image/jpeg"


async def test_screenshot_import_failure_never_breaks_the_case() -> None:
    worker = _FakeWorker([
        {"done": False, "case": _case("c1")},
        {"done": True, "status": "finished"},
    ])
    worker.fail_import_for.add("whart-ui-01-shot.png")
    gateway = _FakeGateway(exec_results=[_success_exec(), _help_exec(), _success_exec()])
    original_call_node = gateway.call_node
    async def call_node_with_files(node_id: str, method: str, params: dict[str, Any] | None = None, *, tenant_id: str | None = None, timeout: float = 120.0) -> dict[str, Any]:
        if method == "fs.list":
            return {"entries": [{"name": "shot.png", "isDir": False}]}
        if method == "fs.read":
            return {"contentB64": base64.b64encode(b"z").decode("ascii")}
        return await original_call_node(node_id, method, params, tenant_id=tenant_id, timeout=timeout)
    gateway.call_node = call_node_with_files  # type: ignore[method-assign]
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker)
    assert summary["status"] == "finished" and summary["cases"] == 1
    payload = _result_for(worker, "c1")
    assert payload["screenshotArtifactIds"] == []
    assert payload["exitCode"] == 0


def test_chunk_base64_boundaries() -> None:
    assert _chunk_base64("") == []
    assert _chunk_base64("ab") == ["ab"]
    chunks = _chunk_base64("x" * (IMPORT_CHUNK_B64_LIMIT + 1))
    assert len(chunks) == 2 and len(chunks[0]) == IMPORT_CHUNK_B64_LIMIT and len(chunks[1]) == 1


# ---------- 身份上下文整轮重绑 ----------


async def test_identity_context_rebound_for_whole_round() -> None:
    worker = _FakeWorker([
        {"done": False, "case": _case("c1")},
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway(exec_results=[_success_exec(), _success_exec()])
    rt = _FakeRuntime(gateway)
    assert current_request_context() is None
    await _execute(rt, worker, identity_ctx=IDENTITY)
    # 循环内的每一次节点访问都绑定了 runs/start 的身份上下文。
    assert gateway.context_at_calls and all(ctx is IDENTITY for ctx in gateway.context_at_calls)
    assert current_request_context() is None  # 结束后复位


async def test_health_precheck_without_identity_ctx_still_works() -> None:
    worker = _FakeWorker([
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway(exec_results=[_success_exec()])
    rt = _FakeRuntime(gateway)
    summary = await _execute(rt, worker, identity_ctx=None)
    assert summary["status"] == "finished"


# ---------- WHTEST-2404 执行排队：finalize next 链式接力 ----------


class _RoutingWorker:
    """按 runId 路由 node-next 响应的 fake：链式接力（WHTEST-2404）测试用。"""

    def __init__(
        self,
        routes: dict[str, list[dict[str, Any]]],
        *,
        finalize_next: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.routes = {key: list(value) for key, value in routes.items()}
        self.finalize_next = dict(finalize_next or {})
        self.hosts: list[tuple[str, dict[str, Any]]] = []
        self.finalize_payloads: list[dict[str, Any]] = []

    async def handle(self, action: str, payload: dict[str, Any], *, tenant: str = "t-1") -> dict[str, Any]:
        host = payload.get("_host")
        assert isinstance(host, dict)
        run_id = str(payload.get("runId") or "")
        if action == "runs/node-next":
            self.hosts.append((run_id, dict(host)))
            return dict(self.routes[run_id].pop(0))
        if action == "runs/node-result":
            return {"ok": True}
        if action == "runs/node-finalize":
            self.finalize_payloads.append(dict(payload))
            result: dict[str, Any] = {"ok": True}
            nxt = self.finalize_next.get(run_id)
            if nxt is not None:
                result["next"] = dict(nxt)
            return result
        raise AssertionError(f"unexpected action {action}")


async def test_finalize_next_chains_queued_run_with_own_identity() -> None:
    """finalize 响应携带 next 时按 FIFO 接力：排队 run 以自己的触发者身份重建通道与上下文。"""
    worker = _RoutingWorker(
        {
            "r-1": [{"done": True, "status": "finished"}],
            "r-2": [{"done": True, "status": "finished"}],
        },
        finalize_next={
            "r-1": {
                "runId": "r-2",
                "nodeId": NODE_ID,
                "identity": {
                    "userId": "u-2",
                    "tenantId": TENANT,
                    "role": "member",
                    "displayName": "二号用户",
                    "email": "u-2@example.com",
                    "orgId": "",
                },
            },
        },
    )
    gateway = _FakeGateway()
    rt = _FakeRuntime(gateway)
    client = _FakeT1Client(worker)
    summary = await execute_ui_node_run(
        rt,
        manifest=rt.manifest,
        run_id="r-1",
        node_id=NODE_ID,
        tenant_id=TENANT,
        user_id=USER,
        project_id=PROJECT,
        invoke=t1_worker_invoker(
            client, tenant_id=TENANT, project_id=PROJECT, user_id=USER, user_display_name="一号用户"
        ),
        identity_ctx=IDENTITY,
        invoker_factory=lambda uid, dn: t1_worker_invoker(
            client, tenant_id=TENANT, project_id=PROJECT, user_id=uid, user_display_name=dn
        ),
    )
    assert summary["status"] == "finished" and summary["chained"] == ["r-2"], summary
    assert summary["finalized"] is True
    # 排队 run 的编排载荷（node-next 的 _host）按它自己的触发者身份绑定，而不是接力者。
    hosts_by_run = {run_id: host for run_id, host in worker.hosts}
    assert hosts_by_run["r-1"]["userId"] == USER and hosts_by_run["r-1"]["userDisplayName"] == "一号用户"
    assert hosts_by_run["r-2"]["userId"] == "u-2" and hosts_by_run["r-2"]["userDisplayName"] == "二号用户"
    # 两个 run 各自 finalize，且身份上下文整轮重绑（接力轮绑定快照身份）。
    assert [payload["runId"] for payload in worker.finalize_payloads] == ["r-1", "r-2"]


async def test_finalize_without_next_stops_after_single_run() -> None:
    """finalize 响应无 next（旧 worker / 无排队）：单轮收尾，行为与排队化之前一致。"""
    worker = _RoutingWorker({"r-1": [{"done": True, "status": "finished"}]})
    gateway = _FakeGateway()
    rt = _FakeRuntime(gateway)
    summary = await execute_ui_node_run(
        rt,
        manifest=rt.manifest,
        run_id="r-1",
        node_id=NODE_ID,
        tenant_id=TENANT,
        user_id=USER,
        project_id=PROJECT,
        invoke=t1_worker_invoker(_FakeT1Client(worker), tenant_id=TENANT, project_id=PROJECT, user_id=USER),
        identity_ctx=IDENTITY,
    )
    assert summary["status"] == "finished" and summary["chained"] == []
    assert len(worker.finalize_payloads) == 1
