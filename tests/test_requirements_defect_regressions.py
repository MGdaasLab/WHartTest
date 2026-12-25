"""Regression tests for ONES requirements-plugin defects (WHTEST-1100/1053/1041/1040/1039/1035/1034/844).

Each test reproduces the original defect and asserts the product-level fix. Isolated to tmp_path;
never touches data/ or the local development database.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "requirements"
REQ_BACKEND_DIR = REQ_PLUGIN_DIR / "backend"


def _load_plugin_modules():
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    import ai_prompts  # type: ignore[import-not-found]
    import diff_engine  # type: ignore[import-not-found]
    import parser  # type: ignore[import-not-found]
    import store  # type: ignore[import-not-found]

    return parser, diff_engine, ai_prompts, store


def _load_worker_module():
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    mod_name = "_wharttest_requirements_worker_reg"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, REQ_BACKEND_DIR / "worker.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _runtime(tmp_path: Path, name: str):
    _parser, _diff, _ai, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / name)
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-reg", "userId": "u-1", "userDisplayName": "QA"}
    return rt, store, host


def _import_doc(rt, host, *, name="reg.md", text="# 登录\n支持密码登录。\n", **kw):
    payload = {
        "_host": host,
        "name": name,
        "filename": name,
        "fileBase64": base64.b64encode(text.encode()).decode("ascii"),
        "autoSplitModules": False,
        "autoSplitRequirements": False,
    }
    payload.update(kw)
    res = rt.handle_invoke("documents/import", payload)
    assert res["ok"] is True, res
    return res["document"]["id"]


# ---------- WHTEST-1034 / WHTEST-1040: mid-array truncation auto-repair must be flagged ----------


def test_extract_json_object_ex_flags_tail_repair() -> None:
    """The unified root-cause fix: tail-bracket repair is reported, complete JSON is not."""
    _, _, ai, _ = _load_plugin_modules()

    # Complete valid JSON -> not repaired.
    obj, repaired = ai.extract_json_object_ex('{"issues":[{"title":"a"},{"title":"b"}]}')
    assert obj["issues"] and repaired is False

    # Truncated mid-array at an element boundary (the WHTEST-1034 repro): rescued, but flagged.
    truncated = '{"issues":[{"title":"问题1","severity":"high"},{"title":"问题2"'
    obj, repaired = ai.extract_json_object_ex(truncated)
    assert len(obj["issues"]) == 2 and repaired is True

    # Complete output missing only closing brackets is also flagged as suspected truncation.
    obj, repaired = ai.extract_json_object_ex('{"modules":[{"name":"M","requirements":[]}]}')
    assert repaired is False  # fully closed
    obj, repaired = ai.extract_json_object_ex('{"modules":[{"name":"M","requirements":[]}')
    assert repaired is True  # missing ]}

    # Truncation inside a string / after , or : is still rejected (no silent repair).
    for bad in ('{"issues":[{"title":"未写完', '{"issues":[{"title":"a",', '{"issues":[{"title":'):
        with pytest.raises(ai.AiResponseParseError):
            ai.extract_json_object_ex(bad)

    # Backward-compatible wrapper still returns the dict.
    assert ai.extract_json_object(truncated)["issues"][1]["title"] == "问题2"


def test_doc_review_truncation_marker_persisted(tmp_path: Path) -> None:
    """WHTEST-1034: a repaired doc-review report carries truncatedRepaired and a visible summary notice."""
    rt, _store, host = _runtime(tmp_path, "docrev-trunc")
    doc_id = _import_doc(rt, host)
    raw = (
        '{"score":80,"conclusion":"pass_with_issues","summary":"整体良好",'
        '"checklist":[{"item":"需求清晰度","result":"warn","note":"x","score":70}],'
        '"issues":[{"title":"问题1","severity":"high"},{"title":"问题2"'
    )
    res = rt.handle_invoke(
        "documents/review/apply-ai",
        {"_host": host, "documentId": doc_id, "rawText": raw, "language": "zh"},
    )
    assert res["ok"] is True
    assert res["truncatedRepaired"] is True
    assert "疑似截断" in res["review"]["aiSummary"]
    # Both complete elements survived the repair; any entries past the cut are silently gone, which
    # is exactly why the truncatedRepaired marker must be surfaced.
    assert len(res["issues"]) == 2

    # English notice is localized.
    _, _, ai, _ = _load_plugin_modules()
    parsed = ai.parse_doc_review_ai_response(raw, language="en")
    assert parsed["truncatedRepaired"] is True
    assert "Suspected truncation" in parsed["summary"]


def test_req_code_compare_truncation_marker_survives_save(tmp_path: Path) -> None:
    """WHTEST-1040: req-code compare repair is flagged and the flag survives the save re-parse."""
    _, _, ai, _ = _load_plugin_modules()
    raw = (
        '{"summary":"x","coverageRate":50,'
        '"matched":[{"requirementChange":"a","codeEvidence":"b"},{"requirementChange":"c"'
    )
    parsed = ai.parse_req_code_compare_ai_response(raw, existing_reqs_by_code=None)
    assert parsed["truncatedRepaired"] is True
    assert "疑似截断" in parsed["summary"]
    assert len(parsed["matched"]) == 2

    rt, _store, host = _runtime(tmp_path, "cmp-trunc")
    doc_id = _import_doc(rt, host)
    # Save a report dict that already carries the marker; re-parsing complete JSON must preserve it.
    report = {
        "summary": "x", "coverageRate": 50,
        "impactedRequirements": [], "addedByCode": [], "removedByCode": [],
        "matched": [], "missingInCode": [], "extraInCode": [],
        "truncatedRepaired": True,
    }
    saved = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host, "documentId": doc_id,
            "baseProjectVersionId": "pv-1", "targetProjectVersionId": "pv-2",
            "report": report, "language": "zh",
        },
    )
    assert saved["ok"] is True
    assert saved["report"]["truncatedRepaired"] is True
    got = rt.handle_invoke(
        "compare/align/get",
        {"_host": host, "documentId": doc_id,
         "baseProjectVersionId": "pv-1", "targetProjectVersionId": "pv-2"},
    )
    assert got["comparison"]["report"]["truncatedRepaired"] is True


def test_incremental_split_truncation_marker() -> None:
    """WHTEST-1040: incremental split repair is flagged with a localized impactSummary notice."""
    _, _, ai, _ = _load_plugin_modules()
    raw = (
        '{"summary":"变更概述","modules":[{"name":"M1","requirements":[{"title":"R1","changeType":"added"}]},'
        '{"name":"M2"'
    )
    parsed = ai.parse_incremental_split_ai_response(raw, existing_reqs_by_code={}, language="zh")
    assert parsed["truncatedRepaired"] is True
    assert "疑似截断" in parsed["impactSummary"]
    assert len(parsed["candidates"]) == 2


def test_req_code_compare_lists_truncated_marker() -> None:
    """WHTEST-1040: the per-list 30-item cap is no longer silent."""
    _, _, ai, _ = _load_plugin_modules()
    matched = [{"requirementChange": f"c{i}", "codeEvidence": f"e{i}"} for i in range(35)]
    raw = json.dumps({"summary": "x", "matched": matched}, ensure_ascii=False)
    parsed = ai.parse_req_code_compare_ai_response(raw, existing_reqs_by_code=None)
    assert len(parsed["matched"]) == 30
    assert parsed["truncatedLists"] is True
    # Under the cap -> no marker.
    raw_small = json.dumps({"summary": "x", "matched": matched[:5]}, ensure_ascii=False)
    assert "truncatedLists" not in ai.parse_req_code_compare_ai_response(raw_small, existing_reqs_by_code=None)


# ---------- WHTEST-1039: baseline requirement inventory must not silently stop at 200 ----------


def test_req_code_compare_baseline_includes_requirements_past_200(tmp_path: Path) -> None:
    """WHTEST-1039: an impacted requirement beyond the old 2-page/200 cap is still matched."""
    rt, _store, host = _runtime(tmp_path, "baseline-250")
    doc_id = _import_doc(rt, host)
    codes: list[str] = []
    for i in range(250):
        res = rt.handle_invoke(
            "requirements/create",
            {"_host": host, "title": f"需求{i}", "documentId": doc_id, "projectVersionId": "pv-1"},
        )
        assert res["ok"] is True
        codes.append(res["requirement"]["code"])
    far_code = codes[240]  # well past the former 200-item baseline

    raw = json.dumps(
        {
            "summary": "x", "coverageRate": 100,
            "impactedRequirements": [
                {"reqCode": far_code, "codeEvidence": "e", "impactSummary": "i", "risk": "high", "testFocus": "t"}
            ],
            "addedByCode": [], "removedByCode": [], "matched": [], "missingInCode": [], "extraInCode": [],
        },
        ensure_ascii=False,
    )
    parsed = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        {"_host": host, "documentId": doc_id, "parseRawText": raw, "language": "zh"},
    )
    assert parsed["ok"] is True
    assert parsed["existingReqTotal"] == 250
    # The baseline itself is fully loaded (the page guard is not hit), so the far requirement is
    # hydrated below; the incremental PROMPT can only list 160 of the 250, which is disclosed in the
    # prompt and flagged rather than silently dropped (WHTEST-1148).
    assert parsed["baselineTruncated"] is True
    impacted = parsed["report"]["impactedRequirements"]
    assert len(impacted) == 1 and impacted[0]["reqCode"] == far_code


# ---------- WHTEST-1100: preview must list every module; import must not silently drop the tail ----------


def _build_120_module_md() -> bytes:
    parts = ["# 需求规格说明书\n\n## 功能需求\n\n概述。\n\n"]
    for f in range(1, 31):
        parts.append(f"### 功能{f}\n\n模块概述。\n\n")
        for sub in ("功能描述", "业务规则", "界面要求", "异常处理"):
            parts.append(f"#### {sub}\n\n- 支持{sub}条目\n\n")
    return "".join(parts).encode()


def test_detect_preview_and_import_over_80_modules(tmp_path: Path) -> None:
    """WHTEST-1100: 30 functions x 4 same-named H4 = 120 modules; preview and import cover them all."""
    rt, _store, host = _runtime(tmp_path, "modules-120")
    md = _build_120_module_md()
    b64 = base64.b64encode(md).decode("ascii")
    preview = rt.handle_invoke(
        "documents/detect-preview",
        {"_host": host, "filename": "srs.md", "fileBase64": b64, "moduleLevel": 4},
    )
    assert preview["ok"] is True
    assert preview["stats"]["modules"] == 120
    # Before the fix this was capped at 80 while the header said 120.
    assert len(preview["detectedModules"]) == 120
    assert [m["moduleIndex"] for m in preview["detectedModules"]] == list(range(120))

    # Simulate the UI default all-select: selectedModules is built from detectedModules.
    selected = [{"moduleIndex": m["moduleIndex"]} for m in preview["detectedModules"]]
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host, "name": "srs", "filename": "srs.md", "fileBase64": b64,
            "moduleLevel": 4, "autoSplitModules": True, "autoSplitRequirements": False,
            "selectedModules": selected,
        },
    )
    assert imp["ok"] is True
    assert imp["createdModules"] == 120

    # Upload-version path is equally lossless: a fresh doc (v1 has no modules) gains all 120 as new.
    fresh_doc = _import_doc(rt, host, name="srs2.md", text="# 概述\n简单内容。\n")
    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host, "documentId": fresh_doc, "filename": "srs.md", "fileBase64": b64,
            "versionLabel": "v2.0", "moduleLevel": 4,
            "autoSplitNewModules": True, "autoSplitRequirements": False,
            "selectedModules": selected,
        },
    )
    assert up["ok"] is True
    assert up["addedModules"] == 120


# ---------- WHTEST-1041: adoption is idempotent so a failed report sync never duplicates ----------


def test_adopt_added_requirement_idempotent_no_duplicate(tmp_path: Path) -> None:
    """WHTEST-1041: re-adopting the same added requirement reuses it instead of creating a duplicate."""
    rt, _store, host = _runtime(tmp_path, "adopt-idem")
    doc_id = _import_doc(rt, host)
    adopt_payload = {
        "_host": host,
        "title": "代码新增的导出功能",
        "description": "支持 Excel 导出",
        "acceptanceCriteria": ["导出成功"],
        "priority": "P1",
        "documentId": doc_id,
        "projectVersionId": "pv-2",
        "projectVersionName": "v2.0",
        "sourceRef": "代码变更补录 · v2.0",
        "idempotent": True,
    }
    first = rt.handle_invoke("requirements/create", adopt_payload)
    assert first["ok"] is True
    # Simulate a failed report sync followed by a refresh + re-adopt of the same item.
    second = rt.handle_invoke("requirements/create", adopt_payload)
    assert second["ok"] is True
    assert second["requirement"]["id"] == first["requirement"]["id"]
    assert second["requirement"]["code"] == first["requirement"]["code"]
    listed = rt.handle_invoke("requirements/list", {"_host": host, "documentId": doc_id})
    assert listed["total"] == 1

    # Without the idempotent flag, normal creation still produces distinct requirements.
    plain = dict(adopt_payload)
    plain.pop("idempotent")
    third = rt.handle_invoke("requirements/create", plain)
    assert third["requirement"]["id"] != first["requirement"]["id"]
    listed2 = rt.handle_invoke("requirements/list", {"_host": host, "documentId": doc_id})
    assert listed2["total"] == 2


# ---------- WHTEST-844: human approved status is never auto-downgraded by issue handling ----------


def test_batch_approved_not_downgraded_by_issue_resolution(tmp_path: Path) -> None:
    """WHTEST-844: batch-approve with open issues, then resolve one -> status stays approved."""
    rt, store, host = _runtime(tmp_path, "approved-844")
    _import_doc(
        rt, host, text="# 支付中心\n## 退款流程\n### 原路退回 P0\n- 7天内原路退回\n",
        autoSplitModules=True, autoSplitRequirements=True,
    )
    req_id = rt.handle_invoke("requirements/list", {"_host": host})["items"][0]["id"]
    store.save_requirement_ai_review(
        "t-1", "p-reg", req_id,
        conclusion="needs_improvement", summary="2 项待修订", ai_suggestion="",
        model_name="m", checklist=[],
        issues=[
            {"title": "缺少退款时限", "severity": "high", "description": "d", "suggestion": "s"},
            {"title": "缺少对账说明", "severity": "medium", "description": "d", "suggestion": "s"},
        ],
        actor="AI",
    )
    issues = rt.handle_invoke("reviews/issues/list", {"_host": host, "requirementId": req_id})["items"]
    assert len(issues) == 2 and all(i["state"] == "open" for i in issues)

    # Human batch-approves while issues are still open (allowed).
    batch = rt.handle_invoke(
        "requirements/batch",
        {"_host": host, "ids": [req_id], "batchAction": "review_status", "value": "approved"},
    )
    assert batch["ok"] is True
    assert rt.handle_invoke("requirements/get", {"_host": host, "id": req_id})["requirement"]["reviewStatus"] == "approved"

    # Resolving one issue must NOT downgrade the human-approved status.
    rt.handle_invoke(
        "reviews/issues/update",
        {"_host": host, "issueId": issues[0]["id"], "state": "resolved", "resolutionNote": "已处理"},
    )
    assert rt.handle_invoke("requirements/get", {"_host": host, "id": req_id})["requirement"]["reviewStatus"] == "approved"


# ---------- WHTEST-1035: guard against dangling UI-referenced i18n keys ----------


def test_ui_i18n_keys_not_dangling() -> None:
    """WHTEST-1035: every copy.X / t().X / t.X key referenced by the UI exists in both zh and en."""
    node = shutil.which("node")
    assert node, "node is required to exercise the plugin i18n dictionaries"
    script = r"""
globalThis.window = {};
const path = require('path');
const fs = require('fs');
const dir = process.argv[2];
new Function('window', fs.readFileSync(path.join(dir, 'i18n', 'copies.js'), 'utf8').replace(/export default COPIES;?/, 'window.REQ_I18N = COPIES;'))(window);
const I = window.REQ_I18N;
// React 化后 UI 源码 = components 目录 + 页面壳的全部 ts/tsx：扫描 copy.X / t().X / t.X 的取词用法。
const roots = [path.join(dir, 'pages'), path.join(dir, 'api.ts'), path.join(dir, 'hooks')];
const sources = [];
function collect(p) {
  const st = fs.statSync(p);
  if (st.isDirectory()) {
    for (const name of fs.readdirSync(p)) collect(path.join(p, name));
  } else if (/\.(tsx?|jsx?)$/.test(p)) {
    // AppDialog 是共享脚手架，走自己的 i18n/dialog.ts 词典，不进 copies.js 的悬空键扫描。
    if (p.includes('AppDialog')) return;
    sources.push(fs.readFileSync(p, 'utf8'));
  }
}
for (const root of roots) collect(root);
const keys = new Set();
for (const src of sources) {
  // React 组件里的取词用法是 copy.X（host.t 的别名）；legacy 的 t().X / t.X 已随控制器删除。
  for (const m of src.matchAll(/\bcopy\.([A-Za-z_]\w*)/g)) keys.add(m[1]);
  for (const m of src.matchAll(/\bt\(\)\.([A-Za-z_]\w*)/g)) keys.add(m[1]);
}
const missingZh = [...keys].filter((k) => !(k in I.zh));
const missingEn = [...keys].filter((k) => !(k in I.en));
console.log(JSON.stringify({
  missingZh, missingEn, count: keys.size,
  actionReviewZh: I.zh.actionReview, actionReviewEn: I.en.actionReview,
}));
"""
    proc = subprocess.run(
        [node, "-e", script, "x", str(REQ_PLUGIN_DIR / "frontend" / "src")],
        capture_output=True, text=True, check=True,
    )
    out = json.loads(proc.stdout.strip())
    assert out["missingZh"] == [] and out["missingEn"] == []
    assert out["count"] > 300
    # The doc-manage review button key must render non-empty text in both languages.
    assert out["actionReviewZh"] and out["actionReviewEn"]
