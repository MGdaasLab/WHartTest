"""Regression tests for ONES requirements-plugin defects (WHTEST-1148/1154/1155/1161/1162/1168).

Each test reproduces the original defect and asserts the product-level fix. Stores live under
tmp_path; nothing touches data/ or the local development database.

- WHTEST-1148  incremental compare rendered only the first 160 requirements, silently
- WHTEST-1154  full compare rendered commits[:80] / files[:120] under honest-looking totals
- WHTEST-1155  full compare re-clamped the host document budget to 14,000 chars
- WHTEST-1161  idempotent adoption ignored the document revision and trusted a clipped title
- WHTEST-1162  compare error-state retry label ignored the mode
- WHTEST-1168  code-only full-audit chat title / message had an empty document slot
"""

from __future__ import annotations

import base64
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "requirements"
REQ_BACKEND_DIR = REQ_PLUGIN_DIR / "backend"
_TENANT, _PROJECT = "t-1", "p-wave4"


def _load_plugin_modules():
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    import ai_prompts  # type: ignore[import-not-found]
    import store  # type: ignore[import-not-found]

    return ai_prompts, store


def _load_worker_module():
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    mod_name = "_wharttest_requirements_worker_wave4"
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
    _ai, store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / name)
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": _TENANT, "projectId": _PROJECT, "userId": "u-1", "userDisplayName": "QA"}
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


def _upload_version(rt, host, doc_id, *, text, label="v2.0", pv="pv-2", filename="reg-v2.md"):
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


def _create_req(rt, host, title, *, doc_id="", pv="pv-1", **extra):
    payload = {"_host": host, "title": title, "projectVersionId": pv, **extra}
    if doc_id:
        payload["documentId"] = doc_id
    res = rt.handle_invoke("requirements/create", payload)
    assert res["ok"] is True, res
    return res["requirement"]


def _commits(count: int) -> list[dict]:
    return [
        {"sha": f"{i:012d}", "summary": f"feat: change {i}", "repoName": "repo"} for i in range(count)
    ]


def _files(count: int) -> list[dict]:
    return [{"path": f"src/mod{i}.py", "status": "modified", "repoName": "repo"} for i in range(count)]


def _full_payload(host, **kw):
    payload = {
        "_host": host,
        "mode": "full",
        "baselineProjectVersionName": "v1.0",
        "targetProjectVersionId": "pv-2",
        "targetProjectVersionName": "v2.0",
        "codeChangeset": {"commits": _commits(1), "files": _files(1)},
        "language": "zh",
    }
    payload.update(kw)
    return payload


def _incremental_payload(host, **kw):
    payload = {
        "_host": host,
        "baseProjectVersionName": "v1.0",
        "targetProjectVersionName": "v2.0",
        "codeChangeset": {"commits": _commits(1), "files": _files(1)},
        "language": "zh",
    }
    payload.update(kw)
    return payload


# ---------- WHTEST-1148: incremental inventory over 160 is disclosed and flagged ----------


def test_incremental_inventory_over_capacity_is_disclosed_and_flagged(tmp_path: Path) -> None:
    """WHTEST-1148: the incremental prompt rendered 160 requirements and claimed a complete audit."""
    rt, _store, host = _runtime(tmp_path, "whtest1148")
    ai, _store_mod = _load_plugin_modules()
    doc_id = _import_doc(rt, host)
    limit = ai.INCREMENTAL_BASELINE_PROMPT_LIMIT
    assert limit == 160
    for i in range(limit + 5):
        _create_req(rt, host, f"需求{i:03d}", doc_id=doc_id)
    payload = _incremental_payload(host, documentId=doc_id)

    prep = rt.handle_invoke("ai/prepare-req-code-compare", payload)
    assert prep["ok"] is True
    assert prep["existingReqTotal"] == limit + 5
    assert prep["baselineTruncated"] is True
    # Honest total in the header + explicit clip note; exactly the capacity is rendered.
    assert f"存量需求点清单（共 {limit + 5} 条）" in prep["prompt"]
    assert f"仅列出前 {limit} 条" in prep["prompt"]
    inventory = prep["prompt"].split("=== 存量需求点清单")[1].split("\n===")[0]
    assert inventory.count("- [") == limit
    # The inventory is listed newest-first, so assert on the set: exactly 5 of the 165 are missing.
    rendered = set(re.findall(r"需求\d{3}", inventory))
    assert len(rendered) == limit
    assert len({f"需求{i:03d}" for i in range(limit + 5)} - rendered) == 5
    # The model is told not to read the unlisted tail as "no change".
    assert "不得当作无变更" in prep["systemPrompt"]

    en = rt.handle_invoke("ai/prepare-req-code-compare", {**payload, "language": "en"})
    assert en["ok"] is True
    assert en["baselineTruncated"] is True
    assert f"EXISTING REQUIREMENTS ({limit + 5} total)" in en["prompt"]
    assert f"only the first {limit}" in en["prompt"]
    assert "never as unchanged" in en["systemPrompt"]

    raw = json.dumps({"summary": "x", "coverageRate": 100})
    parsed = rt.handle_invoke(
        "ai/prepare-req-code-compare", {**payload, "parseRawText": raw}
    )
    assert parsed["ok"] is True
    assert parsed["report"]["baselineTruncated"] is True

    # The marker is stamped at save time too and survives a re-read (same chain as the full mode).
    save_payload = {
        "_host": host,
        "documentId": doc_id,
        "baseProjectVersionId": "pv-1",
        "targetProjectVersionId": "pv-2",
        "rawText": raw,
        "language": "zh",
    }
    saved = rt.handle_invoke("compare/align/save", save_payload)
    assert saved["ok"] is True
    assert saved["report"]["baselineTruncated"] is True
    got = rt.handle_invoke(
        "compare/align/get",
        {
            "_host": host,
            "documentId": doc_id,
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
        },
    )
    assert got["comparison"]["report"]["baselineTruncated"] is True


def test_compare_prompt_lists_at_capacity_are_not_flagged() -> None:
    """Exactly at the capacity nothing is clipped: no note, no flag (both modes)."""
    ai, _store = _load_plugin_modules()
    assert ai.baseline_prompt_limit("incremental") == ai.INCREMENTAL_BASELINE_PROMPT_LIMIT == 160
    assert ai.baseline_prompt_limit("full") == ai.FULL_BASELINE_PROMPT_LIMIT == 120

    inc_limit = ai.INCREMENTAL_BASELINE_PROMPT_LIMIT
    reqs = [{"code": f"REQ-{i:03d}", "title": f"需求{i}"} for i in range(inc_limit)]
    at_capacity = ai.build_req_code_compare_prompt(
        code_commits=_commits(ai.INCREMENTAL_COMPARE_COMMIT_LIMIT),
        code_files=_files(ai.INCREMENTAL_COMPARE_FILE_LIMIT),
        existing_requirements=reqs,
    )
    assert at_capacity["changesetTruncated"] is False
    assert "仅列出前" not in at_capacity["prompt"]
    assert f"存量需求点清单（共 {inc_limit} 条）" in at_capacity["prompt"]

    # One over the capacity on either list: disclosed and flagged, with the honest totals kept.
    over = ai.build_req_code_compare_prompt(
        code_commits=_commits(ai.INCREMENTAL_COMPARE_COMMIT_LIMIT + 1),
        code_files=_files(ai.INCREMENTAL_COMPARE_FILE_LIMIT + 1),
    )
    assert over["changesetTruncated"] is True
    assert "代码提交记录（共 121 条）" in over["prompt"]
    assert "仅列出前 120 条提交" in over["prompt"]
    assert "变更文件列表（共 181 个）" in over["prompt"]
    assert "仅列出前 180 个变更文件" in over["prompt"]

    full_at_capacity = ai.build_req_code_full_compare_prompt(
        code_commits=_commits(ai.FULL_COMPARE_COMMIT_LIMIT),
        code_files=_files(ai.FULL_COMPARE_FILE_LIMIT),
    )
    assert full_at_capacity["changesetTruncated"] is False
    assert full_at_capacity["docTruncated"] is False
    assert "仅列出前" not in full_at_capacity["prompt"]


# ---------- WHTEST-1154: commits / files clipped under honest totals ----------


def test_full_changeset_over_capacity_is_disclosed_and_flagged(tmp_path: Path) -> None:
    """WHTEST-1154: "共 N 条" was printed above a list that silently stopped at 80 / 120."""
    rt, _store, host = _runtime(tmp_path, "whtest1154")
    ai, _store_mod = _load_plugin_modules()
    doc_id = _import_doc(rt, host)
    c_limit, f_limit = ai.FULL_COMPARE_COMMIT_LIMIT, ai.FULL_COMPARE_FILE_LIMIT
    assert (c_limit, f_limit) == (80, 120)
    payload = _full_payload(
        host,
        documentId=doc_id,
        codeChangeset={"commits": _commits(c_limit + 20), "files": _files(f_limit + 30)},
    )

    prep = rt.handle_invoke("ai/prepare-req-code-compare", payload)
    assert prep["ok"] is True
    assert prep["changesetTruncated"] is True
    assert prep["docTruncated"] is False
    prompt = prep["prompt"]
    assert f"代码提交记录（共 {c_limit + 20} 条）" in prompt
    assert f"（共 {c_limit + 20} 条提交，超出单次对照容量，仅列出前 {c_limit} 条提交；" in prompt
    assert f"变更文件列表（共 {f_limit + 30} 个）" in prompt
    assert f"（共 {f_limit + 30} 个变更文件，超出单次对照容量，仅列出前 {f_limit} 个变更文件；" in prompt
    commits = prompt.split("=== 代码提交记录")[1].split("\n===")[0]
    files = prompt.split("=== 变更文件列表")[1].split("\n===")[0]
    assert commits.count("- [") == c_limit
    assert files.count("- [") == f_limit
    assert "feat: change 79" in commits and "feat: change 80" not in commits
    assert "src/mod119.py" in files and "src/mod120.py" not in files
    assert "不得当作无变更" in prep["systemPrompt"]

    en = rt.handle_invoke("ai/prepare-req-code-compare", {**payload, "language": "en"})
    assert en["ok"] is True
    assert en["changesetTruncated"] is True
    assert f"{c_limit + 20} commits in scope" in en["prompt"]
    assert f"only the first {c_limit}" in en["prompt"]
    assert f"{f_limit + 30} changed files in scope" in en["prompt"]
    assert f"only the first {f_limit}" in en["prompt"]
    assert "never as unchanged" in en["systemPrompt"]

    # The prepare-side marker is persisted with the report and survives a re-read.
    raw = json.dumps({"summary": "x", "coverageRate": 100})
    save_payload = {
        "_host": host,
        "mode": "full",
        "documentId": doc_id,
        "targetProjectVersionId": "pv-2",
        "rawText": raw,
        "language": "zh",
    }
    plain = rt.handle_invoke("compare/align/save", save_payload)
    assert plain["ok"] is True
    assert "changesetTruncated" not in plain["report"]

    flagged = rt.handle_invoke(
        "compare/align/save", {**save_payload, "changesetTruncated": True}
    )
    assert flagged["ok"] is True
    assert flagged["report"]["changesetTruncated"] is True
    got = rt.handle_invoke(
        "compare/align/get",
        {"_host": host, "mode": "full", "documentId": doc_id, "targetProjectVersionId": "pv-2"},
    )
    assert got["comparison"]["report"]["changesetTruncated"] is True

    # Re-saving the normalized report (adopt / archive sync: no rawText) keeps the marker.
    report_only = {key: val for key, val in save_payload.items() if key != "rawText"}
    resaved = rt.handle_invoke("compare/align/save", {**report_only, "report": flagged["report"]})
    assert resaved["ok"] is True
    assert resaved["report"]["changesetTruncated"] is True

    # Raw model output cannot mint the marker, and a fresh unflagged run clears a stale one.
    forged = rt.handle_invoke(
        "compare/align/save",
        {
            **save_payload,
            "rawText": json.dumps({"summary": "x", "changesetTruncated": True, "docTruncated": True}),
        },
    )
    assert forged["ok"] is True
    assert "changesetTruncated" not in forged["report"]
    assert "docTruncated" not in forged["report"]


# ---------- WHTEST-1155: the host document budget is honored; real truncation is flagged ----------


def _long_doc(rt, host, *, name: str, lines: int) -> tuple[str, str, int]:
    """Import a long PRD; return (doc_id, a marker token near char 13,000, extracted length)."""
    body = "\n\n".join(f"第{i:04d}条 支持功能{i}的完整流程描述、边界条件与异常处理说明。" for i in range(lines))
    doc_id = _import_doc(rt, host, name=name, text="# 需求规格\n\n" + body)
    text = str(rt.store.get_document_version_raw(_TENANT, _PROJECT, doc_id)["extracted_text"])
    starts = [m.start() for m in re.finditer(r"第\d{4}条", text)]
    offset = min(starts, key=lambda pos: abs(pos - 13_000))
    # Premise of the regression: the old 14,000-char clamp kept the first 10,920 and the last 2,520
    # characters, so this marker never reached the model.
    assert 10_920 <= offset <= len(text) - 2_520
    return doc_id, text[offset : offset + 7], len(text)


def test_full_compare_honors_host_doc_budget_and_flags_real_truncation(tmp_path: Path) -> None:
    """WHTEST-1155: a 14,000 re-clamp reduced a long-PRD audit to a head/tail sample."""
    rt, _store, host = _runtime(tmp_path, "whtest1155")
    medium_id, medium_marker, medium_len = _long_doc(rt, host, name="medium.md", lines=540)
    long_id, long_marker, long_len = _long_doc(rt, host, name="long.md", lines=900)
    assert 14_000 < medium_len <= 20_000  # fits the fallback budget, exceeded the old clamp
    assert long_len > 20_000

    # Fallback budget (20,000): the whole revision goes in — middle clauses included.
    fallback = rt.handle_invoke("ai/prepare-req-code-compare", _full_payload(host, documentId=medium_id))
    assert fallback["ok"] is True
    assert medium_marker in fallback["prompt"]
    assert "已截断中间" not in fallback["prompt"]
    assert fallback["docTruncated"] is False

    # The host model context is trusted as-is: no second clamp below it.
    big_host = {**host, "aiLimits": {"maxPromptChars": 1_000_000}}
    big = rt.handle_invoke("ai/prepare-req-code-compare", _full_payload(big_host, documentId=long_id))
    assert big["ok"] is True
    assert long_marker in big["prompt"]
    assert "已截断中间" not in big["prompt"]
    assert big["docTruncated"] is False

    # A document that really exceeds the budget is cut head/tail, disclosed and flagged.
    small_host = {**host, "aiLimits": {"maxPromptChars": 15_000}}  # -> 10,800 chars
    small = rt.handle_invoke(
        "ai/prepare-req-code-compare", _full_payload(small_host, documentId=long_id)
    )
    assert small["ok"] is True
    assert small["docTruncated"] is True
    assert "文档较长，已截断中间" in small["prompt"]
    assert long_marker not in small["prompt"]

    # The flag travels with the save so the report banner survives a re-read.
    saved = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host,
            "mode": "full",
            "documentId": long_id,
            "targetProjectVersionId": "pv-2",
            "rawText": json.dumps({"summary": "x"}),
            "docTruncated": True,
        },
    )
    assert saved["ok"] is True
    assert saved["report"]["docTruncated"] is True
    got = rt.handle_invoke(
        "compare/align/get",
        {"_host": host, "mode": "full", "documentId": long_id, "targetProjectVersionId": "pv-2"},
    )
    assert got["comparison"]["report"]["docTruncated"] is True


def test_full_compare_builder_trusts_doc_char_budget() -> None:
    """No 14,000 hard clamp: the module default and an explicit budget are both honored."""
    ai, _store = _load_plugin_modules()
    text = "甲" * 16_000
    default = ai.build_req_code_full_compare_prompt(doc_text=text, code_commits=[], code_files=[])
    assert default["docTruncated"] is False
    assert default["prompt"].count("甲") == 16_000

    wide = ai.build_req_code_full_compare_prompt(
        doc_text="乙" * 900_000, code_commits=[], code_files=[], doc_char_limit=900_000
    )
    assert wide["docTruncated"] is False
    assert wide["prompt"].count("乙") == 900_000

    narrow = ai.build_req_code_full_compare_prompt(
        doc_text=text, code_commits=[], code_files=[], doc_char_limit=9_000
    )
    assert narrow["docTruncated"] is True
    assert "文档较长，已截断中间" in narrow["prompt"]
    # Head (78%) + tail (18%) survive; the middle never reaches the model.
    assert narrow["prompt"].count("甲") == int(9_000 * 0.78) + int(9_000 * 0.18)


# ---------- WHTEST-1161: adoption key carries the revision; clipped titles cannot collide ----------


def test_idempotent_adoption_is_scoped_to_the_document_revision(tmp_path: Path) -> None:
    """WHTEST-1161: a same-named requirement of a NEW revision reused the stale one."""
    rt, _store, host = _runtime(tmp_path, "whtest1161-rev")
    doc_id = _import_doc(rt, host)
    v1_id = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"][
        "versions"
    ][0]["id"]
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")

    def adopt(**extra):
        payload = {
            "_host": host,
            "title": "代码新增的导出功能",
            "description": "支持 Excel 导出",
            "projectVersionId": "pv-2",
            "projectVersionName": "v2.0",
            "sourceRef": "代码变更补录 · v2.0",
            "idempotent": True,
            **extra,
        }
        res = rt.handle_invoke("requirements/create", payload)
        assert res["ok"] is True, res
        return res["requirement"]

    first = adopt(documentId=doc_id, docVersionId=v1_id)
    assert first["docVersionId"] == v1_id
    # Retry after a failed report sync: same revision -> reused, no duplicate (WHTEST-1041 kept).
    assert adopt(documentId=doc_id, docVersionId=v1_id)["id"] == first["id"]

    # Same title under the NEW revision -> a new requirement bound to that revision.
    second = adopt(documentId=doc_id, docVersionId=v2_id)
    assert second["id"] != first["id"]
    assert second["code"] != first["code"]
    assert second["docVersionId"] == v2_id
    # The stale requirement is left untouched on its own revision.
    stale = rt.handle_invoke("requirements/get", {"_host": host, "id": first["id"]})["requirement"]
    assert stale["docVersionId"] == v1_id

    # Without an explicit revision the latest one is resolved — and keyed the same way.
    assert adopt(documentId=doc_id)["id"] == second["id"]
    listed = rt.handle_invoke("requirements/list", {"_host": host, "documentId": doc_id})
    assert listed["total"] == 2


def test_idempotent_adoption_long_titles_do_not_collide(tmp_path: Path) -> None:
    """WHTEST-1161: two titles sharing their first 120 chars were adopted as one requirement."""
    rt, _store, host = _runtime(tmp_path, "whtest1161-long")
    ai, _store_mod = _load_plugin_modules()
    doc_id = _import_doc(rt, host)
    shared = "支持" * 60  # the 120-char storage cap
    # The real flow: the compare report clips addedByCode titles to the cap BEFORE the page adopts
    # them, so two different long titles arrive here as the very same 120-char string.
    report = ai.parse_req_code_compare_ai_response(
        json.dumps(
            {
                "summary": "x",
                "addedByCode": [
                    {
                        "title": shared + "导出 Excel 报表",
                        "description": "导出 Excel",
                        "acceptanceCriteria": ["导出成功"],
                    },
                    {
                        "title": shared + "导出 PDF 报表",
                        "description": "导出 PDF",
                        "acceptanceCriteria": ["导出成功"],
                    },
                ],
            },
            ensure_ascii=False,
        )
    )
    item_a, item_b = report["addedByCode"]
    assert item_a["title"] == item_b["title"] == shared

    def adopt(item):
        # Same payload shape as the page's "adopt added-by-code requirement" action.
        payload = {
            "_host": host,
            "title": item["title"],
            "description": item["description"] or item["title"],
            "acceptanceCriteria": item["acceptanceCriteria"],
            "priority": item["priority"],
            "documentId": doc_id,
            "projectVersionId": "pv-2",
            "projectVersionName": "v2.0",
            "sourceRef": "代码变更补录 · v2.0",
            "idempotent": True,
        }
        res = rt.handle_invoke("requirements/create", payload)
        assert res["ok"] is True, res
        return res["requirement"]

    first = adopt(item_a)
    second = adopt(item_b)
    # Same clipped title, different requirement: the description is what tells them apart.
    assert second["id"] != first["id"]
    assert first["title"] == second["title"] == shared
    # A retry of a long-title adoption (same title AND description) is still idempotent.
    assert adopt(item_b)["id"] == second["id"]
    assert adopt(item_a)["id"] == first["id"]
    assert rt.handle_invoke("requirements/list", {"_host": host, "documentId": doc_id})["total"] == 2


def test_idempotent_adoption_without_document_still_reuses(tmp_path: Path) -> None:
    """The document-less adoption path keeps its (project version, sourceRef, title) key."""
    rt, _store, host = _runtime(tmp_path, "whtest1161-nodoc")
    payload = {
        "_host": host,
        "title": "独立的代码补录需求",
        "projectVersionId": "pv-2",
        "sourceRef": "代码变更补录",
        "idempotent": True,
    }
    first = rt.handle_invoke("requirements/create", payload)
    assert first["ok"] is True
    again = rt.handle_invoke("requirements/create", payload)
    assert again["requirement"]["id"] == first["requirement"]["id"]


# ---------- UI (pure logic in Node): WHTEST-1162 / WHTEST-1168 / truncation banners ----------

# React 迁移后插件 UI 的源码锚点：CompareWorkbench.tsx（对照运行 / 文案取值）、
# compare/AlignPanel.tsx（报告渲染与 compareTruncNotes 纯函数）、i18n/copies.js（文案词典）。
_PLUGIN_UI_DIR = REQ_PLUGIN_DIR / "frontend" / "src"
_CMP_WORKBENCH = (
    _PLUGIN_UI_DIR / "pages" / "requirements" / "components" / "CompareWorkbench.tsx"
)
_CMP_ALIGN_PANEL = _CMP_WORKBENCH.parent / "compare" / "AlignPanel.tsx"


# ---------- UI (pure logic in Node): WHTEST-1162 / WHTEST-1168 / truncation banners ----------


_NODE_PRELUDE = """
const fs = require('fs');
const path = require('path');
globalThis.window = {};
const uiDir = process.argv[2];
new Function('window', fs.readFileSync(path.join(uiDir, 'i18n', 'copies.js'), 'utf8').replace(/export default COPIES;?/, 'window.REQ_I18N = COPIES;'))(window);
"""


def _run_node(script: str, tmp_path: Path) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过插件 UI 纯逻辑用例")
    harness = tmp_path / "ui_harness.cts"
    harness.write_text(_NODE_PRELUDE + script, encoding="utf-8")
    proc = subprocess.run(
        [node, "--experimental-strip-types", str(harness), str(_PLUGIN_UI_DIR)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, (proc.stdout + proc.stderr)[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _module_fn_block(src: str, name: str) -> str:
    """抽出模块级 `export function NAME(...)` 块（闭括号在行首），去掉 export 供内嵌执行。"""
    lines = src.splitlines()
    header = "export function " + name + "("
    starts = [i for i, line in enumerate(lines) if line.startswith(header)]
    assert starts, "module function not found: " + name
    i = starts[0]
    j = i + 1
    while j < len(lines) and lines[j] != "}":
        j += 1
    assert j < len(lines), "module function not terminated: " + name
    return chr(10).join(lines[i : j + 1]).replace("export ", "", 1)


def _usecallback_block(lines: list[str], name: str) -> str:
    """按行抽出组件里 `const NAME = useCallback(...)` 的完整块（含 deps 收尾行）。"""
    header = "  const " + name + " = useCallback("
    starts = [i for i, line in enumerate(lines) if line.startswith(header)]
    assert starts, "useCallback block not found: " + name
    i = starts[0]
    j = i + 1
    while j < len(lines) and not (lines[j].startswith("  }, [") and lines[j].endswith(");")):
        j += 1
    assert j < len(lines), "block not terminated: " + name
    return chr(10).join(lines[i : j + 1])


_RUN_LABEL_SCRIPT = """
const I = window.REQ_I18N;
const out = { run: {}, hints: {}, notes: {} };
// 重试 / 发起按钮文案随模式与「屏上是否已有报告」切换：键值 zh / en 成对，逐字对上回归口径。
const labels = {
  errorFull: ['cmpRunFullAlign', 'zh'],
  errorInc: ['cmpRunAlign', 'zh'],
  errorFullEn: ['cmpRunFullAlign', 'en'],
  errorIncEn: ['cmpRunAlign', 'en'],
  errorFullRerun: ['cmpRerunFullAlign', 'zh'],
  emptyFull: ['cmpRunFullAlign', 'zh'],
  emptyInc: ['cmpRunAlign', 'zh'],
};
for (const [key, pair] of Object.entries(labels)) {
  out.run[key] = I[pair[1]][pair[0]];
}
// 截断 / 超限提示经 AlignPanel 导出的 compareTruncNotes 纯函数汇总（抽出的真实实现）。
const compareTruncNotes = __CMP_TRUNC_NOTES__;
const flagged = {
  changesetTruncated: true, docTruncated: true, baselineTruncated: true,
  truncatedLists: true, truncatedRepaired: true,
};
for (const lang of ['zh', 'en']) {
  const dict = I[lang];
  out.hints[lang] = {
    changeset: dict.cmpChangesetTruncatedHint,
    doc: dict.cmpDocTruncatedHint,
    baseline: dict.cmpBaselineTruncatedHint,
  };
  out.notes[lang] = compareTruncNotes(flagged, dict);
  out.notes[lang + 'Clean'] = compareTruncNotes({ summary: 'x' }, dict);
}
console.log(JSON.stringify(out));
"""


def test_ui_compare_retry_label_follows_mode(tmp_path: Path) -> None:
    """WHTEST-1162: 错误态重试按钮曾对全量对照也写「AI 需码对照」。

    React 迁移后按钮文案由 CompareWorkbench 的 runLabel 派生（屏上已有报告 → rerun 键），
    错误态 / 空态都吃同一个 runLabel；这里按词典键逐字断言文案，并静态守住「一处派生、
    两处消费」的接线，截断 / 超限提示仍经 compareTruncNotes 汇总且 zh / en 成对。
    """
    align_panel = _CMP_ALIGN_PANEL.read_text(encoding="utf-8")
    workbench = _CMP_WORKBENCH.read_text(encoding="utf-8")
    script = _RUN_LABEL_SCRIPT.replace(
        "__CMP_TRUNC_NOTES__",
        _module_fn_block(align_panel, "compareTruncNotes"),
    )
    out = _run_node(script, tmp_path)
    # 重试标签 = 真正会运行的那个模式，全量 / 增量 × 中英 × 错误态与空态都不例外。
    assert out["run"]["errorFull"] == "AI 全量对照"
    assert out["run"]["errorInc"] == "AI 需码对照"
    assert out["run"]["errorFullEn"] == "AI Full Audit"
    assert out["run"]["errorIncEn"] == "AI PRD vs Code"
    assert out["run"]["emptyFull"] == "AI 全量对照"
    assert out["run"]["emptyInc"] == "AI 需码对照"
    # 屏上已有上一份报告时，重试被宣告为同一模式的重跑。
    assert out["run"]["errorFullRerun"] == "重新全量对照"

    # 一处派生：runLabel 由「是否有报告 × 模式」选出四个键之一。
    run_label = workbench.split("const runLabel = ")[1].split(";")[0]
    assert "cmp.alignReport" in run_label and "cmp.mode === 'full'" in run_label
    for key in ("cmpRerunFullAlign", "cmpRerunAlign", "cmpRunFullAlign", "cmpRunAlign"):
        assert key in run_label, key
    # 两处消费：错误态与空态的动作按钮都渲染同一个 runLabel（不会各写一套文案）。
    error_block = align_panel.split("if (error) {")[1].split("if (!report) {")[0]
    assert "runLabel" in error_block and "onClick={onRun}" in error_block
    empty_block = align_panel.split("if (!report) {")[1].split("const impacted =")[0]
    assert "runLabel" in empty_block

    # WHTEST-1148 / 1154 / 1155: 每一种缩短都有横幅备注，zh / en 成对；干净报告没有备注。
    for lang in ("zh", "en"):
        hints = out["hints"][lang]
        assert all(isinstance(hints[key], str) and hints[key] for key in hints)
        for note in hints.values():
            assert note in out["notes"][lang]
        assert len(out["notes"][lang]) == 5
        assert out["notes"][lang + "Clean"] == []
    assert out["hints"]["zh"]["changeset"] != out["hints"]["en"]["changeset"]
    # 汇总函数只有一个消费点（报告横幅与折叠头徽标共用 truncNotes）。
    assert "const truncNotes = compareTruncNotes(report, copy);" in align_panel
    assert "{truncBanner}" in align_panel and "truncNotes.length" in align_panel


_RUN_ALIGN_SCRIPT = """
const I = window.REQ_I18N;
const out = {};
// 无文档的全量对照（纯代码范围）：标题与用户消息不得留空文档槽位（WHTEST-1168）。
out.zhTitleNoVer = I.zh.chatTitleReqCodeFull('', '', 'v2.0');
out.zhMsgNoVer = I.zh.chatUserMsgReqCodeFull('', '', 'v1.0', 'v2.0');
out.enTitleNoVer = I.en.chatTitleReqCodeFull('', '', 'v2.0');
out.enMsgNoVer = I.en.chatUserMsgReqCodeFull('', '', 'v1.0', 'v2.0');
// 带文档的全量对照保留文档名与修订号。
out.zhTitleDoc = I.zh.chatTitleReqCodeFull('登录PRD', 'v2.0', 'v2.0');
out.zhMsgDoc = I.zh.chatUserMsgReqCodeFull('登录PRD', 'v2.0', 'v1.0', 'v2.0');
console.log(JSON.stringify(out));
"""


def test_ui_full_audit_chat_copy_has_no_empty_document_slot(tmp_path: Path) -> None:
    """WHTEST-1168: 纯代码范围的全量对照，对话标题 / 用户消息不留空文档槽位。

    legacy 的行为级 runReqCodeAlign harness 拆成两半：文案本体（copies.js 的模板函数）
    仍按真实实现执行，React 接线（取哪个版本标签、把什么传给模板、保存带哪些截断标记）
    以 CompareWorkbench.runAlign 的源码标记守住。
    """
    out = _run_node(_RUN_ALIGN_SCRIPT, tmp_path)

    # 未选文档：标题与用户消息写明真实范围（全部存量需求），没有空槽位 / 空书名号。
    assert out["zhTitleNoVer"] == "需求全量对照 · 全部存量需求 ↔ v2.0"
    assert out["zhMsgNoVer"] == (
        "请以项目全部存量需求为范围，对照项目基线 v1.0 → v2.0 的累计代码变更，逐条给出已覆盖 / 未覆盖结论。"
    )
    assert "  " not in out["zhTitleNoVer"] and "《》" not in out["zhMsgNoVer"]
    assert out["enTitleNoVer"] == "Full PRD Audit · all requirements vs v2.0"
    assert out["enMsgNoVer"] == (
        "Audit every existing requirement against all code changes from v1.0 to v2.0 "
        "and report covered vs uncovered items."
    )

    # 带文档：保留文档名与修订号。
    assert out["zhTitleDoc"] == "需求全量对照 · 登录PRD v2.0 ↔ v2.0"
    assert out["zhMsgDoc"].startswith("请以《登录PRD》（v2.0）的完整 PRD")

    # React 接线（WHTEST-1524 全量转交）：对照改由对话侧工具分析与落库，页面只把真实范围
    # 交给对话（mode / documentId / fromVersionId / toVersionId / 版本对），文档名与修订号
    # 的展示文案仍由上面的词典模板负责（无文档时回落「全部存量需求」，不留空槽位）。
    run_fn = _usecallback_block(_CMP_WORKBENCH.read_text(encoding="utf-8").splitlines(), "runAlign")
    assert "['mode', full ? 'full' : hasCodePair && !runDocId ? 'code_only' : 'incremental']" in run_fn
    assert "['documentId', runDocId]" in run_fn
    assert "['fromVersionId', runFromId]" in run_fn and "['toVersionId', runToId]" in run_fn
    assert "['targetProjectVersionId', runTargetPvId]" in run_fn
    assert "['baseProjectVersionId', full ? getFullBaselinePvId(runTargetPvId) : runBasePvId]" in run_fn
    assert "t.alignHandoffPrompt" in run_fn
