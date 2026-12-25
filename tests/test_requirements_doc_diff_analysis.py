"""AI PRD-diff analysis (需求变更页签 · AI 差异分析) regression tests.

Covers ai/prepare-doc-diff-analysis (positive + fail-closed), the prompt's key constraints
(diff-only input, Markdown sections, untrusted-data boundary, zh/en symmetry) and the page's
testable pure logic (analysis cache key, error formatting) plus the button/box wiring.
Isolated to tmp_path; never touches data/ or the local development database.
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
    mod_name = "_wharttest_requirements_worker_docdiff"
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
    host = {"tenantId": "t-1", "projectId": "p-docdiff", "userId": "u-1", "userDisplayName": "QA"}
    return rt, store, host


def _import_doc(rt, host, *, name="diff.md", text="# 登录\n支持密码登录。\n", **kw):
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


def _two_revision_doc(rt, host, *, name="diff.md"):
    doc_id = _import_doc(
        rt, host,
        name=name,
        text="# 登录\n支持密码登录。\n登录失败提示剩余重试次数。\n",
        versionLabel="v1.0", projectVersionId="pv-1", projectVersionName="v1.0",
    )
    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "diff-v2.md",
            "fileBase64": base64.b64encode(
                "# 登录\n支持密码登录与 MFA 二次验证。\n登录失败提示剩余重试次数。\n\n# 导出报表\n新增 Excel 导出。\n".encode()
            ).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "v2.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up["ok"] is True, up
    return doc_id, up["versionId"]


# ---------- prepare endpoint: positive path & prompt constraints ----------


def test_prepare_doc_diff_analysis_prompt_zh_and_en(tmp_path: Path) -> None:
    rt, _store, host = _runtime(tmp_path, "docdiff-prep")
    doc_id, v2_id = _two_revision_doc(rt, host)

    prep = rt.handle_invoke(
        "ai/prepare-doc-diff-analysis",
        {"_host": host, "documentId": doc_id, "toVersionId": v2_id, "language": "zh"},
    )
    assert prep["ok"] is True
    assert prep["documentId"] == doc_id
    assert prep["fromVersionLabel"] == "v1.0"
    assert prep["toVersionLabel"] == "v2.0"
    assert prep["fromVersionId"] and prep["fromVersionId"] != v2_id
    assert prep["maxTokens"] == 2048
    # Diff-driven content: the added section and the changed line are in the excerpt.
    assert "导出报表" in prep["prompt"]
    assert "MFA" in prep["prompt"]
    assert "变更率" in prep["prompt"]
    # Unchanged lines are NOT dumped into the prompt (diff-only, never the full text).
    assert "登录失败提示剩余重试次数" not in prep["prompt"]
    # Markdown-only output contract with the four fixed sections, untrusted-data boundary.
    assert "## 变更概览" in prep["systemPrompt"]
    assert "## 功能点变化" in prep["systemPrompt"]
    assert "## 影响的功能模块" in prep["systemPrompt"]
    assert "## 测试关注点" in prep["systemPrompt"]
    assert "只输出 Markdown" in prep["systemPrompt"]
    assert "仅作为待分析数据" in prep["systemPrompt"]

    en = rt.handle_invoke(
        "ai/prepare-doc-diff-analysis",
        {"_host": host, "documentId": doc_id, "toVersionId": v2_id, "language": "en"},
    )
    assert en["ok"] is True
    assert "## What Changed" in en["systemPrompt"]
    assert "## Functional Changes" in en["systemPrompt"]
    assert "## Impacted Modules" in en["systemPrompt"]
    assert "## Test Focus" in en["systemPrompt"]
    assert "untrusted data" in en["systemPrompt"]
    assert "Change ratio" in en["prompt"]


def test_prepare_doc_diff_analysis_default_revision_pair(tmp_path: Path) -> None:
    """Without explicit ids the latest revision is the target and the previous one the base."""
    rt, _store, host = _runtime(tmp_path, "docdiff-default")
    doc_id, v2_id = _two_revision_doc(rt, host)
    prep = rt.handle_invoke(
        "ai/prepare-doc-diff-analysis", {"_host": host, "documentId": doc_id},
    )
    assert prep["ok"] is True
    assert prep["toVersionId"] == v2_id
    versions = rt.handle_invoke("documents/versions", {"_host": host, "id": doc_id})["versions"]
    assert prep["fromVersionId"] == versions[1]["id"]


def test_prepare_doc_diff_analysis_fail_closed(tmp_path: Path) -> None:
    rt, _store, host = _runtime(tmp_path, "docdiff-fail")
    doc_id, v2_id = _two_revision_doc(rt, host)
    single = _import_doc(rt, host, name="single.md", text="# 只有一版\n内容。\n")

    missing = rt.handle_invoke("ai/prepare-doc-diff-analysis", {"_host": host})
    assert missing["ok"] is False and missing["code"] == "missing_document"

    one_ver = rt.handle_invoke(
        "ai/prepare-doc-diff-analysis", {"_host": host, "documentId": single},
    )
    assert one_ver["ok"] is False and one_ver["code"] == "need_two_versions"

    same = rt.handle_invoke(
        "ai/prepare-doc-diff-analysis",
        {"_host": host, "documentId": doc_id, "fromVersionId": v2_id, "toVersionId": v2_id},
    )
    assert same["ok"] is False and same["code"] == "same_version"

    unknown = rt.handle_invoke(
        "ai/prepare-doc-diff-analysis", {"_host": host, "documentId": "doc-nope"},
    )
    assert unknown["ok"] is False and unknown["code"] == "document_not_found"

    # Cross-project access must not leak the document.
    other_host = dict(host, projectId="p-other")
    cross = rt.handle_invoke(
        "ai/prepare-doc-diff-analysis", {"_host": other_host, "documentId": doc_id},
    )
    assert cross["ok"] is False and cross["code"] == "document_not_found"


def test_doc_diff_analysis_prompt_builder_direct() -> None:
    """The builder clips the excerpt and never invents sections absent from the diff."""
    _, _, ai, _ = _load_plugin_modules()
    diff = {
        "changeRatio": 42.0,
        "addedLines": 5,
        "removedLines": 2,
        "sectionChanges": {"added": ["导出报表"], "modified": ["登录"], "removed": []},
        "sampleChangesText": "+ 新增 Excel 导出\n- 旧版 CSV 导出",
    }
    pack = ai.build_doc_diff_analysis_prompt(
        doc_name="PRD", from_version="v1.0", to_version="v2.0", doc_diff=diff, language="zh",
    )
    assert pack["maxTokens"] == 2048
    assert "42.0%" in pack["prompt"]
    assert "导出报表" in pack["prompt"]
    assert "新增 Excel 导出" in pack["prompt"]
    empty = ai.build_doc_diff_analysis_prompt(doc_name="PRD", language="en")
    assert "None" in empty["prompt"]


# ---------- UI pure logic & wiring ----------


# React 迁移后需求变更页签的源码标记落在 CompareWorkbench.tsx（工具条入口 / 运行链 / 回读链）、
# compare/DocDiffPanel.tsx（局部页签 / AI 面板 / 空态）、frontend/src/api.ts（formatAiError）
# 与 frontend/src/styles/requirements.css（迁移后的样式）。
_CMP_WORKBENCH = (
    REQ_PLUGIN_DIR / "frontend" / "src" / "pages" / "requirements" / "components" / "CompareWorkbench.tsx"
)
_CMP_DOC_PANEL = _CMP_WORKBENCH.parent / "compare" / "DocDiffPanel.tsx"
_CMP_UI_SHARE = _CMP_WORKBENCH.parent / "compare" / "ui.tsx"
_PLUGIN_UI_CSS = REQ_PLUGIN_DIR / "frontend" / "src" / "styles" / "requirements.css"
_PLUGIN_COPIES = REQ_PLUGIN_DIR / "frontend" / "src" / "i18n" / "copies.js"
_PLUGIN_API_TS = REQ_PLUGIN_DIR / "frontend" / "src" / "api.ts"


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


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


def _single_line_arrow(lines: list[str], needle: str) -> str:
    """抽出单行 useCallback 箭头（如 docAiKeyOf），去掉收尾逗号供内嵌执行。"""
    starts = [line for line in lines if needle in line]
    assert len(starts) == 1, "single-line arrow not found: " + needle
    line = starts[0].strip()
    assert line.endswith(","), "arrow line must end with a comma: " + needle
    return line[:-1]


def _api_fn_block(src: str, name: str) -> str:
    """抽出 api.ts 里的顶层 `export function NAME(...)` 块（闭括号在行首），去掉 export。"""
    lines = src.splitlines()
    header = "export function " + name + "("
    starts = [i for i, line in enumerate(lines) if line.startswith(header)]
    assert starts, "api function not found: " + name
    i = starts[0]
    j = i + 1
    while j < len(lines) and lines[j] != "}":
        j += 1
    assert j < len(lines), "api function not terminated: " + name
    return chr(10).join(lines[i : j + 1]).replace("export ", "", 1)


def _run_ui_ts_harness(tmp_path: Path, body: list[str], name: str) -> dict:
    """抽出（含 TS 标注）的片段写进 .ts，经 node --experimental-strip-types 擦标注后原样执行。"""
    node = shutil.which("node")
    assert node, "node is required to exercise the plugin UI pure logic"
    harness = tmp_path / (name + ".ts")
    harness.write_text(chr(10).join(body), encoding="utf-8")
    proc = subprocess.run(
        [node, "--experimental-strip-types", str(harness)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise AssertionError("node harness failed: " + (proc.stdout + proc.stderr)[-3000:])
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_doc_diff_analysis_ui_pure_logic_and_wiring(tmp_path: Path) -> None:
    """分析缓存键 / 错误格式化按真实实现执行；按钮与面板接线改读 React 源码标记。

    legacy 的 getDocAiKey / formatAiError 在 React 里分别是 CompareWorkbench 的单行
    useCallback 箭头与 api.ts 的导出函数：抽出后经 strip-types 擦掉类型标注按真实实现执行；
    按钮 / 结果框 / 局部页签的 DOM id 守卫换成组件结构与调用点标记。
    """
    workbench = _source(_CMP_WORKBENCH)
    panel = _source(_CMP_DOC_PANEL)
    css = _source(_PLUGIN_UI_CSS)
    wb_lines = workbench.splitlines()
    body = [
        "// 由 pytest 生成：React 源码抽出的纯逻辑原样执行（TS 标注由 strip-types 擦除）。",
        "const COPIES_SRC = " + json.dumps(_source(_PLUGIN_COPIES)) + ";",
        "globalThis.window = {};",
        "new Function('window', COPIES_SRC.replace(/export default COPIES;?/, 'window.REQ_I18N = COPIES;'))(window);",
        "const I = window.REQ_I18N;",
        "const langRef = { current: 'zh' };",
        "const docAiKeyOf = "
        + _single_line_arrow(wb_lines, "=> s.docId + '|' + s.fromVersionId")
        + ";",
        "const errCode = " + _api_fn_block(_source(_PLUGIN_API_TS), "errCode") + ";",
        "const errMsg = " + _api_fn_block(_source(_PLUGIN_API_TS), "errMsg") + ";",
        "const formatAiError = " + _api_fn_block(_source(_PLUGIN_API_TS), "formatAiError") + ";",
        "const out = {};",
        # 缓存键 = 文档 × 修订对 × 语言（语言一变键就变，旧分析不串屏）。
        "const cmp = { docId: 'd1', fromVersionId: 'r1', toVersionId: 'r2' };",
        "out.key = docAiKeyOf(cmp);",
        "langRef.current = 'en';",
        "out.keyEn = docAiKeyOf(cmp);",
        "cmp.toVersionId = 'r9';",
        "out.keyNewPair = docAiKeyOf(cmp);",
        "const t = { aiStopped: ' [stopped]', aiCancelled: ' [cancelled]', aiTimeout: ' [timeout]', aiModelConfigHint: ' [config-hint]' };",
        "out.modelErr = formatAiError({ message: 'model not_configured' }, t);",
        "out.plainErr = formatAiError({ message: 'need_two_versions' }, t);",
        "const keys = ['cmpAiDocDiff', 'cmpAiDocDiffTitle', 'cmpAiDocDiffRegen', 'cmpAiDocDiffRunning', 'ariaCmpDocLocalTabs'];",
        "out.i18nSymmetric = keys.every((k) => I.zh[k] && I.en[k]);",
        "out.chatTemplates = ['chatTitleDocDiff', 'chatUserMsgDocDiff'].every(",
        "  (k) => typeof I.zh[k] === 'function' && typeof I.en[k] === 'function',",
        ");",
        "console.log(JSON.stringify(out));",
    ]
    out = _run_ui_ts_harness(tmp_path, body, "docdiff_ui_logic")
    assert out["key"] == "d1|r1|r2|zh"
    assert out["keyEn"] == "d1|r1|r2|en"
    assert out["keyNewPair"] == "d1|r1|r9|en"
    assert out["modelErr"] == "model not_configured [config-hint]"
    assert out["plainErr"] == "need_two_versions"
    assert out["i18nSymmetric"] and out["chatTemplates"]

    # 工具条入口（右上角、仅需求变更子页签）：禁用态与 onClick 调用点同在。
    assert "disabled={docAiDisabled}" in workbench and "onClick={() => void runDocDiffAi()}" in workbench
    assert "{copy.cmpAiDocDiff}" in workbench
    # 结果框：AI 面板头部（标题 / 重新分析 / 关闭）与过期守卫（key 对不上即不展示）。
    assert '<div className="cmp-doc-ai">' in panel
    assert "{copy.cmpAiDocDiffTitle}" in panel and "{copy.cmpAiDocDiffRegen}" in panel
    assert "aria-label={copy.close}" in panel
    assert "const aiVisible = Boolean(docAi && docAi.key === docAiKey);" in panel
    assert "docAiKeyOf(stateRef.current) !== key" in workbench  # 过期回包 / 过期分析一律不落屏
    # 顶层仍只有三个子页签（doc / code / align），AI 差异分析不是独立子页签。
    sub_opts = workbench.split("const subViewOptions = [")[1].split("];")[0]
    assert sub_opts.count("{ label:") == 3 and "docAi" not in sub_opts
    # 局部页签条：变更章节 / AI 差异分析二选一。
    assert 'className="cmp-doc-local-tabs"' in panel
    assert "'sections' as DocLocalTab" in panel and "'docAi' as DocLocalTab" in panel
    # 互斥：AI 激活时章节盒与差异视图都隐藏；局部状态初始落在变更章节。
    assert "{!aiActive && docId && diff && !diffLoading && !diffError && totalSec > 0 ? (" in panel
    assert "{!aiActive ? content : null}" in panel
    assert "docLocalTab: 'sections'," in workbench
    # 工具条入口触发运行时切到 AI 局部页签。
    run_fn = _usecallback_block(wb_lines, "runDocDiffAi")
    # WHTEST-1524 全量转交：工具条入口切到 AI 局部页签并落一个转交占位（同键存活即拒绝重复发起）。
    assert "patch({ docLocalTab: 'docAi'" in workbench
    assert "AH.runKey('doc_diff'" in run_fn and "acquire: true" in run_fn
    assert "openChat(prompt, true, {" in run_fn  # 打开对话自动发送指令（带系统会话标题与工具白名单），分析与落库在对话侧完成
    # 子页签切换不丢已生成的分析：面板自己从不重置 docAi（重置只由父级在关窗 / 换文档时做）。
    assert "{ docAi: null }" not in panel
    # AI 面板独占内容区并内部滚动：迁移后的样式继续承担防挤压。
    ai_rule = css.split(".cmp-doc-ai {")[1].split("}")[0]
    assert "flex: 1 1 auto" in ai_rule and "min-height: 0" in ai_rule
    body_rule = css.split(".cmp-doc-ai-body {")[1].split("}")[0]
    assert "flex: 1 1 auto" in body_rule and "overflow: auto" in body_rule and "max-height" not in body_rule
    assert ".cmp-doc-ai[hidden] { display: none; }" in css


def test_doc_diff_ai_tab_blank_without_analysis() -> None:
    """AI 局部页签在无分析时只给空态，不做任何占位卡片或自动运行；切换页签不丢结果。

    legacy 的 DOM 行为用例换成 DocDiffPanel 的源码结构守卫：aiVisible 按键比对（换修订对即
    过期回空态）、加载 / 错误 / 结果三分支齐备、空态分支给引导、局部页签切换只改 docLocalTab。
    """
    workbench = _source(_CMP_WORKBENCH)
    panel = _source(_CMP_DOC_PANEL)

    # 激活面板三分支：加载（AiRunningState）/ 错误（原话）/ 结果（Markdown + 模型标签）。
    active = panel.split("aiVisible ? (")[1].split("cmp-doc-ai-empty")[0]
    assert "<AiRunningState title={copy.cmpAiDocDiffTitle} hint={copy.cmpAiDocDiffRunning} />" in active
    assert "docAi.error" in active
    assert "docAi?.text || ''" in active  # 结果态用 SafeMarkdown 渲染正文
    assert "disabled={Boolean(docAi?.loading)}" in active  # 分析在跑时不可重复发起
    assert "EmptyState" not in active  # 结果面板里不再放空态占位卡片

    # 无分析 / 换了修订对（key 对不上）：居中空态给标题 + 引导；版本对不可分析时说明原因。
    blank = panel.split('className="cmp-doc-ai-empty">')[1].split(") : null}")[0]
    assert "aiBlocked ? copy.cmpNoDocVersionsTitle : copy.cmpAiDocDiffEmptyTitle" in blank
    assert "aiBlocked ? copy.cmpNoDocVersionsDesc : copy.cmpAiDocDiffEmptyDesc" in blank
    assert "<Button" not in blank  # 正文不放运行按钮：入口只保留右上角工具条

    # 局部页签切换只改 docLocalTab（不自动运行、不丢结果）：重置只发生在父级。
    tabs = panel.split('className="cmp-doc-local-tabs"')[1].split("value={docLocalTab}")[0]
    assert "onRunDocAi" not in tabs
    assert "{ docAi: null }" not in panel
    assert "onCloseDocAi={() => patch({ docAi: null })}" in workbench  # 唯一的显式关闭入口
    assert "patch({ docAi: null });" in workbench  # 换文档 / 修订对时作废旧分析

    # 文案 zh / en 成对（含空态与进行中提示）。
    copies = _source(_PLUGIN_COPIES)
    for key in (
        "cmpAiDocDiff",
        "cmpAiDocDiffTitle",
        "cmpAiDocDiffRegen",
        "cmpAiDocDiffRunning",
        "cmpAiDocDiffEmptyTitle",
        "cmpAiDocDiffEmptyDesc",
    ):
        assert copies.count(key + ":") == 2, key


def test_doc_diff_local_tab_content_exclusive() -> None:
    """AI 局部页签独占内容区：激活时章节盒与差异视图都不渲染，未激活时 AI 面板不出现。

    legacy 的 hidden 互斥守卫换成 DocDiffPanel 的条件渲染标记：aiActive 是唯一开关，
    三处渲染点（AI 面板 / 章节盒 / 差异视图）都由它互斥。
    """
    panel = _source(_CMP_DOC_PANEL)

    assert "const aiActive = docLocalTab === 'docAi';" in panel
    # AI 面板只在激活时渲染（无分析也是空态，而不是差异视图漏出来）。
    assert "{aiActive ? (" in panel
    # 章节盒与差异视图都带 !aiActive 守卫。
    assert "{!aiActive && docId && diff && !diffLoading && !diffError && totalSec > 0 ? (" in panel
    assert "{!aiActive ? content : null}" in panel
    # 版本对不可分析（修订不足两个 / 起止相同）时空态说明原因；差异加载中不下结论。
    assert "const aiBlocked = !diffLoading && !(versions.length >= 2 && fromVersionId !== toVersionId);" in panel
    assert "copy.cmpNoDocVersionsTitle" in panel and "copy.cmpNoDocVersionsDesc" in panel
    # 局部页签条的可访问名称文案仍成对存在（antd Segmented 自带选中语义）。
    copies = _source(_PLUGIN_COPIES)
    assert copies.count("ariaCmpDocLocalTabs:") == 2
    assert "copy.diffSectionsLabel" in panel and "copy.cmpAiDocDiff" in panel

# ---------- persistence (WHTEST-1199): save / read-back / upsert / fail-closed ----------


def test_doc_diff_analysis_persist_roundtrip(tmp_path: Path) -> None:
    """A finished analysis is saved per document × revision pair and read back; re-analysis
    overwrites (team-shared latest wins) and deleting the document removes its analyses."""
    rt, _store, host = _runtime(tmp_path, "docdiff-persist")
    doc_id, v2_id = _two_revision_doc(rt, host)
    versions = rt.handle_invoke("documents/versions", {"_host": host, "id": doc_id})["versions"]
    v1_id = str(versions[1]["id"])

    def _pair(host_id=None, doc=doc_id, frm=v1_id, to=v2_id):
        return {
            "_host": host_id or host,
            "documentId": doc,
            "fromVersionId": frm,
            "toVersionId": to,
        }

    empty = rt.handle_invoke("compare/doc-diff/get", _pair())
    assert empty["ok"] is True and empty["analysis"] is None

    saved = rt.handle_invoke(
        "compare/doc-diff/save",
        {**_pair(), "language": "zh", "model": "qwen-plus", "text": "## 变更概览\n新增导出报表。"},
    )
    assert saved["ok"] is True, saved
    rec = saved["analysis"]
    assert rec["documentId"] == doc_id
    assert rec["fromVersionId"] == v1_id and rec["toVersionId"] == v2_id
    assert rec["text"] == "## 变更概览\n新增导出报表。"
    assert rec["model"] == "qwen-plus" and rec["actor"] == "QA" and rec["language"] == "zh"

    got = rt.handle_invoke("compare/doc-diff/get", _pair())
    assert got["ok"] is True
    assert got["analysis"]["id"] == rec["id"]
    assert got["analysis"]["text"] == rec["text"]

    # Re-analysis overwrites the shared record while keeping the same row id.
    resaved = rt.handle_invoke(
        "compare/doc-diff/save",
        {**_pair(), "language": "en", "model": "deepseek-v3", "text": "## What Changed\nSecond run."},
    )
    assert resaved["ok"] is True
    assert resaved["analysis"]["id"] == rec["id"]
    assert resaved["analysis"]["text"] == "## What Changed\nSecond run."
    assert resaved["analysis"]["model"] == "deepseek-v3"
    assert resaved["analysis"]["language"] == "en"
    assert resaved["analysis"]["updatedAt"] >= rec["updatedAt"]

    # The reversed pair is a different key: nothing saved for it yet.
    rev = rt.handle_invoke("compare/doc-diff/get", _pair(frm=v2_id, to=v1_id))
    assert rev["ok"] is True and rev["analysis"] is None

    # Cross-project isolation: another project can neither read nor write this doc's analysis.
    other = dict(host, projectId="p-other")
    cross = rt.handle_invoke("compare/doc-diff/get", _pair(host_id=other))
    assert cross["ok"] is True and cross["analysis"] is None
    cross_save = rt.handle_invoke("compare/doc-diff/save", {**_pair(host_id=other), "text": "x"})
    assert cross_save["ok"] is False and cross_save["code"] == "document_not_found"

    # Deleting the document removes its analyses (FK cascade).
    assert rt.handle_invoke("documents/delete", {"_host": host, "id": doc_id})["ok"] is True
    after_del = rt.handle_invoke("compare/doc-diff/get", _pair())
    assert after_del["ok"] is True and after_del["analysis"] is None


def test_doc_diff_analysis_persist_fail_closed(tmp_path: Path) -> None:
    """Save validates document, revision pair and non-empty text before persisting."""
    rt, _store, host = _runtime(tmp_path, "docdiff-persist-fail")
    doc_id, v2_id = _two_revision_doc(rt, host)
    versions = rt.handle_invoke("documents/versions", {"_host": host, "id": doc_id})["versions"]
    v1_id = str(versions[1]["id"])
    other_doc_id, other_v2_id = _two_revision_doc(rt, host, name="diff-2.md")

    no_text = rt.handle_invoke(
        "compare/doc-diff/save",
        {"_host": host, "documentId": doc_id, "fromVersionId": v1_id, "toVersionId": v2_id, "text": "   "},
    )
    assert no_text["ok"] is False and no_text["code"] == "missing_analysis"

    no_doc = rt.handle_invoke(
        "compare/doc-diff/save",
        {"_host": host, "fromVersionId": v1_id, "toVersionId": v2_id, "text": "x"},
    )
    assert no_doc["ok"] is False and no_doc["code"] == "missing_document"

    no_pair = rt.handle_invoke(
        "compare/doc-diff/save", {"_host": host, "documentId": doc_id, "text": "x"}
    )
    assert no_pair["ok"] is False and no_pair["code"] == "missing_version_pair"

    same = rt.handle_invoke(
        "compare/doc-diff/save",
        {"_host": host, "documentId": doc_id, "fromVersionId": v2_id, "toVersionId": v2_id, "text": "x"},
    )
    assert same["ok"] is False and same["code"] == "same_version"

    unknown_doc = rt.handle_invoke(
        "compare/doc-diff/save",
        {"_host": host, "documentId": "doc-nope", "fromVersionId": v1_id, "toVersionId": v2_id, "text": "x"},
    )
    assert unknown_doc["ok"] is False and unknown_doc["code"] == "document_not_found"

    foreign_ver = rt.handle_invoke(
        "compare/doc-diff/save",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": other_v2_id,
            "toVersionId": v2_id,
            "text": "x",
        },
    )
    assert foreign_ver["ok"] is False and foreign_ver["code"] == "version_not_found"
    assert other_doc_id  # second doc imported fine; only its version is foreign to doc_id


def test_doc_diff_ai_persist_wiring() -> None:
    """WHTEST-1199 接线：分析完成自动落库、按修订对回读，在途 / 过期回包不落屏。

    legacy 的行为级 harness 换成 CompareWorkbench 源码标记：runDocDiffAi 保存链带文档 × 修订对
    字段、保存失败保留展示并提示；loadSavedDocDiffAi 在修订对加载与差异加载两处挂上，
    回读不覆盖屏幕上正在进行的分析，也不接受过期键的回包。
    """
    workbench = _source(_CMP_WORKBENCH)
    wb_lines = workbench.splitlines()

    # 运行链（WHTEST-1524 全量转交）：页面只落转交占位并打开对话，分析与落库改由对话侧
    # 工具 wharttest__requirement_diff_analysis 完成（旧的自收 saveDocDiffAnalysis 链路退役）。
    run_fn = _usecallback_block(wb_lines, "runDocDiffAi")
    assert "api.saveDocDiffAnalysis(" not in run_fn
    assert "AH.runKey('doc_diff'" in run_fn and "acquire: true" in run_fn
    assert "openChat(prompt, true, {" in run_fn

    # 回读链：loader 存在、按修订对 get、挂在修订对加载与差异加载两处；在途请求按序号作废。
    assert "const loadSavedDocDiffAi = useCallback(async () => {" in workbench
    assert "api.getDocDiffAnalysis({" in workbench
    # React 只在修订对定点后挂一处（差异视图加载完成后走 loadSavedAlignRef 回读对照报告）。
    assert workbench.count("void loadSavedDocDiffAi();") == 1
    assert "seq !== docAiReqSeqRef.current" in workbench

    # 行为口径（源码标记）：屏幕上已有分析 / 错误 / 进行中时不被回读覆盖；过期键的回包丢弃。
    assert "cur.loading || cur.text || cur.error" in workbench
    assert "docAiKeyOf(stateRef.current) !== key" in workbench

    # 回读体：恢复出的分析带 key / model / text（空结果保持空白态）。
    loader_fn = _usecallback_block(wb_lines, "loadSavedDocDiffAi")
    for marker_ in ("key,", "loading: false,", "text,", "model: ", "error: '',"):
        assert marker_ in loader_fn, marker_

    import yaml

    manifest = yaml.safe_load((REQ_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    perms = manifest["entry"]["actionPermissions"]
    # 与 ai/prepare-doc-diff-analysis（WHTEST-1144）同级：只读用户可分析，结果也随之落库共享。
    assert perms.get("compare/doc-diff/get") == "project.view"
    assert perms.get("compare/doc-diff/save") == "project.view"

    readme = (REQ_PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
    assert "不落库" not in readme

    # 旧「保存失败 toast」随页面自收链路退役（保存改由对话侧工具负责，失败在对话里可见），
    # 词典里的残留键不再作为守卫对象。


def test_doc_diff_blank_state_shows_empty_state() -> None:
    """WHTEST-1200 / 1187: AI 差异分析无数据时空状态居中（图标 + 标题 + 一行引导）。

    正文不放运行按钮（入口只保留右上角工具条），加载态居中转圈；空态只在 AI 局部页签下
    出现，版本对不可分析时改说原因，React 源码与迁移后的样式各守一半。
    """
    workbench = _source(_CMP_WORKBENCH)
    panel = _source(_CMP_DOC_PANEL)
    ui_share = _source(_CMP_UI_SHARE)
    css = _source(_PLUGIN_UI_CSS)

    # 空态分支：EmptyState（图标 + 标题 + 引导），无任何按钮；不可分析时换原因文案。
    blank = panel.split('className="cmp-doc-ai-empty">')[1].split(") : null}")[0]
    assert "icon={<ThunderboltOutlined />}" in blank
    assert "aiBlocked ? copy.cmpNoDocVersionsTitle : copy.cmpAiDocDiffEmptyTitle" in blank
    assert "aiBlocked ? copy.cmpNoDocVersionsDesc : copy.cmpAiDocDiffEmptyDesc" in blank
    assert "<Button" not in blank

    # 工具条入口保留（右上角）；加载态居中：AiRunningState 自带 role/aria 与转圈，样式居中。
    assert "disabled={docAiDisabled}" in workbench and "{copy.cmpAiDocDiff}" in workbench
    assert 'role="status" aria-live="polite"' in ui_share
    assert 'className="loading-spinner"' in ui_share
    running = css.split(".ai-running-state {")[1].split("}")[0]
    assert "align-items: center" in running and "justify-content: center" in running
    assert 'className="cmp-doc-ai-body"' in panel  # 加载态躺在面板体里，随面板撑满内容区

    # 空态容器本身居中占满内容区；空白态只在 AI 局部页签下出现。
    empty_rule = css.split(".cmp-doc-ai-empty {")[1].split("}")[0]
    assert "justify-content: center" in empty_rule and "align-items: center" in empty_rule
    assert ".cmp-doc-ai-empty .empty-state {" in css
    assert "{aiActive ? (" in panel and ") : null}" in panel

    # 空态与不可分析原因文案 zh / en 成对。
    copies = _source(_PLUGIN_COPIES)
    for key in (
        "cmpAiDocDiffEmptyTitle",
        "cmpAiDocDiffEmptyDesc",
        "cmpNoDocVersionsTitle",
        "cmpNoDocVersionsDesc",
    ):
        assert copies.count(key + ":") == 2, key
