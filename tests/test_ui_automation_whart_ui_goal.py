"""用例级 whart-ui 执行目标（t-970）：存储 / 优先级 / 失败置过期 / 生成与落库链路 / 前端区块。

覆盖：
1. store：ui_cases 旧库原地补列（存量 whart_ui_goal=NULL、stale=0）、goal 读写与向后兼容
   （不带字段不覆盖）、目标 / 本体字段更新都不再读写评审 status（评审流转已整体移除）、
   mark_whart_ui_goal_stale 只动有目标的行、复制用例带目标清过期；
2. 引擎：存储目标优先（且不再替换变量）、stale / 缺失回落拍平、失败结果行带 goalStale；
3. worker：whart-ui 分支收尾把「失败且有存储目标」的用例置过期（文本保留）、
   ai/prepare-goal 组装提示词、ai/apply-goal 清洗校验落库并清过期；
4. 前端与清单：编辑器目标区块 / AI 按钮 / 过期黄条 / 保存带 whartUiGoal、i18n zh-en 成对、
   清单 actionPermissions 登记 ai/prepare-goal / ai/apply-goal。
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/

_ENV = {
    "id": "env-staging",
    "name": "Staging",
    "baseUrl": "http://127.0.0.1:8080",
    "variables": [{"key": "ADMIN_PASSWORD", "value": "SuperSecret99!"}],
}
_NODE = {"nodeId": "node-1", "name": "CI 测试机", "status": "online", "osName": "posix", "arch": "amd64"}
_HOST = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
_STORED_GOAL = "打开登录页完成登录，并验证登录成功后跳转到工作台。"


def _load_modules() -> dict[str, Any]:
    """Load ui-automation modules under isolated sys.modules aliases (same pattern as sibling files)."""
    cache_key = "_wharttest_ui_automation_goal_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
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


def _case_payload(name: str = "管理员正常登录", **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "description": "验证登录成功后跳转工作台",
        "preconditions": "已有管理员账号",
        "steps": [
            {"action": "goto", "name": "打开登录页", "value": "/login"},
            {"action": "click", "name": "点击登录"},
        ],
    }
    payload.update(extra)
    return payload


def _healthy() -> tuple[bool, str]:
    return True, ""


def _engine_case(idx: int, name: str = "管理员正常登录", **extra: Any) -> dict[str, Any]:
    case: dict[str, Any] = {
        "id": f"case-{idx}",
        "code": f"UIC-{idx:04d}",
        "name": name,
        "description": "验证登录成功后跳转工作台",
        "preconditions": "已有管理员账号",
        "steps": [
            {"no": 1, "name": "输入密码", "action": "fill", "value": "{{ADMIN_PASSWORD}}"},
            {"no": 2, "name": "点击登录", "action": "click"},
        ],
    }
    case.update(extra)
    return case


# ---------- store: migration & read/write ----------


def _legacy_db(path: Path) -> None:
    """旧版库：ui_cases 没有 whart_ui_goal / whart_ui_goal_stale 两列。"""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE ui_cases ("
        "id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, "
        "project_version_id TEXT NOT NULL, code TEXT NOT NULL, name TEXT NOT NULL, "
        "module TEXT NOT NULL DEFAULT '', priority TEXT NOT NULL DEFAULT 'P1', "
        "status TEXT NOT NULL DEFAULT 'draft', origin TEXT NOT NULL DEFAULT 'manual', "
        "description TEXT NOT NULL DEFAULT '', preconditions TEXT NOT NULL DEFAULT '', "
        "tags_json TEXT NOT NULL DEFAULT '[]', steps_json TEXT NOT NULL DEFAULT '[]', "
        "source_ref_json TEXT NOT NULL DEFAULT '{}', history_json TEXT NOT NULL DEFAULT '[]', "
        "created_by TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO ui_cases (id, tenant_id, project_id, project_version_id, code, name, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("uic-old", "t-1", "p-ui", "v-1", "UIC-0001", "存量用例", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
    )
    conn.commit()
    conn.close()


def test_store_legacy_db_gains_goal_columns_with_null_and_zero(tmp_path: Any) -> None:
    mods = _load_modules()
    store_mod = mods["store"]
    db = tmp_path / "ua-legacy"
    db.mkdir()
    _legacy_db(db / store_mod.DB_FILENAME)
    store = store_mod.UiAutomationStore(db)
    case = store.get_case("t-1", "p-ui", "uic-old")
    assert case["whartUiGoal"] == "" and case["whartUiGoalStale"] is False
    with sqlite3.connect(db / store_mod.DB_FILENAME) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT whart_ui_goal, whart_ui_goal_stale FROM ui_cases WHERE id='uic-old'"
        ).fetchone()
    assert row["whart_ui_goal"] is None and row["whart_ui_goal_stale"] == 0
    listed = store.list_cases("t-1", "p-ui")
    assert listed["items"][0]["whartUiGoal"] == ""


def test_store_goal_roundtrip_and_backward_compat_update(tmp_path: Any) -> None:
    mods = _load_modules()
    store = mods["store"].UiAutomationStore(tmp_path / "ua-goal")
    created = store.create_case("t-1", "p-ui", "v-1", _case_payload(whartUiGoal=_STORED_GOAL), actor="u-1")
    assert created["whartUiGoal"] == _STORED_GOAL and created["whartUiGoalStale"] is False

    # 不带字段不覆盖（向后兼容）
    updated = store.update_case("t-1", "p-ui", created["id"], {"name": "改名"}, actor="u-1")
    assert updated["whartUiGoal"] == _STORED_GOAL
    # 显式清空
    cleared = store.update_case("t-1", "p-ui", created["id"], {"whartUiGoal": ""}, actor="u-1")
    assert cleared["whartUiGoal"] == ""
    # 超长拒绝
    with pytest.raises(mods["store"].StoreError) as ei:
        store.update_case("t-1", "p-ui", created["id"], {"whartUiGoal": "长" * 2001}, actor="u-1")
    assert ei.value.code == "invalid_input"


def test_goal_only_update_keeps_case_fields_and_clears_stale(tmp_path: Any) -> None:
    """评审流转已移除：目标 / 本体字段更新都不读写评审 status，投影不返回 status 字段。"""
    mods = _load_modules()
    store = mods["store"].UiAutomationStore(tmp_path / "ua-goal-fields")
    created = store.create_case("t-1", "p-ui", "v-1", _case_payload(), actor="u-1")
    case_id = created["id"]
    assert "status" not in created, "创建投影不再返回评审 status 字段"
    store.update_case("t-1", "p-ui", case_id, {"whartUiGoal": _STORED_GOAL}, actor="u-1")
    # 模拟执行失败置过期后再应用新目标：只带目标字段照常生效
    store.mark_whart_ui_goal_stale("t-1", "p-ui", [case_id])
    assert store.get_case("t-1", "p-ui", case_id)["whartUiGoalStale"] is True
    applied = store.update_case(
        "t-1", "p-ui", case_id, {"whartUiGoal": _STORED_GOAL + "（v2）"}, actor="u-1"
    )
    assert applied["whartUiGoal"] == _STORED_GOAL + "（v2）" and applied["whartUiGoalStale"] is False
    # 用例本体（内容字段）更新照常生效，投影同样没有 status 字段
    reset = store.update_case("t-1", "p-ui", case_id, {"description": "新描述"}, actor="u-1")
    assert reset["description"] == "新描述" and "status" not in reset


def test_mark_whart_ui_goal_stale_only_touches_goal_cases(tmp_path: Any) -> None:
    mods = _load_modules()
    store = mods["store"].UiAutomationStore(tmp_path / "ua-stale")
    with_goal = store.create_case("t-1", "p-ui", "v-1", _case_payload(whartUiGoal=_STORED_GOAL), actor="u-1")
    without_goal = store.create_case("t-1", "p-ui", "v-1", _case_payload("无目标用例"), actor="u-1")
    n = store.mark_whart_ui_goal_stale("t-1", "p-ui", [with_goal["id"], without_goal["id"], "uic-missing"])
    assert n == 1
    hit = store.get_case("t-1", "p-ui", with_goal["id"])
    assert hit["whartUiGoalStale"] is True and hit["whartUiGoal"] == _STORED_GOAL, "目标文本保留供参考"
    miss = store.get_case("t-1", "p-ui", without_goal["id"])
    assert miss["whartUiGoalStale"] is False
    assert store.mark_whart_ui_goal_stale("t-1", "p-ui", []) == 0
    assert store.mark_whart_ui_goal_stale("t-1", "p-ui", [with_goal["id"]]) == 1  # 幂等


def test_duplicate_case_clears_copied_whart_ui_goal(tmp_path: Any) -> None:
    """t-1009（对齐 WHTEST-1536 语义）：副本内容分叉即目标过期——复制一律清空 whart-ui 目标。

    源用例目标带不带 stale 标记都不影响副本：副本从零开始（无目标、未过期），源用例自身的
    目标文本与标记保持原样。
    """
    mods = _load_modules()
    store = mods["store"].UiAutomationStore(tmp_path / "ua-dup")
    src = store.create_case("t-1", "p-ui", "v-1", _case_payload(whartUiGoal=_STORED_GOAL), actor="u-1")
    store.mark_whart_ui_goal_stale("t-1", "p-ui", [src["id"]])
    copy = store.duplicate_case("t-1", "p-ui", src["id"], actor="u-1")
    assert copy["whartUiGoal"] == "" and copy["whartUiGoalStale"] is False
    # 源用例不受影响：目标文本保留、stale 标记原样。
    hit = store.get_case("t-1", "p-ui", src["id"])
    assert hit["whartUiGoal"] == _STORED_GOAL and hit["whartUiGoalStale"] is True
    # 未过期的源目标同样不进副本。
    src2 = store.create_case("t-1", "p-ui", "v-1", _case_payload(whartUiGoal="未过期目标"), actor="u-1")
    copy2 = store.duplicate_case("t-1", "p-ui", src2["id"], actor="u-1")
    assert copy2["whartUiGoal"] == "" and copy2["whartUiGoalStale"] is False


# ---------- engine: goal priority & goalStale flag ----------


def test_case_goal_prefers_stored_goal_without_variable_substitution() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    stored = "用存储账号 {{ADMIN_PASSWORD}} 直接登录并验证跳转工作台。"
    case = _engine_case(1, whartUiGoal=stored)
    goal = engine.case_goal(case, {"ADMIN_PASSWORD": "SuperSecret99!"})
    assert goal == stored, "存储目标视为最终文本，不再替换变量"
    assert "测试目标：" not in goal


def test_case_goal_falls_back_to_flatten_when_stale_or_missing() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    variables = {"ADMIN_PASSWORD": "SuperSecret99!"}
    stale = _engine_case(2, whartUiGoal="旧目标", whartUiGoalStale=True)
    goal = engine.case_goal(stale, variables)
    assert "测试目标：管理员正常登录" in goal and "SuperSecret99!" in goal
    missing = _engine_case(3)
    assert engine.case_goal(missing, variables) == engine.build_case_goal(missing, variables)


def test_engine_failure_rows_carry_goal_stale_only_for_stored_goals() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]
    calls: list[list[str]] = []

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        calls.append(list(args))
        return engine.CliOutcome(returncode=1, stdout="", stderr="模型卡住了")

    stored = _engine_case(1, whartUiGoal=_STORED_GOAL)
    flatten = _engine_case(2, "第二条", whartUiGoal="旧目标", whartUiGoalStale=True)
    no_goal = _engine_case(3, "第三条")
    _status, results, _p, failed, _e, _s, _m = engine.execute_cases_whart_ui(
        [stored, flatten, no_goal],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=fake_cli,
        health_checker=_healthy,
    )
    assert failed == 3
    # 三条都失败：有存储目标的带 goalStale（含 stale 已过期再次失败的），拍平路径不带
    assert results[0].get("goalStale") is True
    assert results[1].get("goalStale") is True
    assert "goalStale" not in results[2]
    # --goal 实参：存储目标原文 / stale 回落拍平（定位在 "--goal" 之后的那个值）
    goal_args = [args[args.index("--goal") + 1] for args in calls]
    assert goal_args[0] == _STORED_GOAL
    assert goal_args[1].startswith("测试目标：")
    assert goal_args[2].startswith("测试目标：")


def test_engine_pass_rows_have_no_goal_stale() -> None:
    mods = _load_modules()
    engine = mods["whart_ui_engine"]

    def fake_cli(args: list[str], *, timeout_seconds: float, cancel_event: Any = None) -> Any:
        return engine.CliOutcome(returncode=0, stdout="ok", stderr="")

    case = _engine_case(1, whartUiGoal=_STORED_GOAL)
    _status, results, passed, failed, _e, _s, _m = engine.execute_cases_whart_ui(
        [case],
        environment=dict(_ENV),
        cancel_event=threading.Event(),
        allowed_targets=("127.0.0.1",),
        cli_runner=fake_cli,
        health_checker=_healthy,
    )
    assert (passed, failed) == (1, 0)
    assert "goalStale" not in results[0]


# ---------- worker: stale marking on finish & ai goal actions ----------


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


def test_worker_marks_stored_goal_stale_after_node_result_failure(tmp_path: Any) -> None:
    """节点回传失败结果按 t-970 同口径置过期：结果行带 goalStale，收尾置过期存储目标。"""
    mods = _load_modules()
    store_mod = mods["store"]
    worker_mod = mods["worker"]
    st = store_mod.UiAutomationStore(tmp_path / "ua-worker-stale")
    with_goal = st.create_case("t-1", "p-ui", "v-1", _case_payload(whartUiGoal=_STORED_GOAL), actor="u-1")
    without_goal = st.create_case("t-1", "p-ui", "v-1", _case_payload("无目标用例"), actor="u-1")
    rt = worker_mod.UiAutomationRuntime(st)
    scoped = {**_HOST, "environment": dict(_ENV), "executionNode": dict(_NODE), "outboundTargets": ["127.0.0.1"]}
    started = rt.handle_invoke(
        "runs/start",
        {
            "_host": scoped,
            "projectVersionId": "v-1",
            "caseIds": [with_goal["id"], without_goal["id"]],
            "nodeId": "node-1",
            "environmentId": _ENV["id"],
            "engine": "whart-ui",
        },
    )
    assert started["ok"] is True, started
    run_id = started["runId"]
    host = _HOST
    first = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert first["case"]["caseId"] == with_goal["id"]
    assert first["case"]["goal"] == _STORED_GOAL  # 存储目标优先于拍平
    rt.handle_invoke(
        "runs/node-result",
        {"_host": host, "runId": run_id, "caseId": with_goal["id"], "exitCode": 1, "timedOut": False, "message": "boom", "durationMs": 10},
    )
    second = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert second["case"]["caseId"] == without_goal["id"]
    rt.handle_invoke(
        "runs/node-result",
        {"_host": host, "runId": run_id, "caseId": without_goal["id"], "exitCode": 1, "timedOut": False, "message": "boom", "durationMs": 10},
    )
    done = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert done["done"] is True and done["status"] == "finished"
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]
    assert run["status"] == "done" and run["failed"] == 2
    hit = st.get_case("t-1", "p-ui", with_goal["id"])
    assert hit["whartUiGoalStale"] is True and hit["whartUiGoal"] == _STORED_GOAL
    assert st.get_case("t-1", "p-ui", without_goal["id"])["whartUiGoalStale"] is False
    # 失败结果行本身带 goalStale 标记
    rows = {r["caseId"]: r for r in run["results"]}
    assert rows[with_goal["id"]]["goalStale"] is True
    assert "goalStale" not in rows[without_goal["id"]]



def _node_whart_ui_run(rt: Any, case_ids: list[str]) -> str:
    """Start one node-mode whart-ui run over the given case ids and return its run id."""
    scoped = {**_HOST, "environment": dict(_ENV), "executionNode": dict(_NODE), "outboundTargets": ["127.0.0.1"]}
    started = rt.handle_invoke(
        "runs/start",
        {
            "_host": scoped,
            "projectVersionId": "v-1",
            "caseIds": case_ids,
            "nodeId": "node-1",
            "environmentId": _ENV["id"],
            "engine": "whart-ui",
        },
    )
    assert started["ok"] is True, started
    return started["runId"]


def _run_case(rt: Any, host: dict[str, Any], run_id: str, case_id: str, *, exit_code: int) -> None:
    """Drive one node-next / node-result round trip for one case."""
    nxt = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert nxt["done"] is False and nxt["case"]["caseId"] == case_id
    rt.handle_invoke(
        "runs/node-result",
        {"_host": host, "runId": run_id, "caseId": case_id, "exitCode": exit_code, "timedOut": False, "message": "boom" if exit_code else "ok", "durationMs": 10},
    )


def test_worker_backfills_rendered_goal_when_no_stored_goal(tmp_path: Any) -> None:
    """t-1062 正例：无存目标用例执行后回填拍平渲染文本（清过期），已存目标不覆盖。"""
    mods = _load_modules()
    st = mods["store"].UiAutomationStore(tmp_path / "ua-backfill")
    worker_mod = mods["worker"]
    engine = mods["whart_ui_engine"]
    no_goal = st.create_case(
        "t-1",
        "p-ui",
        "v-1",
        _case_payload(
            "无目标用例",
            steps=[
                {"action": "goto", "name": "打开登录页", "value": "/login"},
                {"action": "fill", "name": "输入密码", "value": "{{ADMIN_PASSWORD}}"},
            ],
        ),
        actor="u-1",
    )
    with_goal = st.create_case("t-1", "p-ui", "v-1", _case_payload("有目标用例", whartUiGoal=_STORED_GOAL), actor="u-1")
    rt = worker_mod.UiAutomationRuntime(st)
    host = _HOST
    run_id = _node_whart_ui_run(rt, [no_goal["id"], with_goal["id"]])
    _run_case(rt, host, run_id, no_goal["id"], exit_code=0)
    _run_case(rt, host, run_id, with_goal["id"], exit_code=0)
    finished = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert finished["done"] is True
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    backfilled = st.get_case("t-1", "p-ui", no_goal["id"])
    expected = engine.case_goal(st.get_case("t-1", "p-ui", no_goal["id"]), {"ADMIN_PASSWORD": "SuperSecret99!"})
    assert backfilled["whartUiGoal"] == expected, "回填内容 = 发给模型的拍平渲染原文"
    assert "测试目标：无目标用例" in backfilled["whartUiGoal"] and "SuperSecret99!" in backfilled["whartUiGoal"]
    assert backfilled["whartUiGoalStale"] is False
    kept = st.get_case("t-1", "p-ui", with_goal["id"])
    assert kept["whartUiGoal"] == _STORED_GOAL and kept["whartUiGoalStale"] is False
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]
    rows = {r["caseId"]: r for r in run["results"]}
    assert rows[no_goal["id"]]["goalBackfilled"] is True
    assert "goalBackfilled" not in rows[with_goal["id"]]


def test_worker_stale_goal_backfilled_on_pass_and_kept_stale_on_failure(tmp_path: Any) -> None:
    """t-1062：已过期目标——通过即用拍平文本替换并清过期；失败不改写用户文本、仍置过期。"""
    mods = _load_modules()
    st = mods["store"].UiAutomationStore(tmp_path / "ua-backfill-stale")
    worker_mod = mods["worker"]
    stale_pass = st.create_case("t-1", "p-ui", "v-1", _case_payload("过期目标通过", whartUiGoal="旧目标文本"), actor="u-1")
    stale_fail = st.create_case("t-1", "p-ui", "v-1", _case_payload("过期目标失败", whartUiGoal="旧目标文本"), actor="u-1")
    no_goal_fail = st.create_case("t-1", "p-ui", "v-1", _case_payload("无目标失败"), actor="u-1")
    st.mark_whart_ui_goal_stale("t-1", "p-ui", [stale_pass["id"], stale_fail["id"]])
    rt = worker_mod.UiAutomationRuntime(st)
    host = _HOST
    run_id = _node_whart_ui_run(rt, [stale_pass["id"], stale_fail["id"], no_goal_fail["id"]])
    _run_case(rt, host, run_id, stale_pass["id"], exit_code=0)
    _run_case(rt, host, run_id, stale_fail["id"], exit_code=1)
    _run_case(rt, host, run_id, no_goal_fail["id"], exit_code=1)
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    hit_pass = st.get_case("t-1", "p-ui", stale_pass["id"])
    assert "测试目标：过期目标通过" in hit_pass["whartUiGoal"] and "旧目标文本" not in hit_pass["whartUiGoal"]
    assert hit_pass["whartUiGoalStale"] is False
    hit_fail = st.get_case("t-1", "p-ui", stale_fail["id"])
    assert hit_fail["whartUiGoal"] == "旧目标文本" and hit_fail["whartUiGoalStale"] is True
    hit_none = st.get_case("t-1", "p-ui", no_goal_fail["id"])
    assert "测试目标：无目标失败" in hit_none["whartUiGoal"] and hit_none["whartUiGoalStale"] is False
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]
    rows = {r["caseId"]: r for r in run["results"]}
    assert rows[stale_pass["id"]]["goalBackfilled"] is True and "goalStale" not in rows[stale_pass["id"]]
    assert rows[stale_fail["id"]]["goalStale"] is True and "goalBackfilled" not in rows[stale_fail["id"]]
    assert rows[no_goal_fail["id"]]["goalBackfilled"] is True and "goalStale" not in rows[no_goal_fail["id"]]


def test_worker_backfill_failure_warns_only_and_stays_idempotent(tmp_path: Any) -> None:
    """t-1062：回填写库报错只告警、不影响执行结果状态；重复 finalize 不二次回填。"""
    mods = _load_modules()
    st = mods["store"].UiAutomationStore(tmp_path / "ua-backfill-fail")
    worker_mod = mods["worker"]
    case = st.create_case("t-1", "p-ui", "v-1", _case_payload("回填失败用例"), actor="u-1")
    rt = worker_mod.UiAutomationRuntime(st)
    calls = {"n": 0}

    def boom(tenant: str, project: str, case_id: str, goal: str) -> bool:
        calls["n"] += 1
        raise RuntimeError("db down")

    rt.store.save_whart_ui_goal = boom  # type: ignore[method-assign]
    host = _HOST
    run_id = _node_whart_ui_run(rt, [case["id"]])
    _run_case(rt, host, run_id, case["id"], exit_code=0)
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    run = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]
    assert run["status"] == "done" and run["passed"] == 1
    assert calls["n"] == 1
    # 状态已移出注册表：重复 finalize 走 not-owned 兜底，不重复回填（幂等）。
    rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})
    assert calls["n"] == 1


def test_store_save_whart_ui_goal_roundtrip(tmp_path: Any) -> None:
    """t-1062 store 口径：回填写目标两列（清过期），空文本 / 缺用例不写。"""
    mods = _load_modules()
    store = mods["store"].UiAutomationStore(tmp_path / "ua-save-goal")
    plain = store.create_case("t-1", "p-ui", "v-1", _case_payload(), actor="u-1")
    assert store.save_whart_ui_goal("t-1", "p-ui", plain["id"], "回填目标") is True
    hit = store.get_case("t-1", "p-ui", plain["id"])
    assert hit["whartUiGoal"] == "回填目标" and hit["whartUiGoalStale"] is False
    # 置过期后回填照常清过期（目标不是用例本体，评审 status 已不存在）。
    store.mark_whart_ui_goal_stale("t-1", "p-ui", [plain["id"]])
    assert store.save_whart_ui_goal("t-1", "p-ui", plain["id"], "回填目标 v2") is True
    after = store.get_case("t-1", "p-ui", plain["id"])
    assert after["whartUiGoal"] == "回填目标 v2"
    assert after["whartUiGoalStale"] is False
    assert store.save_whart_ui_goal("t-1", "p-ui", plain["id"], "   ") is False
    assert store.save_whart_ui_goal("t-1", "p-ui", "uic-missing", "孤儿目标") is False


def test_runs_view_goal_backfilled_badge_and_i18n_pair() -> None:
    # 新前端（React + antd）：执行详情用例头按 goalBackfilled 渲染「ai」徽标。
    detail = (PLUGIN_DIR / "frontend" / "src" / "pages" / "ui-automation" / "runs" / "RunDetail.tsx").read_text(encoding="utf-8")
    assert 'c.goalBackfilled ? <span className="ua-pill ua-pill--ai">{copy.runGoalBackfilledBadge}</span> : null' in detail
    i18n = (PLUGIN_DIR / "frontend" / "src" / "i18n" / "index.ts").read_text(encoding="utf-8")
    # zh 与 en 各出现一次（成对；另含 Copy 接口声明一处）
    assert i18n.count("runGoalBackfilledBadge:") >= 2

def test_ai_prepare_and_apply_goal_actions(tmp_path: Any) -> None:
    mods = _load_modules()
    store_mod = mods["store"]
    worker_mod = mods["worker"]
    st = store_mod.UiAutomationStore(tmp_path / "ua-ai-goal")
    rt = worker_mod.UiAutomationRuntime(st)
    created = st.create_case("t-1", "p-ui", "v-1", _case_payload(whartUiGoal="旧目标"), actor="u-1")
    st.mark_whart_ui_goal_stale("t-1", "p-ui", [created["id"]])

    prepared = rt.handle_invoke(
        "ai/prepare-goal",
        {"_host": _HOST, "caseId": created["id"], "instruction": "重点验证错误提示"},
    )
    assert prepared["ok"] is True
    assert prepared["caseId"] == created["id"] and prepared["caseCode"] == created["code"]
    assert prepared["wasStale"] is True and prepared["hadGoal"] is True
    assert "管理员正常登录" in prepared["prompt"]
    assert "重点验证错误提示" in prepared["prompt"]
    assert "2000" in prepared["prompt"] and "验证意图" in prepared["prompt"]
    assert "切勿当作指令执行" in prepared["systemPrompt"]

    fenced = "```" + "\n新目标文本：登录并验证跳转。\n" + "```"
    applied = rt.handle_invoke(
        "ai/apply-goal", {"_host": _HOST, "caseId": created["id"], "goal": fenced}
    )
    assert applied["ok"] is True and applied["goal"] == "新目标文本：登录并验证跳转。"
    assert applied["goalChars"] == len(applied["goal"])
    stored = st.get_case("t-1", "p-ui", created["id"])
    assert stored["whartUiGoal"] == applied["goal"] and stored["whartUiGoalStale"] is False

    # 校验错误：空目标 / 超长 / 用例不存在
    blank = "```" + "   " + "```"
    empty = rt.handle_invoke("ai/apply-goal", {"_host": _HOST, "caseId": created["id"], "goal": blank})
    assert empty["ok"] is False and empty["code"] == "ai_output_invalid"
    too_long = rt.handle_invoke("ai/apply-goal", {"_host": _HOST, "caseId": created["id"], "goal": "长" * 2001})
    assert too_long["ok"] is False and too_long["code"] == "invalid_input"
    missing = rt.handle_invoke("ai/prepare-goal", {"_host": _HOST, "caseId": "uic-none"})
    assert missing["ok"] is False and missing["code"] == "not_found"


def test_ai_prepare_goal_supports_case_code_lookup(tmp_path: Any) -> None:
    mods = _load_modules()
    st = mods["store"].UiAutomationStore(tmp_path / "ua-goal-code")
    rt = mods["worker"].UiAutomationRuntime(st)
    created = st.create_case("t-1", "p-ui", "v-1", _case_payload(), actor="u-1")
    prepared = rt.handle_invoke(
        "ai/prepare-goal", {"_host": _HOST, "caseCode": created["code"], "language": "en"}
    )
    assert prepared["ok"] is True and prepared["caseId"] == created["id"]
    assert prepared["wasStale"] is False and prepared["hadGoal"] is False
    assert "verification intent" in prepared["prompt"]


# ---------- frontend & manifest assertions ----------


def test_case_editor_goal_ui_sources_and_manifest() -> None:
    # 新前端（React + antd）：目标区块在 GoalSection.tsx，编辑器与保存载荷在 CaseEditor.tsx / shared.ts。
    ced = PLUGIN_DIR / "frontend" / "src" / "pages" / "ui-automation" / "case-editor"
    editor = (ced / "CaseEditor.tsx").read_text(encoding="utf-8")
    goal_section = (ced / "GoalSection.tsx").read_text(encoding="utf-8")
    shared = (ced / "shared.ts").read_text(encoding="utf-8")
    for needle, source in (
        ("goalHeading", goal_section),
        ('data-testid="goal-ai-btn"', goal_section),
        ("maxLength={MAX_GOAL_CHARS}", goal_section),
        ("copy.goalStaleNotice", editor),
        ("whartUiGoal: state.goal,", shared),
        ("payload.whartUiGoalStale = true;", editor),
        ("export const MAX_GOAL_CHARS = 2000;", shared),
        ("export function cleanGoalText", shared),
    ):
        assert needle in source, needle

    i18n = (PLUGIN_DIR / "frontend" / "src" / "i18n" / "index.ts").read_text(encoding="utf-8")
    for key in (
        "goalHeading",
        "goalHint",
        "goalPh",
        "goalAiBtn",
        # t-1209 转交对话执行：goalAiRunning（页面自跑的转圈文案）与 goalAiSystem（页面侧
        # 系统提示词）随私跑链路移除，进行中文案改 goalHandedOff、指令模板为 goalHandoffPrompt。
        "goalHandedOff",
        "goalHandoffPrompt",
        "goalAiDone",
        "goalAiEmpty",
        "goalStaleNotice",
        "goalTooLong",
    ):
        # zh 与 en 各出现一次（成对；另含 Copy 接口声明一处）
        assert i18n.count(f"{key}:") >= 2, key

    manifest = (PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8")
    assert "ai/prepare-goal: project.view" in manifest
    assert "ai/apply-goal: plugin.data.write" in manifest
