"""需求管理 · 变更对照加载态守卫（WHTEST-1200 / 1187）。

AI 差异分析无数据时居中展示空状态；生成代码差异说明 / AI 差异分析时有加载反馈。
（原「AI 拆分草稿可靠恢复」守卫随拆解直接落库下线一并移除：草稿机制整链已不存在，
直写行为用例在 apps/web/tests/requirementsSplitHandoff.test.ts 与 tests/test_requirements_split_batching.py。）

legacy app.js / markup.html / style.css 已迁 React：守卫改读 React 组件源码等价标记
（compare/DocDiffPanel.tsx / compare/CodePanel.tsx / CompareWorkbench.tsx 与迁移后的 requirements.css）。
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FRONT_DIR = REPO_ROOT / "bundled-plugins" / "requirements" / "frontend"
UI_DIR = FRONT_DIR / "src"
DOC_DIFF_PANEL_TSX = UI_DIR / "pages" / "requirements" / "components" / "compare" / "DocDiffPanel.tsx"
CODE_PANEL_TSX = UI_DIR / "pages" / "requirements" / "components" / "compare" / "CodePanel.tsx"
WORKBENCH_TSX = UI_DIR / "pages" / "requirements" / "components" / "CompareWorkbench.tsx"
REQ_CSS = UI_DIR / "styles" / "requirements.css"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _all_react_text() -> str:
    """整棵 React 前端源码（已下线入口按全源码判不复存在）。"""
    return "\n".join(
        p.read_text(encoding="utf-8")
        for p in sorted(UI_DIR.rglob("*"))
        if p.is_file() and p.suffix in {".ts", ".tsx", ".js"}
    )


def _between(src: str, head: str, tail: str) -> str:
    """抽取两个标记之间的源码段（标记在源文件里唯一）。"""
    return src.split(head)[1].split(tail)[0]


def test_ai_diff_analysis_blank_state_and_loading_states() -> None:
    panel = _read(DOC_DIFF_PANEL_TSX)
    workbench = _read(WORKBENCH_TSX)
    css = _read(REQ_CSS)
    all_ui = _all_react_text()
    # WHTEST-1200：无数据时居中展示空状态（cmp-doc-ai-empty 容器 + EmptyState 文案键）；
    # 正文里的居中「AI 差异分析」按钮（btnCmpDocAiDiffCenter）已下线，入口只剩工具条右上角
    assert 'className="cmp-doc-ai-empty"' in panel
    assert "copy.cmpAiDocDiffEmptyTitle" in panel and "copy.cmpAiDocDiffEmptyDesc" in panel
    assert "btnCmpDocAiDiffCenter" not in all_ui
    assert "{copy.cmpAiDocDiff}" in workbench, "工具条右上角保留「AI 差异分析」入口"
    assert ".cmp-doc-ai-empty {" in css
    # WHTEST-1187(2)：AI 差异分析生成时居中展示并加转圈
    # （AiRunningState 与 legacy renderAiRunningHtml 同构：ai-running-state 转圈 + 标题 + 提示）
    assert "<AiRunningState title={copy.cmpAiDocDiffTitle} hint={copy.cmpAiDocDiffRunning} />" in panel
    running_rule = css.split(".ai-running-state {")[1].split("}")[0]
    assert "align-items: center;" in running_rule and "justify-content: center;" in running_rule


def test_code_change_summary_generation_has_a_loading_state() -> None:
    """WHTEST-1187(1)：点「生成代码差异说明」后按钮进入加载态，下方换成居中的加载提示。"""
    panel = _read(CODE_PANEL_TSX)
    workbench = _read(WORKBENCH_TSX)
    doc_tab = _between(panel, "const docTab = (", "const tabOptions = [")
    # 「正在生成…」是生成中的按钮文案（docBtnLabel 计算），按钮本体用 antd loading 承接禁用态
    assert "copy.cmpCodeDocGenerating" in panel, "按钮文案进入「正在生成…」"
    assert "loading={changeDocLoading}" in doc_tab, "生成期间按钮进入 antd loading 态，不可重复点"
    assert "<AiRunningState title={copy.cmpCodeDocRunningTitle} hint={copy.cmpCodeDocRunningHint} />" in doc_tab
    assert "data-cmp-doc-elapsed" in doc_tab, "加载提示带已用时长"
    gen_fn = _between(workbench, "const generateCodeDoc = useCallback(", "/* ---------- 需码对照 ---------- */")
    assert "if (s.changeDocLoading) return;" in gen_fn, "不可重复发起"
    assert "changeDocStartedAt: Date.now()" in gen_fn
