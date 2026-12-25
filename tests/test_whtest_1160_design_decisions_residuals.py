"""WHTEST-1160 回归：DESIGN-DECISIONS 的域外残留登记必须与生产资产的实际状态一致。

根因：DESIGN-DECISIONS 是 AGENTS §4.0 指定的冲突裁决唯一出处，但 D23 / D24 的「例外许可」停留在
裁决当日的快照——D23 称 `logo.svg` / `app.html` 启动屏渐变「不在本切片写域，未改动」，D24 称
`QuickChatWidget.css` 回落「仍 10px 登记待收敛」；而 MR !422（提交 bd1a1819）已把启动屏 `wt-grad-a`
三个 stop 改成品牌色、把 QuickChat 回落改成 8px。过时登记会误导后续审查与品牌收敛排期。

守卫策略：登记里的「已收敛」与「仍残留」两头都对生产资产核对——资产回退或登记再次漂移都会红灯。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DECISIONS = REPO_ROOT / "docs" / "设计规范裁决记录.md"
STARTUP_ASSETS = {
    "apps/web/src/assets/logo.svg": REPO_ROOT / "apps/web/src/assets/logo.svg",
    "apps/web/app.html": REPO_ROOT / "apps/web/app.html",
}
QUICKCHAT_CSS = REPO_ROOT / "apps/web/src/host/quickchat/QuickChatWidget.css"
# AGENTS §4.0 品牌色唯一值（--btn-primary-active / -hover / -bg），顺序即 wt-grad-a 的三个 stop。
BRAND_STOPS = ("#0090DC", "#00A0E9", "#00AAF7")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _decision(number: str) -> str:
    text = _read(DECISIONS)
    match = re.search(rf"^### {number} .*?(?=^### D\d+ |^---$|\Z)", text, re.S | re.M)
    assert match, f"DESIGN-DECISIONS 缺少 {number}"
    return match.group(0)


def _exception_clause(number: str) -> str:
    section = _decision(number)
    match = re.search(r"^- \*\*例外许可\*\*(.*)$", section, re.M)
    assert match, f"{number} 必须有「例外许可」字段（维护规则 §五.2）"
    return match.group(1)


def _css_block(css: str, selector: str) -> str:
    """取选择器对应规则块的正文（按花括号配平，回落值里的 var(...) 不会提前截断）。"""
    start = css.index(selector)
    opened = css.index("{", start)
    depth = 0
    for index in range(opened, len(css)):
        if css[index] == "{":
            depth += 1
        elif css[index] == "}":
            depth -= 1
            if depth == 0:
                return css[opened + 1 : index]
    raise AssertionError(f"{selector} 的规则块没有闭合")


def _gradient_stops(svg: str, gradient_id: str) -> tuple[str, ...]:
    match = re.search(
        rf'<(?:radial|linear)Gradient id="{gradient_id}"[^>]*>(.*?)</(?:radial|linear)Gradient>',
        svg,
        re.S,
    )
    assert match, f"启动屏资产缺少渐变 {gradient_id}"
    return tuple(stop.upper() for stop in re.findall(r'stop-color="([^"]+)"', match.group(1)))


@pytest.mark.parametrize("rel_path", sorted(STARTUP_ASSETS))
def test_startup_gradient_a_is_converged_to_brand_colors(rel_path: str) -> None:
    """资产事实：启动屏 wt-grad-a 就是品牌三色——D23「已收敛」的登记以此为据。"""
    assert _gradient_stops(_read(STARTUP_ASSETS[rel_path]), "wt-grad-a") == BRAND_STOPS


@pytest.mark.parametrize("rel_path", sorted(STARTUP_ASSETS))
def test_d23_registered_residuals_still_exist(rel_path: str) -> None:
    """D23 仍登记为域外残留的 wt-grad-b 首个 stop 与 wt-grad-c 必须真的还在资产里。"""
    svg = _read(STARTUP_ASSETS[rel_path])
    assert _gradient_stops(svg, "wt-grad-b")[0] == "#14BAFE"
    assert len(_gradient_stops(svg, "wt-grad-c")) >= 2


def test_d23_no_longer_claims_the_converged_gradient_is_untouched() -> None:
    """原缺陷：登记称两处启动屏渐变「不在本切片写域，未改动」，与 MR !422 的实际改动矛盾。"""
    clause = _exception_clause("D23")
    for stale in ("未改动", "不在本切片写域"):
        assert stale not in clause, f"D23 例外许可仍称启动屏渐变「{stale}」"
    converged_part, separator, residual_part = clause.partition("**域外残留登记**")
    assert separator, "D23 仍须登记真正未收敛的域外残留"
    assert "wt-grad-a" in converged_part
    for stop in BRAND_STOPS:
        assert stop in converged_part, "D23 必须写明 wt-grad-a 已收敛到的品牌色"
    # 残留登记收窄为仍未收敛的两段渐变，且不再把已收敛的旧值列为残留。
    assert "#14bafe" in residual_part and "wt-grad-b" in residual_part
    assert "wt-grad-c" in residual_part
    for converged in ("#0686f8", "#0189fe", "#00afff"):
        assert converged not in residual_part, f"{converged} 已收敛，不得再登记为残留"


def test_quickchat_drawer_fallback_literal_is_8px() -> None:
    """资产事实：.qc-popover 四处回落字面量都是 8px（--drawer-inset 唯一值）。"""
    css = _read(QUICKCHAT_CSS)
    assert re.search(r"^\.qc-popover\s*\{", css, re.M), "QuickChatWidget.css 缺少 .qc-popover 规则"
    block = _css_block(css, ".qc-popover")
    for prop in ("top", "right", "bottom"):
        assert re.search(rf"{prop}:\s*var\(--drawer-inset,\s*8px\);", block), prop
    assert re.search(r"width:\s*min\(.*var\(--drawer-inset,\s*8px\)\s*\*\s*2\)\);", block)


def test_d24_no_longer_registers_quickchat_fallback_as_10px() -> None:
    """原缺陷：登记称 QuickChat 回落「仍 10px 登记待收敛」，而资产与守卫都已是 8px。"""
    clause = _exception_clause("D24")
    for stale in ("仍 10px", "待收敛"):
        assert stale not in clause, f"D24 例外许可仍称 QuickChat 回落「{stale}」"
    assert "QuickChatWidget.css" in clause and "8px" in clause
    # T2 独立资产的那半句仍然成立，不应被顺手删掉。
    assert "requirements" in clause and "10px" in clause


def test_decision_index_and_revision_log_follow_the_alignment() -> None:
    text = _read(DECISIONS)
    index_row = re.search(r"^\| D23 \|.*$", text, re.M)
    assert index_row, "裁决索引缺少 D23 行"
    assert "wt-grad-a" in index_row.group(0), "索引行的处置摘要应反映 wt-grad-a 已收敛"
    assert re.search(r"^\| 2026-12-09 \|.*WHTEST-1160.*$", text, re.M), "修订记录须登记本次对齐"
