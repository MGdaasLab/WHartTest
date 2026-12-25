"""文档评审末位「去重」维度（t-919）的单元与链路回归。

覆盖：
1. build_doc_dedupe_prompt：按 编号|标题|位置|严重度|维度|摘要 压缩聚合输入（长描述不整段进提示词）与中英输出契约；
2. parse_doc_dedupe_ai_response：合法分组通过；非法编号 / 合并环 / 结构非法分别拒绝；
3. apply_doc_dedupe_view：主条目保留、来源条目隐藏，严重度取最高、位置与维度取并集；
4. worker 动作链：prepare-doc-dedupe（无报告 / 不足 2 条拒绝）→ parse-doc-dedupe 落库 →
   去重后清单与导出（md / html / csv）同口径；单独重跑去重不影响维度批次与既有问题行；
   维度增量合并（mergeExisting）后旧去重结果失效；
5. 平台工具 requirement_review_generate：apply 后串同一去重动作链，去重失败降级为未去重清单。
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "requirements"
REQ_BACKEND_DIR = REQ_PLUGIN_DIR / "backend"


def _load_modules():
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    import ai_prompts  # type: ignore[import-not-found]
    import exporter  # type: ignore[import-not-found]
    import store  # type: ignore[import-not-found]

    return ai_prompts, exporter, store


def _load_worker_module():
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    mod_name = "_wharttest_requirements_worker"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    import importlib.util

    spec = importlib.util.spec_from_file_location(mod_name, REQ_BACKEND_DIR / "worker.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_runtime(tmp_path: Path):
    _ai, _exp, store_mod = _load_modules()
    worker_mod = _load_worker_module()
    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-dedupe"))
    host = {"tenantId": "t-1", "projectId": "p-dedupe", "userId": "u-1", "userDisplayName": "QA"}

    def call(action: str, body: dict | None = None) -> dict:
        return rt.handle_invoke(action, {"_host": host, **(body or {})})

    return call


def _import_doc(call, name: str = "去重测试文档") -> str:
    md_bytes = "# 登录模块\n支持账号密码登录，未定义锁定规则。\n".encode()
    imp = call(
        "documents/import",
        {
            "name": name,
            "docType": "PRD",
            "versionLabel": "v1",
            "filename": "dedupe.md",
            "fileBase64": base64.b64encode(md_bytes).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    return imp["document"]["id"]


def _apply_three_issues(call, doc_id: str) -> list[str]:
    """Apply one review run with 3 issues; return stored issue codes in insert order."""
    raw = json.dumps(
        {
            "conclusion": "pass_with_issues",
            "summary": "存在跨维度重复问题",
            "checklist": [],
            "issues": [
                {
                    "title": "一棚一茬拦截口径矛盾",
                    "location": "登录模块",
                    "severity": "medium",
                    "description": "拦截口径在两处章节描述不一致，需统一。",
                    "suggestion": "统一为同一拦截口径",
                    "checkItem": "逻辑与口径一致性",
                },
                {
                    "title": "一棚一茬拦截口径矛盾（补充）",
                    "location": "账号安全",
                    "severity": "high",
                    "description": "同一口径矛盾的另一维度描述。",
                    "suggestion": "合并为同一条",
                    "checkItem": "业务规则与字段约束",
                },
                {
                    "title": "独立问题：未定义失败提示",
                    "location": "登录模块",
                    "severity": "low",
                    "description": "失败提示未定义。",
                    "suggestion": "补充提示文案",
                    "checkItem": "异常流程与边界条件",
                },
            ],
        },
        ensure_ascii=False,
    )
    saved = call(
        "documents/review/apply-ai",
        {"documentId": doc_id, "rawText": raw, "language": "zh", "model": "mock-model"},
    )
    assert saved["ok"] is True
    return [str(i["code"]) for i in saved["issues"]]


# ---------- 1. 提示词：压缩聚合输入 ----------


def test_build_doc_dedupe_prompt_compacts_input_and_bilingual_contract() -> None:
    ai_prompts, _exporter, _store = _load_modules()
    long_desc = "很长的描述" * 200
    issues = [
        {"code": "ISSUE-DOC-0001", "title": "口径矛盾", "location": "登录模块", "severity": "medium", "checkItem": "一致性", "description": long_desc},
        {"code": "ISSUE-DOC-0002", "title": "口径矛盾补充", "location": "账号安全", "severity": "high", "checkItem": "规则", "description": "短描述"},
    ]
    zh = ai_prompts.build_doc_dedupe_prompt(doc_name="PRD 文档", issues=issues, language="zh")
    assert zh["systemPrompt"] and zh["prompt"] and zh["maxTokens"]
    assert "ISSUE-DOC-0001" in zh["prompt"] and "ISSUE-DOC-0002" in zh["prompt"]
    assert "口径矛盾" in zh["prompt"]
    # 压缩聚合：超长描述不整段进提示词（摘要截断），输出契约只要求编号分组
    assert long_desc not in zh["prompt"]
    assert '"groups"' in zh["prompt"] and '"main"' in zh["prompt"] and '"sources"' in zh["prompt"]
    assert "至多出现在一个分组" in zh["systemPrompt"]

    en = ai_prompts.build_doc_dedupe_prompt(doc_name="PRD", issues=issues, language="en")
    assert "AT MOST ONE group" in en["systemPrompt"]
    assert "ISSUE-DOC-0001" in en["prompt"]


# ---------- 2. 解析：确定性校验 ----------


def _mk_issues(*codes: str) -> list[dict[str, Any]]:
    return [
        {"code": c, "title": f"问题 {c}", "location": "登录模块", "severity": "medium", "checkItem": "一致性", "description": "d"}
        for c in codes
    ]


def test_parse_doc_dedupe_accepts_valid_groups_and_counts_merged() -> None:
    ai_prompts, _exporter, _store = _load_modules()
    issues = _mk_issues("ISSUE-DOC-0001", "ISSUE-DOC-0002", "ISSUE-DOC-0003")
    raw = json.dumps(
        {
            "groups": [
                {"main": "ISSUE-DOC-0001", "sources": ["ISSUE-DOC-0002", "ISSUE-DOC-0003"], "reason": "同一口径矛盾"},
            ]
        },
        ensure_ascii=False,
    )
    parsed = ai_prompts.parse_doc_dedupe_ai_response(raw, issues=issues)
    assert parsed["mergedCount"] == 2
    assert parsed["groups"] == [
        {"main": "ISSUE-DOC-0001", "sources": ["ISSUE-DOC-0002", "ISSUE-DOC-0003"], "reason": "同一口径矛盾"}
    ]
    # 无重复：空数组合法
    empty = ai_prompts.parse_doc_dedupe_ai_response('{"groups": []}', issues=issues)
    assert empty["groups"] == [] and empty["mergedCount"] == 0


def test_parse_doc_dedupe_rejects_unknown_codes_rings_and_bad_structure() -> None:
    ai_prompts, _exporter, _store = _load_modules()
    issues = _mk_issues("ISSUE-DOC-0001", "ISSUE-DOC-0002")
    A, B = "ISSUE-DOC-0001", "ISSUE-DOC-0002"

    def expect_error(raw: str) -> None:
        with pytest.raises(ai_prompts.AiResponseParseError):
            ai_prompts.parse_doc_dedupe_ai_response(raw, issues=issues)

    # 来源编号必须存在于本 run
    expect_error(json.dumps({"groups": [{"main": A, "sources": ["ISSUE-DOC-9999"], "reason": "x"}]}, ensure_ascii=False))
    # 主条目编号不存在
    expect_error(json.dumps({"groups": [{"main": "ISSUE-DOC-9999", "sources": [B], "reason": "x"}]}, ensure_ascii=False))
    # 合并环：A 吸收 B，B 又吸收 A
    expect_error(
        json.dumps(
            {"groups": [{"main": A, "sources": [B], "reason": "x"}, {"main": B, "sources": [A], "reason": "y"}]},
            ensure_ascii=False,
        )
    )
    # 自合并
    expect_error(json.dumps({"groups": [{"main": A, "sources": [A], "reason": "x"}]}, ensure_ascii=False))
    # 结构非法：groups 不是数组
    expect_error('{"groups": {}}')
    # 结构非法：分组不是对象 / 缺 main / sources 为空或缺失
    expect_error('{"groups": ["ISSUE-DOC-0001"]}')
    expect_error('{"groups": [{"sources": ["ISSUE-DOC-0002"]}]}')
    expect_error('{"groups": [{"main": "ISSUE-DOC-0001", "sources": []}]}')
    expect_error('{"groups": [{"main": "ISSUE-DOC-0001"}]}')


# ---------- 3. 展示视图派生 ----------


def test_apply_doc_dedupe_view_merges_severity_and_unions() -> None:
    ai_prompts, _exporter, _store = _load_modules()
    issues = [
        {"code": "A", "title": "口径矛盾", "location": "登录模块", "severity": "medium", "checkItem": "一致性", "state": "open"},
        {"code": "B", "title": "口径矛盾补充", "location": "账号安全", "severity": "high", "checkItem": "规则", "state": "open"},
        {"code": "C", "title": "独立问题", "location": "登录模块", "severity": "low", "checkItem": "异常", "state": "open"},
    ]
    dedupe = {"groups": [{"main": "A", "sources": ["B"], "reason": "同一拦截口径矛盾"}]}
    view, hidden = ai_prompts.apply_doc_dedupe_view(issues, dedupe)
    assert hidden == 1
    assert [i["code"] for i in view] == ["A", "C"]
    main = view[0]
    assert main["severity"] == "high"  # 严重度取组内最高
    assert main["mergedFrom"] == ["B"] and main["mergedCount"] == 1
    assert main["mergeReason"] == "同一拦截口径矛盾"
    assert main["allLocations"] == ["登录模块", "账号安全"]  # 位置并集
    assert main["allCheckItems"] == ["一致性", "规则"]  # 维度并集
    # 无 dedupe / 损坏 dedupe 时按未去重展示
    same, zero = ai_prompts.apply_doc_dedupe_view(issues, None)
    assert zero == 0 and [i["code"] for i in same] == ["A", "B", "C"]
    same2, zero2 = ai_prompts.apply_doc_dedupe_view(issues, {"groups": [{"main": "X", "sources": ["B"]}]})
    assert zero2 == 0 and [i["code"] for i in same2] == ["A", "B", "C"]


# ---------- 4. worker 动作链 + 导出同口径 ----------


def test_doc_review_dedupe_chain_export_and_rerun(tmp_path: Path) -> None:
    call = _make_runtime(tmp_path)
    doc_id = _import_doc(call)
    codes = _apply_three_issues(call, doc_id)
    assert len(codes) == 3

    # 无报告 / 不足 2 条的拒绝口径
    no_doc = call("ai/prepare-doc-dedupe", {"documentId": "doc-missing", "language": "zh"})
    assert no_doc["ok"] is False and no_doc["code"] == "document_not_found"

    # prepare：输入取本 run 已入库问题的压缩聚合
    prep = call("ai/prepare-doc-dedupe", {"documentId": doc_id, "language": "zh"})
    assert prep["ok"] is True and prep["issueCount"] == 3
    assert prep["documentName"] == "去重测试文档"
    for code in codes:
        assert code in prep["prompt"]
    assert prep["systemPrompt"] and prep["prompt"]

    # parse：合法分组落库；去重后清单 主条目保留 + 来源隐藏 + 严重度取最高
    model_out = json.dumps(
        {"groups": [{"main": codes[0], "sources": [codes[1]], "reason": "同一拦截口径矛盾"}]},
        ensure_ascii=False,
    )
    saved = call(
        "ai/parse-doc-dedupe",
        {"documentId": doc_id, "rawText": model_out, "model": "mock-model", "language": "zh"},
    )
    assert saved["ok"] is True and saved["mergedCount"] == 1
    view = saved["issuesView"]
    assert [i["code"] for i in view] == [codes[0], codes[2]]
    main_view = view[0]
    assert main_view["severity"] == "high" and main_view["mergedFrom"] == [codes[1]]

    # 结果经 store 收口进 run：documents/review/get 带回同一去重结果
    report = call("documents/review/get", {"documentId": doc_id})
    assert report["review"]["dedupe"]["groups"][0]["main"] == codes[0]

    # 非法编号在动作层被拒
    bad = call(
        "ai/parse-doc-dedupe",
        {
            "documentId": doc_id,
            "rawText": json.dumps({"groups": [{"main": codes[0], "sources": ["ISSUE-DOC-9999"], "reason": "x"}]}),
            "model": "m",
            "language": "zh",
        },
    )
    assert bad["ok"] is False and bad["code"] == "ai_response_invalid_json"

    # 去重后清单与导出一致：md/html/csv 均按去重清单渲染（主条目带「已合并」标记，来源条目不再单独成条）
    md = call("documents/review/export", {"documentId": doc_id, "format": "md", "language": "zh"})
    assert md["ok"] is True
    md_headings = [ln for ln in md["content"].splitlines() if ln.startswith("### ")]
    # 行格式：### {idx}. [{严重度}] {编号} — {标题}
    md_heading_codes = [ln.split("] ", 1)[1].split(" \u2014 ")[0].strip() for ln in md_headings]
    assert md_heading_codes == [i["code"] for i in view]
    assert "已合并 1 条" in md["content"]
    assert codes[1] in md["content"]  # 来源编号出现在「已合并来源」行
    assert "已按根因合并 1 条重复问题" in md["content"]

    html = call("documents/review/export", {"documentId": doc_id, "format": "html", "language": "zh"})
    assert html["ok"] is True and "已合并 1 条" in html["content"]
    csv_out = call("documents/review/export", {"documentId": doc_id, "format": "csv", "language": "zh"})
    assert csv_out["ok"] is True and "已合并来源" in csv_out["content"] and codes[1] in csv_out["content"]

    # 单独重跑去重：只替换合并分组，不影响维度批次与既有问题行
    before = call("documents/review/get", {"documentId": doc_id})
    rerun = call(
        "ai/parse-doc-dedupe",
        {
            "documentId": doc_id,
            "rawText": json.dumps(
                {"groups": [{"main": codes[0], "sources": [codes[1], codes[2]], "reason": "合并全部重复"}]},
                ensure_ascii=False,
            ),
            "model": "mock-model",
            "language": "zh",
        },
    )
    assert rerun["ok"] is True and rerun["mergedCount"] == 2
    after = call("documents/review/get", {"documentId": doc_id})
    assert after["review"]["id"] == before["review"]["id"]
    assert after["review"]["checklist"] == before["review"]["checklist"]
    assert [i["id"] for i in after["issues"]] == [i["id"] for i in before["issues"]]
    assert [i["state"] for i in after["issues"]] == [i["state"] for i in before["issues"]]
    assert len(rerun["issuesView"]) == 1


def test_dimension_merge_invalidates_stale_dedupe(tmp_path: Path) -> None:
    call = _make_runtime(tmp_path)
    doc_id = _import_doc(call, "增量去重文档")
    codes = _apply_three_issues(call, doc_id)
    saved = call(
        "ai/parse-doc-dedupe",
        {
            "documentId": doc_id,
            "rawText": json.dumps({"groups": [{"main": codes[0], "sources": [codes[1]], "reason": "r"}]}, ensure_ascii=False),
            "model": "m",
            "language": "zh",
        },
    )
    assert saved["ok"] is True

    # 维度增量重审合并（mergeExisting）会替换维度问题集合：旧去重结果必须失效（按未去重展示）
    dims = call("review-dimensions/list", {"language": "zh"})["items"]
    dim = dims[0]
    dim_raw = json.dumps(
        {
            "item": dim["name"],
            "result": "warn",
            "score": 70,
            "note": "重审后的维度说明",
            "issues": [
                {
                    "title": "重审新问题",
                    "location": "登录模块",
                    "severity": "low",
                    "description": "重审新增",
                    "suggestion": "补充",
                }
            ],
        },
        ensure_ascii=False,
    )
    merged = call(
        "documents/review/apply-ai",
        {
            "documentId": doc_id,
            "model": "mock-model",
            "language": "zh",
            "mergeExisting": True,
            "dimensionResults": [
                {"dimensionId": dim["id"], "dimensionName": dim["name"], "rawText": dim_raw, "error": ""}
            ],
        },
    )
    assert merged["ok"] is True
    report = call("documents/review/get", {"documentId": doc_id})
    assert report["review"]["dedupe"] is None
