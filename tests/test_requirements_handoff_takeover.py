"""需求对照家族转交占位行的「工具侧接管」回归（WHTEST-2396 / 2399 / 2403）。

第一性口径：占位行（ai_page_runs）的存活租期只能由真正在跑的事实源（对话侧工具）续约，
终态（done / failed / cancelled）由工具回写——页面不再心跳，中断 / 失败不再永挂 Loading，
停止后行是终态不再 busy、可立即重发起。

覆盖：
1. 四个工具的占位键构造与页面逐字符一致（doc_diff / code_doc / compare_align full+incremental /
   commit_impact）。
2. _HandoffRun：认领（acquire + adoptHandoff 载荷）→ busy 拒绝不回写 → 终态回写载荷
   （status + progress.error + handoffPending=False）→ 恰好一次 → 认领通道失败不阻断。
3. 工具级：差异分析成功落库后回写 done；模型调用被取消（CancelledError）回写 cancelled
   并继续向上传播（回合停止语义）；同范围存活占位 busy 拒绝。
4. 廉价入参校验先于认领：无效输入不碰占位行。

全部 mock deps / invoke_action / one_shot，不联网、不触库。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from test_requirement_tools_conversation_analysis import FakeInvoker, FakeOneShot, make_deps
from wharttest_ai.domain_plugin_common import DomainDeps
from wharttest_ai.requirement_tools import (
    RequirementCodeCompareInput,
    RequirementDiffAnalysisInput,
    _code_doc_run_key,
    _commit_impact_run_key,
    _compare_align_run_key,
    _doc_diff_run_key,
    _HandoffRun,
    build_requirement_tools,
)


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# --------------------------- 占位键与页面逐字符一致 ---------------------------


def test_page_run_keys_match_frontend_byte_for_byte() -> None:
    """键结构对照前端实现逐字符核对（改键必须两侧同步）。"""
    assert _doc_diff_run_key("doc-1", "dv-1", "dv-2") == "doc_diff:doc-1:dv-1:dv-2"
    assert _code_doc_run_key("pv-2", "pv-1", "zh") == "code_doc:pv-2:pv-1:zh"
    assert (
        _compare_align_run_key(
            mode="full", document_id="doc-1", from_version_id="", to_version_id="dv-2",
            base_pv_id="", target_pv_id="pv-2",
        )
        == "full|doc-1|dv-2|pv-2"
    )
    assert (
        _compare_align_run_key(
            mode="incremental", document_id="doc-1", from_version_id="dv-1", to_version_id="dv-2",
            base_pv_id="pv-1", target_pv_id="pv-2",
        )
        == "incremental|doc-1|dv-1|dv-2|pv-1|pv-2"
    )
    # 页面无文档对 / 无代码对时是空段占位，工具侧同样
    assert (
        _compare_align_run_key(
            mode="incremental", document_id="doc-1", from_version_id="", to_version_id="",
            base_pv_id="", target_pv_id="pv-2",
        )
        == "incremental|doc-1||||pv-2"
    )
    assert (
        _commit_impact_run_key(
            {"repoId": "repo-9", "sha": "A1B2C3D4E5F60718293A4B5C6D7E8F9012345678"}, "pv-1", "pv-2"
        )
        == "commit:id:repo-9@a1b2c3d4e5f60718293a4b5c6d7e8f9012345678:pv-1->pv-2"
    )
    assert (
        _commit_impact_run_key({"repoName": "demo", "sha": SHA_DEMO}, "pv-1", "pv-2")
        == f"commit:name:demo@{SHA_DEMO.lower()}:pv-1->pv-2"
    )


SHA_DEMO = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


# --------------------------- _HandoffRun 行为 ---------------------------


def test_handoff_claim_sends_acquire_and_adopt() -> None:
    async def scenario() -> tuple[FakeInvoker, dict[str, Any]]:
        invoker = FakeInvoker({"ai/page-run-save": {"busy": False, "created": True, "run": {}}})
        handoff = _HandoffRun(_deps_of(invoker), kind="doc_diff", action_label="占位测试")
        busy = await handoff.claim(run_key="doc_diff:d:1:2", project_id="p-1")
        assert busy is False
        assert invoker.calls[0][0] == "ai/page-run-save"
        claim = invoker.calls[0][1]
        assert claim["kind"] == "doc_diff" and claim["runKey"] == "doc_diff:d:1:2"
        assert claim["acquire"] is True and claim["adoptHandoff"] is True
        await handoff.settle("done")
        return invoker, claim

    invoker, _claim = _run(scenario())
    # 终态回写紧跟认领（认领 1 笔 + 续租节拍未到 + 回写 1 笔 = 共 2 笔）
    assert [a for a, _ in invoker.calls] == ["ai/page-run-save", "ai/page-run-save"]
    assert invoker.calls[-1][1]["status"] == "done"


def test_handoff_busy_claim_is_not_settled() -> None:
    """busy = 行属于对方的进行中展示：本次不占用、终态回写必须是空操作。"""

    async def scenario() -> tuple[FakeInvoker, bool]:
        invoker = FakeInvoker({"ai/page-run-save": {"busy": True, "created": False, "run": {}}})
        handoff = _HandoffRun(_deps_of(invoker), kind="compare_align", action_label="占位测试")
        busy = await handoff.claim(run_key="full|d||pv", project_id="p-1")
        await handoff.settle("cancelled", error="x")
        return invoker, bool(busy)

    invoker, busy = _run(scenario())
    assert busy is True
    assert len(invoker.calls) == 1  # 只有认领一笔，没有回写


def test_handoff_settle_writes_terminal_once_with_error() -> None:
    async def scenario() -> FakeInvoker:
        invoker = FakeInvoker({"ai/page-run-save": {"busy": False, "created": True, "run": {}}})
        handoff = _HandoffRun(_deps_of(invoker), kind="doc_diff", action_label="占位测试")
        await handoff.claim(run_key="k", project_id="p-1")
        await handoff.settle("cancelled", error="对话已中断，本次分析未完成，可重新发起。")
        settle_calls = len(invoker.calls)
        await handoff.settle("done")
        assert len(invoker.calls) == settle_calls  # 恰好一次
        return invoker

    invoker = _run(scenario())
    settle = invoker.calls[-1][1]
    assert settle["status"] == "cancelled"
    assert settle["progress"]["error"] == "对话已中断，本次分析未完成，可重新发起。"
    assert settle["progress"]["handoffPending"] is False


def test_handoff_channel_failure_does_not_block() -> None:
    """占位通道失败（返回 None）不阻断分析；终态回写也随之跳过（没有认领成功的行）。"""

    async def scenario() -> tuple[FakeInvoker, bool | None]:
        invoker = FakeInvoker({"ai/page-run-save": RuntimeError("worker down")})
        handoff = _HandoffRun(_deps_of(invoker), kind="code_doc", action_label="占位测试")
        busy = await handoff.claim(run_key="k", project_id="p-1")
        await handoff.settle("failed", error="x")  # 不抛
        return invoker, busy

    invoker, busy = _run(scenario())
    assert busy is None
    # 认领失败也发起了 acquire 调用（服务端异常），但不重试、不回写
    assert len([c for c in invoker.calls if c[0] == "ai/page-run-save"]) == 1


def _deps_of(invoker: FakeInvoker) -> DomainDeps:
    return make_deps(invoker, FakeOneShot("x"))


# --------------------------- 工具级：认领 / 终态回写 ---------------------------


def _diff_analysis_invoker() -> FakeInvoker:
    return FakeInvoker(
        {
            "ai/page-run-save": {"ok": True, "busy": False, "created": True, "run": {}},
            "ai/prepare-doc-diff-analysis": {
                "documentId": "doc-1",
                "fromVersionId": "dv-1",
                "toVersionId": "dv-2",
                "systemPrompt": "sys",
                "prompt": "user",
            },
            "compare/doc-diff/save": {"analysis": {"text": "结论", "model": "m"}},
        }
    )


def test_diff_analysis_claims_and_settles_done() -> None:
    invoker = _diff_analysis_invoker()
    deps = make_deps(invoker, FakeOneShot("分析正文"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools["wharttest__requirement_diff_analysis"].handler(
            RequirementDiffAnalysisInput(documentId="doc-1", fromVersionId="dv-1", toVersionId="dv-2")
        )
    )
    assert result["ok"] is True
    actions = [a for a, _ in invoker.calls]
    assert actions.count("ai/page-run-save") == 2  # 认领 + 终态
    claim = invoker.calls[0][1]
    assert claim["kind"] == "doc_diff" and claim["acquire"] is True
    assert claim["runKey"] == "doc_diff:doc-1:dv-1:dv-2"
    settle = invoker.calls[-1][1]
    assert settle["status"] == "done"
    assert settle["runKey"] == "doc_diff:doc-1:dv-1:dv-2"


def test_diff_analysis_writes_cancelled_on_interruption() -> None:
    """回合被停止：模型调用处抛 CancelledError → 占位行回写 cancelled → 取消继续向上传播。"""

    class CancelledOneShot(FakeOneShot):
        async def __call__(self, input: Any) -> Any:  # noqa: A002 - 契约形参名
            raise asyncio.CancelledError()

    invoker = _diff_analysis_invoker()
    deps = make_deps(invoker, CancelledOneShot("x"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}

    async def scenario() -> None:
        with pytest.raises(asyncio.CancelledError):
            await tools["wharttest__requirement_diff_analysis"].handler(
                RequirementDiffAnalysisInput(documentId="doc-1", fromVersionId="dv-1", toVersionId="dv-2")
            )

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(scenario())
    finally:
        loop.close()
    settle = [p for a, p in invoker.calls if a == "ai/page-run-save"][-1]
    assert settle["status"] == "cancelled"
    assert "中断" in str(settle["progress"]["error"])
    # 取消路径不落任何产物
    assert [a for a, _ in invoker.calls if a == "compare/doc-diff/save"] == []


def test_diff_analysis_busy_refusal_is_readable() -> None:
    """同范围存活占位（另一页面 / 对话在跑）：可读拒绝，且不动对方的行。"""
    invoker = _diff_analysis_invoker()
    invoker.set("ai/page-run-save", {"busy": True, "created": False, "run": {}})
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools["wharttest__requirement_diff_analysis"].handler(
            RequirementDiffAnalysisInput(documentId="doc-1", fromVersionId="dv-1", toVersionId="dv-2")
        )
    )
    assert result["ok"] is False
    assert result["code"] == "diff_analysis_in_progress"
    assert "另一页面或对话" in result["message"]
    # 只有一笔认领调用，没有终态回写
    assert [p for a, p in invoker.calls if a == "ai/page-run-save"][-1].get("acquire") is True
    assert len([p for a, p in invoker.calls if a == "ai/page-run-save"]) == 1


def test_code_compare_writes_failed_on_tool_error() -> None:
    """工具失败（落库报错）：占位行回写 failed + 可读错误，页面收敛成失败态 + 重试。"""
    invoker = FakeInvoker(
        {
            "ai/page-run-save": {"ok": True, "busy": False, "created": True, "run": {}},
            "ai/prepare-req-code-compare": {
                "documentId": "doc-1",
                "fromVersionId": "dv-1",
                "toVersionId": "dv-2",
                "systemPrompt": "sys",
                "prompt": "user",
            },
            "compare/align/save": RuntimeError("save down"),
        }
    )
    deps = make_deps(invoker, FakeOneShot("对照正文"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(documentId="doc-1", fromVersionId="dv-1", toVersionId="dv-2")
        )
    )
    assert result["ok"] is False
    settle = [p for a, p in invoker.calls if a == "ai/page-run-save"][-1]
    assert settle["status"] == "failed"
    assert settle["progress"]["error"]


def test_invalid_inputs_never_touch_page_run_rows() -> None:
    """廉价入参校验先于认领：无效输入一个占位调用都不发。"""
    deps = make_deps(FakeInvoker(), FakeOneShot("x"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    handler = tools["wharttest__requirement_code_compare"].handler
    for payload in (
        RequirementCodeCompareInput(mode="incremental"),
        RequirementCodeCompareInput(mode="full"),
        RequirementCodeCompareInput(mode="code_only", baseProjectVersionId="pv-1"),
        RequirementCodeCompareInput(
            mode="code_only", documentId="doc-1", baseProjectVersionId="pv-1", targetProjectVersionId="pv-2"
        ),
        RequirementCodeCompareInput(mode="code_only", baseProjectVersionId="pv-1", targetProjectVersionId="pv-1"),
    ):
        result = _run(handler(payload))
        assert result["ok"] is False and result["code"] == "invalid_input"
    invoker = deps.invoke_plugin_action
    assert [a for a, _ in invoker.calls if a == "ai/page-run-save"] == []  # type: ignore[attr-defined]
