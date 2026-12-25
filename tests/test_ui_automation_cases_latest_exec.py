"""UI 自动化插件：用例列表「最近执行结果」聚合（cases/list latestExec）。

用户裁决（评审流转移除）：UI 用例不再有 draft/pending/approved/rejected 评审状态，
用例只看执行结果——列表「执行结果」列（表头 colExecStatus）只渲染**最近一次执行状态** pill
（通过 / 失败 / 错误；从未执行时 pill 缺位），悬停提示最近一次执行的编号与时间；
顶部不再有「评审状态」筛选。

- 后端：cases/list 为当前页 items 附加 ``latestExec``；store 侧聚合只回扫最近
  ``LATEST_EXEC_RUN_SCAN_LIMIT`` 条执行记录（首见即最新，skipped 不算执行），且要求
  执行记录版本与用例版本一致（版本隔离）。读取投影不再返回 ``status`` 字段，
  ``status`` 筛选参数不存在（传入按未知参数忽略）。
- 前端：cases.js 执行结果列只渲染最近执行 pill（悬停 title）；
  i18n 用例表头 colExecStatus（zh 执行结果 / en Exec Result）+ execStatuses / latestExecTitle，
  zh / en 成对；执行记录表头用 colRunStatus（t-1276：列头口径改为执行结果）。
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/
# 新前端是 React + antd 工程（frontend/src）；旧 ui/ 原生 JS 已随重构删除。
UI_SRC = PLUGIN_DIR / "frontend" / "src"
HOST = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}


def _load_modules() -> dict[str, Any]:
    """Load ui-automation modules under isolated sys.modules aliases (same pattern as sibling tests)."""
    cache_key = "_wharttest_ui_automation_latest_exec_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]
    names = (
        "redact",
        "outbound",
        "outbound_proxy",
        "store",
        "browser_engine",
        "ai_prompts",
        "script_export",
        "host_context",
        "worker",
    )
    saved = {name: sys.modules.pop(name) for name in names if name in sys.modules}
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
        del sys.path[0]
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
    sys.modules[cache_key] = loaded  # type: ignore[return-value]
    return loaded


def _runtime(tmp_path: Path) -> tuple[dict[str, Any], Any, Any]:
    mods = _load_modules()
    store = mods["store"].UiAutomationStore(tmp_path / "data")
    # 最近执行聚合只扫 store 里的执行记录（runs 直接经 store 造），不经过 runs/start。
    rt = mods["worker"].UiAutomationRuntime(store)
    return mods, store, rt


def _case(store: Any, version: str, name: str) -> dict[str, Any]:
    return store.create_case(
        "t-1",
        "p-ui",
        version,
        {"name": name, "steps": [{"action": "goto", "value": "/login"}]},
        actor="u-1",
    )


def _run(store: Any, version: str, outcomes: list[tuple[dict[str, Any], str]]) -> dict[str, Any]:
    """Simulate a finished run whose per-case results carry the given statuses."""
    cases = [case for case, _ in outcomes]
    run = store.create_run(
        "t-1",
        "p-ui",
        version,
        name="回归执行",
        environment=None,
        node=None,
        case_ids=[case["id"] for case in cases],
        suite_ids=[],
        total=len(cases),
        headless=True,
        actor="u-1",
    )
    store.mark_run_running("t-1", "p-ui", run["id"])
    results = [
        {
            "caseId": case["id"],
            "code": case["code"],
            "name": case["name"],
            "status": status,
            "durationMs": 120,
            "steps": [],
        }
        for case, status in outcomes
    ]
    store.finish_run(
        "t-1",
        "p-ui",
        run["id"],
        status="done",
        results=results,
        passed=sum(1 for _, s in outcomes if s == "passed"),
        failed=sum(1 for _, s in outcomes if s == "failed"),
        error=sum(1 for _, s in outcomes if s == "error"),
        skipped=sum(1 for _, s in outcomes if s == "skipped"),
    )
    # create_run 返回的是排队时快照（started_at 还是 NULL），重读拿最终 startedAt。
    return store.get_run("t-1", "p-ui", run["id"])


def _latest_by_code(rt: Any, **params: Any) -> dict[str, Any]:
    res = rt.handle_invoke("cases/list", {"_host": HOST, **params})
    assert res["ok"] is True, res
    return {str(item["code"]): item.get("latestExec") for item in res["items"]}


# ---------- worker cases/list: latestExec ----------


def test_cases_list_attaches_latest_exec_and_null_for_never_run(tmp_path: Any) -> None:
    _, store, rt = _runtime(tmp_path)
    c_pass = _case(store, "v-1", "最近通过的用例")
    c_fail = _case(store, "v-1", "最近失败的用例")
    c_none = _case(store, "v-1", "从未执行的用例")
    c_absent = _case(store, "v-1", "不在任何执行里的用例")
    run = _run(store, "v-1", [(c_pass, "passed"), (c_fail, "failed"), (c_none, "skipped")])

    got = _latest_by_code(rt, projectVersionId="v-1")
    # 有执行：通过 / 失败各按其结果展示，并带最近一次执行的编号与时间。
    assert got[c_pass["code"]] == {
        "status": "passed",
        "runCode": run["code"],
        "runAt": run["startedAt"],
    }
    assert got[c_fail["code"]] == {
        "status": "failed",
        "runCode": run["code"],
        "runAt": run["startedAt"],
    }
    # 无执行：skipped 是被失败策略跳过、不算执行，从未真正执行显示 null（前端渲染「—」）。
    assert got[c_none["code"]] is None
    assert got[c_absent["code"]] is None


def test_latest_exec_takes_the_newest_executed_result(tmp_path: Any) -> None:
    _, store, rt = _runtime(tmp_path)
    case = _case(store, "v-1", "多轮执行的用例")
    first = _run(store, "v-1", [(case, "failed")])
    # 新一轮只把它跳过（stop-on-fail 场景）：不算执行，最近执行仍是上一轮的失败。
    _run(store, "v-1", [(case, "skipped")])
    got = _latest_by_code(rt, projectVersionId="v-1")
    assert got[case["code"]] == {
        "status": "failed",
        "runCode": first["code"],
        "runAt": first["startedAt"],
    }
    # 再跑一轮通过：首见（最新）即覆盖为通过。
    newest = _run(store, "v-1", [(case, "passed")])
    got = _latest_by_code(rt)
    assert got[case["code"]] == {
        "status": "passed",
        "runCode": newest["code"],
        "runAt": newest["startedAt"],
    }


def test_latest_exec_is_version_scoped(tmp_path: Any) -> None:
    _, store, rt = _runtime(tmp_path)
    c_v1 = _case(store, "v-1", "版本一用例")
    c_v2 = _case(store, "v-2", "版本二用例")
    run_v1 = _run(store, "v-1", [(c_v1, "passed")])
    run_v2 = _run(store, "v-2", [(c_v2, "failed")])

    # 版本过滤视图：各自只看到本版本的执行。
    got_v1 = _latest_by_code(rt, projectVersionId="v-1")
    assert got_v1[c_v1["code"]]["runCode"] == run_v1["code"]
    assert got_v1[c_v1["code"]]["status"] == "passed"
    got_v2 = _latest_by_code(rt, projectVersionId="v-2")
    assert got_v2[c_v2["code"]]["runCode"] == run_v2["code"]
    assert got_v2[c_v2["code"]]["status"] == "failed"

    # 全版本视图：各自取到自己版本最近一次执行，不串版本。
    got_all = _latest_by_code(rt)
    assert got_all[c_v1["code"]]["runCode"] == run_v1["code"]
    assert got_all[c_v2["code"]]["runCode"] == run_v2["code"]

    # 跨版本脏数据（runs/start 不校验用例 id 属于该版本）：执行记录版本必须与用例版本一致才生效。
    stray = _run(store, "v-2", [(c_v1, "error")])
    got_v1 = _latest_by_code(rt, projectVersionId="v-1")
    assert got_v1[c_v1["code"]]["runCode"] == run_v1["code"], "版本过滤视图不得采纳他版本执行"
    got_all = _latest_by_code(rt)
    assert got_all[c_v1["code"]]["runCode"] == run_v1["code"], "全版本视图同样按用例版本隔离"
    assert stray["code"] != run_v1["code"]


def test_cases_list_has_no_review_status_projection_or_filter(tmp_path: Any) -> None:
    """评审流转移除的 fail-closed 口径（实现口径：未知 status 参数忽略、投影不返回 status）。

    - 创建默认不再有草稿语义：用例投影里根本没有 ``status`` 字段（前端不再消费）；
    - ``status`` 筛选参数不存在：cases/list 收到它按未知参数忽略（不报错、不过滤），
      与 keyword / module 等可选筛选的宽松读取口径一致；
    - 编辑（store.update_case）不再打回评审：返回投影同样没有 ``status`` 字段；
    - ``cases/review`` 动作已从 worker 注册表移除：调用 fail-closed 报 Unsupported action。
    """
    _, store, rt = _runtime(tmp_path)
    case = _case(store, "v-1", "用例只看执行结果")
    assert "status" not in case, "创建投影不再返回评审 status 字段"
    _run(store, "v-1", [(case, "passed")])

    # 未知 status 参数按未知参数忽略：不报错、不过滤（用例照常返回）。
    res = rt.handle_invoke("cases/list", {"_host": HOST, "projectVersionId": "v-1", "status": "pending"})
    assert res["ok"] is True
    codes = [str(item["code"]) for item in res["items"]]
    assert case["code"] in codes, "status 筛选参数不存在，传入即被忽略"
    for item in res["items"]:
        assert "status" not in item, "列表投影不返回评审 status 字段"
    item = next(i for i in res["items"] if str(i["code"]) == case["code"])
    assert item["latestExec"]["status"] == "passed"

    updated = store.update_case("t-1", "p-ui", case["id"], {"description": "改一次"}, actor="u-1")
    assert "status" not in updated, "编辑投影不再返回评审 status 字段"

    # 评审动作已移除：worker 层 fail-closed（未知动作）。
    with pytest.raises(ValueError, match="Unsupported action"):
        rt.handle_invoke("cases/review", {"_host": HOST, "id": case["id"], "reviewAction": "submit"})


# ---------- frontend source contract ----------


def test_cases_ui_renders_latest_exec_pill_only() -> None:
    """评审流转移除后的口径：执行结果列只渲染最近执行 pill（表头 colExecStatus）。

    有最近执行时按执行结果渲染 pill，悬停提示最近执行的编号与时间；从未执行时列留空。
    评审状态 pill 与「评审状态」筛选（caseStatuses / caseFilterStatus）已随评审流转一并移除。
    新前端是 React + antd 工程（CasesTab.tsx），行为语义由插件 vitest 覆盖，这里按源码契约钉住。
    """
    cases_tsx = (UI_SRC / "pages" / "ui-automation" / "cases" / "CasesTab.tsx").read_text(encoding="utf-8")
    # 执行结果列只渲染最近执行 pill，悬停提示最近执行的编号与时间。
    assert "c.latestExec ?" in cases_tsx
    assert "copy.execStatuses[c.latestExec.status] || c.latestExec.status" in cases_tsx
    assert "copy.latestExecTitle(c.latestExec.runCode || '—', formatTime(c.latestExec.runAt))" in cases_tsx
    assert "title: copy.colExecStatus" in cases_tsx
    # 评审状态 pill 与评审状态筛选已移除。
    assert "caseStatuses" not in cases_tsx
    assert "caseFilterStatus" not in cases_tsx
    # 执行记录表头用 colRunStatus（t-1276：执行结果口径；运行详情 KPI 仍用 colStatus）。
    runs_tsx = (UI_SRC / "pages" / "ui-automation" / "runs" / "RunsTab.tsx").read_text(encoding="utf-8")
    assert "title: copy.colRunStatus" in runs_tsx


def test_cases_table_header_and_i18n_keys_are_paired() -> None:
    """评审流转移除后的口径：用例表头用 colExecStatus（执行结果列只看最近执行）。

    执行记录表头用 colRunStatus；i18n 键 colExecStatus 且 zh / en 成对，评审状态键
    （caseStatuses / allStatuses）与评审操作键（reviewSubmit / reviewApprove / reviewReject /
    reviewNotePlaceholder）成对删除；zh / en 不得互串。
    """
    cases_tsx = (UI_SRC / "pages" / "ui-automation" / "cases" / "CasesTab.tsx").read_text(encoding="utf-8")
    assert "title: copy.colExecStatus" in cases_tsx
    assert "title: copy.colStatus" not in cases_tsx
    runs_tsx = (UI_SRC / "pages" / "ui-automation" / "runs" / "RunsTab.tsx").read_text(encoding="utf-8")
    assert "title: copy.colRunStatus" in runs_tsx

    i18n = (UI_SRC / "i18n" / "index.ts").read_text(encoding="utf-8")
    zh, en = i18n.split("const en: Copy = {", 1)
    for key in ("colStatus", "colRunStatus", "colExecStatus", "execStatuses", "latestExecTitle"):
        assert re.search(rf"\b{key}:", zh) and re.search(rf"\b{key}:", en), key
    assert "colExecStatus: '执行结果'" in zh and "colExecStatus: 'Exec Result'" in en
    assert "colStatus: '状态'" in zh and "colStatus: 'Status'" in en
    assert "passed: '通过', failed: '失败', error: '错误'" in zh
    assert "passed: 'Passed', failed: 'Failed', error: 'Error'" in en
    assert "最近执行：" in zh and "Last run:" in en
    # 评审键 zh / en 成对删除；zh / en 不得互串。
    for key in ("caseStatuses", "allStatuses", "reviewSubmit", "reviewApprove", "reviewReject", "reviewNotePlaceholder"):
        assert not re.search(rf"\b{key}:", i18n), key
    assert "执行状态" not in en and "Execution" not in zh
