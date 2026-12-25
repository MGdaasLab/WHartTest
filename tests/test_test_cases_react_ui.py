"""React + antd behaviour tests for the bundled test-cases UI.

The old hand-written DOM harness targeted the removed vanilla JS bundle. The replacement
frontend is exercised by Vitest + Testing Library inside the plugin package, so this suite
keeps those tests visible to the repository's normal pytest gate.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / "bundled-plugins" / "test-cases" / "frontend"


def _pnpm_command() -> str | None:
    return shutil.which("pnpm.cmd") or shutil.which("pnpm")


def test_react_ui_behaviour_suite() -> None:
    """Run the plugin's jsdom tests against the React hooks and antd components."""
    command = _pnpm_command()
    if command is None:
        pytest.skip("pnpm 不存在，跳过 test-cases React UI 用例")
    result = subprocess.run(
        # The dep-status check fails in linked-worktree checkouts (shared node_modules);
        # the suite itself is what this pin verifies, so run pnpm with the check disabled.
        [command, "--config.verify-deps-before-run=false", "run", "test"],
        cwd=FRONTEND_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-8000:]
    # Pin the whole suite actually ran: bump the numbers when adding test files / cases
    # (the 15/53 pin went stale when later merges added executions tests; 17/69 predated the
    # deep-link / read-only gating / picker async-arrival regression tests; 83 -> 81 when the
    # execution-history dialog became an in-page view and its tests were rewritten; 81 -> 82
    # when the master-detail selection test replaced the expand-toggle one; 82 -> 83 when
    # server-side pagination / filtering tests were added to the execution history suite;
    # 83 -> 84 for the case-list last-run column test; 19/84 -> 23/117 for the module directory
    # tree, two-view selector and requirement revision-tag tests; 23/117 -> 22/114 after folding
    # the standalone module tree into the combined sidebar tree; 114 -> 116 for the collapsed-by-
    # default tree and module-dropdown hierarchy options; 116 -> 117 for the TreeSelect module
    # picker tests; 117 -> 119 for requirement document/functional-module grouping in the tree
    # select; merged with main's summary-only AI-improve restore test -> 120; 22/120 -> 23/124 for
    # the three-state execution status column tests; 24/125 includes the shared table column
    # helper tests; the toolbar tally moved into per-row execution counts -> 23/123; 123 -> 126
    # for the host.dataChanged silent-refresh tests (coords-truth regroup / archived hiding /
    # reset-cache-and-refresh on the page); merged with main's AI-agent-tools wave -> 24/132;
    # 132 -> 133 for the execution dialog's headed/headless browser-mode payload test;
    # the case-execution feature moved to the UI Automation plugin (handoff deep link), so the
    # execution pages / column / picker tests went with it; the handoff deep-link tests took
    # their place -> 21/110; later merges (module dropdown / tree-select / AI-improve restore)
    # had silently outgrown the 110 pin (stale-red on main), and the one-click update scope
    # tests add three more (new+changed collection, sync handoff notes, empty scope) -> 21/118;
    # AI 生成改直接创建服务端任务（不再转交宿主对话）后删去 aiHandoff 工具单测与旧的转交
    # 用例 -> 20/120; AI 生成开跑后交给对话面板（面板聚焦 / 抽屉不可用回落监视 / 轮询节奏 /
    # 自动关闭后续跑版本组 / 轮询兜底刷新）-> 20/125; 模块下拉改多选并下探到需求点、关联需求
    # 区块并入该下拉（选择器用例换成下拉选点 / 搜索 / 原样回传 / 标签移除 / 目录替换用例，
    # 另加树构建 / 搜索 / 选择映射与同名功能模块的纯函数用例）-> 20/137; AI 生成任务读取带
    # driver（执行器失联后服务端重新拉起）/ 对话面板停止的批次落结果页 / 落定后收尾出错不卡
    # 「生成中」-> 20/140; 用例弹窗的未关联目录候选改取范围级目录索引（页面把全量目录传给
    # 弹窗的用例）-> 20/141; 列表去掉「模块」列（关联需求 / 目录只在弹窗里选）的回归用例 -> 20/142;
    # 一键同步改为按 50 个 ID 批量读需求（批量分片 / 超限对半重读 / 失败上抛 / 空范围）-> 20/146;
    # AI 生成发起即离场统一对话面板交接（发起即关 / 一键同步不经弹窗 / 重复确认提示 /
    # 面板失败回调带回监视弹窗）+ 任务读取 / 收尾动作钉任务版本（切版本不漂移 / 查空给说明）
    # -> 20/150; 确认框读在途任务：同批在跑禁用开始、别的批警告将替换 -> 20/151.
    assert "Test Files" in result.stdout and "20 passed" in result.stdout, result.stdout[-4000:]
    assert "151 passed" in result.stdout, result.stdout[-4000:]
    assert "failed" not in result.stdout, result.stdout[-4000:]
