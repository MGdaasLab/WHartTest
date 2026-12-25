"""Full requirement-to-code comparison (需码对照 · 全量对比) regression tests.

Covers the whole chain: prepare(mode=full) prompt & fail-closed validation, parse(mode=full)
per-requirement conclusions / coverage fallback / truncation markers, store persistence keyed by
mode, and the UI pure logic (baseline selection, saved-report fetch keys). Isolated to tmp_path;
never touches data/ or the local development database.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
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
    mod_name = "_wharttest_requirements_worker_full"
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
    host = {"tenantId": "t-1", "projectId": "p-full", "userId": "u-1", "userDisplayName": "QA"}
    return rt, store, host


def _import_doc(rt, host, *, name="full.md", text="# 登录\n支持密码登录。\n", **kw):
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


def _upload_version(rt, host, doc_id, *, text, label="v2.0", pv="pv-2", filename="full-v2.md"):
    res = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": filename,
            "fileBase64": base64.b64encode(text.encode()).decode("ascii"),
            "versionLabel": label,
            "projectVersionId": pv,
            "projectVersionName": label,
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert res["ok"] is True, res
    return res["versionId"]


def _create_req(rt, host, title, *, doc_id="", pv="pv-1", description=""):
    payload = {"_host": host, "title": title, "projectVersionId": pv}
    if doc_id:
        payload["documentId"] = doc_id
    if description:
        payload["description"] = description
    res = rt.handle_invoke("requirements/create", payload)
    assert res["ok"] is True, res
    return res["requirement"]


_CHANGESET = {
    "commits": [
        {
            "sha": "abc1234567",
            "summary": "feat(auth): add MFA verification",
            "repoName": "backend-api",
            "authorEmail": "secret@example.com",
        }
    ],
    "files": [{"path": "apps/server/auth/mfa.py", "status": "added", "repoName": "backend-api"}],
}


def _full_payload(host, **kw):
    payload = {
        "_host": host,
        "mode": "full",
        "baselineProjectVersionName": "v1.0",
        "targetProjectVersionId": "pv-2",
        "targetProjectVersionName": "v2.0",
        "codeChangeset": _CHANGESET,
        "codeChangeDoc": "本版本新增了 MFA 二次验证流程。",
        "language": "zh",
    }
    payload.update(kw)
    return payload


# ---------- prepare(mode=full): prompt content, scope, fail-closed ----------


def test_prepare_full_doc_and_code_prompt(tmp_path: Path) -> None:
    """Full prepare audits the WHOLE target revision text + inventory vs accumulated changes."""
    rt, _store, host = _runtime(tmp_path, "full-prep")
    doc_id = _import_doc(
        rt, host, text="# 登录\n支持密码登录。\n\n# 导出报表\n新增 Excel 导出。\n",
        versionLabel="v1.0", projectVersionId="pv-1", projectVersionName="v1.0",
    )
    v2_id = _upload_version(
        rt, host, doc_id,
        text="# 登录\n支持密码登录与 MFA。\n\n# 导出报表\n新增 Excel 导出。\n",
    )
    req = _create_req(rt, host, "MFA 二次验证", doc_id=doc_id)

    prep = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        _full_payload(host, documentId=doc_id, toVersionId=v2_id),
    )
    assert prep["ok"] is True
    assert prep["mode"] == "full"
    assert prep["analysisScope"] == "doc_and_code"
    assert prep["existingReqCount"] == 1
    assert prep["existingReqTotal"] == 1
    assert prep["baselineTruncated"] is False
    assert prep["targetProjectVersionId"] == "pv-2"
    # Full PRD text of the target revision (not a diff excerpt): untouched sections included.
    assert "支持密码登录与 MFA" in prep["prompt"]
    assert "新增 Excel 导出" in prep["prompt"]
    assert req["code"] in prep["prompt"]
    assert "feat(auth): add MFA verification" in prep["prompt"]
    assert "apps/server/auth/mfa.py" in prep["prompt"]
    assert "本版本新增了 MFA 二次验证流程" in prep["prompt"]
    # Commit author emails never reach the model.
    assert "secret@example.com" not in prep["prompt"]
    assert "v1.0 → v2.0" in prep["prompt"]
    assert prep["maxTokens"] == 6144
    # The full-audit system prompt demands a per-requirement verdict.
    assert "逐条核对" in prep["systemPrompt"]

    en = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        _full_payload(host, documentId=doc_id, toVersionId=v2_id, language="en"),
    )
    assert en["ok"] is True
    assert "FULL requirement-to-code audit" in en["systemPrompt"]
    assert "EXISTING REQUIREMENTS (1 total)" in en["prompt"]


def test_prepare_full_rejects_empty_code_changes(tmp_path: Path) -> None:
    """Full mode fails closed without accumulated code changes — even when a PRD is selected."""
    rt, _store, host = _runtime(tmp_path, "full-empty")
    doc_id = _import_doc(rt, host)

    for extra in (
        {"documentId": doc_id},
        {},  # code-only scope, still no changes
        {"documentId": doc_id, "codeChangeDoc": "   "},  # whitespace-only doc is stripped
    ):
        payload = _full_payload(host, codeChangeset={"commits": [], "files": []}, codeChangeDoc="")
        payload.update(extra)
        res = rt.handle_invoke("ai/prepare-req-code-compare", payload)
        assert res["ok"] is False
        assert res["code"] == "empty_code_changes"
        assert res["message"]

    # Files-only changeset or an AI change doc alone are enough to proceed.
    files_only = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        _full_payload(host, codeChangeset={"commits": [], "files": _CHANGESET["files"]}, codeChangeDoc=""),
    )
    assert files_only["ok"] is True
    doc_only = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        _full_payload(host, codeChangeset={"commits": [], "files": []}),
    )
    assert doc_only["ok"] is True


def test_prepare_full_code_only_includes_project_wide_baseline(tmp_path: Path) -> None:
    """Without a document the full audit covers every active requirement in the project."""
    rt, _store, host = _runtime(tmp_path, "full-codeonly")
    doc_a = _import_doc(rt, host, name="a.md")
    doc_b = _import_doc(rt, host, name="b.md", text="# 支付\n支持退款。\n")
    req_a = _create_req(rt, host, "登录校验", doc_id=doc_a)
    req_b = _create_req(rt, host, "退款流程", doc_id=doc_b)

    prep = rt.handle_invoke("ai/prepare-req-code-compare", _full_payload(host))
    assert prep["ok"] is True
    assert prep["analysisScope"] == "code_only"
    assert prep["documentId"] == ""
    assert prep["existingReqCount"] == 2
    assert req_a["code"] in prep["prompt"]
    assert req_b["code"] in prep["prompt"]


def test_prepare_full_baseline_truncated_passthrough(tmp_path: Path, monkeypatch) -> None:
    """The load-guard truncation flag reaches prepare, parseRawText and the persisted report."""
    rt, _store, host = _runtime(tmp_path, "full-trunc")
    worker_mod = _load_worker_module()
    doc_id = _import_doc(rt, host)
    for i in range(5):
        _create_req(rt, host, f"需求{i}", doc_id=doc_id)
    # Shrink the runaway guard so 5 requirements overflow it (2 pages x 2 items < 5).
    monkeypatch.setattr(worker_mod, "_BASELINE_PAGE_SIZE", 2)
    monkeypatch.setattr(worker_mod, "_BASELINE_MAX_PAGES", 2)

    prep = rt.handle_invoke(
        "ai/prepare-req-code-compare", _full_payload(host, documentId=doc_id),
    )
    assert prep["ok"] is True
    assert prep["baselineTruncated"] is True
    assert prep["existingReqTotal"] == 5
    assert prep["existingReqCount"] == 4

    raw = json.dumps({"summary": "x", "coverageRate": 100, "impactedRequirements": []})
    parsed = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        _full_payload(host, documentId=doc_id, parseRawText=raw),
    )
    assert parsed["ok"] is True
    assert parsed["report"]["baselineTruncated"] is True
    assert parsed["report"]["mode"] == "full"

    saved = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host, "mode": "full", "documentId": doc_id,
            "toVersionId": "", "targetProjectVersionId": "pv-2",
            "rawText": raw, "language": "zh",
        },
    )
    assert saved["ok"] is True
    assert saved["report"]["baselineTruncated"] is True


def test_prepare_full_inventory_over_prompt_limit_is_flagged(tmp_path: Path) -> None:
    """An inventory larger than the prompt capacity is surfaced, never silently clipped."""
    rt, _store, host = _runtime(tmp_path, "full-clip")
    _, _, ai, _ = _load_plugin_modules()
    doc_id = _import_doc(rt, host)
    limit = ai.FULL_BASELINE_PROMPT_LIMIT
    for i in range(limit + 5):
        _create_req(rt, host, f"需求{i}", doc_id=doc_id)

    prep = rt.handle_invoke(
        "ai/prepare-req-code-compare", _full_payload(host, documentId=doc_id),
    )
    assert prep["ok"] is True
    assert prep["existingReqTotal"] == limit + 5
    assert prep["baselineTruncated"] is True
    # Honest header + explicit clip note; exactly limit inventory lines rendered.
    assert f"共 {limit + 5} 条" in prep["prompt"]
    assert f"仅列出前 {limit} 条" in prep["prompt"]
    inventory = prep["prompt"].split("=== 存量需求点清单")[1].split("\n===")[0]
    assert inventory.count("- [") == limit

    en = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        _full_payload(host, documentId=doc_id, language="en"),
    )
    assert en["baselineTruncated"] is True
    assert f"{limit + 5} total" in en["prompt"]
    assert f"only the first {limit}" in en["prompt"]

    # The marker survives save + read-back so the report banner is shown on reopen too.
    saved = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host, "mode": "full", "documentId": doc_id,
            "targetProjectVersionId": "pv-2",
            "rawText": json.dumps({"summary": "x", "coverageRate": 100}),
            "language": "zh",
        },
    )
    assert saved["ok"] is True
    assert saved["report"]["baselineTruncated"] is True
    got = rt.handle_invoke(
        "compare/align/get",
        {"_host": host, "mode": "full", "documentId": doc_id, "targetProjectVersionId": "pv-2"},
    )
    assert got["comparison"]["report"]["baselineTruncated"] is True


# ---------- parse(mode=full): per-requirement conclusions, coverage, truncation ----------


def test_parse_full_hydrates_req_ids_and_filters_hallucinations() -> None:
    _, _, ai, _ = _load_plugin_modules()
    lookup = {
        "REQ-001": {"id": "r1", "code": "REQ-001", "title": "登录校验", "moduleName": "认证"},
        "REQ-002": {"id": "r2", "code": "REQ-002", "title": "导出报表", "moduleName": "报表"},
        "REQ-003": {"id": "r3", "code": "REQ-003", "title": "旧版 CSV", "moduleName": "报表"},
    }
    raw = json.dumps(
        {
            "summary": "全量结论",
            "impactedRequirements": [
                {"reqCode": "REQ-001", "codeEvidence": "login.py", "impactSummary": "i", "risk": "high", "testFocus": "t"},
                {"reqCode": "REQ-999", "codeEvidence": "fake.py", "impactSummary": "hallucinated"},
            ],
            "missingInCode": [
                {"reqCode": "REQ-002", "requirementChange": "Excel 导出未实现", "reason": "无导出模块", "severity": "high", "action": "跟进"},
                {"requirementChange": "文档新增水印要求", "reason": "清单尚无此条", "severity": "medium", "action": "补录"},
            ],
            "removedByCode": [
                {"reqCode": "REQ-003", "codeEvidence": "legacy_csv.py deleted", "reason": "模块已删除", "risk": "high"},
                {"reqCode": "REQ-998", "reason": "hallucinated"},
            ],
            "addedByCode": [
                {"title": "OAuth 回调登录", "priority": "P9", "description": "d", "acceptanceCriteria": ["a"], "codeEvidence": "oauth.py"}
            ],
        },
        ensure_ascii=False,
    )
    rpt = ai.parse_req_code_compare_ai_response(raw, existing_reqs_by_code=lookup, mode="full")
    assert rpt["mode"] == "full"
    assert len(rpt["impactedRequirements"]) == 1
    assert rpt["impactedRequirements"][0]["reqId"] == "r1"
    assert rpt["impactedRequirements"][0]["reqTitle"] == "登录校验"
    # Per-requirement uncovered verdicts carry the real reqId so the page can open the detail.
    assert len(rpt["missingInCode"]) == 2
    assert rpt["missingInCode"][0]["reqId"] == "r2"
    assert rpt["missingInCode"][0]["reqCode"] == "REQ-002"
    assert "reqId" not in rpt["missingInCode"][1]  # PRD-only statement, no inventory entry
    assert len(rpt["removedByCode"]) == 1
    assert rpt["removedByCode"][0]["reqId"] == "r3"
    assert len(rpt["addedByCode"]) == 1
    assert rpt["addedByCode"][0]["priority"] == "P1"  # invalid priority normalized

    # Incremental parse of the same payload must not grow a full-mode marker.
    inc = ai.parse_req_code_compare_ai_response(raw, existing_reqs_by_code=lookup)
    assert "mode" not in inc


def test_parse_full_coverage_fallback_uses_per_req_verdicts() -> None:
    """Without coverageRate the full-mode fallback counts impacted vs missing+removed."""
    _, _, ai, _ = _load_plugin_modules()
    raw = json.dumps(
        {
            "summary": "x",
            "impactedRequirements": [
                {"reqCode": "REQ-001", "codeEvidence": "e"},
                {"reqCode": "REQ-002", "codeEvidence": "e"},
            ],
            "missingInCode": [{"reqCode": "REQ-003", "requirementChange": "未实现"}],
            "removedByCode": [{"reqCode": "REQ-004", "reason": "deleted"}],
        }
    )
    rpt = ai.parse_req_code_compare_ai_response(raw, mode="full")
    assert rpt["coverageRate"] == 50  # 2 covered / 4 checked; legacy matched is empty here
    empty = ai.parse_req_code_compare_ai_response('{"summary":"x"}', mode="full")
    assert empty["coverageRate"] == 100
    explicit = ai.parse_req_code_compare_ai_response('{"summary":"x","coverageRate":85}', mode="full")
    assert explicit["coverageRate"] == 85
    # Incremental keeps the legacy matched-based fallback when matched is present,
    # and falls back to impactedRequirements when matched is absent (new schema).
    inc_raw = json.dumps(
        {
            "summary": "x",
            "impactedRequirements": [{"reqCode": "REQ-001", "codeEvidence": "e"}],
            "matched": [{"requirementChange": "a", "codeEvidence": "b"}],
            "missingInCode": [{"requirementChange": "c"}],
        }
    )
    assert ai.parse_req_code_compare_ai_response(inc_raw)["coverageRate"] == 50
    inc_new_schema = json.dumps(
        {
            "summary": "x",
            "impactedRequirements": [
                {"reqCode": "REQ-001", "codeEvidence": "e1"},
                {"reqCode": "REQ-002", "codeEvidence": "e2"},
            ],
            "missingInCode": [{"requirementChange": "c"}],
        }
    )
    assert ai.parse_req_code_compare_ai_response(inc_new_schema)["coverageRate"] == 67


def test_parse_full_truncation_markers_and_save_roundtrip(tmp_path: Path) -> None:
    _, _, ai, _ = _load_plugin_modules()
    truncated = (
        '{"summary":"全量","coverageRate":60,'
        '"missingInCode":[{"reqCode":"REQ-001","requirementChange":"a"},{"reqCode":"REQ-002","requirementChange":"b"'
    )
    rpt = ai.parse_req_code_compare_ai_response(truncated, mode="full")
    assert rpt["truncatedRepaired"] is True
    assert "疑似截断" in rpt["summary"]
    assert rpt["mode"] == "full"
    en = ai.parse_req_code_compare_ai_response(truncated, language="en", mode="full")
    assert "Suspected truncation" in en["summary"]

    many = json.dumps(
        {
            "summary": "x",
            "missingInCode": [{"requirementChange": f"c{i}"} for i in range(35)],
        }
    )
    capped = ai.parse_req_code_compare_ai_response(many, mode="full")
    assert len(capped["missingInCode"]) == 30
    assert capped["truncatedLists"] is True

    # Markers survive the save re-parse of an already-normalized report dict.
    rt, _store, host = _runtime(tmp_path, "full-markers")
    doc_id = _import_doc(rt, host)
    report = dict(capped)
    report["truncatedRepaired"] = True
    saved = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host, "mode": "full", "documentId": doc_id,
            "targetProjectVersionId": "pv-2", "report": report, "language": "zh",
        },
    )
    assert saved["ok"] is True
    assert saved["report"]["truncatedRepaired"] is True
    assert saved["report"]["truncatedLists"] is True
    assert saved["report"]["mode"] == "full"


# ---------- store: mode-keyed persistence, coexistence, fail-closed keys ----------


def test_full_and_incremental_reports_coexist_and_restore(tmp_path: Path) -> None:
    """The same document/version pair keeps one report per mode; both survive a reopen."""
    data_dir = tmp_path / "full-coexist"
    rt, _store, host = _runtime(tmp_path, "full-coexist")
    doc_id = _import_doc(rt, host, versionLabel="v1.0", projectVersionId="pv-1")
    v1_id = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]["versions"][0]["id"]
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")

    inc = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host, "documentId": doc_id,
            "fromVersionId": v1_id, "toVersionId": v2_id,
            "baseProjectVersionId": "pv-1", "targetProjectVersionId": "pv-2",
            "rawText": json.dumps({"summary": "增量结论", "coverageRate": 80}),
            "language": "zh",
        },
    )
    assert inc["ok"] is True
    full = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host, "mode": "full", "documentId": doc_id,
            "fromVersionId": "", "toVersionId": v2_id,
            "baseProjectVersionId": "", "targetProjectVersionId": "pv-2",
            "baselineProjectVersionName": "v1.0", "targetProjectVersionName": "v2.0",
            "rawText": json.dumps({"summary": "全量结论", "coverageRate": 60}),
            "language": "zh",
        },
    )
    assert full["ok"] is True
    assert full["comparison"]["id"] != inc["comparison"]["id"]
    assert full["comparison"]["mode"] == "full"
    assert full["report"]["mode"] == "full"

    got_inc = rt.handle_invoke(
        "compare/align/get",
        {"_host": host, "documentId": doc_id, "fromVersionId": v1_id, "toVersionId": v2_id,
         "baseProjectVersionId": "pv-1", "targetProjectVersionId": "pv-2"},
    )
    assert got_inc["comparison"]["report"]["summary"] == "增量结论"
    got_full = rt.handle_invoke(
        "compare/align/get",
        {"_host": host, "mode": "full", "documentId": doc_id, "toVersionId": v2_id,
         "targetProjectVersionId": "pv-2"},
    )
    assert got_full["comparison"]["report"]["summary"] == "全量结论"

    # Upserting the full report keeps its row identity.
    full2 = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host, "mode": "full", "documentId": doc_id,
            "toVersionId": v2_id, "targetProjectVersionId": "pv-2",
            "rawText": json.dumps({"summary": "全量更新", "coverageRate": 70}),
            "language": "zh",
        },
    )
    assert full2["comparison"]["id"] == full["comparison"]["id"]
    assert full2["report"]["summary"] == "全量更新"

    # Reopen the store from disk: both modes restore under their own keys.
    worker_mod = _load_worker_module()
    store_mod = sys.modules["store"]
    rt2 = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(data_dir))
    r_inc = rt2.handle_invoke(
        "compare/align/get",
        {"_host": host, "documentId": doc_id, "fromVersionId": v1_id, "toVersionId": v2_id,
         "baseProjectVersionId": "pv-1", "targetProjectVersionId": "pv-2"},
    )
    r_full = rt2.handle_invoke(
        "compare/align/get",
        {"_host": host, "mode": "full", "documentId": doc_id, "toVersionId": v2_id,
         "targetProjectVersionId": "pv-2"},
    )
    assert r_inc["comparison"]["report"]["summary"] == "增量结论"
    assert r_full["comparison"]["report"]["summary"] == "全量更新"
    # Same-second saves tie on updated_at; latest must be one of the two saved reports.
    latest = rt2.handle_invoke("compare/align/get", {"_host": host, "latest": "1"})
    assert latest["comparison"]["id"] in {inc["comparison"]["id"], full2["comparison"]["id"]}


def test_full_save_get_fail_closed_without_target(tmp_path: Path) -> None:
    rt, _store, host = _runtime(tmp_path, "full-nokey")
    doc_id = _import_doc(rt, host)
    raw = json.dumps({"summary": "x"})

    no_target = rt.handle_invoke(
        "compare/align/save",
        {"_host": host, "mode": "full", "documentId": doc_id, "rawText": raw},
    )
    assert no_target["ok"] is False
    assert no_target["code"] == "missing_compare_target"

    docless = rt.handle_invoke(
        "compare/align/save", {"_host": host, "mode": "full", "rawText": raw},
    )
    assert docless["ok"] is False
    assert docless["code"] == "missing_compare_target"

    got = rt.handle_invoke("compare/align/get", {"_host": host, "mode": "full"})
    assert got["ok"] is True
    assert got["comparison"] is None

    # A document revision alone is a valid full-audit target (doc-only scope).
    v1_id = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]["versions"][0]["id"]
    doc_only = rt.handle_invoke(
        "compare/align/save",
        {"_host": host, "mode": "full", "documentId": doc_id, "toVersionId": v1_id, "rawText": raw},
    )
    assert doc_only["ok"] is True
    got_doc = rt.handle_invoke(
        "compare/align/get",
        {"_host": host, "mode": "full", "documentId": doc_id, "toVersionId": v1_id},
    )
    assert got_doc["comparison"]["id"] == doc_only["comparison"]["id"]


def test_full_code_only_report_persists_across_reopen(tmp_path: Path) -> None:
    data_dir = tmp_path / "full-docless"
    rt, _store, host = _runtime(tmp_path, "full-docless")
    saved = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host, "mode": "full", "documentId": "",
            "targetProjectVersionId": "pv-9", "targetProjectVersionName": "v9.0",
            "report": {"summary": "纯代码全量", "coverageRate": 90, "impactedRequirements": []},
            "language": "zh",
        },
    )
    assert saved["ok"] is True
    assert saved["comparison"]["documentId"] == ""
    assert saved["report"]["mode"] == "full"

    worker_mod = _load_worker_module()
    store_mod = sys.modules["store"]
    rt2 = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(data_dir))
    got = rt2.handle_invoke(
        "compare/align/get",
        {"_host": host, "mode": "full", "targetProjectVersionId": "pv-9"},
    )
    assert got["comparison"]["report"]["summary"] == "纯代码全量"
    # Incremental lookup of the same target must not see the full report.
    inc = rt2.handle_invoke(
        "compare/align/get",
        {"_host": host, "baseProjectVersionId": "pv-8", "targetProjectVersionId": "pv-9"},
    )
    assert inc["comparison"] is None
    # The UI restore path (latest=1) brings back the full mode with its report.
    latest = rt2.handle_invoke("compare/align/get", {"_host": host, "latest": "1"})
    assert latest["comparison"]["mode"] == "full"
    assert latest["comparison"]["report"]["mode"] == "full"

# ---------- UI pure logic: baseline selection & saved-report fetch keys ----------

# React 迁移后这些守卫不再读 legacy/app.js / markup.html / style.css：纯逻辑在
# CompareWorkbench.tsx（useCallback 箭头 + 模块级纯函数），报告结构在 compare/AlignPanel.tsx，
# 样式落在 frontend/src/styles/requirements.css（styles.css 全局加载，沿用原 CSS 类）。
_CMP_WORKBENCH = (
    REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "CompareWorkbench.tsx"
)
_CMP_ALIGN_PANEL = _CMP_WORKBENCH.parent / "compare" / "AlignPanel.tsx"
_PLUGIN_UI_CSS = REQ_PLUGIN_DIR / "frontend" / "src" / "styles" / "requirements.css"
_PLUGIN_COPIES = REQ_PLUGIN_DIR / "frontend" / "src" / "i18n" / "copies.js"


def _tsx_usecallback_arrow(lines: list[str], name: str) -> str:
    """抽出组件里 `const NAME = useCallback(...)` 的箭头函数体（去掉 useCallback 壳）。"""
    header = "  const " + name + " = useCallback("
    starts = [i for i, line in enumerate(lines) if line.startswith(header)]
    assert starts, "useCallback block not found: " + name
    i = starts[0]
    j = i + 1
    while j < len(lines) and not (lines[j].startswith("  }, [") and lines[j].endswith(");")):
        j += 1
    assert j < len(lines), "block not terminated: " + name
    rows = lines[i : j + 1]
    rows[0] = rows[0].replace(header, "")
    rows[-1] = "  }"  # 收尾行是 `  }, []);`：去壳后只剩箭头体的闭括号
    return chr(10).join(rows)


def _tsx_module_fn(lines: list[str], name: str) -> str:
    """抽出模块级纯函数（顶层 function 块，闭括号在行首）。"""
    header = "function " + name + "("
    starts = [i for i, line in enumerate(lines) if line.startswith(header)]
    assert starts, "module function not found: " + name
    i = starts[0]
    j = i + 1
    while j < len(lines) and lines[j] != "}":
        j += 1
    assert j < len(lines), "module function not terminated: " + name
    return chr(10).join(lines[i : j + 1])


def _run_ts_harness(tmp_path: Path, body: list[str], name: str) -> dict:
    """抽出（含 TS 标注）的片段写进 .ts，经 node --experimental-strip-types 擦标注后原样执行。"""
    node = shutil.which("node")
    assert node, "node is required to exercise the plugin UI pure logic"
    harness = tmp_path / (name + ".ts")
    harness.write_text(chr(10).join(body), encoding="utf-8")
    proc = subprocess.run(
        [node, "--experimental-strip-types", str(harness)],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "PYTHONHASHSEED": "0"},
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_ui_full_compare_pure_logic(tmp_path: Path) -> None:
    """React 版基线选择与落库键：抽出的 CompareWorkbench 纯逻辑按真实实现执行。

    getFullBaselinePvId / getAlignKey / getAlignQuery 是组件内 useCallback 箭头（读 pvsRef 与
    入参），matchDocRevisionsForPvPair 仍是模块级纯函数：四处源码原样抽出、擦掉类型标注后
    执行，键 / 查询口径与落库契约逐字一致。
    """
    lines = _CMP_WORKBENCH.read_text(encoding="utf-8").splitlines()
    body = [
        "// 由 pytest 生成：React 源码抽出的纯逻辑原样执行（TS 标注由 strip-types 擦除）。",
        "const pvsRef = { current: [] };",
        "const matchDocRevisionsForPvPair = "
        + _tsx_module_fn(lines, "matchDocRevisionsForPvPair")
        + ";",
        "const getFullBaselinePvId = " + _tsx_usecallback_arrow(lines, "getFullBaselinePvId") + ";",
        "const getAlignKey = " + _tsx_usecallback_arrow(lines, "getAlignKey") + ";",
        "const getAlignQuery = " + _tsx_usecallback_arrow(lines, "getAlignQuery") + ";",
        "const out = {};",
        # 基线 = 创建时间最早的项目版本，绝不取目标版本自身。
        "pvsRef.current = [",
        "  { id: 'pv-3', createdAt: '2026-03-01T00:00:00Z' },",
        "  { id: 'pv-1', createdAt: '2026-01-01T00:00:00Z' },",
        "  { id: 'pv-2', createdAt: '2026-02-01T00:00:00Z' },",
        "];",
        "out.baseline = getFullBaselinePvId('pv-3');",
        "out.baselineWhenTargetOldest = getFullBaselinePvId('pv-1');",
        "pvsRef.current = [{ id: 'only', createdAt: '2026-01-01T00:00:00Z' }];",
        "out.baselineSingleVersion = getFullBaselinePvId('only');",
        # 解析不出 createdAt 时按列表顺序回退（第一个非目标版本）。
        "pvsRef.current = [{ id: 'pv-3' }, { id: 'pv-1' }, { id: 'pv-2' }];",
        "out.baselineListOrder = getFullBaselinePvId('pv-3');",
        "pvsRef.current = [",
        "  { id: 'pv-3', createdAt: '2026-03-01T00:00:00Z' },",
        "  { id: 'pv-1', createdAt: '2026-01-01T00:00:00Z' },",
        "  { id: 'pv-2', createdAt: '2026-02-01T00:00:00Z' },",
        "];",
        "const cmp = { mode: 'full', docId: 'd1', fromVersionId: 'r1', toVersionId: 'r2', basePvId: 'pv-2', targetPvId: 'pv-3' };",
        "out.fullKey = getAlignKey(cmp);",
        "out.fullQuery = getAlignQuery(cmp);",
        "cmp.mode = 'incremental';",
        "out.incKey = getAlignKey(cmp);",
        "out.incQuery = getAlignQuery(cmp);",
        "cmp.fromVersionId = 'r2'; // same revision -> no doc pair",
        "out.incKeyNoPair = getAlignKey(cmp);",
        "out.incQueryNoPair = getAlignQuery(cmp);",
        "out.matched = matchDocRevisionsForPvPair(",
        "  [{ id: 'r1', projectVersionId: 'pv-1' }, { id: 'r2', projectVersionId: 'pv-2' }], 'pv-1', 'pv-2',",
        ");",
        "out.matchedSingle = matchDocRevisionsForPvPair([{ id: 'r1', projectVersionId: 'pv-1' }], 'pv-1', 'pv-2');",
        "console.log(JSON.stringify(out));",
    ]
    out = _run_ts_harness(tmp_path, body, "cmp_ui_logic")
    assert out["baseline"] == "pv-1"
    # 目标本身已是最早版本时不再拿更新的版本（pv-2）当基线，防止反向 diff。
    assert out["baselineWhenTargetOldest"] == ""
    assert out["baselineSingleVersion"] == ""
    assert out["baselineListOrder"] == "pv-1"
    assert out["fullKey"] == "full|d1|r2|pv-3"
    assert out["fullQuery"] == {
        "mode": "full", "documentId": "d1", "fromVersionId": "",
        "toVersionId": "r2", "baseProjectVersionId": "", "targetProjectVersionId": "pv-3",
    }
    assert out["incKey"] == "incremental|d1|r1|r2|pv-2|pv-3"
    assert out["incQuery"]["fromVersionId"] == "r1"
    assert out["incQuery"]["baseProjectVersionId"] == "pv-2"
    assert out["incKeyNoPair"] == "incremental|d1|||pv-2|pv-3"
    assert out["incQueryNoPair"]["fromVersionId"] == ""
    assert out["incQueryNoPair"]["toVersionId"] == ""
    assert out["matched"] == {"fromId": "r1", "toId": "r2"}
    assert out["matchedSingle"] == {"fromId": "", "toId": "r1"}
    # 旧用例还断言「归档版本也参与基线候选」：React 的基线读宿主 versions 过滤归档后的列表
    # （CompareWorkbench 的 pvs），归档条目不再进入候选，该断言随数据面一起退役。


def test_ui_align_mode_switch_during_run_keeps_save_key() -> None:
    """WHTEST-1146: 对照运行中途切换模式不得重键（React 接线保持同一口径）。

    WHTEST-1524 全量转交后对照不再由页面自收结果，但「运行键在起跑时一次性定格」的口径不变：
    runAlign 在 alignLoading 翻转（也就先于任何 await）之前用 getAlignKey(s0) 定格 runKey，
    占位落库（savePageRun acquire）与撤占位一律用这个 runKey，绝不重读实时键；
    onModeChange 在写入新模式前先退出运行中的对照。
    """
    lines = _CMP_WORKBENCH.read_text(encoding="utf-8").splitlines()

    def callback_block(name: str) -> str:
        header = "  const " + name + " = useCallback("
        starts = [i for i, line in enumerate(lines) if line.startswith(header)]
        assert starts, "useCallback block not found: " + name
        i = starts[0]
        j = i + 1
        while j < len(lines) and not (
            (lines[j].startswith("  }, [") and lines[j].endswith(");")) or lines[j] == "  );"
        ):
            j += 1
        assert j < len(lines), "block not terminated: " + name
        return chr(10).join(lines[i : j + 1])

    run_fn = callback_block("runAlign")
    # 运行键在起跑前定格：先于 alignLoading 翻转（也就先于任何 await）。
    snapshot = "const runKey = getAlignKey(s0);"
    assert snapshot in run_fn
    assert run_fn.index(snapshot) < run_fn.index("alignLoading: true")
    # 起跑即落库占位：服务端原子 acquire（同键存活即拒绝），键用定格的 runKey，绝不实时重读。
    # runAlign 里 getAlignKey 只出现两次：恢复条目守卫在前，起跑定格是最后一次（其后不再重读）。
    assert run_fn.count("getAlignKey(") == 2
    assert run_fn.rindex("getAlignKey(s0)") == run_fn.index(snapshot) + len("const runKey = ")
    assert run_fn.index("acquire: true") > run_fn.index(snapshot)
    placeholder = run_fn[run_fn.index("api.savePageRun(") :][:320]
    assert "kind: 'compare_align'" in placeholder and "runKey," in placeholder

    # 模式切换在运行中先行退出。
    mode_fn = callback_block("onModeChange")
    guard = "if (cur.alignLoading) return;"
    assert guard in mode_fn
    assert mode_fn.index(guard) < mode_fn.index("mode: next")


# ---------- UI layout guard: full report stays one four-column row ----------


def test_ui_full_report_four_column_layout() -> None:
    """全量对照四区块保持单行四列（1024x900 最小桌面视口不折叠）。

    React 渲染守卫在 compare/AlignPanel.tsx（四个无条件卡片 + 空列表回落 NoneNote），
    样式守卫在迁移后的 requirements.css（双类选择器压过窄屏单列回落）。
    """
    align_panel = _CMP_ALIGN_PANEL.read_text(encoding="utf-8")
    css = _PLUGIN_UI_CSS.read_text(encoding="utf-8")

    full_block = align_panel.split("if (report.mode === 'full') {")[1].split("if (hasNewReqImpact)")[0]
    assert '<div className="align-grid align-grid--full">' in full_block
    # 四个无条件卡片：已覆盖 / 未覆盖 / 代码新增 / 疑似删除（每列空列表回落 NoneNote），
    # 行永不塌成三列、第四列也永不换行。
    assert full_block.count("<AlignCard") == 4
    assert full_block.count("<NoneNote copy={copy} />") == 4
    assert "cmpRemovedByCodeTitle" in full_block
    assert "cmpNoneInSection" in align_panel  # NoneNote 渲染的列内空态文案
    # 增量 / 旧口径报告保持原来的三列网格（新口径与旧口径各一处分支）。
    assert align_panel.count('<div className="align-grid">') == 2

    # 双类选择器压过 max-width:1024px 的窄屏回落，四列收缩但不换行：
    # 逐块扫描每一条 .align-grid.align-grid--full 规则，至少一条保住四列模板。
    marker = ".align-grid.align-grid--full {"
    blocks = []
    at = css.find(marker)
    while at != -1:
        blocks.append(css[at + len(marker) : css.find("}", at)])
        at = css.find(marker, at + 1)
    assert blocks, "missing .align-grid.align-grid--full rule"
    assert any("repeat(4, minmax(0, 1fr))" in block for block in blocks)
    base = css.split(".align-grid {")[1].split("}")[0]
    assert "repeat(3, minmax(0, 1fr))" in base
    # 逐列滚动留在卡片本体，而不是网格上。
    body = css.split(".align-card-body {")[1].split("}")[0]
    assert "overflow-y: auto" in body


def test_ui_full_report_collapsible_summary() -> None:
    """全量对账总结是 details 折叠：默认收起，折叠头保留关键徽标（React 受控 + 迁移后样式）。

    legacy 的 data-cmp-hero + capture 监听换成了受控 details：open 由组件状态
    cmp.alignHeroOpen 驱动，toggle 经 onSetHeroOpen 回写，切页签 / 重渲染不丢折叠。
    """
    workbench = _CMP_WORKBENCH.read_text(encoding="utf-8")
    align_panel = _CMP_ALIGN_PANEL.read_text(encoding="utf-8")
    css = _PLUGIN_UI_CSS.read_text(encoding="utf-8")

    # 默认收起态活在组件状态里。
    assert "alignHeroOpen: false" in workbench
    full_block = align_panel.split("if (report.mode === 'full') {")[1].split("if (hasNewReqImpact)")[0]
    assert "<details" in full_block and 'className="align-hero-box"' in full_block
    assert "open={heroOpen}" in full_block
    assert "onToggle={(e) => onSetHeroOpen((e.target as HTMLDetailsElement).open)}" in full_block
    # 折叠头保留关键徽标：对账总结、截断/超限标记、基线标签、覆盖率胶囊。
    summary = full_block.split("<summary")[1].split("</summary>")[0]
    assert "cmpFullSummaryLabel" in summary
    assert "cmpFullTruncTag" in summary and "truncNotes.length" in summary
    assert "cmpFullBaselineTag" in summary
    assert "{covPill}" in summary
    assert 'className="align-cov-pill"' in align_panel and "{cov}%" in align_panel
    # 展开体保留完整总结、截断横幅、模型与时间。
    body = full_block.split('className="align-hero-body"')[1].split("</details>")[0]
    assert "align-summary" in body and "{truncBanner}" in body and "{metaLine}" in body
    meta_line = align_panel.split("const metaLine = (")[1].split(");")[0]
    assert "{model" in meta_line and "formatTime(updatedAt)" in meta_line
    # 折叠态经 onSetHeroOpen 回写组件状态（受控 details，替代 legacy 的 capture 监听）。
    assert "onSetHeroOpen={(open) => patch({ alignHeroOpen: open })}" in workbench

    # 高度守卫：盒子不撑开面板；展开体内部滚动。
    box = css.split(".align-hero-box {")[1].split("}")[0]
    assert "flex: none" in box
    hero_body = css.split(".align-hero-body {")[1].split("}")[0]
    assert "max-height" in hero_body and "overflow-y: auto" in hero_body
    assert ".align-hero-box[open] .diff-sections-chevron" in css

    i18n = _PLUGIN_COPIES.read_text(encoding="utf-8")
    for key in ("cmpFullSummaryLabel", "cmpFullTruncTag"):
        assert i18n.count(key + ":") == 2  # zh + en 成对