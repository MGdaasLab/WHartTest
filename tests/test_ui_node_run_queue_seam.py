"""宿主触发钩子 × 真实 worker 运行时的执行排队接缝回归（WHTEST-2517）。

桥侧用例（test_ui_node_run_bridge）用桩 worker 回放排队回执，worker 侧用例
（test_ui_automation_node_runs）直接调 handle_invoke——两头的契约各自测过，却没人钉住接缝：

- 宿主钩子直接持 client.invoke 询问 runs/queue-activate，不经 dispatch 的 _host 注入；真实
  worker 对缺 projectId 的询问一律回 project_required，钩子把它当「询问失败」兜底直启；
- 宿主回执经 worker 的 _scope 收窄后才到 runs/node-run，收窄按抓取桥形状会把 queued / runId 丢掉。

两处任一失守，排队中的第二条执行都被确认动作按 not_found 拒绝（页面红字「节点执行会话
不存在」+ 记录被补偿取消）。这里用「载荷原样透传的 client + 真实 UiAutomationRuntime」把两段
真实代码接起来跑完整链路：首条执行中发起第二条 → 触发回执 queued → 首条收尾后链式接力。
节点网关全部用桩，不发起任何真实节点 RPC。

最后一层按工单场景走真实链路（heavy）：HTTP → dispatch → 触发钩子 → T1 stdio worker 子进程
→ 自动应答的在线节点，同一节点先后两个执行，第二个排队、首个结束后自动执行。
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest
from test_ui_automation_node_runs import _create_case, _load_modules, _start_node_run
from test_ui_automation_node_runs import _host as _worker_host
from test_ui_automation_project_environment import (
    ADMIN_EMAIL,
    ADMIN_PWD,
    REPO_ROOT,
    _client,
    _login,
    _register_node,
)
from test_ui_node_run_bridge import NODE, PROJECT, TENANT, USER, _FakeGateway, _FakeRuntime
from wharttest_server import create_app
from wharttest_server.runtime import PlatformRuntime, plugin_host_nodes
from wharttest_server.runtime.plugin_host_nodes import resolve_node_inspect_command
from wharttest_services.identity import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

PLUGIN_ID = "com.wharttest.ui-automation"
SECOND_USER = "u-2"
SECOND_USER_NAME = "二号用户"


@pytest.fixture(autouse=True)
def _clear_orchestration_registry():
    """编排任务表与探测缓存按用例清空，避免用例间串味。"""
    for table in (
        plugin_host_nodes._RUN_ORCHESTRATION_TASKS,
        plugin_host_nodes._RUN_ORCHESTRATION_KEYS,
        plugin_host_nodes._RUN_PROBE_CACHE,
    ):
        table.clear()
    yield
    for table in (
        plugin_host_nodes._RUN_ORCHESTRATION_TASKS,
        plugin_host_nodes._RUN_ORCHESTRATION_KEYS,
        plugin_host_nodes._RUN_PROBE_CACHE,
    ):
        table.clear()


class _PassThroughT1Client:
    """与 T1PluginClient.invoke 同口径：载荷原样交给 worker，不补 _host（那是 dispatch 的职责）。"""

    def __init__(self, worker: Any) -> None:
        self.worker = worker
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def invoke(
        self,
        action: str,
        payload: dict[str, Any],
        *,
        tenant: str = "t-1",
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        self.calls.append((action, dict(payload)))
        return self.worker.handle_invoke(action, payload, tenant=tenant)


class _GatedRunGateway(_FakeGateway):
    """第一条用例命令卡在闸门上，制造「项目槽位被占」的窗口；其余沿用桩网关的默认成功应答。"""

    def __init__(self, nodes: list[dict[str, Any]]) -> None:
        super().__init__(nodes)
        self.gate = asyncio.Event()
        self.case_execs = 0

    async def call_node(
        self,
        node_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        tenant_id: str | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        command = list((params or {}).get("command") or [])
        if method == "exec.run" and command[:2] == ["whart-ui", "run"]:
            self.case_execs += 1
            if self.case_execs == 1:
                await self.gate.wait()
        return await super().call_node(node_id, method, params, tenant_id=tenant_id, timeout=timeout)


class _Seam:
    def __init__(self, tmp_path: Any, *, dirname: str) -> None:
        mods = _load_modules()
        self.worker = mods["worker"].UiAutomationRuntime(mods["store"].UiAutomationStore(tmp_path / dirname))
        self.gateway = _GatedRunGateway([NODE])
        self.rt = _FakeRuntime({"node.exec"}, self.gateway)
        self.client = _PassThroughT1Client(self.worker)
        self.rt.host = SimpleNamespace(
            registry={PLUGIN_ID: SimpleNamespace(manifest=self.rt.manifest)},
            entries=[],
            contributions=[SimpleNamespace(plugin_id=PLUGIN_ID, point="t1.client", value=self.client)],
        )
        # runs/start 需要的执行前提（在线节点 / 环境 / 出网白名单）由 dispatch 注入，这里直接给。
        self.worker_host = _worker_host()
        case = _create_case(self.worker, self.worker_host)
        self.first = _start_node_run(self.worker, self.worker_host, [case["id"]])
        self.second = _start_node_run(self.worker, self.worker_host, [case["id"]], name="第二条")
        self.first_id = str(self.first["runId"])
        self.second_id = str(self.second["runId"])

    def run(self, run_id: str) -> dict[str, Any]:
        return self.worker.store.get_run(TENANT, PROJECT, run_id)

    def payloads(self, action: str, run_id: str | None = None) -> list[dict[str, Any]]:
        return [payload for called, payload in self.client.calls if called == action and run_id in (None, payload.get("runId"))]


async def _dispatch_node_run(seam: _Seam, run_id: str, *, user_id: str = USER) -> dict[str, Any]:
    """install_dispatch 的 T1 转发尾段：剥伪 _host → node:exec 钩子 → 注入 _host.nodeExec → 转发。"""
    payload: dict[str, Any] = {
        "runId": run_id,
        "nodeId": NODE["nodeId"],
        "nodeRun": {"runId": run_id},
        "_host": {"projectId": "forged-project", "nodeExec": {"queued": False}},
    }
    payload.pop("_host", None)
    host_ctx: dict[str, Any] = {
        "tenantId": TENANT,
        "projectId": PROJECT,
        "userId": user_id,
        "userDisplayName": user_id,
    }
    node_exec = await resolve_node_inspect_command(
        seam.rt,
        manifest=seam.rt.manifest,
        payload=payload,
        tenant_id=TENANT,
        user_id=user_id,
        project_id=PROJECT,
    )
    if node_exec is not None:
        host_ctx["nodeExec"] = node_exec
    payload["_host"] = host_ctx
    return await seam.client.invoke("runs/node-run", payload, tenant=TENANT)


async def _wait_until(predicate: Any, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "条件在超时前未满足"
        await asyncio.sleep(0.01)


async def _trigger_first_and_queue_second(seam: _Seam) -> dict[str, Any]:
    """首条触发后卡在用例命令上（槽位被占），再以另一位用户的身份触发第二条，返回确认回执。"""
    ack1 = await _dispatch_node_run(seam, seam.first_id)
    assert ack1["ok"] is True and ack1["queued"] is False, ack1
    assert ack1["nodeRun"]["started"] is True and ack1["nodeRun"]["runId"] == seam.first_id
    await _wait_until(lambda: seam.gateway.case_execs == 1)

    token = bind_request_context(
        RequestIdentityContext(
            user_id=SECOND_USER,
            tenant_id=TENANT,
            role="member",
            display_name=SECOND_USER_NAME,
            email="u-2@example.com",
        )
    )
    try:
        ack2 = await _dispatch_node_run(seam, seam.second_id, user_id=SECOND_USER)
    finally:
        reset_request_context(token)
    return ack2


def _assert_queued_without_orchestration(seam: _Seam, ack2: dict[str, Any]) -> None:
    # 修复前这里是 {"ok": False, "code": "not_found", "message": "节点执行会话不存在…"}。
    assert ack2["ok"] is True and ack2["queued"] is True, ack2
    assert ack2["nodeRun"] == {
        "started": False,
        "alreadyRunning": False,
        "queued": True,
        "runId": seam.second_id,
        "nodeId": NODE["nodeId"],
    }
    # 排队不是启动：没有第二条编排任务，worker 也从未给它派单。
    assert all(key[2] != seam.second_id for key in plugin_host_nodes._RUN_ORCHESTRATION_KEYS)
    assert seam.payloads("runs/node-next", seam.second_id) == []
    assert seam.run(seam.second_id)["status"] == "queued"
    # 触发者身份快照并入排队项，供链式接力按「谁的执行按谁的权限跑」重建身份。
    pending = seam.worker._pending_runs[(TENANT, PROJECT)]
    assert [state.run_id for state in pending] == [seam.second_id]
    assert pending[0].identity["userId"] == SECOND_USER
    # 询问载荷带受信 _host：client.invoke 不经 dispatch 注入，漏带即被真实 worker 回 project_required。
    probes = [payload for action, payload in seam.client.calls if action == "runs/queue-activate"]
    assert len(probes) == 2
    assert probes[1]["_host"] == {
        "tenantId": TENANT,
        "projectId": PROJECT,
        "userId": SECOND_USER,
        "userDisplayName": "",
    }
    assert probes[1]["identity"]["userId"] == SECOND_USER


async def test_second_run_queues_then_chains_after_first(tmp_path: Any) -> None:
    """首条执行中发起第二条：触发回执 queued，首条收尾后链式接力、按第二条触发者身份执行。"""
    seam = _Seam(tmp_path, dirname="ua-queue-seam")
    assert seam.first["queued"] is False and seam.second["queued"] is True
    ack2 = await _trigger_first_and_queue_second(seam)
    _assert_queued_without_orchestration(seam, ack2)

    tasks = list(plugin_host_nodes._RUN_ORCHESTRATION_TASKS)
    assert len(tasks) == 1
    seam.gateway.gate.set()
    summary = (await asyncio.gather(*tasks))[0]
    assert summary["chained"] == [seam.second_id]

    # 两条都真实跑完；第二条的用例命令只在首条收尾之后才下发。
    for run_id in (seam.first_id, seam.second_id):
        run = seam.run(run_id)
        assert run["status"] == "done" and run["passed"] == 1 and run["failed"] == 0, run
    assert seam.gateway.case_execs == 2
    order = [(action, payload.get("runId")) for action, payload in seam.client.calls]
    assert order.index(("runs/node-finalize", seam.first_id)) < order.index(("runs/node-next", seam.second_id))
    # 链式接力用第二条自己的触发者身份接单，不沿用首条的。
    next_payload = seam.payloads("runs/node-next", seam.second_id)[0]
    assert next_payload["_host"]["userId"] == SECOND_USER
    assert next_payload["_host"]["userDisplayName"] == SECOND_USER_NAME
    assert not plugin_host_nodes._RUN_ORCHESTRATION_KEYS
    assert ("t-1", PROJECT) not in seam.worker._pending_runs


async def test_queued_run_cancelled_while_waiting_is_never_chained(tmp_path: Any) -> None:
    """排队中的执行被取消：立即落终态并移出队列，首条收尾后不再接力它。"""
    seam = _Seam(tmp_path, dirname="ua-queue-seam-cancel")
    ack2 = await _trigger_first_and_queue_second(seam)
    _assert_queued_without_orchestration(seam, ack2)

    tasks = list(plugin_host_nodes._RUN_ORCHESTRATION_TASKS)
    cancelled = seam.worker.handle_invoke("runs/cancel", {"_host": seam.worker_host, "runId": seam.second_id})
    assert cancelled["ok"] is True and cancelled["item"]["status"] == "cancelled", cancelled
    assert ("t-1", PROJECT) not in seam.worker._pending_runs

    seam.gateway.gate.set()
    summary = (await asyncio.gather(*tasks))[0]
    assert summary["chained"] == []
    assert seam.gateway.case_execs == 1
    assert seam.run(seam.second_id)["status"] == "cancelled"
    assert seam.payloads("runs/node-next", seam.second_id) == []


def test_real_worker_refuses_queue_probe_without_host_scope(tmp_path: Any) -> None:
    """契约钉子：真实 worker 的排队询问只认载荷里的 _host，宿主钩子必须自带。"""
    seam = _Seam(tmp_path, dirname="ua-queue-seam-host")
    refused = seam.worker.handle_invoke(
        "runs/queue-activate", {"runId": seam.first_id, "identity": {"userId": USER}}
    )
    assert refused == {"ok": False, "code": "project_required", "message": "缺少项目上下文。"}
    accepted = seam.worker.handle_invoke(
        "runs/queue-activate", {"_host": seam.worker_host, "runId": seam.first_id, "identity": {"userId": USER}}
    )
    assert accepted == {
        "ok": True,
        "activated": True,
        "alreadyActive": True,
        "activatedRunId": seam.first_id,
        "queued": False,
    }


# ---------- 真实链路：HTTP → dispatch → 钩子 → T1 stdio worker 子进程 → 在线节点 ----------


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


class _AutoRpcNodeWebSocket:
    """模拟在线节点：收到 JSON-RPC 请求立即应答成功，并按下发顺序记录每条用例命令所属的执行。"""

    def __init__(self, gateway: Any, node_id: str) -> None:
        self._gateway = gateway
        self._node_id = node_id
        self.case_runs: list[str] = []
        self.closed = False

    async def send_text(self, data: str) -> None:
        env = json.loads(data)
        if env.get("id") is None:
            return
        method = env.get("method")
        params = env.get("params") or {}
        if method == "exec.run":
            command = list(params.get("command") or [])
            if command[:2] == ["whart-ui", "run"]:
                # --out 落在该执行的临时目录里：…/run-<runId>/case-<caseId>/out.json
                out_arg = command[command.index("--out") + 1] if "--out" in command else ""
                self.case_runs.append(out_arg)
            result = {"exitCode": 0, "timedOut": False, "stdoutB64": _b64("OK"), "stderrB64": ""}
        elif method == "fs.read":
            result = {"contentB64": _b64(json.dumps({"results": [{"status": "passed"}]}))}
        elif method == "fs.getcwd":
            result = {"cwd": "/srv"}
        elif method == "fs.list":
            result = {"entries": []}
        else:
            result = {"ok": True}
        await self._gateway.handle_ws_message(
            self._node_id, json.dumps({"jsonrpc": "2.0", "id": env["id"], "result": result})
        )

    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = (code, reason)
        self.closed = True


@pytest.mark.heavy
async def test_queue_through_platform_with_real_t1_worker(tmp_path: Any, monkeypatch: Any) -> None:
    """工单场景原样走真实链路：同一节点先后发起两个执行，第二个排队而非报错，首个结束后自动执行。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime(
        plugins_dir=tmp_path / "plugins",
        bundled_plugins_dir=REPO_ROOT / "bundled-plugins",
    )
    app = create_app(rt, require_auth=True)
    await rt.start()
    try:
        async with _client(app) as admin, _client(app) as anon:
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            enabled = await admin.post(f"/api/v1/plugins/{PLUGIN_ID}/enable")
            assert enabled.status_code == 200, enabled.text
            project = (
                await admin.post("/api/v1/projects", json={"name": "UI 排队", "key": "ui-queue-e2e"})
            ).json()
            proj_id = project["id"]
            assert (await admin.post(f"/api/v1/projects/{proj_id}/select")).status_code == 200
            policy = await admin.put(
                f"/api/v1/projects/{proj_id}/policy",
                json={
                    "plugins": {
                        "mode": "all",
                        "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}},
                    },
                    "outbound": {"allowedTargets": ["127.0.0.1"]},
                },
            )
            assert policy.status_code == 200, policy.text
            version = await admin.post(f"/api/v1/projects/{proj_id}/versions", json={"name": "v1.0.0"})
            assert version.status_code == 201, version.text
            ver_id = (version.json().get("item") or version.json())["id"]
            environment = await admin.post(
                f"/api/v1/projects/{proj_id}/environments",
                json={"name": "Staging", "baseUrl": "http://127.0.0.1:8080"},
            )
            assert environment.status_code == 201, environment.text
            env_id = environment.json()["id"]

            node = await _register_node(admin, anon, label="shared-host")
            node_id = node["reg"]["nodeId"]
            node_ws = _AutoRpcNodeWebSocket(rt.node_gateway, node_id)
            cred = await rt.node_gateway.verify_node_token_async(node["reg"]["nodeToken"])
            await rt.node_gateway.attach_node(
                credential=cred,
                websocket=node_ws,
                hello={"name": "shared-host", "osName": "posix", "workdir": "/srv", "allowedRoots": ["/srv"]},
            )

            base = f"/api/v1/x/{PLUGIN_ID}"
            case = await admin.post(
                f"{base}/cases/create",
                json={
                    "projectVersionId": ver_id,
                    "name": "打开登录页",
                    "steps": [{"action": "goto", "value": "/login"}],
                },
            )
            assert case.status_code == 200 and case.json()["ok"] is True, case.text
            case_id = case.json()["item"]["id"]

            async def start(name: str) -> str:
                resp = await admin.post(
                    f"{base}/runs/start",
                    json={
                        "projectVersionId": ver_id,
                        "name": name,
                        "nodeId": node_id,
                        "environmentId": env_id,
                        "headless": True,
                        "engine": "whart-ui",
                        "caseIds": [case_id],
                    },
                )
                assert resp.status_code == 200 and resp.json().get("ok") is True, resp.text
                return str(resp.json()["runId"])

            async def trigger(run_id: str) -> dict[str, Any]:
                resp = await admin.post(
                    f"{base}/runs/node-run",
                    json={"runId": run_id, "nodeId": node_id, "nodeRun": {"runId": run_id}},
                )
                assert resp.status_code == 200, resp.text
                return resp.json()

            async def run_of(run_id: str) -> dict[str, Any]:
                resp = await admin.get(f"{base}/runs/get", params={"runId": run_id})
                assert resp.status_code == 200 and resp.json().get("ok") is True, resp.text
                return resp.json()["item"]

            first_id = await start("第一条")
            second_id = await start("第二条")
            # 第二条触发时首条仍占着项目槽位：必须回执排队（修复前 HTTP 这一步回 not_found）。
            ack2 = await trigger(second_id)
            assert ack2["ok"] is True and ack2["queued"] is True, ack2
            assert (await run_of(second_id))["status"] == "queued"
            assert node_ws.case_runs == []
            ack1 = await trigger(first_id)
            assert ack1["ok"] is True and ack1["queued"] is False, ack1

            deadline = time.monotonic() + 30.0
            while True:
                first_run, second_run = await run_of(first_id), await run_of(second_id)
                if first_run["status"] not in ("queued", "running") and second_run["status"] not in (
                    "queued",
                    "running",
                ):
                    break
                assert time.monotonic() < deadline, (first_run, second_run)
                await asyncio.sleep(0.05)
            pending_tasks = [task for task in plugin_host_nodes._RUN_ORCHESTRATION_TASKS if not task.done()]
            if pending_tasks:
                await asyncio.gather(*pending_tasks)

            # 两条都真实跑完；第二条的用例命令在首条之后才下发到节点（各自落在自己的执行目录）。
            assert first_run["status"] == "done" and first_run["passed"] == 1, first_run
            assert second_run["status"] == "done" and second_run["passed"] == 1, second_run
            assert len(node_ws.case_runs) == 2
            assert f"run-{first_id}/" in node_ws.case_runs[0]
            assert f"run-{second_id}/" in node_ws.case_runs[1]
    finally:
        await rt.stop()
