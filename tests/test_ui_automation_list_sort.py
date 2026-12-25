"""UI 自动化插件：服务端列表排序回归（cases / suites / runs）。

覆盖：排序白名单（合法字段生效、未知字段回落默认）、升 / 降双向、非法方向回落默认方向、
分页前排序（跨页顺序稳定、主键相同值走 tiebreaker 不重不漏）、latestExec 派生列排序。
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/
HOST = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}


def _load_modules() -> dict[str, Any]:
    """Load ui-automation modules under isolated sys.modules aliases (same pattern as sibling tests)."""
    cache_key = "_wharttest_ui_automation_list_sort_loaded"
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
    rt = mods["worker"].UiAutomationRuntime(store)
    return mods, store, rt


def _call(rt: Any, action: str, **params: Any) -> dict[str, Any]:
    res = rt.handle_invoke(action, {"_host": HOST, **params})
    assert res["ok"] is True, res
    return res


def _pages(rt: Any, action: str, *, page_size: int, **params: Any) -> list[dict[str, Any]]:
    """按 pageSize 翻完所有页，返回按页顺序拼起来的 items（验证跨页排序一致性）。"""
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        res = _call(rt, action, page=page, pageSize=page_size, **params)
        batch = res["items"]
        items.extend(batch)
        if len(batch) < page_size or len(items) >= int(res["total"]):
            return items
        page += 1


def _update(store: Any, table: str, row_id: str, **columns: Any) -> None:
    with sqlite3.connect(store.db_path) as conn:
        assignments = ", ".join(f"{column} = ?" for column in columns)
        conn.execute(
            f"UPDATE {table} SET {assignments} WHERE id = ?",
            [*columns.values(), row_id],
        )


def _case(store: Any, version: str, name: str, **extra: Any) -> dict[str, Any]:
    payload = {"name": name, "steps": [{"action": "goto", "value": "/login"}], **extra}
    return store.create_case("t-1", "p-ui", version, payload, actor="u-1")


def _ids(items: list[dict[str, Any]]) -> list[str]:
    return [str(item["id"]) for item in items]


def _run(store: Any, version: str, name: str, *, total: int, passed: int, results: list[dict[str, Any]] | None = None, status: str = "done", node: dict[str, Any] | None = None) -> dict[str, Any]:
    run = store.create_run(
        "t-1",
        "p-ui",
        version,
        name=name,
        environment=None,
        node=node,
        case_ids=[str(r.get("caseId")) for r in (results or []) if r.get("caseId")],
        suite_ids=[],
        total=total,
        headless=True,
        actor="u-1",
    )
    store.finish_run(
        "t-1",
        "p-ui",
        run["id"],
        status=status,
        results=results or [],
        passed=passed,
        failed=0,
        error=0,
        skipped=0,
    )
    return store.get_run("t-1", "p-ui", run["id"])


# ---------- cases/list ----------


def test_cases_list_sort_whitelist_both_directions_and_pagination(tmp_path: Any) -> None:
    _, store, rt = _runtime(tmp_path)
    names = ["echo", "alpha", "golf", "bravo", "delta", "charlie", "foxtrot"]
    modules = ["mod-z", "mod-a", "mod-c", "mod-b", "mod-a", "mod-c", "mod-b"]
    priorities = ["P2", "P0", "P1", "P0", "P2", "P1", "P0"]
    step_counts = [3, 1, 5, 2, 7, 2, 4]
    cases: list[dict[str, Any]] = []
    for index, name in enumerate(names):
        case = _case(
            store,
            "v-1",
            name,
            module=modules[index],
            priority=priorities[index],
            steps=[{"action": "goto", "value": "/x"}] * step_counts[index],
        )
        _update(store, "ui_cases", case["id"], updated_at=f"2026-01-0{index + 1}T00:00:00Z")
        case["updatedAt"] = f"2026-01-0{index + 1}T00:00:00Z"
        cases.append(case)
    by_id = {str(c["id"]): c for c in cases}

    def expected(key: str, reverse: bool) -> list[str]:
        # 默认 tiebreak = code DESC, id ASC：先按 tiebreak 排好，再稳定排序主键。
        ordered = sorted(cases, key=lambda c: str(c["id"]))
        ordered.sort(key=lambda c: str(c["code"] or ""), reverse=True)
        if key in ("code", "name", "module", "priority"):
            field = {"code": "code", "name": "name", "module": "module", "priority": "priority"}[key]
            ordered.sort(key=lambda c: str(c[field] or "").lower(), reverse=reverse)
        elif key == "stepCount":
            ordered.sort(key=lambda c: int(c["stepCount"]), reverse=reverse)
        else:
            ordered.sort(key=lambda c: str(c["updatedAt"]), reverse=reverse)
        return [str(c["id"]) for c in ordered]

    for key in ("code", "name", "module", "priority", "stepCount", "updatedAt"):
        for direction in ("asc", "desc"):
            got = _pages(rt, "cases/list", page_size=2, projectVersionId="v-1", sortBy=key, sortDir=direction)
            assert _ids(got) == expected(key, direction == "desc"), (key, direction)
            assert len({i["id"] for i in got}) == len(cases), "跨页不得重 / 漏"
            assert all(i["id"] in by_id for i in got)

    # versionId 也是白名单字段：两个版本混排时按版本 id 分组。
    other = _case(store, "v-2", "version-two")
    got_versions = _pages(rt, "cases/list", page_size=2, allVersions="1", sortBy="versionId", sortDir="desc")
    assert got_versions[0]["versionId"] == "v-2"
    assert other["id"] in _ids(got_versions)


def test_cases_list_tiebreaker_is_stable_across_pages(tmp_path: Any) -> None:
    _, store, rt = _runtime(tmp_path)
    cases = [_case(store, "v-1", f"same-{i}", priority="P1", module="same") for i in range(7)]
    # 主键相同（全部 P1）：tiebreaker 固定 code DESC, id ASC，跨页顺序稳定且不重不漏。
    for direction in ("asc", "desc"):
        got = _pages(rt, "cases/list", page_size=2, projectVersionId="v-1", sortBy="priority", sortDir=direction)
        assert _ids(got) == [str(c["id"]) for c in sorted(cases, key=lambda c: str(c["code"]), reverse=True)]
    # 全量按 module 排序（值全同）同样验证稳定 tiebreaker。
    got = _pages(rt, "cases/list", page_size=3, projectVersionId="v-1", sortBy="module", sortDir="asc")
    assert len(got) == 7 and len({i["id"] for i in got}) == 7


def test_cases_list_invalid_sort_falls_back_to_default(tmp_path: Any) -> None:
    _, store, rt = _runtime(tmp_path)
    for i in range(5):
        case = _case(store, "v-1", f"case-{i}")
        _update(store, "ui_cases", case["id"], updated_at=f"2026-01-0{i + 1}T00:00:00Z")
    default = _call(rt, "cases/list", projectVersionId="v-1", pageSize=20)["items"]
    # 未知字段 / SQL 注入样式字符串：整体回落默认（updated_at desc, code desc），不报错。
    bogus = _call(rt, "cases/list", projectVersionId="v-1", pageSize=20, sortBy="name; DROP TABLE ui_cases", sortDir="asc")["items"]
    assert _ids(bogus) == _ids(default)
    # 已知字段 + 非法方向：方向回落默认 desc。
    bad_dir = _call(rt, "cases/list", projectVersionId="v-1", pageSize=20, sortBy="updatedAt", sortDir="sideways")["items"]
    assert _ids(bad_dir) == _ids(default)
    # 合法升序与默认倒序不同（证明确实按参数排）。
    asc = _call(rt, "cases/list", projectVersionId="v-1", pageSize=20, sortBy="updatedAt", sortDir="asc")["items"]
    assert _ids(asc) == list(reversed(_ids(default)))


def test_cases_list_latest_exec_sort_orders_status_then_ties(tmp_path: Any) -> None:
    _, store, rt = _runtime(tmp_path)
    c_pass1 = _case(store, "v-1", "p1")
    c_pass2 = _case(store, "v-1", "p2")
    c_fail = _case(store, "v-1", "f1")
    c_error = _case(store, "v-1", "e1")
    c_none = _case(store, "v-1", "n1")
    c_skipped = _case(store, "v-1", "s1")
    results = [
        {"caseId": c_pass1["id"], "status": "passed"},
        {"caseId": c_pass2["id"], "status": "passed"},
        {"caseId": c_fail["id"], "status": "failed"},
        {"caseId": c_error["id"], "status": "error"},
        {"caseId": c_skipped["id"], "status": "skipped"},
    ]
    _run(store, "v-1", "带执行结果", total=5, passed=2, results=results)

    pass_ids_by_code_desc = sorted(
        [str(c_pass1["id"]), str(c_pass2["id"])],
        key=lambda cid: next(c["code"] for c in (c_pass1, c_pass2) if c["id"] == cid),
        reverse=True,
    )
    asc = _pages(rt, "cases/list", page_size=2, projectVersionId="v-1", sortBy="latestExec", sortDir="asc")
    assert _ids(asc) == [
        *pass_ids_by_code_desc,
        str(c_fail["id"]),
        str(c_error["id"]),
        str(c_skipped["id"]),
        str(c_none["id"]),
    ]  # skipped 不算执行，与未执行同属缺席，恒排尾（组内 code DESC）
    assert len(asc) == 6 and len({i["id"] for i in asc}) == 6
    assert all("latestExec" in i for i in asc)

    desc = _pages(rt, "cases/list", page_size=2, projectVersionId="v-1", sortBy="latestExec", sortDir="desc")
    # 降序：状态序反转，但缺席（未执行 / 仅 skipped）仍恒定排尾。
    assert _ids(desc) == [
        str(c_error["id"]),
        str(c_fail["id"]),
        *pass_ids_by_code_desc,
        str(c_skipped["id"]),
        str(c_none["id"]),
    ]
    assert len(desc) == 6 and len({i["id"] for i in desc}) == 6


# ---------- suites/list ----------


def test_suites_list_sort_whitelist_directions_and_pagination(tmp_path: Any) -> None:
    _, store, rt = _runtime(tmp_path)
    cases = [_case(store, "v-1", f"c-{i}") for i in range(4)]
    names = ["zeta", "alpha", "delta", "bravo", "charlie"]
    case_counts = [3, 0, 2, 4, 1]
    stop_flags = [True, False, True, False, True]
    suites: list[dict[str, Any]] = []
    for index, name in enumerate(names):
        suite = store.create_suite(
            "t-1",
            "p-ui",
            "v-1",
            {
                "name": name,
                "caseIds": [c["id"] for c in cases[: case_counts[index]]],
                "stopOnFail": stop_flags[index],
            },
            actor="u-1",
        )
        _update(store, "test_suites", suite["id"], updated_at=f"2026-02-0{index + 1}T00:00:00Z")
        suites.append(store.get_suite("t-1", "p-ui", suite["id"]))

    def expected(key: str, reverse: bool) -> list[str]:
        ordered = sorted(suites, key=lambda s: str(s["id"]))
        ordered.sort(key=lambda s: str(s["code"] or ""), reverse=True)
        if key in ("code", "name"):
            ordered.sort(key=lambda s: str(s[key]).lower(), reverse=reverse)
        elif key == "caseCount":
            ordered.sort(key=lambda s: int(s["caseCount"]), reverse=reverse)
        elif key == "stopOnFail":
            ordered.sort(key=lambda s: int(bool(s["stopOnFail"])), reverse=reverse)
        else:
            ordered.sort(key=lambda s: str(s["updatedAt"]), reverse=reverse)
        return [str(s["id"]) for s in ordered]

    for key in ("code", "name", "caseCount", "stopOnFail", "updatedAt"):
        for direction in ("asc", "desc"):
            got = _pages(rt, "suites/list", page_size=2, projectVersionId="v-1", sortBy=key, sortDir=direction)
            assert _ids(got) == expected(key, direction == "desc"), (key, direction)
            assert len({i["id"] for i in got}) == len(suites)

    default = _call(rt, "suites/list", projectVersionId="v-1", pageSize=20)["items"]
    bogus = _call(rt, "suites/list", projectVersionId="v-1", pageSize=20, sortBy="bogus", sortDir="asc")["items"]
    assert _ids(bogus) == _ids(default)
    bad_dir = _call(rt, "suites/list", projectVersionId="v-1", pageSize=20, sortBy="name", sortDir="oops")["items"]
    assert _ids(bad_dir) == [str(s["id"]) for s in sorted(suites, key=lambda s: str(s["name"]), reverse=True)]


# ---------- runs/list ----------


def test_runs_list_sort_whitelist_directions_and_pagination(tmp_path: Any) -> None:
    _, store, rt = _runtime(tmp_path)
    specs = [
        ("z-run", "Node B", "done", 4, 1, "2026-03-01T00:00:00Z", 1000),
        ("a-run", "Node A", "failed", 4, 3, "2026-03-02T00:00:00Z", 4000),
        ("m-run", "Node C", "cancelled", 5, 2, "2026-03-03T00:00:00Z", 2000),
        ("b-run", "Node A", "done", 0, 0, "2026-03-04T00:00:00Z", 0),
        ("c-run", "Node B", "done", 4, 4, None, 3000),
    ]
    runs: list[dict[str, Any]] = []
    for index, (name, node_name, status, total, passed, started, duration_ms) in enumerate(specs):
        run = _run(
            store,
            "v-1",
            name,
            total=total,
            passed=passed,
            status=status,
            node={"nodeId": f"n-{index}", "name": node_name},
        )
        created = f"2026-03-01T00:00:0{index}Z"
        started_at = started if started is not None else None
        runs.append((run, created, started_at, duration_ms))
        _update(store, "runs", run["id"], created_at=created, started_at=started_at)

    # 用真实时间戳写 started / finished，保证 julianday 表达式可解析。
    for run, _created, started_at, duration_ms in runs:
        if started_at is None:
            continue
        start_dt = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        finish_dt = start_dt + timedelta(milliseconds=duration_ms)
        _update(
            store,
            "runs",
            run["id"],
            started_at=start_dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            finished_at=finish_dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        )
    store_runs = [store.get_run("t-1", "p-ui", run["id"]) for run, *_ in runs]
    by_id = {str(r["id"]): r for r in store_runs}

    def expected(key: str, reverse: bool) -> list[str]:
        def value(run: dict[str, Any]) -> Any:
            if key in ("code", "name", "status", "nodeName"):
                return str(run.get(key) or "").lower() if key != "status" else str(run.get(key) or "")
            if key == "progress":
                total = int(run["total"] or 0)
                return (float(run["passed"]) / total) if total else None
            if key == "durationMs":
                return int(run["durationMs"] or 0)
            return str(run["startedAt"] or run["createdAt"])

        ordered = sorted(store_runs, key=lambda r: str(r["id"]))
        ordered.sort(key=lambda r: str(r["code"] or ""), reverse=True)
        present = [r for r in ordered if value(r) is not None]
        absent = [r for r in ordered if value(r) is None]
        present.sort(key=lambda r: value(r), reverse=reverse)
        ordered = present + absent  # NULLS LAST 恒排尾
        return [str(r["id"]) for r in ordered]

    for key in ("code", "name", "status", "nodeName", "progress", "durationMs", "startedAt"):
        for direction in ("asc", "desc"):
            got = _pages(rt, "runs/list", page_size=2, projectVersionId="v-1", sortBy=key, sortDir=direction)
            assert _ids(got) == expected(key, direction == "desc"), (key, direction, _ids(got), expected(key, direction == "desc"))
            assert len({i["id"] for i in got}) == len(runs)
            assert all(i["id"] in by_id for i in got)

    default = _call(rt, "runs/list", projectVersionId="v-1", pageSize=20)["items"]
    bogus = _call(rt, "runs/list", projectVersionId="v-1", pageSize=20, sortBy="bogus", sortDir="asc")["items"]
    assert _ids(bogus) == _ids(default)
    bad_dir = _call(rt, "runs/list", projectVersionId="v-1", pageSize=20, sortBy="name", sortDir="oops")["items"]
    assert _ids(bad_dir) == expected("name", True)


def test_runs_list_tiebreaker_is_stable_across_pages(tmp_path: Any) -> None:
    _, store, rt = _runtime(tmp_path)
    runs = []
    for i in range(7):
        run = _run(store, "v-1", f"same-{i}", total=1, passed=1, status="done")
        _update(store, "runs", run["id"], created_at=f"2026-04-0{i + 1}T00:00:00Z")
        runs.append(store.get_run("t-1", "p-ui", run["id"]))
    for direction in ("asc", "desc"):
        got = _pages(rt, "runs/list", page_size=2, projectVersionId="v-1", sortBy="status", sortDir=direction)
        assert _ids(got) == [
            str(r["id"]) for r in sorted(runs, key=lambda r: str(r["code"]), reverse=True)
        ]
    got = _pages(rt, "runs/list", page_size=3, projectVersionId="v-1", sortBy="status", sortDir="asc")
    assert len(got) == 7 and len({i["id"] for i in got}) == 7
