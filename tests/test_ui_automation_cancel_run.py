"""执行取消链路（BUG 工单 WHEST-2136）的 worker 侧回归。

真实故障：节点编排模式（生产的唯一执行通道）下 ``runs/cancel`` 只置内存标志，宿主编排
循环要到下一条 ``runs/node-next`` 才看到取消——正在节点上执行的用例跑完之前（单用例
上限默认 10 分钟），执行记录一直停在 running：用户看到「点取消无作用」，迟到的用例
结果继续计入通过 / 失败，且占住项目「单活动执行」名额。

回归口径（与本地引擎取消语义一致）：
- 取消立即落库「已取消」→ 页面轮询当即看到终态、释放单活动名额；
- 在途用例的迟到结果被忽略，由 node-finalize 补 skipped「执行已取消」行（不改正文统计）；
- 未接单的剩余用例不再执行；重复 / 并发取消幂等；终态后的取消照旧拒绝。
全程无真实浏览器、无真实节点 RPC（宿主编排循环用线程 + 同形动作序列仿真）。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"


def _load_modules() -> dict[str, Any]:
    """Load ui-automation modules under isolated sys.modules aliases (same pattern as siblings)."""
    import importlib.util
    import sys

    cache_key = "_wharttest_ui_automation_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        if "whart_ui_engine" not in cached:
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
_ENV = {"id": "env-staging", "name": "Staging", "baseUrl": "http://127.0.0.1:8080", "variables": []}


def _host() -> dict[str, Any]:
    return {
        "tenantId": "t-1",
        "projectId": "p-ui",
        "userId": "u-1",
        "userDisplayName": "Alice",
        "executionNode": _ONLINE_NODE,
        "environment": dict(_ENV),
        "outboundTargets": ["127.0.0.1"],
    }


def _runtime(tmp_path: Any, mods: dict[str, Any], dirname: str) -> Any:
    return mods["worker"].UiAutomationRuntime(mods["store"].UiAutomationStore(tmp_path / dirname))


def _create_case(rt: Any, host: dict[str, Any], name: str) -> dict[str, Any]:
    res = rt.handle_invoke(
        "cases/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": name,
            "steps": [{"no": 1, "name": "打开登录页", "action": "goto", "value": "/login"}],
        },
    )
    assert res["ok"] is True, res
    return res["item"]


def _start_run(rt: Any, host: dict[str, Any], case_ids: list[str]) -> dict[str, Any]:
    res = rt.handle_invoke(
        "runs/start",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "caseIds": case_ids,
            "nodeId": _ONLINE_NODE["nodeId"],
            "environmentId": _ENV["id"],
            "engine": "whart-ui",
        },
    )
    assert res["ok"] is True, res
    return res


def _get_run(rt: Any, host: dict[str, Any], run_id: str) -> dict[str, Any]:
    got = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})
    assert got["ok"] is True, got
    return got["item"]


def _host_orchestration(
    rt: Any,
    host: dict[str, Any],
    run_id: str,
    *,
    case_seconds: float,
    case_started: threading.Event,
    late_results: list[dict[str, Any]],
    summary: dict[str, Any],
) -> None:
    """仿真宿主 execute_ui_node_run 的编排循环（同形动作序列，节点侧执行用 sleep 代替）。

    每条用例：node-next 接单 → 节点 CLI 长跑（case_seconds，期间不与 worker 通信）→
    node-result 回传 → 下一条；node-next 返回 done 即收尾 node-finalize。
    """
    while True:
        nxt = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
        if nxt.get("done"):
            summary["status"] = str(nxt.get("status") or "")
            fin = rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
            summary["finalized"] = bool(fin.get("finished"))
            return
        case = nxt["case"]
        case_started.set()
        time.sleep(case_seconds)
        res = rt.handle_invoke(
            "runs/node-result",
            {
                "_host": host,
                "runId": run_id,
                "caseId": str(case["caseId"]),
                "exitCode": 0,
                "timedOut": False,
                "message": "节点执行成功（exit 0）。",
                "durationMs": int(case_seconds * 1000),
            },
        )
        late_results.append(res)


def test_cancel_mid_node_run_takes_effect_immediately(tmp_path: Any) -> None:
    """取消在途用例：状态立即落「已取消」，迟到结果被忽略，剩余用例不再执行。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, "ua-cancel-mid")
    host = _host()
    c1 = _create_case(rt, host, "第一条")
    c2 = _create_case(rt, host, "第二条")
    started = _start_run(rt, host, [c1["id"], c2["id"]])
    run_id = started["runId"]

    case_started = threading.Event()
    late_results: list[dict[str, Any]] = []
    summary: dict[str, Any] = {}
    loop = threading.Thread(
        target=_host_orchestration,
        args=(rt, host, run_id),
        kwargs={
            "case_seconds": 1.0,
            "case_started": case_started,
            "late_results": late_results,
            "summary": summary,
        },
        daemon=True,
    )
    loop.start()
    assert case_started.wait(timeout=5.0), "orchestration never picked case 1"
    assert _get_run(rt, host, run_id)["status"] == "running"

    # 用户点取消（在途用例仍在节点上执行）：必须立即生效。
    cancelled = rt.handle_invoke("runs/cancel", {"_host": host, "runId": run_id})
    assert cancelled["ok"] is True, cancelled
    assert _get_run(rt, host, run_id)["status"] == "cancelled"

    loop.join(timeout=10.0)
    assert not loop.is_alive(), "orchestration loop did not stop after cancel"
    assert summary.get("status") == "cancelled" and summary.get("finalized") is True, summary

    # 迟到的在途用例结果被忽略：不计入通过统计（收尾统一补 skipped「执行已取消」行）。
    assert late_results and late_results[0].get("ignored") is True, late_results
    run = _get_run(rt, host, run_id)
    assert run["status"] == "cancelled"
    assert run["passed"] == 0 and run["failed"] == 0 and run["skipped"] == 2
    assert [row["status"] for row in run["results"]] == ["skipped", "skipped"]
    assert all("执行已取消" in str(row.get("message") or "") for row in run["results"])

    # 重复取消幂等：已取消的执行再点取消不报错、状态不变。
    again = rt.handle_invoke("runs/cancel", {"_host": host, "runId": run_id})
    assert again["ok"] is True, again
    assert _get_run(rt, host, run_id)["status"] == "cancelled"


def test_cancel_queued_run_before_first_node_next(tmp_path: Any) -> None:
    """排队中的执行被取消：立即落「已取消」并移除内存态，迟到接单不复活记录。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, "ua-cancel-queued")
    host = _host()
    case = _create_case(rt, host, "排队即取消")
    started = _start_run(rt, host, [case["id"]])
    run_id = started["runId"]
    assert _get_run(rt, host, run_id)["status"] == "queued"

    cancelled = rt.handle_invoke("runs/cancel", {"_host": host, "runId": run_id})
    assert cancelled["ok"] is True, cancelled
    assert cancelled["item"]["status"] == "cancelled"
    assert _get_run(rt, host, run_id)["status"] == "cancelled"
    # 尚未进入 runs/node-next：内存编排态已移除，迟到的 node-next / node-result 按
    # not_found 拒绝，绝不把已取消记录重新拉起。
    assert run_id not in rt._node_runs
    late_next = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert late_next["ok"] is False and late_next["code"] == "not_found", late_next
    late_result = rt.handle_invoke(
        "runs/node-result",
        {"_host": host, "runId": run_id, "caseId": case["id"], "exitCode": 0, "timedOut": False, "durationMs": 100},
    )
    assert late_result["ok"] is False and late_result["code"] == "not_found", late_result
    # 收尾兜底对已取消记录无副作用（不在活动状态、不再改写终态）。
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    assert _get_run(rt, host, run_id)["status"] == "cancelled"
    # 单活名额已释放：可立即发起下一轮执行。
    second = _start_run(rt, host, [case["id"]])
    assert second["ok"] is True and second["runId"] != run_id
    rt.handle_invoke("runs/cancel", {"_host": host, "runId": second["runId"]})


def test_cancel_single_case_run_frees_project_slot(tmp_path: Any) -> None:
    """取消立即释放项目「单活动执行」名额：取消后可直接发起新执行。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, "ua-cancel-slot")
    host = _host()
    case = _create_case(rt, host, "占名额")
    started = _start_run(rt, host, [case["id"]])
    run_id = started["runId"]
    rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    cancelled = rt.handle_invoke("runs/cancel", {"_host": host, "runId": run_id})
    assert cancelled["ok"] is True, cancelled
    nxt = rt.handle_invoke("runs/start", {
        "_host": host,
        "projectVersionId": "v-1",
        "caseIds": [case["id"]],
        "nodeId": _ONLINE_NODE["nodeId"],
        "environmentId": _ENV["id"],
        "engine": "whart-ui",
    })
    assert nxt["ok"] is True, nxt
    rt.handle_invoke("runs/cancel", {"_host": host, "runId": nxt["runId"]})
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": nxt["runId"]})
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})


def test_cancel_terminal_run_still_rejected(tmp_path: Any) -> None:
    """自然完成的执行再点取消：维持既有 invalid_state 拒绝口径（不是幂等成功）。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, "ua-cancel-done")
    host = _host()
    case = _create_case(rt, host, "正常完成")
    started = _start_run(rt, host, [case["id"]])
    run_id = started["runId"]
    rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    rt.handle_invoke(
        "runs/node-result",
        {"_host": host, "runId": run_id, "caseId": case["id"], "exitCode": 0, "timedOut": False, "durationMs": 100},
    )
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    assert _get_run(rt, host, run_id)["status"] == "done"
    rejected = rt.handle_invoke("runs/cancel", {"_host": host, "runId": run_id})
    assert rejected["ok"] is False and rejected["code"] == "invalid_state", rejected


def test_orchestration_never_starts_without_cancel(tmp_path: Any) -> None:
    """对照组：不取消时编排循环正常跑完（防回归测试自身失真）。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, "ua-cancel-control")
    host = _host()
    case = _create_case(rt, host, "对照组")
    started = _start_run(rt, host, [case["id"]])
    run_id = started["runId"]
    case_started = threading.Event()
    late_results: list[dict[str, Any]] = []
    summary: dict[str, Any] = {}
    loop = threading.Thread(
        target=_host_orchestration,
        args=(rt, host, run_id),
        kwargs={
            "case_seconds": 0.05,
            "case_started": case_started,
            "late_results": late_results,
            "summary": summary,
        },
        daemon=True,
    )
    loop.start()
    loop.join(timeout=10.0)
    assert not loop.is_alive()
    assert summary.get("status") == "finished" and summary.get("finalized") is True, summary
    run = _get_run(rt, host, run_id)
    assert run["status"] == "done" and run["passed"] == 1


def test_host_orchestration_mirrors_real_loop_shape() -> None:
    """仿真循环的动作序列与宿主 ui_node_run 一致（防仿真漂移）。"""
    source = (REPO_ROOT / "apps" / "server" / "src" / "wharttest_server" / "runtime" / "ui_node_run.py").read_text(
        encoding="utf-8"
    )
    for action in ("runs/node-next", "runs/node-result", "runs/node-finalize"):
        assert action in source, action


@pytest.mark.parametrize("dirname", ["ua-cancel-shape"])
def test_cancel_registered_in_manifest(dirname: str) -> None:
    """runs/cancel 在清单与 worker 两侧登记（防路由缺失类回归）。"""
    import yaml

    raw = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    assert "runs/cancel" in (raw["entry"].get("actionPermissions") or {})
    mods = _load_modules()
    assert "runs/cancel" in set(mods["worker"]._HANDLERS)
