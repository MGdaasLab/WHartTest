"""Regression tests for ONES WHTEST-1136 / 1137 / 1101 / 1042 / 966 / 857 (requirements side).

Each test reproduces the original defect and asserts the product-level fix. Isolated to tmp_path;
never touches data/ or the local development database. The cross-plugin write chain is exercised
against the real Test Cases store (loaded by path under a private module name).
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "requirements"
REQ_BACKEND_DIR = REQ_PLUGIN_DIR / "backend"
TC_PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "test-cases"
TC_BACKEND_DIR = TC_PLUGIN_DIR / "backend"


def _load_req_modules() -> tuple[Any, Any, Any]:
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    import ai_prompts  # type: ignore[import-not-found]
    import parser  # type: ignore[import-not-found]
    import store  # type: ignore[import-not-found]

    return parser, ai_prompts, store


def _load_req_worker() -> Any:
    _load_req_modules()
    mod_name = "_wharttest_requirements_worker_wave2"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, REQ_BACKEND_DIR / "worker.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_tc_module(private_name: str, filename: str) -> Any:
    cached = sys.modules.get(private_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(private_name, TC_BACKEND_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[private_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _runtime(tmp_path: Path, name: str) -> tuple[Any, Any, dict[str, str]]:
    _parser, _ai, store_mod = _load_req_modules()
    worker_mod = _load_req_worker()
    store = store_mod.RequirementsStore(tmp_path / name)
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-wave2", "userId": "u-1", "userDisplayName": "QA"}
    return rt, store, host


def _import_doc(rt: Any, host: dict[str, str], *, name: str = "wave2.md", text: str, **kw: Any) -> str:
    payload = {
        "_host": host,
        "name": name,
        "filename": name,
        "fileBase64": base64.b64encode(text.encode()).decode("ascii"),
    }
    payload.update(kw)
    res = rt.handle_invoke("documents/import", payload)
    assert res["ok"] is True, res
    return str(res["document"]["id"])


def _draft_raw(title: str = "用例A", steps: list[dict[str, str]] | None = None) -> str:
    return json.dumps(
        {
            "cases": [
                {
                    "requirementCode": "REQ-1",
                    "title": title,
                    "priority": "P1",
                    "preconditions": "",
                    "steps": steps if steps is not None else [{"action": "打开页面", "expected": "页面显示"}],
                    "remark": "",
                }
            ]
        },
        ensure_ascii=False,
    )


# ---------- WHTEST-1136: module name limit unified to the receiver's 100 chars ----------


def test_generate_cases_module_clipped_to_receiver_limit(tmp_path: Path) -> None:
    """A 101-120 char requirement module name must not produce a draft the case store rejects."""
    _parser, ai, _store = _load_req_modules()
    tc_store_mod = _load_tc_module("_tc_wave2_store", "store.py")
    long_module = "模" * 110
    req = {"id": "r1", "code": "REQ-1", "title": "长模块需求", "moduleName": long_module, "priority": "P1"}
    parsed = ai.parse_generate_cases_ai_response(_draft_raw(), [req])
    case = parsed["cases"][0]
    # Before the fix the parser clipped to 120, shipping 110 chars into a 100-char receiver.
    assert len(case["module"]) == tc_store_mod.MAX_MODULE == 100
    assert case["module"] == long_module[:100]

    tc = tc_store_mod.TestCasesStore(tmp_path / "tc")
    created = tc.create_case(
        tenant_id="t-1",
        project_id="p-wave2",
        project_version_id="pv-1",
        data={
            "title": case["title"],
            "module": case["module"],
            "priority": case["priority"],
            "steps": case["steps"],
            "requirements": [case["requirement"]],
        },
        actor="u-1",
    )
    assert created["module"] == long_module[:100]

    # The receiver limit is NOT relaxed: 101 chars still fails closed with invalid_input.
    with pytest.raises(tc_store_mod.StoreError) as exc:
        tc.create_case(
            tenant_id="t-1",
            project_id="p-wave2",
            project_version_id="pv-1",
            data={"title": "超限", "module": "模" * 101},
            actor="u-1",
        )
    assert exc.value.code == "invalid_input"


def test_cases_create_export_schema_matches_store_module_limit() -> None:
    """cases.create@1 input schema, the parser clip and the store must declare one single limit."""
    _parser, ai, _store = _load_req_modules()
    tc_store_mod = _load_tc_module("_tc_wave2_store", "store.py")
    manifest = yaml.safe_load((TC_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    export = next(e for e in manifest["exports"] if e["name"] == "cases.create@1")
    schema_limit = export["inputSchema"]["properties"]["module"]["maxLength"]
    assert schema_limit == tc_store_mod.MAX_MODULE == ai.MAX_GENERATE_MODULE == 100


def test_generate_cases_chain_via_worker_and_case_store(tmp_path: Path) -> None:
    """Full chain: document import -> requirement point -> parse drafts -> write into Test Cases."""
    rt, store, host = _runtime(tmp_path, "req-chain")
    tc_store_mod = _load_tc_module("_tc_wave2_store", "store.py")
    module_name = "功" * 60
    # Markdown headings are clipped to 48 chars by the parser (the store caps module names at 60).
    expected_module = module_name[:48]
    md = f"# 规格说明\n\n## {module_name}\n\n- 支持密码登录\n- 支持验证码登录\n"
    _import_doc(rt, host, text=md)
    reqs = store.list_requirements("t-1", "p-wave2")["items"]
    assert reqs, "import should create requirement points"
    req = reqs[0]
    assert req["moduleName"] == expected_module
    parsed = rt.handle_invoke(
        "ai/prepare-generate-cases",
        {"_host": host, "requirementIds": [req["id"]], "parseRawText": _draft_raw()},
    )
    assert parsed["ok"] is True, parsed
    tc = tc_store_mod.TestCasesStore(tmp_path / "tc-chain")
    for case in parsed["cases"]:
        created = tc.create_case(
            tenant_id="t-1",
            project_id="p-wave2",
            project_version_id="pv-1",
            data={
                "title": case["title"],
                "module": case["module"],
                "steps": case["steps"],
                "requirements": [case["requirement"]],
            },
            actor="u-1",
        )
        assert created["module"] == expected_module
        assert created["requirements"][0]["id"] == req["id"]


# ---------- WHTEST-1137: steps with an empty action must never reach the case store ----------


def test_generate_steps_drop_empty_action_steps(tmp_path: Path) -> None:
    """The store rejects the WHOLE case when any kept step has an empty action; drop them early."""
    _parser, ai, _store = _load_req_modules()
    tc_store_mod = _load_tc_module("_tc_wave2_store", "store.py")
    req = {"id": "r1", "code": "REQ-1", "title": "需求", "moduleName": "模块", "priority": "P1"}
    steps = [
        {"action": "", "expected": "只有预期没有操作"},
        {"action": "打开页面", "expected": "页面显示"},
        {"action": "   ", "expected": "空白操作"},
        {"action": "点击提交", "expected": ""},
    ]
    parsed = ai.parse_generate_cases_ai_response(_draft_raw(steps=steps), [req])
    case = parsed["cases"][0]
    assert case["steps"] == [
        {"action": "打开页面", "expected": "页面显示"},
        {"action": "点击提交", "expected": ""},
    ]
    tc = tc_store_mod.TestCasesStore(tmp_path / "tc-steps")
    created = tc.create_case(
        tenant_id="t-1",
        project_id="p-wave2",
        project_version_id="pv-1",
        data={"title": case["title"], "module": case["module"], "steps": case["steps"]},
        actor="u-1",
    )
    assert created["stepsCount"] == 2

    # A draft whose steps ALL lack an action is rejected at parse time, not shipped to fail the write.
    with pytest.raises(ai.AiResponseParseError):
        ai.parse_generate_cases_ai_response(
            _draft_raw(steps=[{"action": "", "expected": "只有预期"}]), [req]
        )
    parsed2 = ai.parse_generate_cases_ai_response(
        json.dumps(
            {
                "cases": [
                    {"requirementCode": "REQ-1", "title": "全空步骤", "steps": [{"action": "", "expected": "x"}]},
                    {"requirementCode": "REQ-1", "title": "可用用例", "steps": [{"action": "操作", "expected": "预期"}]},
                ]
            },
            ensure_ascii=False,
        ),
        [req],
    )
    assert [c["title"] for c in parsed2["cases"]] == ["可用用例"]
    assert {"title": "全空步骤", "reason": "missing_steps"} in parsed2["rejected"]


# ---------- WHTEST-1101: whole-word boilerplate matching keeps real non-functional chapters ----------


def test_boilerplate_suffix_and_background_headings(tmp_path: Path) -> None:
    parser_mod, _ai, _store = _load_req_modules()
    for title in (
        "修订记录表",
        "版本历史记录",
        "变更记录说明",
        "参考资料清单",
        "行业背景",
        "1.2 行业背景",
        "公司背景",
        "技术背景",
        "客户背景",
        "组织背景",
        "修订记录表（2026 版）",
    ):
        assert parser_mod._is_boilerplate_heading(title) is True, title
    # WHTEST-910 must not regress: functional headings that merely contain the words stay functional.
    for title in (
        "版本历史对比",
        "背景音乐设置",
        "商品目录浏览",
        "流程定义",
        "数据目录",
        "术语管理",
        "指标定义",
        "登录背景图上传",
        "技术背景图配置",
        "变更记录说明文档下载",
    ):
        assert parser_mod._is_boilerplate_heading(title) is False, title

    rt, _store2, host = _runtime(tmp_path, "req-bp")
    md = (
        "# 需求规格说明书\n\n"
        "## 修订记录表\n\n| 版本 | 日期 |\n| --- | --- |\n| v1 | 2026-01-01 |\n\n"
        "## 1.2 行业背景\n\n行业概述。\n\n"
        "## 2 功能需求\n\n- 支持密码登录\n"
    )
    preview = rt.handle_invoke(
        "documents/detect-preview",
        {"_host": host, "filename": "bp.md", "fileBase64": base64.b64encode(md.encode()).decode("ascii"), "moduleLevel": 2},
    )
    assert preview["ok"] is True, preview
    flags = {m["name"]: m["boilerplate"] for m in preview["detectedModules"]}
    assert flags.get("修订记录表") is True
    assert flags.get("1.2 行业背景") is True
    assert flags.get("2 功能需求") is False


# ---------- WHTEST-1042: compare-workbench code panel headers are bilingual ----------


def test_compare_code_headers_use_i18n_copy() -> None:
    # 前端已 React 化（legacy app.js 已删除）：代码变更面板的表头守卫改读 compare/CodePanel.tsx，
    # 六个列头都从 i18n copy 键取文案（compare/AlignPanel 与 pytest 导出守卫不受影响）。
    code_panel_tsx = (
        REQ_PLUGIN_DIR
        / "frontend" / "src" / "pages" / "requirements" / "components" / "compare" / "CodePanel.tsx"
    ).read_text(encoding="utf-8")
    for key in ("cmpCodeColFile", "cmpCodeColRepo", "cmpCodeColStatus", "cmpCodeColCommit", "cmpCodeColSummary", "cmpCodeColTime"):
        assert f"copy.{key}" in code_panel_tsx, key
    # React 等价守卫：不允许把英文列名硬编码进 JSX 表头（表头一律 copy.cmpCodeCol* 渲染）
    for hardcoded in (">File</th>", ">Summary</th>", ">Repo</th>", ">Status</th>", ">Commit</th>", ">Time</th>"):
        assert hardcoded not in code_panel_tsx, hardcoded


def test_requirements_i18n_zh_en_symmetry_node(tmp_path: Path) -> None:
    """zh / en dictionaries stay key-symmetric (AGENTS.md §5), including the new header keys."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过 i18n 对称用例")
    harness = tmp_path / "req_i18n.test.mjs"
    harness.write_text(
        """
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const raw = fs.readFileSync(process.env.REQ_I18N_PATH, 'utf8');
const src = raw.replace(/export default COPIES;?/, 'window.REQ_I18N = COPIES;');
const win = {};
const sandbox = { window: win };
vm.createContext(sandbox);
vm.runInContext(src, sandbox);
const dict = win.REQ_I18N;

test('zh / en key sets are identical', () => {
  const zh = Object.keys(dict.zh).sort();
  const en = Object.keys(dict.en).sort();
  assert.deepEqual(zh, en);
});

test('code panel header keys exist in both languages', () => {
  for (const key of ['cmpCodeColFile', 'cmpCodeColRepo', 'cmpCodeColStatus', 'cmpCodeColCommit', 'cmpCodeColSummary', 'cmpCodeColTime']) {
    assert.equal(typeof dict.zh[key], 'string', key);
    assert.equal(typeof dict.en[key], 'string', key);
    assert.ok(dict.zh[key].length > 0 && dict.en[key].length > 0, key);
  }
  assert.equal(dict.zh.cmpCodeColFile, '文件');
  assert.equal(dict.en.cmpCodeColFile, 'File');
});
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [node, "--test", "--test-reporter=tap", str(harness)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "REQ_I18N_PATH": str(REQ_PLUGIN_DIR / "frontend" / "src" / "i18n" / "copies.js")},
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    assert "# fail 0" in result.stdout, result.stdout[-2000:]


# ---------- WHTEST-966: deleting a requirement deletes its change history ----------


def _strip_history_fk(db_path: Path) -> None:
    """Simulate a legacy database whose requirement_history table has no FK cascade clause."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("ALTER TABLE requirement_history RENAME TO rh_old")
        conn.execute(
            "CREATE TABLE requirement_history ("
            "id TEXT PRIMARY KEY, requirement_id TEXT NOT NULL, action TEXT NOT NULL, "
            "actor TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', "
            "diff_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO requirement_history SELECT * FROM rh_old")
        conn.execute("DROP TABLE rh_old")
        conn.commit()
    finally:
        conn.close()


def _history_count(db_path: Path, req_id: str | None = None) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        if req_id is None:
            return int(conn.execute("SELECT COUNT(*) FROM requirement_history").fetchone()[0])
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM requirement_history WHERE requirement_id = ?", (req_id,)
            ).fetchone()[0]
        )
    finally:
        conn.close()


def test_delete_requirement_cleans_history(tmp_path: Path) -> None:
    _parser, _ai, store_mod = _load_req_modules()
    store = store_mod.RequirementsStore(tmp_path / "req-del")
    req = store.create_requirement(tenant_id="t-1", project_id="p-wave2", title="需求A", actor="u-1")
    store.update_requirement("t-1", "p-wave2", req["id"], changes={"title": "需求A改"}, actor="u-1")
    assert _history_count(store.db_path, req["id"]) >= 2
    store.delete_requirement("t-1", "p-wave2", req["id"])
    assert _history_count(store.db_path, req["id"]) == 0


def test_delete_requirement_cleans_history_without_fk_cascade(tmp_path: Path) -> None:
    """Legacy tables without the FK clause must not keep orphan history rows (the reported symptom)."""
    _parser, _ai, store_mod = _load_req_modules()
    store = store_mod.RequirementsStore(tmp_path / "req-del-legacy")
    _strip_history_fk(store.db_path)
    req = store.create_requirement(tenant_id="t-1", project_id="p-wave2", title="遗留需求", actor="u-1")
    store.update_requirement("t-1", "p-wave2", req["id"], changes={"title": "遗留需求改"}, actor="u-1")
    assert _history_count(store.db_path, req["id"]) >= 2
    store.delete_requirement("t-1", "p-wave2", req["id"])
    assert _history_count(store.db_path, req["id"]) == 0


def test_batch_delete_cleans_history_and_keeps_other_requirements(tmp_path: Path) -> None:
    _parser, _ai, store_mod = _load_req_modules()
    store = store_mod.RequirementsStore(tmp_path / "req-batch-del")
    _strip_history_fk(store.db_path)
    ids = []
    for i in range(3):
        req = store.create_requirement(tenant_id="t-1", project_id="p-wave2", title=f"需求{i}", actor="u-1")
        store.update_requirement("t-1", "p-wave2", req["id"], changes={"title": f"需求{i}改"}, actor="u-1")
        ids.append(req["id"])
    assert _history_count(store.db_path) == 6
    res = store.batch_update_requirements("t-1", "p-wave2", ids=ids[:2], action="delete", actor="u-1")
    assert res["affected"] == 2
    assert _history_count(store.db_path, ids[0]) == 0
    assert _history_count(store.db_path, ids[1]) == 0
    # The untouched requirement keeps its history.
    assert _history_count(store.db_path, ids[2]) == 2


# ---------- WHTEST-857: retry quota counts only OPEN issues ----------


def _review_payload(n_issues: int, check_item: str, prefix: str) -> dict[str, Any]:
    return {
        "conclusion": "needs_improvement",
        "summary": "摘要",
        "model_name": "test-model",
        "checklist": [
            {"dimensionId": "dim-1", "item": "完整性", "score": 80, "note": ""},
            {"dimensionId": "dim-2", "item": "一致性", "score": 80, "note": ""},
        ],
        "issues": [
            {"title": f"{prefix}问题{i}", "location": f"第{i}节", "severity": "medium", "checkItem": check_item}
            for i in range(n_issues)
        ],
        "actor": "u-1",
    }


def test_retry_quota_counts_only_open_issues(tmp_path: Path) -> None:
    rt, store, host = _runtime(tmp_path, "req-quota")
    doc_id = _import_doc(rt, host, text="# 登录\n支持密码登录。\n", autoSplitModules=False, autoSplitRequirements=False)
    # Accumulate 60 issues on ONE review: 50 via the initial save + 10 via a dimension retry merge.
    store.save_document_ai_review("t-1", "p-wave2", doc_id, **_review_payload(50, "完整性", "初批"))
    merge_kw = {
        "updated_checklist": [{"dimensionId": "dim-2", "item": "一致性", "score": 90, "note": ""}],
        "replaced_dimension_names": ["一致性"],
        "replaced_dimension_ids": ["dim-2"],
        "model_name": "test-model",
        "actor": "u-1",
    }
    store.merge_document_ai_review_dimensions(
        "t-1", "p-wave2", doc_id,
        updated_issues=[
            {"title": f"重试问题{i}", "location": f"第{i}节", "severity": "medium", "checkItem": "一致性"}
            for i in range(10)
        ],
        **merge_kw,
    )
    issues = store.get_document_review("t-1", "p-wave2", doc_id)["issues"]
    assert len(issues) == 60
    # The user processes ALL of them (resolved / dismissed): the review now carries 60 non-open rows.
    for idx, issue in enumerate(issues):
        store.update_issue_state(
            "t-1", "p-wave2", issue["id"],
            state="resolved" if idx % 2 == 0 else "dismissed",
            actor="u-1",
        )
    # Another failed-dimension retry finds 8 NEW issues. Before the fix the quota was 60-60=0 and
    # every new issue was silently dropped; now the quota counts only open issues (0 open -> 60 free).
    new_issues = [
        {"title": f"新发现{i}", "location": f"第{i}章", "severity": "high", "checkItem": "一致性"}
        for i in range(8)
    ]
    store.merge_document_ai_review_dimensions(
        "t-1", "p-wave2", doc_id, updated_issues=new_issues, **merge_kw
    )
    after = store.get_document_review("t-1", "p-wave2", doc_id)["issues"]
    titles = {i["title"] for i in after}
    for i in range(8):
        assert f"新发现{i}" in titles, f"new issue 新发现{i} was silently dropped"
    assert len(after) == 68
    assert sum(1 for i in after if i["state"] == "open") == 8
    # Dedup still spans ALL states: re-merging the same titles must not resurrect processed issues.
    store.merge_document_ai_review_dimensions(
        "t-1", "p-wave2", doc_id,
        updated_issues=[
            {"title": "初批问题0", "location": "第0节", "severity": "medium", "checkItem": "完整性"},
            *new_issues,
        ],
        **merge_kw,
    )
    again = store.get_document_review("t-1", "p-wave2", doc_id)["issues"]
    assert len(again) == 68


def test_retry_quota_still_caps_open_issues(tmp_path: Path) -> None:
    """The 60-issue bound is a payload guard, not removed: with 60 OPEN issues new rows stay capped."""
    rt, store, host = _runtime(tmp_path, "req-quota-cap")
    doc_id = _import_doc(rt, host, text="# 登录\n支持密码登录。\n", autoSplitModules=False, autoSplitRequirements=False)
    store.save_document_ai_review("t-1", "p-wave2", doc_id, **_review_payload(50, "完整性", "初批"))
    merge_kw = {
        "updated_checklist": [{"dimensionId": "dim-2", "item": "一致性", "score": 90, "note": ""}],
        "replaced_dimension_names": ["一致性"],
        "replaced_dimension_ids": ["dim-2"],
        "model_name": "test-model",
        "actor": "u-1",
    }
    store.merge_document_ai_review_dimensions(
        "t-1", "p-wave2", doc_id,
        updated_issues=[
            {"title": f"重试问题{i}", "location": f"第{i}节", "severity": "medium", "checkItem": "完整性"}
            for i in range(10)
        ],
        **merge_kw,
    )
    assert len(store.get_document_review("t-1", "p-wave2", doc_id)["issues"]) == 60
    # All 60 still open on the non-retried dimension: a further merge must not grow beyond the cap.
    store.merge_document_ai_review_dimensions(
        "t-1", "p-wave2", doc_id,
        updated_issues=[
            {"title": f"溢出问题{i}", "location": "全文", "severity": "low", "checkItem": "一致性"}
            for i in range(5)
        ],
        **merge_kw,
    )
    after = store.get_document_review("t-1", "p-wave2", doc_id)["issues"]
    assert len(after) == 60
    assert not any(i["title"].startswith("溢出问题") for i in after)
