"""node:exec run 桥（t-1014：UI 用例在执行节点上跑 whart-ui）的宿主侧单测。

覆盖一次 run-case 桥的完整 RPC 序列（fs.write 0600 目标文件 → exec.run 固定 argv → fs.read
--out JSON + fs.list/fs.read 截图 → fs.delete 清理）与全部 fail-closed 口径：能力位缺失、
node.exec RBAC 缺失、节点不可见、只读节点写拒绝、旧 CLI 降级（goal 走 argv 并留可读告警）、
路径净化（run/case id 不得产生越狱段）、nodeRun 触发器解析与 detached 编排启动。
NodeGateway 全部用桩：不发起任何真实 WS RPC。
"""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Any

import pytest
from wharttest_contracts import ServiceError
from wharttest_server.runtime import plugin_host_nodes, ui_steps_node_runner
from wharttest_server.runtime.plugin_host_nodes import (
    RUN_STATE_DIRNAME,
    RUN_STEPS_UNSUPPORTED_MESSAGE,
    _clamp_out_record,
    _parse_node_out_record,
    _run_allow_hosts,
    node_case_file_stem,
    node_case_timeout_ms,
    node_health_probe,
    node_run_case_argv,
    node_run_dir_name,
    node_run_steps_argv,
    probe_node_cli_capabilities,
    resolve_node_inspect_command,
    run_node_ui_case,
)

TENANT = "t-1"
PROJECT = "p-ui"
USER = "u-1"
NODE = {
    "tenantId": TENANT,
    "nodeId": "node-1",
    "name": "CI 测试机",
    "status": "online",
    "osName": "posix",
    "arch": "amd64",
    "scope": "public",
    "ownerUserId": "",
}
CWD = "/home/u/work"
FULL_CAPS = frozenset({"goal-file", "max-goal-chars", "screenshots", "allow-host", "steps"})
GOAL_CAPS = frozenset({"goal-file", "max-goal-chars", "screenshots", "allow-host"})


def _manifest(*, capability: bool = True, scope: str = "project") -> SimpleNamespace:
    return SimpleNamespace(
        capabilities=["node:exec"] if capability else ["node:read"],
        client=SimpleNamespace(scope=scope),
    )


class _FakeGateway:
    """fs/exec 桩：按方法名回放预置响应并记录全部调用参数。"""

    def __init__(
        self,
        nodes: list[dict[str, Any]],
        *,
        cwd: str = CWD,
        exec_results: list[dict[str, Any]] | None = None,
        files: dict[str, str] | None = None,
        lists: dict[str, list[dict[str, Any]]] | None = None,
        write_error: ServiceError | None = None,
        exec_error: ServiceError | None = None,
        env_probe: dict[str, Any] | None = None,
    ) -> None:
        self.nodes = nodes
        self.cwd = cwd
        self.exec_results = list(exec_results or [])
        self.files = dict(files or {})
        self.lists = dict(lists or {})
        self.write_error = write_error
        self.exec_error = exec_error
        self.env_probe = env_probe
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def find_node_async(self, node_id: str, *, tenant_id: str | None = None) -> dict[str, Any] | None:
        return next(
            (dict(n) for n in self.nodes if n["nodeId"] == node_id and n["tenantId"] == tenant_id),
            None,
        )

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
        if method == "fs.getcwd":
            return {"cwd": self.cwd}
        if method == "fs.write":
            if self.write_error is not None:
                raise self.write_error
            return {"ok": True, "bytes": 0, "path": params["path"]}
        if method == "fs.read":
            content = self.files.get(params["path"])
            if content is None:
                raise ServiceError("node_rpc_error", "文件不存在", http_status=502)
            return {"contentB64": content}
        if method == "fs.list":
            return {"entries": self.lists.get(params["path"], [])}
        if method == "fs.delete":
            return {"ok": True}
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
        raise AssertionError(f"unexpected method {method}")


class _FakeRuntime:
    def __init__(
        self,
        permissions: set[str],
        gateway: _FakeGateway,
        *,
        manifest: SimpleNamespace | None = None,
        host: Any | None = None,
    ) -> None:
        self.permissions = permissions
        self.node_gateway = gateway
        self.manifest = manifest or _manifest()
        if host is not None:
            self.host = host

    def allowed(self, permission: str | None) -> bool:
        return permission in self.permissions


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


@pytest.fixture(autouse=True)
def _reset_bridge_state():
    """探测缓存与后台任务表按用例清空，避免用例间串味。"""
    plugin_host_nodes._RUN_PROBE_CACHE.clear()
    plugin_host_nodes._RUN_ORCHESTRATION_TASKS.clear()
    plugin_host_nodes._RUN_ORCHESTRATION_KEYS.clear()
    ui_steps_node_runner._PLAYWRIGHT_PROBE_CACHE.clear()
    yield
    plugin_host_nodes._RUN_PROBE_CACHE.clear()
    plugin_host_nodes._RUN_ORCHESTRATION_TASKS.clear()
    plugin_host_nodes._RUN_ORCHESTRATION_KEYS.clear()
    ui_steps_node_runner._PLAYWRIGHT_PROBE_CACHE.clear()


def _case(**overrides: Any) -> dict[str, Any]:
    case = {
        "caseId": "c1",
        "code": "TC-1",
        "name": "登录",
        "kind": "goal",
        "goal": "打开首页并登录",
        "headed": False,
        "timeoutMs": 120_000,
        "url": "https://demo.example.com/login",
    }
    case.update(overrides)
    return case


def _steps_case(**overrides: Any) -> dict[str, Any]:
    """切片D契约的计划项形状：kind=steps + stepsSpec（原始步骤 + variables/secrets 透传）。"""
    case = _case(kind="steps")
    case.pop("goal", None)
    case["stepsSpec"] = {
        "caseId": "c1",
        "code": "TC-1",
        "name": "登录",
        "baseUrl": "https://demo.example.com",
        "variables": {"USER": "alice", "PASSWORD": "SuperSecret99!"},
        "secrets": ["SuperSecret99!"],
        "steps": [
            {"no": 1, "name": "打开首页", "action": "goto", "value": "/"},
            {"no": 2, "name": "输入密码", "action": "fill", "value": "{{PASSWORD}}"},
        ],
    }
    case.update(overrides)
    return case


async def _run_case(
    rt: _FakeRuntime,
    *,
    run_id: str = "r-1",
    case: dict[str, Any] | None = None,
    capabilities: frozenset[str] | None = FULL_CAPS,
    allow_hosts: tuple[str, ...] = ("demo.example.com",),
) -> dict[str, Any]:
    return await run_node_ui_case(
        rt,
        manifest=rt.manifest,
        node_id="node-1",
        tenant_id=TENANT,
        user_id=USER,
        run_id=run_id,
        case=case or _case(),
        allow_hosts=allow_hosts,
        capabilities=capabilities,
    )


def _exec_calls(gateway: _FakeGateway) -> list[tuple[str, dict[str, Any]]]:
    return [(node_id, params) for node_id, method, params in gateway.calls if method == "exec.run"]


def _write_calls(gateway: _FakeGateway) -> list[dict[str, Any]]:
    return [params for _node_id, method, params in gateway.calls if method == "fs.write"]


def _delete_calls(gateway: _FakeGateway) -> list[str]:
    return [params["path"] for _node_id, method, params in gateway.calls if method == "fs.delete"]


# ---------- 成功路径：固定 argv / 0600 goal 文件 / --out 解析 / 截图采集 / 清理 ----------


async def test_run_case_full_success_path() -> None:
    case_dir = f"{CWD}/{RUN_STATE_DIRNAME}/run-r-1/case-c1"
    shots_dir = f"{case_dir}/shots"
    out_path = f"{case_dir}/out.json"
    goal_path = f"{case_dir}/goal.txt"
    out_record = {"status": "passed", "trace": [{"op": "navigate", "url": "https://demo.example.com/login"}]}
    gateway = _FakeGateway(
        [NODE],
        exec_results=[{"exitCode": 0, "timedOut": False, "stdoutB64": _b64("done"), "stderrB64": ""}],
        files={
            out_path: _b64(json.dumps({"results": [out_record]})),
            f"{shots_dir}/step_1_fill.png": _b64("png1"),
            f"{shots_dir}/step 2 click.png": _b64("png2"),
        },
        lists={
            shots_dir: [
                {"name": "step_1_fill.png", "isDir": False},
                {"name": "note.txt", "isDir": False},
                {"name": "step 2 click.png", "isDir": False},
            ],
        },
    )
    rt = _FakeRuntime({"node.exec"}, gateway)
    result = await _run_case(rt)
    assert result["ok"] is True and result["exitCode"] == 0 and result["timedOut"] is False
    assert result["downgraded"] is False
    # fs.write：0600 goal 文件（WHTEST-1407），路径全部由授权根派生。
    writes = _write_calls(gateway)
    assert len(writes) == 1
    assert writes[0]["path"] == goal_path and writes[0]["mode"] == "0600"
    assert base64.b64decode(writes[0]["contentB64"]).decode("utf-8") == "打开首页并登录"
    # exec.run：固定 argv 模板 + 每用例超时预算。
    node_id, params = _exec_calls(gateway)[0]
    assert node_id == "node-1"
    assert params["command"] == [
        "whart-ui",
        "run",
        "--url",
        "https://demo.example.com/login",
        "--goal-file",
        goal_path,
        "--max-goal-chars",
        "0",
        "--screenshot-dir",
        shots_dir,
        "--screenshot-mode",
        "every-step",
        "--allow-host",
        "demo.example.com",
        "--out",
        out_path,
    ]
    assert params["cwd"] == CWD and params["timeoutMs"] == 120_000
    # --out 记录与截图（名称净化、按名称排序、txt 被过滤）都进了桥结果。
    assert result["outRecord"] == out_record
    # 名称序（基座同口径）：'step 2 click.png' 的空格排在下划线前。
    assert [s["name"] for s in result["screenshots"]] == [
        "whart-ui-01-step_2_click.png",
        "whart-ui-02-step_1_fill.png",
    ]
    assert result["screenshots"][0]["mime"] == "image/png"
    # 用例临时目录（goal/out/shots）用完即删。
    assert _delete_calls(gateway) == [case_dir]
    # 结论行 + 无告警 + 节点输出摘要。
    assert result["message"].startswith("节点 whart-ui 执行成功（exit 0）。")
    assert "节点输出：done" in result["message"]


async def test_run_case_headed_flag_and_rpc_pad() -> None:
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    await _run_case(rt, case=_case(headed=True))
    _node_id, params = _exec_calls(gateway)[0]
    assert "--headed" in params["command"]


async def test_run_case_without_screenshot_support_reads_no_shots() -> None:
    caps = frozenset({"goal-file"})
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    result = await _run_case(rt, capabilities=caps, allow_hosts=())
    _node_id, params = _exec_calls(gateway)[0]
    assert "--screenshot-dir" not in params["command"]
    assert "--allow-host" not in params["command"]
    assert result["screenshots"] == []
    assert result["shotsDir"] == ""


# ---------- 旧 CLI 降级：goal 走 argv（基座同口径）+ 可读告警 ----------


async def test_run_case_old_cli_downgrade_keeps_goal_argv_with_warning() -> None:
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    result = await _run_case(rt, capabilities=frozenset())
    # 旧 CLI：不写 goal 文件（0644 明文落盘绝不做），goal 原文进 argv（与基座 --goal 通道一致）。
    assert _write_calls(gateway) == []
    _node_id, params = _exec_calls(gateway)[0]
    command = params["command"]
    assert "--goal-file" not in command
    assert "--goal" in command and command[command.index("--goal") + 1] == "打开首页并登录"
    assert "--screenshot-dir" not in command and "--allow-host" not in command
    assert "--max-goal-chars" not in command
    assert result["downgraded"] is True
    message = result["message"]
    assert "--goal-file（旧版 CLI）" in message
    assert "--screenshot-dir（旧版 CLI）" in message
    assert "--allow-host（旧版 CLI）" in message
    # goal 明文只允许出现在 argv 通道（其风险为旧 CLI 既定口径），结果字段不携带 goal 全文。
    assert result["goalPath"] == ""


# ---------- fail-closed：能力位 / RBAC / 可见性 / 形状 / 只读写拒绝 / 清理 ----------


async def test_run_case_fail_closed_gates() -> None:
    gateway = _FakeGateway([NODE])
    with pytest.raises(ServiceError) as exc_info:
        await _run_case(_FakeRuntime({"node.exec"}, gateway, manifest=_manifest(capability=False)))
    assert exc_info.value.code == "capability_denied"
    with pytest.raises(ServiceError) as exc_info:
        await _run_case(_FakeRuntime(set(), gateway))
    assert exc_info.value.code == "permission_denied"
    invisible = _FakeGateway([])
    with pytest.raises(ServiceError) as exc_info:
        await _run_case(_FakeRuntime({"node.exec"}, invisible))
    assert exc_info.value.code == "node_not_found"
    # fail-closed 拒绝必须发生在任何节点 RPC 之前。
    assert gateway.calls == [] and invisible.calls == []


async def test_run_case_rejects_invalid_shape() -> None:
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    with pytest.raises(ServiceError) as exc_info:
        await _run_case(rt, case=_case(caseId=""))
    assert exc_info.value.code == "invalid_input"
    with pytest.raises(ServiceError) as exc_info:
        await _run_case(rt, case=_case(goal="   "))
    assert "缺少执行目标" in exc_info.value.message
    with pytest.raises(ServiceError) as exc_info:
        await _run_case(rt, case=_case(url="ftp://demo.example.com"))
    assert exc_info.value.code == "invalid_input"
    assert gateway.calls == []


async def test_run_case_read_only_node_write_rejected_fail_closed() -> None:
    gateway = _FakeGateway([NODE], write_error=ServiceError("node_policy_denied", "节点处于只读模式（readOnly=true），禁止写入文件。", http_status=502))
    rt = _FakeRuntime({"node.exec"}, gateway)
    with pytest.raises(ServiceError) as exc_info:
        await _run_case(rt)
    assert exc_info.value.code == "node_write_failed"
    assert "节点写入 0600 目标文件失败" in exc_info.value.message
    # 写拒绝后绝不回落：不执行任何命令，且尽力清理临时目录。
    assert _exec_calls(gateway) == []
    assert len(_delete_calls(gateway)) == 1


async def test_run_case_cleans_up_case_dir_when_exec_fails() -> None:
    gateway = _FakeGateway([NODE], exec_error=ServiceError("node_offline", "目标宿主机节点 'node-1' 当前不在线。", http_status=503))
    rt = _FakeRuntime({"node.exec"}, gateway)
    with pytest.raises(ServiceError) as exc_info:
        await _run_case(rt)
    assert exc_info.value.code == "node_offline"
    # exec 失败（含节点掉线）仍走 finally 清理：goal 明文文件绝不留在节点上。
    assert len(_delete_calls(gateway)) == 1


async def test_run_case_timeout_verdict_on_timed_out_exec() -> None:
    gateway = _FakeGateway([NODE], exec_results=[{"exitCode": -1, "timedOut": True, "stdoutB64": "", "stderrB64": ""}])
    rt = _FakeRuntime({"node.exec"}, gateway)
    result = await _run_case(rt, case=_case(timeoutMs=45_000))
    assert result["ok"] is False and result["timedOut"] is True and result["exitCode"] == -1
    assert result["message"].startswith("节点 whart-ui 执行超时（单用例上限 45 秒）")
    _node_id, params = _exec_calls(gateway)[0]
    assert params["timeoutMs"] == 45_000


async def test_run_case_failed_exit_verdict() -> None:
    gateway = _FakeGateway([NODE], exec_results=[{"exitCode": 1, "timedOut": False, "stdoutB64": "", "stderrB64": _b64("assertion failed")}])
    rt = _FakeRuntime({"node.exec"}, gateway)
    result = await _run_case(rt)
    assert result["ok"] is False
    assert result["message"].startswith("节点 whart-ui 执行失败（exit 1）。")
    assert "节点输出：assertion failed" in result["message"]
    assert result["outcome"] == "failed"


# ---------- steps 引擎（t-1014 切片E）：0600 步骤文件 + 切片D 契约 argv + 旧 CLI 整条落 error ----------


async def test_run_steps_case_full_success_path() -> None:
    """切片E：steps 用例走 0600 步骤文件 + 固定 steps argv；--out steps[] 与截图（含 srcName）回传。"""
    case_dir = f"{CWD}/{RUN_STATE_DIRNAME}/run-r-steps/case-c1"
    shots_dir = f"{case_dir}/shots"
    out_path = f"{case_dir}/out.json"
    steps_path = f"{case_dir}/steps.json"
    case = _steps_case()
    out_record = {
        "caseId": "c1",
        "status": "passed",
        "finalUrl": "https://demo.example.com/home",
        "steps": [
            {"index": 1, "status": "passed", "message": "已打开 /", "usedLocator": None, "locatorHealed": False, "screenshot": "", "durationMs": 120},
            {"index": 2, "status": "passed", "message": "已填写", "usedLocator": {"strategy": "css", "value": "#pw"}, "locatorHealed": True, "screenshot": "step-02.png", "durationMs": 340},
        ],
        "screenshots": ["step-02.png"],
    }
    gateway = _FakeGateway(
        [NODE],
        exec_results=[{"exitCode": 0, "timedOut": False, "stdoutB64": _b64("done"), "stderrB64": ""}],
        files={
            out_path: _b64(json.dumps({"results": [out_record]})),
            f"{shots_dir}/step-02.png": _b64("png2"),
        },
        lists={shots_dir: [{"name": "step-02.png", "isDir": False}]},
    )
    rt = _FakeRuntime({"node.exec"}, gateway)
    result = await _run_case(rt, run_id="r-steps", case=case)
    assert result["ok"] is True and result["outcome"] == "passed"
    # fs.write：0600 步骤文件（明文永不进 argv），内容为整份 stepsSpec JSON。
    writes = _write_calls(gateway)
    assert len(writes) == 1 and writes[0]["path"] == steps_path and writes[0]["mode"] == "0600"
    assert json.loads(base64.b64decode(writes[0]["contentB64"]).decode("utf-8")) == case["stepsSpec"]
    # exec.run：切片D 契约 argv（无 --goal / --max-goal-chars 通道）。
    _node_id, params = _exec_calls(gateway)[0]
    assert params["command"] == [
        "whart-ui",
        "steps",
        "--steps-file",
        steps_path,
        "--url",
        "https://demo.example.com/login",
        "--screenshot-dir",
        shots_dir,
        "--screenshot-mode",
        "every-step",
        "--allow-host",
        "demo.example.com",
        "--out",
        out_path,
    ]
    # 截图带 srcName（worker 侧凭它把每步 screenshot 映射回 artifactId）。
    assert result["screenshots"][0]["srcName"] == "step-02.png"
    # 用例临时目录（steps/out/shots）用完即删。
    assert _delete_calls(gateway) == [case_dir]
    assert result["message"].startswith("节点 whart-ui steps 执行成功（exit 0）。")


async def test_run_steps_case_old_cli_falls_to_error_without_exec() -> None:
    """探测不到 --steps-file 的节点 CLI：整条落 error（可读文案），不写文件、不执行、无残留。"""
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    result = await _run_case(rt, case=_steps_case(), capabilities=GOAL_CAPS)
    assert result["ok"] is False
    assert result["outcome"] == "error" and result["exitCode"] == -1
    assert result["message"] == RUN_STEPS_UNSUPPORTED_MESSAGE
    assert result["outRecord"] is None and result["screenshots"] == []
    # 全程零节点写入 / 零执行 / 零删除（无半截临时目录可残留）。
    assert _write_calls(gateway) == [] and _exec_calls(gateway) == [] and _delete_calls(gateway) == []


async def test_run_steps_case_prefers_managed_node_playwright_runner() -> None:
    """主路径：节点具备 Node.js 时走托管 Node.js Playwright 步骤执行器，零 whart-ui CLI 依赖。"""
    case_dir = f"{CWD}/{RUN_STATE_DIRNAME}/run-r-pw/case-c1"
    shots_dir = f"{case_dir}/shots"
    out_path = f"{case_dir}/out.json"
    steps_path = f"{case_dir}/steps.json"
    runner_path = f"{case_dir}/runner.mjs"
    config_path = f"{case_dir}/config.json"
    case = _steps_case()
    out_record = {
        "runner": "node-playwright",
        "caseId": "c1",
        "status": "passed",
        "finalUrl": "https://demo.example.com/projects",
        "steps": [
            {"index": 1, "name": "打开首页", "action": "goto", "status": "passed", "message": "已打开 /", "screenshot": "step-01.png", "durationMs": 200},
        ],
        "screenshots": ["step-01.png"],
    }
    gateway = _FakeGateway(
        [NODE],
        env_probe={
            "components": [
                {"name": "nodejs", "status": "ok", "path": "/opt/node/bin/node"},
                {"name": "playwright", "status": "ok", "path": "/opt/pw/bin/playwright"},
            ],
            "browsers": [{"kind": "playwright-chromium", "path": "/opt/ms-playwright/chrome"}],
        },
        exec_results=[{"exitCode": 0, "timedOut": False, "stdoutB64": "", "stderrB64": ""}],
        files={
            out_path: _b64(json.dumps({"results": [out_record]})),
            f"{shots_dir}/step-01.png": _b64("png1"),
        },
        lists={shots_dir: [{"name": "step-01.png", "isDir": False}]},
    )
    rt = _FakeRuntime({"node.exec"}, gateway)
    # 即使 capabilities 不含 steps（节点根本没装 whart-ui），也能走托管 Playwright 执行成功。
    result = await _run_case(rt, run_id="r-pw", case=case, capabilities=frozenset())
    assert result["ok"] is True and result["outcome"] == "passed"
    assert result["runner"] == "node-playwright"
    writes = _write_calls(gateway)
    assert [w["path"] for w in writes] == [steps_path, runner_path, config_path]
    assert all(w["mode"] == "0600" for w in writes)
    assert json.loads(base64.b64decode(writes[0]["contentB64"]).decode("utf-8")) == case["stepsSpec"]
    cfg = json.loads(base64.b64decode(writes[2]["contentB64"]).decode("utf-8"))
    assert cfg["stepsPath"] == steps_path and cfg["outPath"] == out_path and cfg["shotsDir"] == shots_dir
    assert cfg["allowHosts"] == ["demo.example.com"]
    assert cfg["playwrightHint"] == "/opt/pw/bin/playwright"
    assert cfg["browserExe"] == "/opt/ms-playwright/chrome"
    # WHTEST-2238：每步必留截图——固定 every-step，张数上限按平台最大步数下发（不是省截图的开关）。
    assert cfg["screenshotMode"] == "every-step"
    assert cfg["maxScreenshots"] == plugin_host_nodes.RUN_MAX_SCREENSHOTS == 200
    runner = base64.b64decode(writes[1]["contentB64"])
    assert ui_steps_node_runner.NODE_STEPS_SHOT_JS.encode("utf-8") in runner
    assert b"Page.captureScreenshot" in runner and b"type: 'jpeg'" in runner and b"type: 'png'" not in runner
    _node_id, params = _exec_calls(gateway)[0]
    assert params["command"] == ["/opt/node/bin/node", runner_path, config_path]
    assert result["screenshots"][0]["srcName"] == "step-01.png"
    assert _delete_calls(gateway) == [case_dir]
    assert "Playwright 步骤引擎（Node.js）" in result["message"]


async def test_run_case_collects_every_screenshot_up_to_the_step_budget() -> None:
    """WHTEST-2238：回流不再卡在 50 张——每一步的截图都收，上限只是按平台最大步数设的防御值（200）。"""
    case_dir = f"{CWD}/{RUN_STATE_DIRNAME}/run-r-many/case-c1"
    shots_dir = f"{case_dir}/shots"
    out_path = f"{case_dir}/out.json"
    names = [f"step-{i:03d}.jpg" for i in range(1, 202)]
    gateway = _FakeGateway(
        [NODE],
        exec_results=[{"exitCode": 0, "timedOut": False, "stdoutB64": "", "stderrB64": ""}],
        files={
            out_path: _b64(json.dumps({"results": [{"status": "passed", "trace": []}]})),
            **{f"{shots_dir}/{name}": _b64(f"jpg-{name}") for name in names},
        },
        lists={shots_dir: [{"name": name, "isDir": False} for name in names]},
    )
    rt = _FakeRuntime({"node.exec"}, gateway)
    result = await _run_case(rt, run_id="r-many")
    assert result["ok"] is True
    assert [s["srcName"] for s in result["screenshots"]] == names[:200]
    assert result["screenshots"][49]["srcName"] == "step-050.jpg"
    assert result["screenshots"][199] == {
        "name": "whart-ui-200-step-200.jpg",
        "mime": "image/jpeg",
        "contentB64": _b64("jpg-step-200.jpg"),
        "srcName": "step-200.jpg",
    }
    assert result["message"].startswith("节点 whart-ui 执行成功（exit 0）。")


async def test_run_steps_case_rejects_missing_steps_spec() -> None:
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    bad = _steps_case()
    bad.pop("stepsSpec")
    with pytest.raises(ServiceError) as excinfo:
        await _run_case(rt, case=bad)
    assert excinfo.value.code == "invalid_input"
    # 拒绝发生在任何节点写 / 执行之前。
    assert _write_calls(gateway) == [] and _exec_calls(gateway) == []


# ---------- 路径净化与主机白名单过滤 ----------


def test_run_and_case_dir_names_are_flat_segments() -> None:
    for raw in ("../../etc/passwd", "..\\..\\win", "r/1", "", "a" * 300):
        run_dir = node_run_dir_name(raw)
        case_stem = node_case_file_stem(raw)
        assert "/" not in run_dir and "\\" not in run_dir and run_dir.startswith("run-")
        assert "/" not in case_stem and "\\" not in case_stem and case_stem.startswith("case-")
    assert node_run_dir_name("r-1") == "run-r-1"
    assert node_case_file_stem("c#1") == "case-c_1"


def test_run_allow_hosts_filters_unsafe_entries() -> None:
    hosts = _run_allow_hosts(("demo.example.com", "10.0.0.5", "10.0.0.0/8", "https://evil.example.com", "", "a b", "Demo.Example.COM.", "x" * 300))
    assert hosts == ("demo.example.com", "10.0.0.5")
    many = tuple(f"h{i}.example.com" for i in range(40))
    assert len(_run_allow_hosts(many)) == 32


# ---------- 每用例超时预算（环境变量同口径 + 用例参数覆盖） ----------


def test_node_case_timeout_ms_clamps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WHARTTEST_UI_WHART_UI_CASE_TIMEOUT", raising=False)
    assert node_case_timeout_ms() == 600_000
    assert node_case_timeout_ms(None) == 600_000
    assert node_case_timeout_ms(True) == 600_000  # bool 不是合法数值
    assert node_case_timeout_ms(5_000) == 30_000  # 下限夹紧
    assert node_case_timeout_ms(7_200_000) == 3_600_000  # 上限夹紧
    assert node_case_timeout_ms("120000") == 120_000
    assert node_case_timeout_ms("abc") == 600_000
    monkeypatch.setenv("WHARTTEST_UI_WHART_UI_CASE_TIMEOUT", "45")
    assert node_case_timeout_ms() == 45_000
    monkeypatch.setenv("WHARTTEST_UI_WHART_UI_CASE_TIMEOUT", "10")
    assert node_case_timeout_ms() == 30_000
    monkeypatch.setenv("WHARTTEST_UI_WHART_UI_CASE_TIMEOUT", "99999")
    assert node_case_timeout_ms() == 3_600_000
    monkeypatch.setenv("WHARTTEST_UI_WHART_UI_CASE_TIMEOUT", "not-a-number")
    assert node_case_timeout_ms() == 600_000
    # 用例参数覆盖环境默认值。
    assert node_case_timeout_ms(90_000) == 90_000


# ---------- 健康预检与能力探测（照搬基座口径） ----------


async def test_node_health_probe_ok_and_failures() -> None:
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    ok, hint = await node_health_probe(rt, node_id="node-1", tenant_id=TENANT)
    assert ok is True and hint == ""
    node_id, params = _exec_calls(gateway)[0]
    assert node_id == "node-1"
    assert params["command"] == ["whart-ui", "health"]
    assert params["cwd"] == CWD and params["timeoutMs"] == 60_000
    gateway2 = _FakeGateway([NODE], exec_results=[{"exitCode": 1, "timedOut": False, "stdoutB64": "", "stderrB64": _b64("endpoint unreachable")}])
    ok, hint = await node_health_probe(_FakeRuntime({"node.exec"}, gateway2), node_id="node-1", tenant_id=TENANT)
    assert ok is False
    assert "whart-ui 模型端点不可用" in hint and "endpoint unreachable" in hint


async def test_probe_capabilities_parses_markers_and_caches_success() -> None:
    help_text = "\n".join(["usage: whart-ui", "--goal-file <f>", "--screenshot-dir <d>", "--max-goal-chars <n>", "--allow-host <h>"])
    gateway = _FakeGateway([NODE], exec_results=[{"exitCode": 0, "timedOut": False, "stdoutB64": _b64(help_text), "stderrB64": ""}])
    rt = _FakeRuntime({"node.exec"}, gateway)
    caps = await probe_node_cli_capabilities(rt, node_id="node-1", tenant_id=TENANT)
    assert caps == frozenset({"goal-file", "screenshots", "max-goal-chars", "allow-host"})
    caps_again = await probe_node_cli_capabilities(rt, node_id="node-1", tenant_id=TENANT)
    assert caps_again == caps
    assert len(_exec_calls(gateway)) == 1  # 成功探测按 (tenant, node) 缓存


async def test_probe_capabilities_detects_steps_marker() -> None:
    """切片D CLI 的 --help 广告 --steps-file：同一探测拿到 steps 能力（goal/steps 一帧两用）。"""
    help_text = "\n".join(["usage: whart-ui", "steps", "--steps-file <f>", "--screenshot-dir <d>", "--allow-host <h>"])
    gateway = _FakeGateway([NODE], exec_results=[{"exitCode": 0, "timedOut": False, "stdoutB64": _b64(help_text), "stderrB64": ""}])
    rt = _FakeRuntime({"node.exec"}, gateway)
    caps = await probe_node_cli_capabilities(rt, node_id="node-1", tenant_id=TENANT)
    assert "steps" in caps and "screenshots" in caps and "allow-host" in caps
    assert "goal-file" not in caps and "max-goal-chars" not in caps


async def test_probe_capabilities_failure_not_cached() -> None:
    gateway = _FakeGateway([NODE], exec_results=[{"exitCode": 2, "timedOut": False, "stdoutB64": "", "stderrB64": ""}])
    rt = _FakeRuntime({"node.exec"}, gateway)
    caps = await probe_node_cli_capabilities(rt, node_id="node-1", tenant_id=TENANT)
    assert caps == frozenset()
    await probe_node_cli_capabilities(rt, node_id="node-1", tenant_id=TENANT)
    assert len(_exec_calls(gateway)) == 2  # 失败不缓存：装好/升级 CLI 后下一轮即可拿到新能力


def test_run_case_argv_templates() -> None:
    argv = node_run_case_argv(
        url="https://demo.example.com",
        goal="g",
        goal_path="/x/goal.txt",
        headed=True,
        caps=FULL_CAPS,
        allow_hosts=("a.example.com", "b.example.com"),
        shots_dir="/x/shots",
        out_path="/x/out.json",
    )
    assert argv[:3] == ["whart-ui", "run", "--url"]
    assert argv.count("--allow-host") == 2
    assert argv[-2:] == ["--out", "/x/out.json"]
    legacy = node_run_case_argv(
        url="https://demo.example.com",
        goal="g",
        goal_path="",
        headed=False,
        caps=frozenset(),
        allow_hosts=(),
        shots_dir="",
        out_path="/x/out.json",
    )
    assert "--goal" in legacy and "--goal-file" not in legacy and "--headed" not in legacy


def test_run_steps_argv_template() -> None:
    """切片D 契约 argv：steps --steps-file <0600> --url --out [--headed] [--allow-host] [--screenshot-*]。"""
    argv = node_run_steps_argv(
        url="https://demo.example.com",
        steps_path="/x/steps.json",
        headed=True,
        caps=FULL_CAPS,
        allow_hosts=("demo.example.com",),
        shots_dir="/x/shots",
        out_path="/x/out.json",
    )
    assert argv[:5] == ["whart-ui", "steps", "--steps-file", "/x/steps.json", "--url"]
    assert "--headed" in argv
    assert argv[argv.index("--allow-host") + 1] == "demo.example.com"
    assert argv[argv.index("--screenshot-dir") + 1] == "/x/shots"
    assert argv[argv.index("--screenshot-mode") + 1] == "every-step"
    assert argv[-2:] == ["--out", "/x/out.json"]
    bare = node_run_steps_argv(
        url="https://demo.example.com",
        steps_path="/x/steps.json",
        headed=False,
        caps=frozenset({"steps"}),
        allow_hosts=(),
        shots_dir="",
        out_path="/x/out.json",
    )
    assert bare == ["whart-ui", "steps", "--steps-file", "/x/steps.json", "--url", "https://demo.example.com", "--out", "/x/out.json"]


# ---------- --out 解析与传输预算 ----------


def test_parse_node_out_record_degrades_with_warning() -> None:
    record, warning = _parse_node_out_record(b"")
    assert record is None and warning
    record, warning = _parse_node_out_record(b"not-json")
    assert record is None and warning
    record, warning = _parse_node_out_record(json.dumps({"results": []}).encode())
    assert record is None and warning
    record, warning = _parse_node_out_record(json.dumps({"results": [{"status": "passed"}]}).encode())
    assert record == {"status": "passed"} and warning == ""


def test_clamp_out_record_trims_oversized_trace() -> None:
    record = {"status": "failed", "trace": [{"op": "click", "label": "x" * 2000} for _ in range(500)]}
    clamped = _clamp_out_record(record)
    assert clamped is not None and len(clamped["trace"]) < 500
    assert len(json.dumps(clamped, ensure_ascii=False)) <= 400_000
    tiny = _clamp_out_record({"trace": [{"op": "click"}]})
    assert tiny == {"trace": [{"op": "click"}]}
    huge_single = _clamp_out_record({"trace": [{"blob": "x" * 500_000}]})
    assert huge_single is None


def _b64_text(text: str) -> bytes:
    return base64.b64encode(text.encode("utf-8"))


# ---------- nodeRun 触发器：fail-closed 解析 + detached 编排启动 ----------


class _FakeWorkerInvokeClient:
    """最小 T1 client 桩：invoke 直通 fake worker。"""

    def __init__(self, worker: _FakeOrchestrationWorker) -> None:
        self.worker = worker

    async def invoke(self, action: str, payload: dict[str, Any], *, tenant: str = "t-1", timeout: float = 5.0) -> dict[str, Any]:
        return await self.worker.handle(action, payload, tenant=tenant)


class _FakeOrchestrationWorker:
    """按切片B契约 fake 的 worker 状态机：node-next 逐条派发、result/finalize 记录。"""

    def __init__(self, next_responses: list[dict[str, Any]]) -> None:
        self.next_responses = list(next_responses)
        self.invocations: list[tuple[str, dict[str, Any]]] = []
        self.finalize_payloads: list[dict[str, Any]] = []
        self.import_counter = 0

    async def handle(self, action: str, payload: dict[str, Any], *, tenant: str = "t-1") -> dict[str, Any]:
        self.invocations.append((action, dict(payload)))
        host = payload.get("_host")
        assert isinstance(host, dict) and host.get("tenantId") and host.get("projectId")
        if action == "runs/node-next":
            return dict(self.next_responses.pop(0))
        if action == "runs/node-result":
            return {"ok": True}
        if action == "runs/node-finalize":
            self.finalize_payloads.append(dict(payload))
            return {"ok": True}
        if action == "artifacts/import-chunk":
            self.import_counter += 1
            if payload.get("seq") == payload.get("total"):
                return {"artifactId": f"art-{self.import_counter}"}
            return {"ok": True}
        raise AssertionError(f"unexpected action {action}")


def _host_with_t1_client(rt: _FakeRuntime, worker: _FakeOrchestrationWorker) -> None:
    rt.host = SimpleNamespace(
        registry={"com.wharttest.ui-automation": SimpleNamespace(manifest=rt.manifest)},
        entries=[],
        contributions=[SimpleNamespace(plugin_id="com.wharttest.ui-automation", point="t1.client", value=_FakeWorkerInvokeClient(worker))],
    )


async def _await_orchestration_tasks() -> None:
    tasks = list(plugin_host_nodes._RUN_ORCHESTRATION_TASKS)
    assert tasks, "orchestration task was not started"
    await asyncio.gather(*tasks)


async def test_resolve_node_inspect_command_delegates_node_run_trigger() -> None:
    worker = _FakeOrchestrationWorker([
        {"done": False, "case": {"caseId": "c1", "goal": "g", "headed": False, "timeoutMs": 600_000, "url": "https://demo.example.com"}},
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    _host_with_t1_client(rt, worker)
    payload = {"runId": "r-1", "nodeId": "node-1", "nodeRun": {"runId": "r-1"}}
    result = await resolve_node_inspect_command(
        rt,
        manifest=rt.manifest,
        payload=payload,
        tenant_id=TENANT,
        user_id=USER,
        project_id=PROJECT,
    )
    assert result == {"started": True, "runId": "r-1", "nodeId": "node-1"}
    await _await_orchestration_tasks()
    # 触发即后台编排：node-next/node-result/finalize 都按契约打到 worker。
    actions = [action for action, _payload in worker.invocations]
    assert actions.count("runs/node-next") == 2
    assert actions.count("runs/node-result") == 1
    assert actions.count("runs/node-finalize") == 1
    assert len(worker.finalize_payloads) == 1
    assert "error" not in worker.finalize_payloads[0]
    # node-result 严格按契约字段携带（不含 goal 明文；切片E 增 caseStatus 与截图引用）。
    result_payload = next(p for action, p in worker.invocations if action == "runs/node-result")
    assert set(result_payload) == {"runId", "caseId", "exitCode", "timedOut", "message", "outRecord", "durationMs", "screenshotArtifactIds", "caseStatus", "screenshots", "_host"}
    assert result_payload["caseStatus"] == "passed" and result_payload["screenshots"] == []
    assert "g" != result_payload["message"] and "g" not in json.dumps(result_payload["outRecord"])


async def test_resolve_node_run_command_fail_closed() -> None:
    worker = _FakeOrchestrationWorker([])
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    _host_with_t1_client(rt, worker)
    async def _resolve(payload: dict[str, Any], *, manifest: Any | None = None, runtime: Any | None = None) -> Any:
        return await resolve_node_inspect_command(
            runtime or rt,
            manifest=manifest or rt.manifest,
            payload=payload,
            tenant_id=TENANT,
            user_id=USER,
            project_id=PROJECT,
        )
    base = {"runId": "r-1", "nodeId": "node-1", "nodeRun": {"runId": "r-1"}}
    with pytest.raises(ServiceError) as exc_info:
        await _resolve(base, manifest=_manifest(capability=False))
    assert exc_info.value.code == "capability_denied"
    with pytest.raises(ServiceError) as exc_info:
        await _resolve(base, runtime=_FakeRuntime(set(), gateway))
    assert exc_info.value.code == "permission_denied"
    with pytest.raises(ServiceError) as exc_info:
        await _resolve({"nodeRun": {"runId": "r-1"}})
    assert exc_info.value.code == "invalid_input"
    with pytest.raises(ServiceError) as exc_info:
        await _resolve({"runId": "r-1", "nodeId": "node-1", "nodeRun": {"runId": "../escape"}})
    assert exc_info.value.code == "invalid_input"
    # 外层 runId 缺失或与 nodeRun.runId 不一致：fail-closed 400（触发键劈叉绝不放行）。
    with pytest.raises(ServiceError) as exc_info:
        await _resolve({"nodeId": "node-1", "nodeRun": {"runId": "r-1"}})
    assert exc_info.value.code == "invalid_input"
    with pytest.raises(ServiceError) as exc_info:
        await _resolve({"runId": "r-9", "nodeId": "node-1", "nodeRun": {"runId": "r-1"}})
    assert exc_info.value.code == "invalid_input"
    with pytest.raises(ServiceError) as exc_info:
        await _resolve({"runId": "r-1", "nodeId": "ghost", "nodeRun": {"runId": "r-1"}})
    assert exc_info.value.code == "node_not_found"
    # 未定位到 T1 client：fail-closed，503 可读。
    rt_no_client = _FakeRuntime({"node.exec"}, gateway)
    rt_no_client.host = SimpleNamespace(registry={"p": SimpleNamespace(manifest=rt.manifest)}, entries=[], contributions=[])
    with pytest.raises(ServiceError) as exc_info:
        await _resolve(base, runtime=rt_no_client)
    assert exc_info.value.code == "node_run_gateway_missing"
    # 两个键都不在：桥不介入（返回 None），零节点 RPC。
    assert await _resolve({"nodeId": "node-1"}) is None
    assert await _resolve({"nodeId": "node-1", "nodeInspect": "not-a-dict"}) is None
    assert worker.invocations == []


async def test_resolve_node_run_command_duplicate_trigger_is_idempotent() -> None:
    """防双启动：在途轮次重复触发幂等返回；轮次结束后注册表释放。"""
    worker = _FakeOrchestrationWorker([
        {"done": False, "case": {"caseId": "c1", "goal": "g", "headed": False, "timeoutMs": 600_000, "url": "https://demo.example.com"}},
        {"done": True, "status": "finished"},
        # 第二轮（注册表释放后再触发）：worker 侧由状态机裁决，这里直接给 done。
        {"done": True, "status": "finished"},
    ])
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    _host_with_t1_client(rt, worker)
    payload = {"runId": "r-1", "nodeId": "node-1", "nodeRun": {"runId": "r-1"}}
    # 卡住首轮的 node-next，让编排保持在途。
    gate = asyncio.Event()
    original_handle = worker.handle

    async def gated_handle(action, payload, *, tenant="t-1"):
        if action == "runs/node-next" and not gate.is_set():
            await gate.wait()
        return await original_handle(action, payload, tenant=tenant)

    worker.handle = gated_handle  # type: ignore[method-assign]
    first = await resolve_node_inspect_command(
        rt, manifest=rt.manifest, payload=payload, tenant_id=TENANT, user_id=USER, project_id=PROJECT
    )
    assert first == {"started": True, "runId": "r-1", "nodeId": "node-1"}
    await asyncio.sleep(0)  # 让后台编排真正跑到被卡住的 node-next（fake 网关不会主动让出）
    await asyncio.sleep(0)
    second = await resolve_node_inspect_command(
        rt, manifest=rt.manifest, payload=payload, tenant_id=TENANT, user_id=USER, project_id=PROJECT
    )
    assert second == {"started": False, "alreadyRunning": True, "runId": "r-1", "nodeId": "node-1"}
    # 只有一条编排循环在途（单例注册表恰好一个键，被首轮占住）。
    assert len(plugin_host_nodes._RUN_ORCHESTRATION_KEYS) == 1
    gate.set()
    await _await_orchestration_tasks()
    assert len(worker.finalize_payloads) == 1
    assert not plugin_host_nodes._RUN_ORCHESTRATION_KEYS  # 轮次结束注册表释放
    third = await resolve_node_inspect_command(
        rt, manifest=rt.manifest, payload=payload, tenant_id=TENANT, user_id=USER, project_id=PROJECT
    )
    assert third["started"] is True  # 释放后再次触发按新轮启动（worker 状态机裁决是否受理）
    await _await_orchestration_tasks()


async def test_resolve_node_run_command_ignores_foreign_manifest() -> None:
    worker = _FakeOrchestrationWorker([])
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    rt.host = SimpleNamespace(registry={"p": SimpleNamespace(manifest=_manifest())}, entries=[], contributions=[SimpleNamespace(plugin_id="p", point="t1.client", value=_FakeWorkerInvokeClient(worker))])
    # rt.manifest 与 registry 里的 manifest 不是同一对象：fail-closed，不得误持别人的 worker。
    with pytest.raises(ServiceError) as exc_info:
        await resolve_node_inspect_command(
            rt,
            manifest=rt.manifest,
            payload={"runId": "r-1", "nodeId": "node-1", "nodeRun": {"runId": "r-1"}},
            tenant_id=TENANT,
            user_id=USER,
            project_id=PROJECT,
        )
    assert exc_info.value.code == "node_run_gateway_missing"
    assert worker.invocations == []


# ---------- WHTEST-2404 执行排队：触发钩子的排队询问 ----------


class _QueueAwareWorker(_FakeOrchestrationWorker):
    """支持 runs/queue-activate 的编排 worker 桩：其余动作沿用既有契约 fake。

    排队询问与真实 worker 的 handle_invoke 同口径：_scope 只认载荷里的 _host，缺 projectId 一律
    回 project_required——宿主钩子直接持 client.invoke，不经 dispatch 的 _host 注入（WHTEST-2517）。
    """

    def __init__(self, next_responses: list[dict[str, Any]], *, queue_response: dict[str, Any]) -> None:
        super().__init__(next_responses)
        self.queue_response = dict(queue_response)
        self.queue_payloads: list[dict[str, Any]] = []

    async def handle(self, action: str, payload: dict[str, Any], *, tenant: str = "t-1") -> dict[str, Any]:
        if action == "runs/queue-activate":
            host = payload.get("_host")
            if not (isinstance(host, dict) and host.get("tenantId") and host.get("projectId")):
                return {"ok": False, "code": "project_required", "message": "缺少项目上下文。"}
            self.queue_payloads.append(dict(payload))
            return dict(self.queue_response)
        return await super().handle(action, payload, tenant=tenant)


async def test_resolve_node_run_command_queues_when_slot_busy() -> None:
    """项目槽位被占：queue-activate 回执 queued → 钩子不启动编排，回执 queued 交确认动作透传。"""
    worker = _QueueAwareWorker(
        [],
        queue_response={"activated": False, "alreadyActive": False, "activatedRunId": "", "queued": True},
    )
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    _host_with_t1_client(rt, worker)
    result = await resolve_node_inspect_command(
        rt,
        manifest=rt.manifest,
        payload={"runId": "r-1", "nodeId": "node-1", "nodeRun": {"runId": "r-1"}},
        tenant_id=TENANT,
        user_id=USER,
        project_id=PROJECT,
    )
    assert result == {"started": False, "queued": True, "runId": "r-1", "nodeId": "node-1"}
    await asyncio.sleep(0)
    # 未启动任何编排任务；询问载荷带身份快照（键集由 identity_snapshot 定义）。
    assert not plugin_host_nodes._RUN_ORCHESTRATION_TASKS
    assert not plugin_host_nodes._RUN_ORCHESTRATION_KEYS
    assert len(worker.queue_payloads) == 1
    assert isinstance(worker.queue_payloads[0].get("identity"), dict)
    assert all(action != "runs/node-next" for action, _p in worker.invocations)
    # 询问载荷带受信 _host（WHTEST-2517）：client.invoke 不经 dispatch 注入，真实 worker 对缺
    # projectId 的询问回 project_required，会被钩子当成「询问失败」兜底直启。
    probe = worker.queue_payloads[0]
    assert probe["_host"]["tenantId"] == TENANT
    assert probe["_host"]["projectId"] == PROJECT
    assert probe["_host"]["userId"] == USER
    assert probe["runId"] == "r-1"


async def test_resolve_node_run_command_activates_queue_head_with_own_identity() -> None:
    """空闲触发激活队首（可能是更早排队的别人）：编排按队首触发者身份快照重建并登记防双启动键。"""
    worker = _QueueAwareWorker(
        [{"done": True, "status": "finished"}],
        queue_response={
            "activated": True,
            "alreadyActive": False,
            "activatedRunId": "r-0",
            "queued": False,
            "identity": {
                "userId": "u-2",
                "tenantId": TENANT,
                "role": "member",
                "displayName": "二号用户",
                "email": "u-2@example.com",
                "orgId": "",
            },
        },
    )
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    _host_with_t1_client(rt, worker)
    result = await resolve_node_inspect_command(
        rt,
        manifest=rt.manifest,
        payload={"runId": "r-1", "nodeId": "node-1", "nodeRun": {"runId": "r-1"}},
        tenant_id=TENANT,
        user_id=USER,
        project_id=PROJECT,
    )
    assert result == {"started": True, "runId": "r-0", "nodeId": "node-1"}
    # 防双启动注册的是激活目标 r-0（接力期间重复触发幂等）。
    assert (TENANT, PROJECT, "r-0") in plugin_host_nodes._RUN_ORCHESTRATION_KEYS
    await _await_orchestration_tasks()
    hosts = [payload.get("_host") for action, payload in worker.invocations if action == "runs/node-next"]
    assert hosts and hosts[0]["userId"] == "u-2" and hosts[0]["userDisplayName"] == "二号用户"
    assert len(worker.finalize_payloads) == 1
    assert not plugin_host_nodes._RUN_ORCHESTRATION_KEYS  # 轮次结束注册表释放


async def test_resolve_node_run_command_falls_back_without_queue_action() -> None:
    """worker 无 runs/queue-activate（旧版本）：询问失败按既有语义直接启动编排。"""
    worker = _FakeOrchestrationWorker([{"done": True, "status": "finished"}])
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    _host_with_t1_client(rt, worker)
    result = await resolve_node_inspect_command(
        rt,
        manifest=rt.manifest,
        payload={"runId": "r-1", "nodeId": "node-1", "nodeRun": {"runId": "r-1"}},
        tenant_id=TENANT,
        user_id=USER,
        project_id=PROJECT,
    )
    assert result == {"started": True, "runId": "r-1", "nodeId": "node-1"}
    await _await_orchestration_tasks()
    assert len(worker.finalize_payloads) == 1


async def test_materialize_node_upload_files_copies_base_file_to_node() -> None:
    """UI 自动化 upload 步骤引用的基座文件下发到节点 case_dir/files/<id>/<原名>。"""
    from wharttest_services.files import CoreFileService
    from wharttest_services.persistence import DatabasePersistenceManager

    svc = CoreFileService()
    svc.bind_persistence(DatabasePersistenceManager(None))
    meta = svc.put_bytes(
        tenant_id=TENANT,
        project_id=PROJECT,
        owner_user_id=USER,
        purpose="ui-upload",
        filename="知识库手册.docx",
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        content=b"DOC-BYTES",
    )
    other_project = svc.put_bytes(
        tenant_id=TENANT,
        project_id="p-other",
        owner_user_id=USER,
        purpose="ui-upload",
        filename="secret.txt",
        content=b"SECRET",
    )
    gateway = _FakeGateway([NODE])
    rt = _FakeRuntime({"node.exec"}, gateway)
    rt.core = SimpleNamespace(files=svc)
    steps_spec = {
        "steps": [
            {
                "action": "upload",
                "locator": {"strategy": "css", "value": "input[type=file]"},
                "fileId": meta["id"],
                "fileName": "知识库手册.docx",
            }
        ]
    }
    mapping = await plugin_host_nodes._materialize_node_upload_files(
        rt,
        node_id="node-1",
        tenant_id=TENANT,
        project_id=PROJECT,
        user_id=USER,
        steps_spec=steps_spec,
        case_dir="/home/u/work/.wharttest-node/runs/r-1/c1",
    )
    assert mapping[meta["id"]]["filename"] == "知识库手册.docx"
    assert mapping[meta["id"]]["path"].endswith(f"/files/{meta['id']}/知识库手册.docx")
    writes = [params for _nid, method, params in gateway.calls if method == "fs.write"]
    assert len(writes) == 1
    assert base64.b64decode(writes[0]["contentB64"]) == b"DOC-BYTES"
    assert writes[0]["mode"] == "0600"

    with pytest.raises(ServiceError) as excinfo:
        await plugin_host_nodes._materialize_node_upload_files(
            rt,
            node_id="node-1",
            tenant_id=TENANT,
            project_id=PROJECT,
            user_id=USER,
            steps_spec={
                "steps": [
                    {
                        "action": "upload",
                        "locator": {"strategy": "css", "value": "input[type=file]"},
                        "fileId": other_project["id"],
                        "fileName": "secret.txt",
                    }
                ]
            },
            case_dir="/home/u/work/x",
        )
    assert excinfo.value.code == "file_not_found"
