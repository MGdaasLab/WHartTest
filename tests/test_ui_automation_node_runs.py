"""节点执行模式（t-1014 切片B/E）的 worker 侧单测。

两种引擎 = 节点引擎（切片E 用户裁决：UI 自动化一律下发执行节点，基座不执行）：runs/start
提交侧校验（在线节点必填、环境地址、出站白名单 fail-closed 预检、计划帧预算）后创建
queued 记录并返回编排计划（whart-ui → kind=goal；playwright → kind=steps 携带原始步骤与
variables/secrets 透传），执行由宿主经 runs/node-next / runs/node-result /
runs/node-finalize 驱动（queued→running→逐条→finished / cancelled / halted）；
runs/node-run 为宿主 dispatch 钩子的立即确认动作；节点侧产物经 artifacts/import-chunk
分块入库（seq 从 1 起，乱序 / 超限即弃、重传从 seq 1 重来）；runs/start-goal 节点化为
单条合成用例的 goal 计划。全程无真实浏览器、无真实节点 RPC。
"""

from __future__ import annotations

import base64
import importlib.util
import sys
import time
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/


def _load_modules() -> dict[str, Any]:
    """Load ui-automation modules under isolated sys.modules aliases (same pattern as siblings)."""
    cache_key = "_wharttest_ui_automation_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        if "whart_ui_engine" not in cached:
            # An older sibling loader built the cache before whart_ui_engine existed; its worker
            # still imported the module plainly, and that instance stays consistent with it.
            leftover = sys.modules.get("whart_ui_engine")
            assert leftover is not None, "cached loader lost the whart_ui_engine module"
            cached["whart_ui_engine"] = leftover
        return cached  # type: ignore[return-value]
    prev_path = list(sys.path)
    saved: dict[str, Any] = {}
    names = (
        "redact",
        "outbound",
        "outbound_proxy",
        "store",
        "browser_engine",
        "ai_prompts",
        "script_export",
        "host_context",
        "whart_ui_engine",
        "worker",
    )
    for name in names:
        if name in sys.modules:
            saved[name] = sys.modules.pop(name)
    sys.path.insert(0, str(BACKEND_DIR))
    loaded: dict[str, Any] = {}
    try:
        for name in names:
            spec = importlib.util.spec_from_file_location(name, BACKEND_DIR / f"{name}.py")
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            loaded[name] = mod
    finally:
        sys.path[:] = prev_path
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
    sys.modules[cache_key] = loaded  # type: ignore[assignment]
    return loaded


_ONLINE_NODE = {"nodeId": "node-1", "name": "CI 测试机", "status": "online", "osName": "posix", "arch": "amd64"}
_ENV = {
    "id": "env-staging",
    "name": "Staging",
    "baseUrl": "http://127.0.0.1:8080",
    "variables": [
        {"key": "ADMIN_USER", "value": "alice"},
        {"key": "ADMIN_PASSWORD", "value": "SuperSecret99!"},
    ],
}

_OUT_RECORD = {
    "terminated_by": "model_done",
    "steps": 2,
    "trace": [
        {"step": 1, "op": "fill", "id": "e1", "label": "密码", "value": "SuperSecret99!", "ok": True, "changed": True},
        {"step": 2, "op": "done", "ok": True},
    ],
    "final_url": "http://127.0.0.1:8080/dashboard?token=SuperSecret99!",
    "elapsed_ms": 4321,
}

# steps 引擎（切片D CLI 契约）的 --out 单条结果：steps[] + 用例级 status/passed/failed/error。
_STEPS_OUT_RECORD = {
    "caseId": "case-x",
    "code": "TC-1",
    "name": "管理员正常登录",
    "status": "failed",
    "passed": 1,
    "failed": 1,
    "error": 0,
    "error_message": "",
    "durationMs": 1234,
    "finalUrl": "http://127.0.0.1:8080/dashboard?token=SuperSecret99!",
    "steps": [
        {"index": 1, "status": "passed", "message": "已打开 /login", "usedLocator": None, "locatorHealed": False, "screenshot": "", "durationMs": 300},
        {"index": 2, "status": "failed", "message": "元素未找到：密码 SuperSecret99!", "usedLocator": {"strategy": "text", "value": "登录"}, "locatorHealed": True, "screenshot": "step-02.png", "durationMs": 900},
    ],
    "screenshots": ["step-02.png"],
}

# 宿主 dispatch 钩子注入的节点命令桥（_host.nodeExec 收窄形状）：runs/node-run 原样回显。
_NODE_EXEC_BRIDGE = {"op": "run-case", "ok": True, "sessionId": "sess-1", "exitCode": 0, "timedOut": False, "message": "", "result": {}}


def _host(
    *,
    node: dict[str, Any] | None = _ONLINE_NODE,
    env: dict[str, Any] | None = _ENV,
    nodes: list[dict[str, Any]] | None = None,
    targets: list[str] | tuple[str, ...] | None = ("127.0.0.1",),
) -> dict[str, Any]:
    host: dict[str, Any] = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
    if node is not None:
        host["executionNode"] = node
    if nodes is not None:
        host["executionNodes"] = nodes
    if env is not None:
        host["environment"] = dict(env)
    if targets is not None:
        host["outboundTargets"] = list(targets)
    return host


def _runtime(tmp_path: Any, mods: dict[str, Any], *, dirname: str, **kw: Any) -> Any:
    return mods["worker"].UiAutomationRuntime(mods["store"].UiAutomationStore(tmp_path / dirname), **kw)


def _create_case(rt: Any, host: dict[str, Any], name: str = "管理员正常登录", steps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    payload = {
        "_host": host,
        "projectVersionId": "v-1",
        "name": name,
        "steps": steps
        or [
            {"no": 1, "name": "打开登录页", "action": "goto", "value": "/login"},
            {"no": 2, "name": "输入密码", "action": "fill", "value": "{{ADMIN_PASSWORD}}"},
            {"no": 3, "name": "点击登录", "action": "click"},
        ],
    }
    res = rt.handle_invoke("cases/create", payload)
    assert res["ok"] is True, res
    return res["item"]


def _start_node_run(rt: Any, host: dict[str, Any], case_ids: list[str], **extra: Any) -> dict[str, Any]:
    payload = {
        "_host": host,
        "projectVersionId": "v-1",
        "caseIds": case_ids,
        "nodeId": _ONLINE_NODE["nodeId"],
        "environmentId": _ENV["id"],
        "engine": "whart-ui",
    }
    payload.update(extra)
    res = rt.handle_invoke("runs/start", payload)
    assert res["ok"] is True, res
    return res


def _wait_finished(rt: Any, host: dict[str, Any], run_id: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        got = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})
        last = got["item"]
        if last["status"] in ("done", "failed", "cancelled"):
            return last
        time.sleep(0.02)
    raise AssertionError(f"run did not finish in time: {last.get('status')}")


# ---------- runs/start 双模式：提交侧校验 ----------


def test_whart_ui_start_requires_online_node(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-gate")
    host = _host()
    case = _create_case(rt, host)
    base = {"projectVersionId": "v-1", "caseIds": [case["id"]], "environmentId": _ENV["id"], "engine": "whart-ui"}
    no_node = rt.handle_invoke("runs/start", {"_host": _host(node=None), **base})
    assert no_node["ok"] is False and no_node["code"] == "node_missing", no_node
    offline = rt.handle_invoke(
        "runs/start",
        {"_host": _host(node=dict(_ONLINE_NODE, status="offline")), **base, "nodeId": _ONLINE_NODE["nodeId"]},
    )
    assert offline["ok"] is False and offline["code"] == "node_offline", offline
    # 提交被拒不创建执行记录
    assert rt.store.list_runs("t-1", "p-ui")["total"] == 0
    # playwright 引擎同样必选节点（t-1014 切片E：基座不再执行用例）。
    pw_no_node = rt.handle_invoke(
        "runs/start",
        {
            "_host": _host(node=None),
            "projectVersionId": "v-1",
            "caseIds": [case["id"]],
            "environmentId": _ENV["id"],
            "engine": "playwright",
        },
    )
    assert pw_no_node["ok"] is False and pw_no_node["code"] == "node_missing", pw_no_node
    assert rt.store.list_runs("t-1", "p-ui")["total"] == 0


def test_runs_start_deduplicates_overlapping_suite_and_case_ids(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-dedup")
    host = _host()
    case1 = _create_case(rt, host, name="用例一")
    case2 = _create_case(rt, host, name="用例二")
    suite = rt.handle_invoke(
        "suites/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": "回归套件",
            "caseIds": [case1["id"], case1["id"], case2["id"]],
        },
    )
    assert suite["ok"] is True, suite
    suite_id = suite["item"]["id"]

    res = _start_node_run(
        rt,
        host,
        [case2["id"], case1["id"], case2["id"]],
        suiteIds=[suite_id],
    )
    plan_case_ids = [item["caseId"] for item in res["plan"]]
    assert plan_case_ids == [case1["id"], case2["id"]]
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": res["runId"]})["item"]
    assert run["total"] == 2


def test_whart_ui_start_outbound_whitelist_precheck(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-outbound")
    host = _host()
    case = _create_case(rt, host)
    ok = _start_node_run(rt, host, [case["id"]])
    assert ok["mode"] == "node" and ok["plan"][0]["url"] == "http://127.0.0.1:8080"
    run_id = ok["runId"]
    # 白名单不含目标地址：提交即拒（fail-closed），不创建第二条记录
    denied = rt.handle_invoke(
        "runs/start",
        {
            "_host": _host(targets=("203.0.113.0/24",)),
            "projectVersionId": "v-1",
            "caseIds": [case["id"]],
            "nodeId": _ONLINE_NODE["nodeId"],
            "environmentId": _ENV["id"],
            "engine": "whart-ui",
        },
    )
    assert denied["ok"] is False and denied["code"] == "target_not_allowed", denied
    # 白名单缺失 / 为空 = 全拒（fail-closed 口径同本地引擎）
    empty = rt.handle_invoke(
        "runs/start",
        {
            "_host": _host(targets=()),
            "projectVersionId": "v-1",
            "caseIds": [case["id"]],
            "nodeId": _ONLINE_NODE["nodeId"],
            "environmentId": _ENV["id"],
            "engine": "whart-ui",
        },
    )
    assert empty["ok"] is False and empty["code"] == "target_not_allowed", empty
    assert rt.store.list_runs("t-1", "p-ui")["total"] == 1
    # 清理：取消首条 queued 记录，避免影响后续用例（本项目单活动执行约束）
    rt.handle_invoke("runs/cancel", {"_host": host, "runId": run_id})
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})


def test_whart_ui_start_plan_frame_budget(tmp_path: Any, monkeypatch: Any) -> None:
    mods = _load_modules()
    worker_mod = mods["worker"]
    rt = _runtime(tmp_path, mods, dirname="ua-node-frame")
    host = _host()
    case = _create_case(rt, host)  # 先建用例：调小帧预算后 cases/create 响应也过不了 _fit_frame
    monkeypatch.setattr(worker_mod, "MAX_FRAME_BYTES", 400)
    res = rt.handle_invoke(
        "runs/start",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "caseIds": [case["id"]],
            "nodeId": _ONLINE_NODE["nodeId"],
            "environmentId": _ENV["id"],
            "engine": "whart-ui",
        },
    )
    assert res["ok"] is False and res["code"] == "result_too_large", res
    assert rt.store.list_runs("t-1", "p-ui")["total"] == 0  # 不留悬空 queued 记录


def _start_steps_run(rt: Any, host: dict[str, Any], case_ids: list[str], **extra: Any) -> dict[str, Any]:
    payload = {
        "_host": host,
        "projectVersionId": "v-1",
        "caseIds": case_ids,
        "nodeId": _ONLINE_NODE["nodeId"],
        "environmentId": _ENV["id"],
        "engine": "playwright",
    }
    payload.update(extra)
    res = rt.handle_invoke("runs/start", payload)
    assert res["ok"] is True, res
    return res


def test_playwright_start_requires_node_and_builds_steps_plan(tmp_path: Any) -> None:
    """切片E：playwright 引擎同样必选节点；计划项 kind=steps 携带原始步骤与 variables/secrets。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-pw-node")
    host = _host()
    case = _create_case(
        rt,
        host,
        name="只点一下",
        steps=[
            {"no": 1, "name": "打开登录页", "action": "goto", "value": "/login"},
            {"no": 2, "name": "输入密码", "action": "fill", "value": "{{ADMIN_PASSWORD}}"},
        ],
    )
    started = _start_steps_run(rt, host, [case["id"]])
    assert started["mode"] == "node" and started["item"]["engine"] == "playwright"
    item = started["plan"][0]
    assert item["kind"] == "steps"
    spec = item["stepsSpec"]
    assert spec["caseId"] == case["id"] and spec["code"] == case["code"] and spec["name"] == case["name"]
    assert spec["baseUrl"] == "http://127.0.0.1:8080"
    # variables/secrets 与 goal 口径同源渲染前透传；原始步骤对象原样下发。
    assert spec["variables"]["ADMIN_PASSWORD"] == "SuperSecret99!"
    assert "SuperSecret99!" in spec["secrets"]
    assert [s["action"] for s in spec["steps"]] == ["goto", "fill"]
    assert spec["steps"][1]["value"] == "{{ADMIN_PASSWORD}}"
    # 编排循环照常接单：node-next 下发 kind=steps + stepsSpec（不含内部 _secrets）。
    first = rt.handle_invoke("runs/node-next", {"_host": host, "runId": started["runId"]})
    assert first["done"] is False and first["case"]["kind"] == "steps", first
    assert first["case"]["stepsSpec"]["baseUrl"] == "http://127.0.0.1:8080"
    assert "_secrets" not in first["case"] and "_landingUrl" not in first["case"]


def test_node_steps_result_mapping_sweep_and_shots(tmp_path: Any) -> None:
    """切片E：node-result(kind=steps) 把 CLI steps[] 映射为平台步骤结果（sweep / 截图回流 / 失败语义）。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-steps-map")
    host = _host()
    case = _create_case(rt, host, name="管理员正常登录")
    started = _start_steps_run(rt, host, [case["id"]])
    run_id = started["runId"]
    rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    res = rt.handle_invoke(
        "runs/node-result",
        {
            "_host": host,
            "runId": run_id,
            "caseId": case["id"],
            "exitCode": 1,
            "timedOut": False,
            "message": "节点 whart-ui steps 执行失败（exit 1）。\n节点输出：密码 SuperSecret99! 风险",
            "outRecord": _STEPS_OUT_RECORD,
            "durationMs": 1300,
            "caseStatus": "failed",
            "screenshotArtifactIds": ["art-2"],
            "screenshots": [
                {"artifactId": "art-2", "name": "whart-ui-01-step_02.png", "srcName": "step-02.png"}
            ],
        },
    )
    assert res["ok"] is True, res
    rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    row = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]["results"][0]
    assert row["status"] == "failed"
    # 步骤逐条映射：状态 / 定位修复 / 使用定位器 / 时长。
    assert len(row["steps"]) == 2
    assert row["steps"][0]["status"] == "passed" and row["steps"][0]["no"] == 1
    assert row["steps"][1]["status"] == "failed" and row["steps"][1]["durationMs"] == 900
    assert row["steps"][1]["locatorHealed"] is True
    assert row["steps"][1]["usedLocator"] == {"strategy": "text", "value": "登录"}
    # screenshot 文件名按 srcName 基名映射回 import-chunk 回流的 artifactId。
    assert row["steps"][1]["screenshotId"] == "art-2" and row["steps"][0]["screenshotId"] == ""
    assert row["screenshotId"] == "art-2" and row["screenshotIds"] == ["art-2"]
    # message 过 sweep_secrets；URL 过 redact_url（敏感 query 掩码）。
    assert "密码 ****** 风险" in row["message"].split("输出：")[-1]
    assert "token=******" in row["message"]
    assert row["lastUrl"].startswith("http://127.0.0.1:8080/dashboard")
    assert "SuperSecret99!" not in row["lastUrl"]
    # 命令行段为 steps 口径。
    assert row["message"].startswith("命令：whart-ui steps --steps-file")


def test_node_steps_old_cli_falls_to_error_and_run_continues(tmp_path: Any) -> None:
    """探测不到 steps 能力的节点：该用例落 error（可读文案），同轮其余用例继续。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-steps-oldcli")
    host = _host()
    c1 = _create_case(rt, host, name="第一条")
    c2 = _create_case(rt, host, name="第二条")
    started = _start_steps_run(rt, host, [c1["id"], c2["id"]])
    run_id = started["runId"]
    first = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert first["case"]["caseId"] == c1["id"]
    rt.handle_invoke(
        "runs/node-result",
        {
            "_host": host,
            "runId": run_id,
            "caseId": c1["id"],
            "exitCode": -1,
            "timedOut": False,
            "message": "节点 CLI 版本过旧，不支持步骤模式。",
            "outRecord": None,
            "durationMs": 0,
            "caseStatus": "error",
        },
    )
    # 未开失败即停：同轮其余用例继续。
    second = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert second["done"] is False and second["case"]["caseId"] == c2["id"]
    rt.handle_invoke(
        "runs/node-result",
        {"_host": host, "runId": run_id, "caseId": c2["id"], "exitCode": 0, "timedOut": False, "durationMs": 100, "caseStatus": "passed"},
    )
    done = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert done["done"] is True and done["status"] == "finished"
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]
    assert run["error"] == 1 and run["passed"] == 1 and run["failed"] == 0
    row1 = run["results"][0]
    assert row1["status"] == "error" and "节点 CLI 版本过旧，不支持步骤模式" in row1["message"]
    assert row1["steps"] == []


def test_node_steps_error_triggers_stop_on_fail(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-steps-halt")
    host = _host()
    c1 = _create_case(rt, host, name="第一条")
    c2 = _create_case(rt, host, name="第二条")
    started = _start_steps_run(rt, host, [c1["id"], c2["id"]], stopOnFail=True)
    run_id = started["runId"]
    rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    rt.handle_invoke(
        "runs/node-result",
        {
            "_host": host,
            "runId": run_id,
            "caseId": c1["id"],
            "exitCode": -1,
            "timedOut": False,
            "message": "节点 CLI 版本过旧，不支持步骤模式。",
            "durationMs": 0,
            "caseStatus": "error",
        },
    )
    nxt = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert nxt["done"] is True and nxt["status"] == "halted"
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]
    assert run["error"] == 1 and run["skipped"] == 1 and run["results"][1]["status"] == "skipped"
    assert "前置用例失败" in run["results"][1]["message"]


# ---------- 节点编排状态机 ----------


def test_node_state_machine_success(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-fsm")
    host = _host()
    c1 = _create_case(rt, host)
    c2 = _create_case(rt, host, name="第二条")
    started = _start_node_run(rt, host, [c1["id"], c2["id"]])
    run_id = started["runId"]
    # 首次接单：queued → running，逐条下发计划
    first = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert first["ok"] is True and first["done"] is False, first
    case1 = first["case"]
    assert case1["caseId"] == c1["id"] and case1["url"] == "http://127.0.0.1:8080"
    assert case1["headed"] is False and isinstance(case1["timeoutMs"], int) and case1["timeoutMs"] > 0
    assert case1["goal"].startswith("测试目标：管理员正常登录")
    assert "SuperSecret99!" in case1["goal"]  # 变量已渲染（明文凭据仅经 T1 通道传输）
    got = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})
    assert got["item"]["status"] == "running"
    acc = rt.handle_invoke(
        "runs/node-result",
        {"_host": host, "runId": run_id, "caseId": c1["id"], "exitCode": 0, "timedOut": False, "message": "ok", "durationMs": 1200},
    )
    assert acc["ok"] is True and acc["accepted"] is True, acc
    got = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})
    assert got["item"]["passed"] == 1 and got["item"]["failed"] == 0  # 进度已落库
    second = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert second["done"] is False and second["case"]["caseId"] == c2["id"]
    rt.handle_invoke(
        "runs/node-result",
        {"_host": host, "runId": run_id, "caseId": c2["id"], "exitCode": 0, "timedOut": False, "message": "", "outRecord": _OUT_RECORD, "durationMs": 3000, "screenshotArtifactIds": ["art-1", "art-2"]},
    )
    done = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert done["done"] is True and done["status"] == "finished"
    fin = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    assert fin["ok"] is True and fin["finished"] is True
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]
    assert run["status"] == "done" and run["passed"] == 2 and run["failed"] == 0
    assert run["total"] == 2 and len(run["results"]) == 2
    row = run["results"][1]
    # --out 轨迹 / 截图按本地引擎口径适配为任务级结果
    assert row["status"] == "passed" and row["screenshotId"] == "art-2"
    assert row["screenshotIds"] == ["art-1", "art-2"]
    assert "1. 填写 「密码」值=SuperSecret99!（已变更） -> 成功" in row["message"]
    assert "模型侧耗时 4321 ms" in row["message"] and "目标：" in row["message"]
    # 终态后注册表已移除：再次编排按不存在拒绝
    again = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert again["ok"] is False and again["code"] == "not_found"


def test_node_result_out_of_order_rejected(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-order")
    host = _host()
    case = _create_case(rt, host)
    started = _start_node_run(rt, host, [case["id"]])
    run_id = started["runId"]
    # 未接单先回传：拒绝
    early = rt.handle_invoke(
        "runs/node-result", {"_host": host, "runId": run_id, "caseId": case["id"], "exitCode": 0}
    )
    assert early["ok"] is False and early["code"] == "invalid_input", early
    rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    # 错序（caseId 与接单不一致）：拒绝
    wrong = rt.handle_invoke(
        "runs/node-result", {"_host": host, "runId": run_id, "caseId": "case-other", "exitCode": 0}
    )
    assert wrong["ok"] is False and wrong["code"] == "invalid_input", wrong


def test_node_result_redaction_and_timeout(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-adapt")
    host = _host()
    case = _create_case(rt, host)
    started = _start_node_run(rt, host, [case["id"]])
    run_id = started["runId"]
    rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    res = rt.handle_invoke(
        "runs/node-result",
        {
            "_host": host,
            "runId": run_id,
            "caseId": case["id"],
            "exitCode": None,
            "timedOut": True,
            "message": "密码 SuperSecret99! 泄漏风险",
            "outRecord": _OUT_RECORD,
            "durationMs": 60000,
        },
    )
    assert res["ok"] is True, res
    nxt = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert nxt["done"] is True and nxt["status"] == "finished"
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    row = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]["results"][0]
    assert row["status"] == "failed"
    assert "whart-ui 执行超时（单用例上限" in row["message"]
    # URL 过 redact_url（敏感 query 掩码）、输出回显过 sweep_secrets；目标段按裁决保持明文
    assert "token=******" in row["message"]
    assert row["lastUrl"].startswith("http://127.0.0.1:8080/dashboard")
    assert "SuperSecret99!" not in row["lastUrl"]
    assert "SuperSecret99!" not in row["message"].split("输出：")[-1]
    assert "密码 ****** 泄漏风险" in row["message"].split("输出：")[-1]


def test_node_cancel_mid_run(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-cancel")
    host = _host()
    c1 = _create_case(rt, host)
    c2 = _create_case(rt, host, name="第二条")
    started = _start_node_run(rt, host, [c1["id"], c2["id"]])
    run_id = started["runId"]
    first = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert first["done"] is False
    cancelled = rt.handle_invoke("runs/cancel", {"_host": host, "runId": run_id})
    assert cancelled["ok"] is True, cancelled
    # 节点模式取消立即落库终态（WHEST-2136）：页面轮询当即看到「已取消」；宿主编排循环
    # 在下一次 node-next 收到 done:cancelled 后走完协议，未跑用例由收尾补 skipped 行。
    got = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})
    assert got["item"]["status"] == "cancelled"
    nxt = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert nxt["done"] is True and nxt["status"] == "cancelled"
    fin = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    assert fin["ok"] is True
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]
    assert run["status"] == "cancelled" and run["skipped"] == 2
    assert [row["status"] for row in run["results"]] == ["skipped", "skipped"]
    assert all("执行已取消" in row["message"] for row in run["results"])


def test_node_stop_on_fail_halts_and_marks_goal_stale(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-halt")
    host = _host()
    c1 = _create_case(rt, host)
    c2 = _create_case(rt, host, name="第二条")
    upd = rt.handle_invoke("cases/update", {"_host": host, "id": c1["id"], "whartUiGoal": "打开登录页并登录"})
    assert upd["ok"] is True, upd
    started = _start_node_run(rt, host, [c1["id"], c2["id"]], stopOnFail=True)
    run_id = started["runId"]
    first = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert first["case"]["goal"] == "打开登录页并登录"  # 存储目标优先于拍平（t-970 同口径）
    rt.handle_invoke(
        "runs/node-result",
        {"_host": host, "runId": run_id, "caseId": c1["id"], "exitCode": 2, "timedOut": False, "message": "boom", "durationMs": 500},
    )
    nxt = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert nxt["done"] is True and nxt["status"] == "halted"
    fin = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    assert fin["ok"] is True
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]
    assert run["status"] == "done" and run["failed"] == 1 and run["skipped"] == 1
    assert run["results"][1]["status"] == "skipped"
    assert "前置用例失败" in run["results"][1]["message"]
    # 失败且有存储目标 → 收尾把目标置过期（文本保留）
    case_now = rt.handle_invoke("cases/get", {"_host": host, "id": c1["id"]})["item"]
    assert case_now["whartUiGoalStale"] is True
    assert case_now["whartUiGoal"] == "打开登录页并登录"


def test_node_finalize_marks_unreported_and_is_idempotent(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-final")
    host = _host()
    case = _create_case(rt, host)
    # 报错收尾：failed + error_message
    started = _start_node_run(rt, host, [case["id"]])
    fin = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": started["runId"], "error": "节点 CLI 崩溃"})
    assert fin["ok"] is True
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": started["runId"]})["item"]
    assert run["status"] == "failed" and "节点 CLI 崩溃" in run["errorMessage"]
    assert run["skipped"] == 1 and run["results"][0]["message"] == "执行已中止"
    # 重复收尾幂等：不改已有终态
    fin2 = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": started["runId"]})
    assert fin2["ok"] is True
    run2 = rt.handle_invoke("runs/get", {"_host": host, "runId": started["runId"]})["item"]
    assert run2["status"] == "failed"
    # 在途未回传（无取消 / 无失败即停）：done + skipped（节点未回传该用例结果）
    started2 = _start_node_run(rt, host, [case["id"]])
    rt.handle_invoke("runs/node-next", {"_host": host, "runId": started2["runId"]})
    fin3 = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": started2["runId"]})
    assert fin3["ok"] is True
    run3 = rt.handle_invoke("runs/get", {"_host": host, "runId": started2["runId"]})["item"]
    assert run3["status"] == "done" and run3["skipped"] == 1
    assert "节点未回传该用例结果" in run3["results"][0]["message"]


# ---------- runs/node-run 触发确认（t-1018 收尾衔接） ----------


def test_node_run_trigger_ack_fail_closed_and_idempotent(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-run-ack")
    host = _host()
    case = _create_case(rt, host)
    started = _start_node_run(rt, host, [case["id"]])
    run_id = started["runId"]
    host_bridge = {**host, "nodeExec": dict(_NODE_EXEC_BRIDGE)}
    payload = {
        "_host": host_bridge,
        "runId": run_id,
        "nodeId": _ONLINE_NODE["nodeId"],
        "nodeRun": {"runId": run_id},
    }
    ack = rt.handle_invoke("runs/node-run", payload)
    assert ack["ok"] is True and ack["nodeRun"]["op"] == "run-case", ack
    # 重复触发（宿主单例注册表幂等之外，worker 确认可重入）
    ack2 = rt.handle_invoke("runs/node-run", payload)
    assert ack2["ok"] is True and ack2["nodeRun"]["op"] == "run-case"
    # 宿主未注入 nodeExec（T1 通道缺失已被宿主 503 拦截；防御口径回 null）
    ack3 = rt.handle_invoke("runs/node-run", {"_host": host, "runId": run_id, "nodeRun": {"runId": run_id}})
    assert ack3["ok"] is True and ack3["nodeRun"] is None
    # 不存在的 run：not_found
    ghost = rt.handle_invoke("runs/node-run", {"_host": host_bridge, "runId": "run-none"})
    assert ghost["ok"] is False and ghost["code"] == "not_found", ghost
    # 跨项目：not_found（不泄露存在性）
    other = rt.handle_invoke(
        "runs/node-run", {"_host": {**host_bridge, "projectId": "p-other"}, "runId": run_id}
    )
    assert other["ok"] is False and other["code"] == "not_found", other
    # 已收尾 → invalid_state
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    done_trigger = rt.handle_invoke("runs/node-run", payload)
    assert done_trigger["ok"] is False and done_trigger["code"] == "invalid_state", done_trigger
    assert "已结束" in done_trigger["message"]
    # playwright 引擎已是节点引擎（切片E）：绕过 runs/start 直造的记录没有编排会话，
    # fail-closed 按不存在拒绝（不泄露记录状态）。
    pw_run = rt.store.create_run(
        "t-1", "p-ui", "v-1",
        name="pw", environment=None, node=None, case_ids=[], suite_ids=[], total=1, headless=True, actor="u-1", engine="playwright",
    )
    pw_trigger = rt.handle_invoke("runs/node-run", {"_host": host_bridge, "runId": pw_run["id"]})
    assert pw_trigger["ok"] is False and pw_trigger["code"] == "not_found", pw_trigger


def test_node_actions_registered_in_manifest() -> None:
    """清单登记 node 系列动作与 artifacts/import-chunk（project.write，与 runs/start 同口径）。"""
    mods = _load_modules()
    raw = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    perms = raw["entry"]["actionPermissions"]
    for action in (
        "runs/node-next",
        "runs/node-result",
        "runs/node-finalize",
        "runs/node-run",
        "runs/queue-activate",
        "artifacts/import-chunk",
    ):
        assert perms.get(action) == "plugin.data.write", action
        assert action in set(mods["worker"]._HANDLERS), action


# ---------- artifacts/import-chunk 分块入库 ----------


def _chunk(rt: Any, host: dict[str, Any], run_id: str, name: str, seq: int, total: int, raw: bytes) -> dict[str, Any]:
    return rt.handle_invoke(
        "artifacts/import-chunk",
        {
            "_host": host,
            "runId": run_id,
            "name": name,
            "mime": "image/png",
            "seq": seq,
            "total": total,
            "contentB64": base64.b64encode(raw).decode("ascii"),
        },
    )


def test_artifacts_import_chunk_assembles_and_stores(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-chunk")
    host = _host()
    case = _create_case(rt, host)
    started = _start_node_run(rt, host, [case["id"]])
    run_id = started["runId"]
    data = (b"A" * 40000) + (b"B" * 50000)
    first = _chunk(rt, host, run_id, "shot-1.png", 1, 2, data[:40000])
    assert first["ok"] is True and first["done"] is False and first["received"] == 1, first
    last = _chunk(rt, host, run_id, "shot-1.png", 2, 2, data[40000:])
    assert last["ok"] is True and "artifactId" in last, last
    art = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": last["artifactId"]})
    assert art["ok"] is True and art["mimeType"] == "image/png"
    assert base64.b64decode(art["dataBase64"]) == data


def test_artifacts_import_chunk_discards_on_any_anomaly(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-chunk-bad")
    host = _host()
    case = _create_case(rt, host)
    started = _start_node_run(rt, host, [case["id"]])
    run_id = started["runId"]
    data = b"XY" * 20000
    # 乱序：期望 seq 1 时收到 seq 2 → 拒绝；重传从 seq 1 重新开始后可完整入库
    bad_order = _chunk(rt, host, run_id, "shot.png", 2, 2, data)
    assert bad_order["ok"] is False and bad_order["code"] == "invalid_input", bad_order
    first = _chunk(rt, host, run_id, "shot.png", 1, 2, data[:20000])
    assert first["ok"] is True
    # 元信息不一致（total 变化）→ 拒绝并丢弃半截
    mismatch = rt.handle_invoke(
        "artifacts/import-chunk",
        {"_host": host, "runId": run_id, "name": "shot.png", "mime": "image/png", "seq": 2, "total": 3, "contentB64": base64.b64encode(data[20000:]).decode("ascii")},
    )
    assert mismatch["ok"] is False and mismatch["code"] == "invalid_input"
    # 丢弃后重传从 seq 1 重新开始 → 完整入库
    again1 = _chunk(rt, host, run_id, "shot.png", 1, 2, data[:20000])
    assert again1["ok"] is True
    again2 = _chunk(rt, host, run_id, "shot.png", 2, 2, data[20000:])
    assert again2["ok"] is True and "artifactId" in again2
    # 单块超限（base64 > 600KB）→ 拒绝
    oversize = rt.handle_invoke(
        "artifacts/import-chunk",
        {"_host": host, "runId": run_id, "name": "big.png", "mime": "image/png", "seq": 1, "total": 1, "contentB64": "A" * (600 * 1024 + 1)},
    )
    assert oversize["ok"] is False and oversize["code"] == "invalid_input", oversize
    # 非法 base64 → 拒绝
    garbled = rt.handle_invoke(
        "artifacts/import-chunk",
        {"_host": host, "runId": run_id, "name": "bad.png", "mime": "image/png", "seq": 1, "total": 1, "contentB64": "not-base64!!!"},
    )
    assert garbled["ok"] is False and garbled["code"] == "invalid_input", garbled
    # 组装总量超产物库单文件上限（550KB）→ 整笔拒绝
    huge = rt.handle_invoke(
        "artifacts/import-chunk",
        {"_host": host, "runId": run_id, "name": "huge.png", "mime": "image/png", "seq": 1, "total": 2, "contentB64": base64.b64encode(b"Z" * (300 * 1024)).decode("ascii")},
    )
    assert huge["ok"] is True
    over = rt.handle_invoke(
        "artifacts/import-chunk",
        {"_host": host, "runId": run_id, "name": "huge.png", "mime": "image/png", "seq": 2, "total": 2, "contentB64": base64.b64encode(b"Z" * (300 * 1024)).decode("ascii")},
    )
    assert over["ok"] is False and over["code"] == "artifact_too_large", over


def test_artifacts_import_chunk_fail_closed_on_scope(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-chunk-scope")
    host = _host()
    case = _create_case(rt, host)
    started = _start_node_run(rt, host, [case["id"]])
    # 跨项目 / 不存在的 run：一律 not_found（不泄露存在性）
    other = _chunk(rt, {**_host(), "projectId": "p-other"}, started["runId"], "s.png", 1, 1, b"x")
    assert other["ok"] is False and other["code"] == "not_found", other
    ghost = _chunk(rt, host, "run-none", "s.png", 1, 1, b"x")
    assert ghost["ok"] is False and ghost["code"] == "not_found", ghost


# ---------- status 在线节点摘要 ----------


def test_status_reports_online_node_count(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-status")
    nodes = [
        {"nodeId": "n1", "name": "A", "status": "online"},
        {"nodeId": "n2", "name": "B", "status": "offline"},
        {"nodeId": "n3", "name": "C", "status": "online"},
    ]
    res = rt.handle_invoke("status", {"_host": _host(nodes=nodes, env=None, targets=None, node=None)})
    assert res["ok"] is True and res["onlineNodeCount"] == 2, res
    empty = rt.handle_invoke("status", {"_host": _host(env=None, targets=None, node=None)})
    assert empty["ok"] is True and empty["onlineNodeCount"] == 0


def test_node_cancel_before_start_finalizes_immediately(tmp_path: Any) -> None:
    """尚未进入 runs/node-next 的 queued 记录取消时立刻落库 cancelled 并释放单活名额。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-cancel-queued")
    host = _host()
    c1 = _create_case(rt, host)
    started = _start_node_run(rt, host, [c1["id"]])
    run_id = started["runId"]

    cancelled = rt.handle_invoke("runs/cancel", {"_host": host, "runId": run_id})
    assert cancelled["ok"] is True, cancelled
    assert cancelled["item"]["status"] == "cancelled"
    assert run_id not in rt._node_runs

    # 取消后延迟到达的 node-next / node-run 不会把已取消记录重新拉起
    late_next = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert late_next["ok"] is False and late_next["code"] == "not_found"

    # 单活名额已释放：可立即发起下一轮执行
    second = _start_node_run(rt, host, [c1["id"]])
    assert second["ok"] is True and second["runId"] != run_id


def test_node_start_timeout_sweeps_stale_queued_run(tmp_path: Any) -> None:
    """queued 记录超过启动窗口仍未进入 runs/node-next 时自动按 failed 收口并释放名额。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-queued-timeout")
    host = _host()
    c1 = _create_case(rt, host)
    started = _start_node_run(rt, host, [c1["id"]])
    run_id = started["runId"]

    # 模拟创建于启动超时窗口之前
    rt._node_runs[run_id].created_at_mono -= mods["worker"].NODE_RUN_START_TIMEOUT_SECONDS + 1.0

    listed = rt.handle_invoke("runs/list", {"_host": host, "projectVersionId": "v-1"})
    assert listed["ok"] is True
    row = next(item for item in listed["items"] if item["id"] == run_id)
    assert row["status"] == "failed"
    assert run_id not in rt._node_runs

    got = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})
    assert got["item"]["status"] == "failed"
    assert "超时" in got["item"]["errorMessage"]

    # 单活名额已释放：可直接重新发起执行
    second = _start_node_run(rt, host, [c1["id"]])
    assert second["ok"] is True and second["runId"] != run_id

# ---------- WHTEST-2404 执行排队：排队 / 激活 / 链式交接 ----------


def test_second_run_queues_instead_of_rejecting(tmp_path: Any) -> None:
    """同项目已有执行时第二个发起不再被拒绝：以 queued 状态按 FIFO 排队等待。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-queue-basic")
    host = _host()
    case = _create_case(rt, host)
    first = _start_node_run(rt, host, [case["id"]])
    assert first["queued"] is False, first
    second = _start_node_run(rt, host, [case["id"]], name="第二条")
    assert second["queued"] is True, second
    runs = rt.store.list_runs("t-1", "p-ui")
    assert sorted(str(item["status"]) for item in runs["items"]) == ["queued", "queued"]
    # 激活注册表里只有首条；第二条只在排队队列里持有完整计划（含内存态）。
    assert set(rt._node_runs) == {first["runId"]}
    pending = rt._pending_runs[("t-1", "p-ui")]
    assert [state.run_id for state in pending] == [second["runId"]]
    assert pending[0].plan, "排队项必须持有完整计划（激活时零重建）"


def test_node_run_trigger_ack_keeps_queue_receipt_through_host_scope(tmp_path: Any) -> None:
    """WHTEST-2517：宿主触发回执经 _host.nodeExec 进 worker 后，排队标记与激活目标必须还在。

    回执按触发回执形状收窄（不是抓取桥形状）：排队中的执行 → queued=true；激活态执行 +
    started 回执 → 正常确认；激活目标是别的 run → 同样算排队。收窄仍是白名单，fail-closed 不变。
    """
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-run-ack-queue")
    host = _host()
    case = _create_case(rt, host)
    first = _start_node_run(rt, host, [case["id"]])
    second = _start_node_run(rt, host, [case["id"]], name="第二条")
    node_id = _ONLINE_NODE["nodeId"]

    def trigger(run_id: str, receipt: dict[str, Any]) -> dict[str, Any]:
        # 与 dispatch 同口径：钩子回执原样放进 _host.nodeExec，由 worker 的 _scope 收窄后才被读取。
        return rt.handle_invoke(
            "runs/node-run",
            {
                "_host": {**host, "nodeExec": receipt},
                "runId": run_id,
                "nodeId": node_id,
                "nodeRun": {"runId": run_id},
            },
        )

    # 项目槽位被占：钩子回执 queued，确认动作必须回 queued（旧实现把它收窄成抓取桥形状，
    # queued / runId 全丢，排队中的执行被按 not_found 拒绝）。
    queued_ack = trigger(
        second["runId"], {"started": False, "queued": True, "runId": second["runId"], "nodeId": node_id}
    )
    assert queued_ack["ok"] is True and queued_ack["queued"] is True, queued_ack
    assert queued_ack["nodeRun"] == {
        "started": False,
        "alreadyRunning": False,
        "queued": True,
        "runId": second["runId"],
        "nodeId": node_id,
    }
    # 收窄仍是白名单：回执里夹带的任何其它键不进响应。
    leaky = trigger(
        second["runId"],
        {
            "started": False,
            "queued": True,
            "runId": second["runId"],
            "nodeId": node_id,
            "identity": {"userId": "u-9"},
            "goal": "不该透出的目标",
        },
    )
    assert "identity" not in leaky["nodeRun"] and "goal" not in leaky["nodeRun"]
    # 确认动作只读：排队记录原样留在队列里，不激活、不改状态。
    assert set(rt._node_runs) == {first["runId"]}
    assert [state.run_id for state in rt._pending_runs[("t-1", "p-ui")]] == [second["runId"]]
    assert rt.store.get_run("t-1", "p-ui", second["runId"])["status"] == "queued"

    # 激活态执行 + started 回执（钩子确认本 run 的编排已启动）：正常确认，不算排队。
    started_ack = trigger(first["runId"], {"started": True, "runId": first["runId"], "nodeId": node_id})
    assert started_ack["ok"] is True and started_ack["queued"] is False, started_ack
    assert started_ack["nodeRun"]["started"] is True and started_ack["nodeRun"]["runId"] == first["runId"]

    # 激活目标是别的 run（队首被激活）：本次触发的 run 仍在排队 → 同样回 queued。
    head_ack = trigger(second["runId"], {"started": True, "runId": first["runId"], "nodeId": node_id})
    assert head_ack["ok"] is True and head_ack["queued"] is True, head_ack

    # fail-closed 不变：排队中的执行被回执说成「自己已启动」——没有编排态，按不存在拒绝。
    ghost = trigger(second["runId"], {"started": True, "runId": second["runId"], "nodeId": node_id})
    assert ghost["ok"] is False and ghost["code"] == "not_found", ghost
    # 抓取桥回执（nodeInspect）仍按原形状收窄，不受触发回执分支影响。
    inspect_ack = rt.handle_invoke(
        "runs/node-run",
        {"_host": {**host, "nodeExec": {**_NODE_EXEC_BRIDGE, "message": "m" * 700}}, "runId": first["runId"]},
    )
    assert inspect_ack["ok"] is True and inspect_ack["nodeRun"]["op"] == "run-case", inspect_ack
    assert set(inspect_ack["nodeRun"]) == {
        "op",
        "ok",
        "sessionId",
        "exitCode",
        "timedOut",
        "message",
        "result",
    }


def test_run_queue_limit_rejects_overflow(tmp_path: Any, monkeypatch: Any) -> None:
    """在途记录达 RUN_QUEUE_LIMIT 后继续发起按 run_queue_full 可读拒绝，不再静默堆积。"""
    mods = _load_modules()
    monkeypatch.setattr(mods["store"], "RUN_QUEUE_LIMIT", 1)
    rt = _runtime(tmp_path, mods, dirname="ua-node-queue-cap")
    host = _host()
    case = _create_case(rt, host)
    first = _start_node_run(rt, host, [case["id"]])
    overflow = rt.handle_invoke(
        "runs/start",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "caseIds": [case["id"]],
            "nodeId": _ONLINE_NODE["nodeId"],
            "environmentId": _ENV["id"],
            "engine": "whart-ui",
        },
    )
    assert overflow["ok"] is False and overflow["code"] == "run_queue_full", overflow
    assert "排队已达上限" in overflow["message"]
    assert rt.store.list_runs("t-1", "p-ui")["total"] == 1
    # 首条取消后名额释放，可再次发起。
    rt.handle_invoke("runs/cancel", {"_host": host, "runId": first["runId"]})
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": first["runId"]})
    again = _start_node_run(rt, host, [case["id"]])
    assert again["ok"] is True and again["queued"] is False


def test_finalize_chains_queued_run_in_fifo_order(tmp_path: Any) -> None:
    """收尾后链式交接：finalize 响应携带队首排队项（runId/节点/身份），激活顺序严格 FIFO。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-queue-chain")
    host = _host()
    case = _create_case(rt, host)
    first = _start_node_run(rt, host, [case["id"]])
    second = _start_node_run(rt, host, [case["id"]], name="第二")
    third = _start_node_run(rt, host, [case["id"]], name="第三")
    identity_b = {"userId": "u-b", "tenantId": "t-1", "role": "member", "displayName": "B", "email": "", "orgId": ""}
    identity_c = {"userId": "u-c", "tenantId": "t-1", "role": "member", "displayName": "C", "email": "", "orgId": ""}
    busy_b = rt.handle_invoke(
        "runs/queue-activate", {"_host": {**host, "userId": "u-b"}, "runId": second["runId"], "identity": identity_b}
    )
    assert busy_b["ok"] is True
    assert busy_b["activated"] is False and busy_b["queued"] is True, busy_b
    assert busy_b["alreadyActive"] is False and busy_b["activatedRunId"] == ""
    busy_c = rt.handle_invoke(
        "runs/queue-activate", {"_host": {**host, "userId": "u-c"}, "runId": third["runId"], "identity": identity_c}
    )
    assert busy_c["queued"] is True
    # 首条收尾 → 链式交接激活队首（第二），身份随交接下发。
    fin1 = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": first["runId"]})
    assert fin1["finished"] is True, fin1
    assert fin1["next"]["runId"] == second["runId"], fin1
    assert fin1["next"]["nodeId"] == _ONLINE_NODE["nodeId"]
    assert fin1["next"]["identity"]["userId"] == "u-b"
    # 激活后走既有 node-next 状态机（queued → running）。
    nxt = rt.handle_invoke("runs/node-next", {"_host": {**host, "userId": "u-b"}, "runId": second["runId"]})
    assert nxt["done"] is False, nxt
    got = rt.store.get_run("t-1", "p-ui", second["runId"])
    assert got["status"] == "running"
    rt.handle_invoke(
        "runs/node-result",
        {"_host": {**host, "userId": "u-b"}, "runId": second["runId"], "caseId": nxt["case"]["caseId"], "exitCode": 0},
    )
    fin2 = rt.handle_invoke("runs/node-finalize", {"_host": {**host, "userId": "u-b"}, "runId": second["runId"]})
    assert fin2["next"]["runId"] == third["runId"], fin2
    assert fin2["next"]["identity"]["userId"] == "u-c"
    fin3 = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": third["runId"]})
    assert "next" not in fin3, fin3
    statuses = {item["id"]: item["status"] for item in rt.store.list_runs("t-1", "p-ui")["items"]}
    assert statuses[first["item"]["id"]] == "done"
    assert statuses[second["runId"]] == "done"
    assert statuses[third["runId"]] == "done"


def test_queue_activate_reactivates_duplicate_trigger_and_terminals(tmp_path: Any) -> None:
    """queue-activate 幂等：激活态重复触发回 alreadyActive；已收尾按 invalid_state 拒绝。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-queue-dup")
    host = _host()
    case = _create_case(rt, host)
    first = _start_node_run(rt, host, [case["id"]])
    dup = rt.handle_invoke("runs/queue-activate", {"_host": host, "runId": first["runId"]})
    assert dup["ok"] is True and dup["alreadyActive"] is True, dup
    assert dup["activated"] is True and dup["queued"] is False
    assert dup["activatedRunId"] == first["runId"]
    rt.handle_invoke("runs/cancel", {"_host": host, "runId": first["runId"]})
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": first["runId"]})
    done = rt.handle_invoke("runs/queue-activate", {"_host": host, "runId": first["runId"]})
    assert done["ok"] is False and done["code"] == "invalid_state", done


def test_queue_activate_rescues_orphan_head_when_idle(tmp_path: Any) -> None:
    """空闲且队列非空（宿主循环丢失等孤儿场景）：queue-activate 激活队首而非触发者自己的 run。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-queue-rescue")
    host = _host()
    case = _create_case(rt, host)
    first = _start_node_run(rt, host, [case["id"]])
    second = _start_node_run(rt, host, [case["id"]], name="第二")
    third = _start_node_run(rt, host, [case["id"]], name="第三")
    ident_b = {"userId": "u-b", "tenantId": "t-1", "role": "member", "displayName": "B", "email": "", "orgId": ""}
    rt.handle_invoke(
        "runs/queue-activate", {"_host": {**host, "userId": "u-b"}, "runId": second["runId"], "identity": ident_b}
    )
    # 模拟首条的编排循环彻底丢失（激活态被清，store 行仍在途）。
    with rt._node_lock:
        rt._node_runs.clear()
    rescue = rt.handle_invoke("runs/queue-activate", {"_host": host, "runId": third["runId"]})
    assert rescue["activated"] is True and rescue["activatedRunId"] == second["runId"], rescue
    assert rescue["identity"]["userId"] == "u-b", rescue
    assert set(rt._node_runs) == {second["runId"]}
    assert [state.run_id for state in rt._pending_runs[("t-1", "p-ui")]] == [third["runId"]]
    assert first["runId"] != second["runId"] and third["runId"] != second["runId"]


def test_cancelled_queued_run_is_dropped_from_pending(tmp_path: Any) -> None:
    """取消排队中的执行：立即落终态、移出排队，后续链式交接绝不再激活它。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-queue-cancel")
    host = _host()
    case = _create_case(rt, host)
    first = _start_node_run(rt, host, [case["id"]])
    second = _start_node_run(rt, host, [case["id"]], name="待取消")
    cancelled = rt.handle_invoke("runs/cancel", {"_host": host, "runId": second["runId"]})
    assert cancelled["item"]["status"] == "cancelled", cancelled
    assert ("t-1", "p-ui") not in rt._pending_runs or all(
        state.run_id != second["runId"] for state in rt._pending_runs.get(("t-1", "p-ui"), ())
    )
    fin = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": first["runId"]})
    assert "next" not in fin, fin


def test_pending_run_not_swept_by_start_window(tmp_path: Any) -> None:
    """120 秒启动超时兜底只清「已激活但未接单」的僵尸；排队等待槽位的记录绝不误杀。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-node-queue-sweep")
    host = _host()
    case = _create_case(rt, host)
    first = _start_node_run(rt, host, [case["id"]])
    second = _start_node_run(rt, host, [case["id"]], name="排队中")
    # 把首条的启动超时基准回拨到窗口之外（等价于「激活后一直没被接单」），不动全局常量：
    # 补丁成 0 会让第二次 runs/start 内置的清扫先把首条吃掉，反而让排队项被直接激活。
    with rt._node_lock:
        rt._node_runs[first["runId"]].created_at_mono -= mods["worker"].NODE_RUN_START_TIMEOUT_SECONDS + 1.0
    rt.handle_invoke("runs/list", {"_host": host})  # 触发兜底清扫
    statuses = {item["id"]: item["status"] for item in rt.store.list_runs("t-1", "p-ui")["items"]}
    assert statuses[first["runId"]] == "failed"  # 激活未接单：启动窗口超时按失败收尾
    assert statuses[second["runId"]] == "queued"  # 排队等待：不参与启动窗口判定
    assert [state.run_id for state in rt._pending_runs[("t-1", "p-ui")]] == [second["runId"]]


def test_orphan_sweep_fails_rows_without_memory_state(tmp_path: Any, monkeypatch: Any) -> None:
    """既无激活态也无排队项的在途记录（幽灵）超过最小时龄后被兜底清扫按失败收尾。"""
    mods = _load_modules()
    monkeypatch.setattr(mods["worker"], "ORPHAN_RUN_SWEEP_MIN_AGE_SECONDS", -60.0)
    rt = _runtime(tmp_path, mods, dirname="ua-node-orphan")
    host = _host()
    case = _create_case(rt, host)
    ghost = rt.store.create_run(
        "t-1", "p-ui", "v-1",
        name="幽灵", environment=None, node=None, case_ids=[case["id"]], suite_ids=[],
        total=1, headless=True, actor="u-1", engine="whart-ui",
    )
    first = _start_node_run(rt, host, [case["id"]])
    second = _start_node_run(rt, host, [case["id"]], name="排队中")
    rt.handle_invoke("runs/list", {"_host": host})  # 触发兜底清扫
    statuses = {item["id"]: item["status"] for item in rt.store.list_runs("t-1", "p-ui")["items"]}
    assert statuses[ghost["id"]] == "failed"  # 幽灵：无任何内存状态接管
    assert "编排状态丢失" in rt.store.get_run("t-1", "p-ui", ghost["id"])["errorMessage"]
    assert statuses[first["item"]["id"]] == "queued"  # 激活态在册：不误杀
    assert statuses[second["runId"]] == "queued"  # 排队项在册：不误杀
