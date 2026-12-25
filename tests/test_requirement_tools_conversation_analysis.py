"""需求管理对话侧分析工具（对照扩展 / 提交影响分析 / 评审问题查重）回归。

覆盖（分析入口全量转交对话执行）：
1. wharttest__requirement_code_compare 三种模式：
   - incremental 文档对保持现状兼容（不取代码变更集、保存键不变）；
   - full 由服务端 deps 取「推导基线（排除目标的最早非归档版本）→ 目标」的累计变更集与
     差异说明喂给 ai/prepare-req-code-compare，保存键与页面 getAlignQuery/getAlignKey 对齐；
   - code_only 只比代码变更（显式版本对）；缺目标版本 / 带文档 / 缺基线的可读错误；
   - 变更集不可读（status != ready）与差异说明读取失败（降级继续并在 warnings 注明）。
2. wharttest__requirement_commit_impact：逐提交整链（deps 取文件改动 → prepare → 一次性模型
   → save 落库）、缓存命中短路、大提交分批 + 逐轮汇总计划逐步走完、逐提交失败隔离（整批继续）、
   推导基线、单次提交数护栏截断、SHA 未命中可读错误、取数失败按退回口径继续。
3. wharttest__requirement_doc_dedupe：保守阈值自动应用（只合并显式 confidence=high 且编号可校验、
   无合并环的分组）、模型未标注置信度时按页面同款全量应用、编号存疑分组只报告不合并、
   问题不足 2 条直接返回且不触发模型。
4. 服务端未注入取数依赖时的可读错误（不抛穿）。
全部 mock deps / invoke_action / one_shot，不联网、不触库。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from wharttest_ai.domain_plugin_common import DomainDeps
from wharttest_ai.requirement_tools import (
    REQUIREMENT_CODE_DOC_TOOL_NAME,
    REQUIREMENT_COMMIT_IMPACT_TOOL_NAME,
    REQUIREMENT_DOC_DEDUPE_TOOL_NAME,
    REQUIREMENT_DOCUMENT_IMPORT_TOOL_NAME,
    REQUIREMENT_DOCUMENT_UPLOAD_VERSION_TOOL_NAME,
    REQUIREMENT_REVIEW_GENERATE_TOOL_NAME,
    REQUIREMENT_TOOL_NAMES,
    REQUIREMENT_WRITE_TOOL_NAMES,
    RequirementCodeCompareInput,
    RequirementCodeDocInput,
    RequirementCommitImpactInput,
    RequirementDocDedupeInput,
    RequirementDocumentImportInput,
    RequirementDocumentUploadVersionInput,
    RequirementReviewGenerateInput,
    _filter_dedupe_groups,
    _pick_full_baseline,
    build_requirement_tools,
)
from wharttest_contracts import ServiceError

SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
SHA2 = "b2b2c3d4e5f60718293a4b5c6d7e8f9012345678"


class FakeOneShot:
    """一次性模型出口桩：记录每次调用的提示词，按脚本返回文本。"""

    def __init__(self, outputs: list[str] | str) -> None:
        self._outputs = [outputs] if isinstance(outputs, str) else list(outputs)
        self.prompts: list[tuple[str, str]] = []

    def model_key(self) -> str:
        return "mock-model-id"

    async def __call__(self, input: Any) -> Any:  # noqa: A002 - 契约形参名
        self.prompts.append((input.system_prompt, input.prompt))
        text = self._outputs.pop(0) if len(self._outputs) > 1 else self._outputs[0]
        return type(
            "OneShotOutput", (), {"text": text, "model_name": "mock-model", "model_id": "mock-model-id"}
        )()


class FakeInvoker:
    """插件动作派发桩：记录调用序列，按动作映射预设返回（可按请求回调）。"""

    def __init__(self, results: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._results = dict(results or {})

    def set(self, action: str, result: Any) -> None:
        self._results[action] = result

    async def __call__(
        self, plugin_id: str, action: str, payload: dict[str, Any], *, project_id: str, method: str = "POST"
    ) -> Any:
        self.calls.append((action, dict(payload)))
        assert project_id == "p-1"
        result = self._results.get(action)
        if isinstance(result, Exception):
            raise result
        if callable(result) and not isinstance(result, type):
            return result(action, payload)
        return result


async def _resolved(one_shot: FakeOneShot) -> FakeOneShot:
    return one_shot


def make_deps(invoker: FakeInvoker, one_shot: FakeOneShot, **fetchers: Any) -> DomainDeps:
    return DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-1", "演示项目"),
        invoke_plugin_action=invoker,
        one_shot_factory=lambda tenant_id, project_id: _resolved(one_shot),
        **fetchers,
    )


def _run(coro: Any) -> dict[str, Any]:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def build(tools: list[Any]) -> dict[str, Any]:
    return {t.name: t for t in tools}


# --------------------------- 桩数据 ---------------------------


def versions_list() -> list[dict[str, Any]]:
    """版本清单（服务端口径：最新在前、含归档）：推导基线应为 pv-1（跳过已归档的 pv-arch）。"""
    return [
        {
            "id": "pv-arch",
            "name": "V0 归档",
            "status": "archived",
            "createdAt": "2026-01-01T00:00:00Z",
            "archivedAt": "2026-01-05T00:00:00Z",
        },
        {"id": "pv-1", "name": "V1", "status": "active", "createdAt": "2026-02-01T00:00:00Z"},
        {"id": "pv-2", "name": "V2", "status": "active", "createdAt": "2026-03-01T00:00:00Z"},
    ]


def changeset(commits: list[dict[str, Any]], files: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"status": "ready", "commits": commits, "files": files, "failed": [], **extra}


def commit_item(sha: str, *, repo_id: str = "repo-1", repo_name: str = "wharttest", summary: str = "feat: 登录") -> dict[str, Any]:
    return {
        "sha": sha,
        "parents": [],
        "authorName": "alice",
        "authorEmail": "alice@example.com",
        "commitTime": 1700000000,
        "summary": summary,
        "repoId": repo_id,
        "repoName": repo_name,
    }


def commit_files() -> list[dict[str, Any]]:
    return [
        {"path": "apps/web/src/login.ts", "status": "modified", "additions": 10, "deletions": 2, "binary": False, "patch": "@@ -1,2 +1,10 @@\n+新登录"},
        {"path": "assets/logo.png", "status": "modified", "additions": 0, "deletions": 0, "binary": True},
    ]


class RecordingFetcher:
    """记录调用参数的异步取数桩。"""

    def __init__(self, result: Any) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self._result = result

    async def __call__(self, *args: Any) -> Any:
        self.calls.append(args)
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


def compare_actions(invoker: FakeInvoker) -> list[str]:
    # ai/page-run-save 是占位行接管的横切通道（认领 / 续租 / 终态回写，WHTEST-2396/2399/2403）：
    # 序列断言里过滤掉，载荷由专属用例（tests/test_requirements_handoff_takeover.py）钉住。
    return [action for action, _ in invoker.calls if action != "ai/page-run-save"]


def last_call_of(invoker: FakeInvoker, action: str) -> dict[str, Any]:
    """指定动作的最后一次调用载荷（占位行接管后，落库动作不再是整个调用序列的最后一笔）。"""
    hits = [payload for name, payload in invoker.calls if name == action]
    assert hits, f"missing invocation of {action}"
    return hits[-1]


# --------------------------- 注册与审批口径 ---------------------------


def test_new_requirement_tools_registered_with_always_approval() -> None:
    tools = build(tools=build_requirement_tools(deps=make_deps(FakeInvoker(), FakeOneShot("x"))))
    assert REQUIREMENT_COMMIT_IMPACT_TOOL_NAME in tools
    assert REQUIREMENT_DOC_DEDUPE_TOOL_NAME in tools
    assert REQUIREMENT_CODE_DOC_TOOL_NAME in tools
    assert {REQUIREMENT_COMMIT_IMPACT_TOOL_NAME, REQUIREMENT_DOC_DEDUPE_TOOL_NAME, REQUIREMENT_CODE_DOC_TOOL_NAME} <= REQUIREMENT_TOOL_NAMES
    assert {REQUIREMENT_COMMIT_IMPACT_TOOL_NAME, REQUIREMENT_DOC_DEDUPE_TOOL_NAME, REQUIREMENT_CODE_DOC_TOOL_NAME} <= REQUIREMENT_WRITE_TOOL_NAMES
    for name in (REQUIREMENT_COMMIT_IMPACT_TOOL_NAME, REQUIREMENT_DOC_DEDUPE_TOOL_NAME, REQUIREMENT_CODE_DOC_TOOL_NAME):
        assert tools[name].approval == "always"
        assert tools[name].mode == "写"


# --------------------------- 需码对照扩展 ---------------------------


def _compare_fetchers(
    *,
    changeset_result: Any | None = None,
    change_doc_result: Any | None = None,
) -> dict[str, Any]:
    return {
        "list_project_versions": RecordingFetcher(versions_list()),
        "fetch_project_changeset": RecordingFetcher(
            changeset_result
            if changeset_result is not None
            else changeset([commit_item(SHA)], [{"path": "a.py", "status": "modified", "repoId": "repo-1", "repoName": "wharttest"}]),
        ),
        "fetch_project_change_doc": RecordingFetcher(
            change_doc_result if change_doc_result is not None else {"status": "ready", "doc": {"content": "差异说明文本"}},
        ),
    }


def test_code_compare_full_fetches_changeset_and_saves_page_aligned_query() -> None:
    """full：服务端 deps 取「推导基线 → 目标」变更集 + 差异说明；保存键与页面 full 模式对齐。"""
    fetchers = _compare_fetchers()
    invoker = FakeInvoker(
        {
            "ai/prepare-req-code-compare": {
                "documentId": "doc-1",
                "fromVersionId": "dv-1",
                "toVersionId": "dv-2",
                "changesetTruncated": True,
                "docTruncated": False,
                "systemPrompt": "sys",
                "prompt": "user-prompt",
            },
            "compare/align/save": {
                "comparison": {"documentId": "doc-1"},
                "report": {"summary": "总体一致", "coverageRate": 90, "matched": [{"reqCode": "REQ-1"}]},
            },
        }
    )
    deps = make_deps(invoker, FakeOneShot("对照正文"), **fetchers)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(mode="full", documentId="doc-1", targetProjectVersionId="pv-2")
        )
    )
    assert result["ok"] is True
    assert result["mode"] == "full"
    assert result["matchedCount"] == 1
    # 推导基线：跳过已归档的 pv-arch，取 createdAt 最早的 pv-1
    assert fetchers["fetch_project_changeset"].calls == [("t-1", "p-1", "pv-2", "pv-1")]
    assert fetchers["fetch_project_change_doc"].calls == [("t-1", "p-1", "pv-2", "pv-1", "zh")]
    prepare = next(payload for action, payload in invoker.calls if action == "ai/prepare-req-code-compare")
    assert prepare["mode"] == "full"
    assert prepare["baselineProjectVersionName"] == "V1"
    assert prepare["targetProjectVersionId"] == "pv-2"
    assert prepare["targetProjectVersionName"] == "V2"
    assert prepare["codeChangeDoc"] == "差异说明文本"
    assert prepare["codeChangeset"]["commits"][0]["sha"] == SHA
    save = last_call_of(invoker, "compare/align/save")
    assert save["mode"] == "full"
    assert save["fromVersionId"] == ""
    assert save["baseProjectVersionId"] == ""
    assert save["targetProjectVersionId"] == "pv-2"
    assert save["toVersionId"] == "dv-2"
    assert save["baseProjectVersionName"] == "V1"
    assert save["changesetTruncated"] is True
    assert save["rawText"] == "对照正文"


def test_code_compare_code_only_saves_incremental_key_with_explicit_pair() -> None:
    """code_only：worker 走 incremental（无文档对），保存键 = incremental + 显式版本对。"""
    fetchers = _compare_fetchers()
    invoker = FakeInvoker(
        {
            "ai/prepare-req-code-compare": {
                "documentId": "",
                "analysisScope": "code_only",
                "systemPrompt": "sys",
                "prompt": "user-prompt",
            },
            "compare/align/save": {
                "comparison": {"documentId": ""},
                "report": {"summary": "仅代码"},
            },
        }
    )
    deps = make_deps(invoker, FakeOneShot("对照正文"), **fetchers)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(mode="code_only", baseProjectVersionId="pv-1", targetProjectVersionId="pv-2")
        )
    )
    assert result["ok"] is True
    assert result["mode"] == "code_only"
    assert result["baseProjectVersionId"] == "pv-1"
    prepare = next(payload for action, payload in invoker.calls if action == "ai/prepare-req-code-compare")
    assert prepare["mode"] == "incremental"
    assert prepare["documentId"] is None
    assert prepare["baseProjectVersionName"] == "V1"
    save = last_call_of(invoker, "compare/align/save")
    assert save["mode"] == "incremental"
    assert save["documentId"] == ""
    assert save["fromVersionId"] == ""
    assert save["toVersionId"] == ""
    assert save["baseProjectVersionId"] == "pv-1"
    assert save["targetProjectVersionId"] == "pv-2"


def test_code_compare_invalid_inputs_are_readable() -> None:
    deps = make_deps(FakeInvoker(), FakeOneShot("x"), **_compare_fetchers())
    tools = build(tools=build_requirement_tools(deps=deps))
    handler = tools["wharttest__requirement_code_compare"].handler
    # incremental 文档对模式缺 documentId（现状兼容口径）
    result = _run(handler(RequirementCodeCompareInput(mode="incremental")))
    assert result["ok"] is False and result["code"] == "invalid_input"
    # full / code_only 缺目标版本
    result = _run(handler(RequirementCodeCompareInput(mode="full")))
    assert result["ok"] is False and result["code"] == "invalid_input"
    result = _run(handler(RequirementCodeCompareInput(mode="code_only", baseProjectVersionId="pv-1")))
    assert result["ok"] is False and result["code"] == "invalid_input"
    # code_only 不带文档
    result = _run(
        handler(
            RequirementCodeCompareInput(
                mode="code_only", documentId="doc-1", baseProjectVersionId="pv-1", targetProjectVersionId="pv-2"
            )
        )
    )
    assert result["ok"] is False and result["code"] == "invalid_input"
    # code_only 基线与目标相同
    result = _run(
        handler(RequirementCodeCompareInput(mode="code_only", baseProjectVersionId="pv-1", targetProjectVersionId="pv-1"))
    )
    assert result["ok"] is False and result["code"] == "invalid_input"
    # 全程没有模型调用
    assert compare_actions(deps.invoke_plugin_action) == []  # type: ignore[attr-defined]


def test_code_compare_changeset_not_ready_is_readable() -> None:
    fetchers = _compare_fetchers(changeset_result=changeset([], [], status="unavailable", reason="remote_unreachable"))
    invoker = FakeInvoker({})
    deps = make_deps(invoker, FakeOneShot("x"), **fetchers)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(mode="full", targetProjectVersionId="pv-2")
        )
    )
    assert result["ok"] is False
    assert result["code"] == "changeset_not_ready"
    assert "锚点" in result["message"] and "remote_unreachable" in result["message"]
    assert compare_actions(invoker) == []


def test_code_compare_change_doc_failure_degrades_with_warning() -> None:
    fetchers = _compare_fetchers(
        change_doc_result=ServiceError("change_doc_fetch_failed", "差异说明读取失败。", http_status=502),
    )
    invoker = FakeInvoker(
        {
            "ai/prepare-req-code-compare": {
                "documentId": "",
                "systemPrompt": "sys",
                "prompt": "user-prompt",
            },
            "compare/align/save": {"comparison": {}, "report": {"summary": "ok"}},
        }
    )
    deps = make_deps(invoker, FakeOneShot("对照正文"), **fetchers)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(mode="code_only", baseProjectVersionId="pv-1", targetProjectVersionId="pv-2")
        )
    )
    assert result["ok"] is True
    prepare = next(payload for action, payload in invoker.calls if action == "ai/prepare-req-code-compare")
    assert prepare["codeChangeDoc"] == ""
    assert any("差异说明" in warning for warning in result["warnings"])


def test_code_compare_requires_fetch_deps_when_unavailable() -> None:
    """服务端未注入取数依赖：可读错误而不是抛穿。"""
    invoker = FakeInvoker({})
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(mode="full", targetProjectVersionId="pv-2")
        )
    )
    assert result["ok"] is False
    assert result["code"] in {"versions_unavailable", "changeset_unavailable"}
    assert compare_actions(invoker) == []


def test_code_compare_incremental_document_pair_untouched() -> None:
    """incremental 文档对模式不取变更集；prepare 桩不带版本对回显、入参也不带版本对时
    （两侧不齐全即不落对），保存键与旧版一致。版本对落库见 test_requirements_code_compare_version_pair。"""
    invoker = FakeInvoker(
        {
            "ai/prepare-req-code-compare": {
                "documentId": "doc-1",
                "fromVersionId": "dv-1",
                "toVersionId": "dv-2",
                "systemPrompt": "sys",
                "prompt": "user-prompt",
            },
            "compare/align/save": {
                "comparison": {"documentId": "doc-1"},
                "report": {"summary": "ok", "coverageRate": 80},
            },
        }
    )
    deps = make_deps(invoker, FakeOneShot("对照正文"))
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(documentId="doc-1", fromVersionId="dv-1", toVersionId="dv-2")
        )
    )
    assert result["ok"] is True and result["mode"] == "incremental"
    prepare = last_call_of(invoker, "ai/prepare-req-code-compare")
    assert prepare == {
        "documentId": "doc-1",
        "fromVersionId": "dv-1",
        "toVersionId": "dv-2",
        "mode": "incremental",
        "language": "zh",
    }
    save = last_call_of(invoker, "compare/align/save")
    assert save["mode"] == "incremental"
    assert save["rawText"] == "对照正文"
    assert "baseProjectVersionId" not in save


# --------------------------- 版本差异说明（wharttest__requirement_code_doc） ---------------------------


def _code_doc_deps(
    invoker: FakeInvoker,
    *,
    read_result: Any | None = None,
    generate_result: Any | None = None,
) -> tuple[DomainDeps, dict[str, RecordingFetcher]]:
    """差异说明工具的双依赖桩：GET 口径只读 + POST 口径生成（同一条服务层方法）。"""
    fetchers = {
        "fetch_project_change_doc": RecordingFetcher(
            read_result if read_result is not None else {"status": "none", "doc": None}
        ),
        "generate_project_change_doc": RecordingFetcher(
            generate_result
            if generate_result is not None
            else {
                "status": "ready",
                "doc": {
                    "content": "# 差异说明\n本周完成登录模块改造。",
                    "model": "mock-model",
                    "generatedAt": "2026-12-18T10:00:00Z",
                },
            },
        ),
    }
    deps = make_deps(invoker, FakeOneShot("不应被调用"), **fetchers)
    return deps, fetchers


def _run_code_doc(tools: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    payload = {"versionId": "pv-2", "base": "pv-1", "language": "zh"}
    payload.update(overrides)
    return _run(tools[REQUIREMENT_CODE_DOC_TOOL_NAME].handler(RequirementCodeDocInput(**payload)))


def test_code_doc_reuses_cached_doc_without_generation() -> None:
    """已有未过期文档（GET ready 且正文非空）直接复用缓存：不调生成依赖，cached=True。"""
    invoker = FakeInvoker({})
    deps, fetchers = _code_doc_deps(
        invoker,
        read_result={
            "status": "ready",
            "doc": {"content": "缓存正文", "model": "m1", "generatedAt": "2026-12-01T00:00:00Z"},
        },
    )
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run_code_doc(tools)
    assert result["ok"] is True
    assert result["cached"] is True
    assert result["doc"]["text"] == "缓存正文"
    assert result["model"] == "m1"
    assert fetchers["generate_project_change_doc"].calls == [], "缓存可复用就不绕开重新生成"
    assert compare_actions(invoker) == []


def test_code_doc_generates_via_service_path_when_missing() -> None:
    """缺文档（GET none）走 POST 侧同一条服务路径生成：regenerate=False、参数原样透传。"""
    invoker = FakeInvoker({})
    deps, fetchers = _code_doc_deps(invoker)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run_code_doc(tools, language="en")
    assert result["ok"] is True
    assert result["cached"] is False
    assert "差异说明" in result["doc"]["text"]
    assert result["model"] == "mock-model"
    assert fetchers["fetch_project_change_doc"].calls == [("t-1", "p-1", "pv-2", "pv-1", "en")]
    assert fetchers["generate_project_change_doc"].calls == [("t-1", "p-1", "pv-2", "pv-1", "en", False)]
    assert compare_actions(invoker) == []


def test_code_doc_stale_doc_triggers_regeneration() -> None:
    """文档过期（GET stale）重新生成（周段缓存由服务层按内容寻址复用）。"""
    invoker = FakeInvoker({})
    deps, fetchers = _code_doc_deps(invoker, read_result={"status": "stale", "doc": {"content": "旧"}})
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run_code_doc(tools)
    assert result["ok"] is True and result["cached"] is False
    assert fetchers["generate_project_change_doc"].calls == [("t-1", "p-1", "pv-2", "pv-1", "zh", False)]


def test_code_doc_read_failure_falls_through_to_generation() -> None:
    """只读取数失败（取数 / 服务不可用）不阻断生成路径：POST 自取变更集再判。"""
    invoker = FakeInvoker({})
    deps, fetchers = _code_doc_deps(
        invoker,
        read_result=ServiceError("changeset_unavailable", "远端暂不可达。", http_status=502),
    )
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run_code_doc(tools)
    assert result["ok"] is True and result["cached"] is False
    assert fetchers["generate_project_change_doc"].calls == [("t-1", "p-1", "pv-2", "pv-1", "zh", False)]


def test_code_doc_empty_range_surfaces_service_error_code() -> None:
    """版本范围没有变更：服务层 change_doc_empty 按统一错误码原样透出。"""
    invoker = FakeInvoker({})
    deps, _fetchers = _code_doc_deps(
        invoker,
        read_result={"status": "empty", "doc": None},
        generate_result=ServiceError("change_doc_empty", "这一对版本没有可说明的变更", http_status=400),
    )
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run_code_doc(tools)
    assert result["ok"] is False
    assert result["code"] == "change_doc_empty"


def test_code_doc_permission_and_model_errors_pass_through_unified_codes() -> None:
    """权限 / 模型失败按服务层统一错误码返回（页面同口径，不吞码不换码）。"""
    for svc_error in (
        ServiceError("permission_denied", "permission denied: project.view", http_status=403),
        ServiceError("change_doc_model_unavailable", "未配置可用的大模型", http_status=400),
    ):
        invoker = FakeInvoker({})
        deps, _fetchers = _code_doc_deps(invoker, generate_result=svc_error)
        tools = build(tools=build_requirement_tools(deps=deps))
        result = _run_code_doc(tools)
        assert result["ok"] is False
        assert result["code"] == svc_error.code


def test_code_doc_invalid_inputs_rejected_before_any_call() -> None:
    """参数校验（缺 base / 起始与目标相同）先于任何取数，不触发依赖调用。"""
    invoker = FakeInvoker({})
    deps, fetchers = _code_doc_deps(invoker)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run_code_doc(tools, base="  ")
    assert result["ok"] is False and result["code"] == "invalid_input"
    result = _run_code_doc(tools, base="pv-2")
    assert result["ok"] is False and result["code"] == "invalid_input"
    assert fetchers["fetch_project_change_doc"].calls == []
    assert fetchers["generate_project_change_doc"].calls == []


def test_code_doc_requires_generate_dep_when_unavailable() -> None:
    """服务端未注入生成依赖：可读错误而不是抛穿。"""
    invoker = FakeInvoker({})
    deps = make_deps(
        invoker,
        FakeOneShot("x"),
        fetch_project_change_doc=RecordingFetcher({"status": "none", "doc": None}),
    )
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run_code_doc(tools)
    assert result["ok"] is False
    assert result["code"] == "change_doc_unavailable"
    assert compare_actions(invoker) == []


# --------------------------- 逐提交影响分析 ---------------------------


def _ci_fetchers(
    *,
    versions: Any | None = None,
    changeset_result: Any | None = None,
    commit_changes: Any | None = None,
) -> dict[str, Any]:
    return {
        "list_project_versions": RecordingFetcher(versions if versions is not None else versions_list()),
        "fetch_project_changeset": RecordingFetcher(
            changeset_result
            if changeset_result is not None
            else changeset(
                [commit_item(SHA)],
                [{"path": "apps/web/src/login.ts", "status": "modified", "repoId": "repo-1", "repoName": "wharttest"}],
            ),
        ),
        "fetch_commit_changes": RecordingFetcher(
            commit_changes if commit_changes is not None else {"ok": True, "files": commit_files(), "truncated": False, "filesTotal": 2},
        ),
    }


def _ci_results() -> dict[str, Any]:
    return {
        "ai/prepare-commit-impact": {
            "ok": True,
            "cached": False,
            "docSetFingerprint": "fp-1",
            "evidenceKey": "ek-1",
            "fileBasis": "commit",
            "evidence": "changeset",
            "systemPrompt": "sys",
            "prompt": "user-prompt",
        },
        "code/commit-impact/save": {
            "ok": True,
            "analysis": {"content": "影响分析正文", "shortSha": SHA[:7]},
        },
    }


def _ci_input(**overrides: Any) -> RequirementCommitImpactInput:
    payload: dict[str, Any] = {
        "targetProjectVersionId": "pv-2",
        "baseProjectVersionId": "pv-1",
        "repoId": "repo-1",
        "sha": SHA,
    }
    payload.update(overrides)
    return RequirementCommitImpactInput(**payload)


def test_commit_impact_single_commit_end_to_end() -> None:
    """单提交：deps 取文件改动（changeset 证据）→ prepare → 一次性模型 → save，逐字段白名单投影。"""
    fetchers = _ci_fetchers()
    invoker = FakeInvoker(_ci_results())
    one_shot = FakeOneShot("单提交结论")
    deps = make_deps(invoker, one_shot, **fetchers)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools[REQUIREMENT_COMMIT_IMPACT_TOOL_NAME].handler(_ci_input())
    )
    assert result["ok"] is True
    assert result["savedCount"] == 1 and result["failedCount"] == 0
    assert result["commits"][0]["status"] == "saved"
    assert result["commits"][0]["sha"] == SHA[:7]
    assert fetchers["fetch_commit_changes"].calls == [("t-1", "p-1", "repo-1", SHA)]
    prep = next(payload for action, payload in invoker.calls if action == "ai/prepare-commit-impact")
    assert prep["fileBasis"] == "commit" and prep["evidence"] == "changeset"
    assert prep["files"] == commit_files()
    assert prep["filesTotal"] == 2
    assert prep["commitSha"] == SHA
    assert prep["repoName"] == "wharttest"
    assert prep["commitSummary"] == "feat: 登录"
    assert prep["commitTime"] == 1700000000
    assert prep["parentCount"] == 0
    assert prep["commitCountInRepo"] == 1
    assert prep["baseProjectVersionName"] == "V1"
    # 白名单投影：作者信息与父提交 SHA 不下发
    assert "authorName" not in prep and "authorEmail" not in prep and "parents" not in prep
    save = last_call_of(invoker, "code/commit-impact/save")
    assert save["docSetFingerprint"] == "fp-1"
    assert save["evidenceKey"] == "ek-1"
    assert save["rawText"] == "单提交结论"
    assert save["model"] == "mock-model"
    assert "steps" not in save


def test_commit_impact_cached_analysis_short_circuits_model_and_save() -> None:
    fetchers = _ci_fetchers()
    invoker = FakeInvoker(
        {
            "ai/prepare-commit-impact": {"ok": True, "cached": True, "analysis": {"content": "缓存结论"}},
        }
    )
    one_shot = FakeOneShot("不应被调用")
    deps = make_deps(invoker, one_shot, **fetchers)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(tools[REQUIREMENT_COMMIT_IMPACT_TOOL_NAME].handler(_ci_input()))
    assert result["ok"] is True
    assert result["commits"][0]["status"] == "cached"
    assert result["commits"][0]["analysis"]["text"] == "缓存结论"
    assert one_shot.prompts == []
    assert compare_actions(invoker) == ["ai/prepare-commit-impact"]


def _batched_results() -> dict[str, Any]:
    units = [{"path": "a.py", "part": 1, "parts": 1, "fromLine": 0, "toLine": 3}]

    def prepare(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        step = payload.get("step")
        if step is None:
            return {
                "ok": True,
                "cached": False,
                "docSetFingerprint": "fp-1",
                "evidenceKey": "ek-1",
                "plan": {
                    "single": False,
                    "batchCount": 2,
                    "segmentFileCount": 1,
                    "steps": [
                        {"round": 0, "group": 0, "kind": "batch", "units": units},
                        {"round": 0, "group": 1, "kind": "batch", "units": units},
                    ],
                },
            }
        if isinstance(step, int):
            return {"ok": True, "cached": False, "step": {"round": 0, "group": step, "kind": "batch"}, "systemPrompt": f"batch-{step}", "prompt": f"batch-prompt-{step}"}
        if step.get("round") == 1:
            group = step["group"]
            return {
                "ok": True,
                "cached": False,
                "step": {"round": 1, "group": group, "kind": "reduce", "groups": 2, "sources": [f"n{group}"]},
                "systemPrompt": f"reduce-{group}",
                "prompt": f"reduce-prompt-{group}",
            }
        assert step.get("round") == 2 and step.get("group") == 0
        return {
            "ok": True,
            "cached": False,
            "step": {"round": 2, "group": 0, "kind": "merge", "groups": 1, "sources": ["m0"]},
            "systemPrompt": "merge",
            "prompt": "merge-prompt",
        }

    return {"ai/prepare-commit-impact": prepare, "code/commit-impact/save": _ci_results()["code/commit-impact/save"]}


def test_commit_impact_batched_plan_walks_steps_and_merge_rounds() -> None:
    """大提交：逐批 + 逐轮汇总计划全部走完，save 带全部中间结论。"""
    fetchers = _ci_fetchers()
    invoker = FakeInvoker(_batched_results())
    one_shot = FakeOneShot(["批0要点", "批1要点", "汇总0", "汇总1", "最终结论"])
    deps = make_deps(invoker, one_shot, **fetchers)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(tools[REQUIREMENT_COMMIT_IMPACT_TOOL_NAME].handler(_ci_input()))
    assert result["ok"] is True and result["savedCount"] == 1
    prepare_calls = [payload for action, payload in invoker.calls if action == "ai/prepare-commit-impact"]
    assert [c.get("step") for c in prepare_calls] == [
        None,
        0,
        1,
        {"round": 1, "group": 0},
        {"round": 1, "group": 1},
        {"round": 2, "group": 0},
    ]
    # 逐批调用带 batchCount 与 units；汇总轮带上一轮 notes
    assert prepare_calls[1]["batchCount"] == 2
    assert prepare_calls[3]["notes"][0]["text"] == "批0要点"
    assert prepare_calls[5]["notes"][0]["text"] == "汇总0"
    assert [p[0] for p in one_shot.prompts] == [
        "batch-0",
        "batch-1",
        "reduce-0",
        "reduce-1",
        "merge",
    ]
    save = last_call_of(invoker, "code/commit-impact/save")
    assert save["rawText"] == "最终结论"
    steps = save["steps"]
    assert [s["kind"] for s in steps] == ["batch", "batch", "reduce", "reduce"]
    assert steps[2]["sources"] == ["n0"]


def test_commit_impact_save_failure_isolated_per_commit() -> None:
    """逐提交失败不中断整批：第一个提交 save 失败，第二个照常落库。"""
    fetchers = _ci_fetchers(
        changeset_result=changeset(
            [commit_item(SHA), commit_item(SHA2)],
            [{"path": "a.py", "status": "modified", "repoId": "repo-1", "repoName": "wharttest"}],
        ),
    )

    save_calls = {"n": 0}

    def save(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        save_calls["n"] += 1
        if save_calls["n"] == 1:
            return {"ok": False, "code": "ai_output_invalid", "message": "模型输出无效"}
        return {"ok": True, "analysis": {"content": "第二个提交的分析"}}

    invoker = FakeInvoker({**_ci_results(), "code/commit-impact/save": save})
    one_shot = FakeOneShot(["第一次结论", "第二次结论"])
    deps = make_deps(invoker, one_shot, **fetchers)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools[REQUIREMENT_COMMIT_IMPACT_TOOL_NAME].handler(
            _ci_input(sha=None)
        )
    )
    assert result["ok"] is True
    assert result["analyzedCount"] == 2
    assert result["failedCount"] == 1 and result["savedCount"] == 1
    assert result["commits"][0]["status"] == "failed"
    assert result["commits"][0]["code"] == "ai_output_invalid"
    assert result["commits"][1]["status"] == "saved"
    assert save_calls["n"] == 2


def test_commit_impact_fetch_failure_falls_back_and_continues() -> None:
    """单提交取数失败：按退回口径（fallbackCode）继续分析，不失败整批。"""
    fetchers = _ci_fetchers(
        commit_changes=ServiceError("remote_unreachable", "远端暂不可达。", http_status=502),
    )
    invoker = FakeInvoker(_ci_results())
    deps = make_deps(invoker, FakeOneShot("退回口径结论"), **fetchers)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(tools[REQUIREMENT_COMMIT_IMPACT_TOOL_NAME].handler(_ci_input()))
    assert result["ok"] is True and result["savedCount"] == 1
    prep = next(payload for action, payload in invoker.calls if action == "ai/prepare-commit-impact")
    assert prep["fallbackCode"] == "failed"
    assert "远端暂不可达" in prep["fallbackReason"]
    # 退回口径不声明 fileBasis / evidence：由 worker 按提交数判定归属（页面同款）
    assert "fileBasis" not in prep and "evidence" not in prep
    # 变更集归属证据：范围内只有这一条提交且变更集未截断 → 文件归属给本次提交
    assert prep["files"] == [{"path": "apps/web/src/login.ts", "status": "modified"}]


def test_commit_impact_derives_baseline_and_caps_commit_count() -> None:
    """省略 base 取推导基线；单次至多 10 个提交，超出截断并在 warnings 说明续跑方式。"""
    commits = [commit_item(f"{i:040x}") for i in range(12)]
    fetchers = _ci_fetchers(changeset_result=changeset(commits, []))

    def prepare(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "cached": False,
            "docSetFingerprint": "fp",
            "evidenceKey": "ek",
            "systemPrompt": "sys",
            "prompt": "user-prompt",
        }

    invoker = FakeInvoker(
        {
            "ai/prepare-commit-impact": prepare,
            "code/commit-impact/save": {"ok": True, "analysis": {"content": "结论"}},
        }
    )
    one_shot = FakeOneShot("结论")
    deps = make_deps(invoker, one_shot, **fetchers)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools[REQUIREMENT_COMMIT_IMPACT_TOOL_NAME].handler(
            _ci_input(sha=None)
        )
    )
    assert result["ok"] is True
    assert result["baseProjectVersionId"] == "pv-1"
    assert result["totalCommitsInRange"] == 12
    assert result["analyzedCount"] == 10
    assert result["savedCount"] == 10
    assert "剩余 2 个未分析" in result["warnings"][0]
    assert fetchers["fetch_project_changeset"].calls == [("t-1", "p-1", "pv-2", "pv-1")]


def test_commit_impact_sha_not_found_is_readable() -> None:
    fetchers = _ci_fetchers()
    invoker = FakeInvoker({})
    deps = make_deps(invoker, FakeOneShot("x"), **fetchers)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools[REQUIREMENT_COMMIT_IMPACT_TOOL_NAME].handler(
            _ci_input(sha="ffffffffffffffffffffffffffffffffffffffff")
        )
    )
    assert result["ok"] is False and result["code"] == "commit_not_found"
    assert compare_actions(invoker) == []


def test_commit_impact_requires_fetch_commit_changes_dep() -> None:
    """未注入单提交取数依赖属于装配缺口：快速失败给可读错误，不发起降级分析。"""
    invoker = FakeInvoker({})
    deps = make_deps(invoker, FakeOneShot("x"), list_project_versions=RecordingFetcher(versions_list()), fetch_project_changeset=RecordingFetcher(changeset([commit_item(SHA)], [])))
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(tools[REQUIREMENT_COMMIT_IMPACT_TOOL_NAME].handler(_ci_input()))
    assert result["ok"] is False
    assert result["code"] == "commit_changes_unavailable"
    assert compare_actions(invoker) == []


# --------------------------- 评审问题查重合并 ---------------------------


def _dedupe_results() -> dict[str, Any]:
    return {
        "documents/review/get": {
            "document": {"id": "doc-1", "name": "PRD"},
            "review": {"id": "review-1"},
            "issues": [
                {"code": "ISSUE-DOC-0001", "title": "口径矛盾", "severity": "medium", "state": "open"},
                {"code": "ISSUE-DOC-0002", "title": "口径矛盾（补充）", "severity": "high", "state": "open"},
                {"code": "ISSUE-DOC-0003", "title": "重复的口径问题", "severity": "low", "state": "open"},
                {"code": "ISSUE-DOC-0004", "title": "重复的口径问题（另一处）", "severity": "low", "state": "open"},
            ],
            "history": [],
        },
        "ai/prepare-doc-dedupe": {
            "documentId": "doc-1",
            "documentName": "PRD",
            "systemPrompt": "dedupe-sys",
            "prompt": "dedupe-user",
        },
        "ai/parse-doc-dedupe": {
            "ok": True,
            "documentId": "doc-1",
            "review": {"id": "review-1"},
            "issues": [],
            "issuesView": [
                {"code": "ISSUE-DOC-0001", "title": "口径矛盾", "severity": "high"},
                {"code": "ISSUE-DOC-0003", "title": "重复的口径问题", "severity": "low"},
            ],
            "mergedCount": 1,
        },
    }


def test_doc_dedupe_applies_only_high_confidence_groups() -> None:
    """保守阈值：只有显式 confidence=high 的分组进自动应用；低置信分组只报告。"""
    invoker = FakeInvoker(_dedupe_results())
    one_shot = FakeOneShot(
        json.dumps(
            {
                "groups": [
                    {"main": "ISSUE-DOC-0001", "sources": ["ISSUE-DOC-0002"], "reason": "同一根因", "confidence": "high"},
                    {"main": "ISSUE-DOC-0003", "sources": ["ISSUE-DOC-0004"], "reason": "拿不准", "confidence": "medium"},
                ]
            },
            ensure_ascii=False,
        ),
    )
    deps = make_deps(invoker, one_shot)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools[REQUIREMENT_DOC_DEDUPE_TOOL_NAME].handler(
            RequirementDocDedupeInput(documentId="doc-1")
        )
    )
    assert result["ok"] is True
    assert result["mergedCount"] == 1
    assert result["appliedGroups"] == [{"main": "ISSUE-DOC-0001", "sources": ["ISSUE-DOC-0002"], "reason": "同一根因"}]
    assert len(result["skippedGroups"]) == 1
    assert "置信度不足" in result["skippedGroups"][0]["why"]
    parse = next(payload for action, payload in invoker.calls if action == "ai/parse-doc-dedupe")
    sent = json.loads(parse["rawText"])
    assert sent["groups"] == [{"main": "ISSUE-DOC-0001", "sources": ["ISSUE-DOC-0002"], "reason": "同一根因"}]
    # 置信度标注附件进了一次性模型提示词
    assert "置信度标注" in one_shot.prompts[0][0]


def test_doc_dedupe_without_confidence_annotations_applies_all_valid_groups() -> None:
    """模型完全没标注置信度（忽略附件）：按页面同款全量应用，去重不失效。"""
    invoker = FakeInvoker(_dedupe_results())
    one_shot = FakeOneShot(
        json.dumps(
            {"groups": [{"main": "ISSUE-DOC-0001", "sources": ["ISSUE-DOC-0002"], "reason": "同一根因"}]},
            ensure_ascii=False,
        ),
    )
    deps = make_deps(invoker, one_shot)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools[REQUIREMENT_DOC_DEDUPE_TOOL_NAME].handler(
            RequirementDocDedupeInput(documentId="doc-1")
        )
    )
    assert result["ok"] is True and result["mergedCount"] == 1
    assert result["skippedGroups"] == []


def test_doc_dedupe_skips_unknown_codes_and_merge_rings() -> None:
    """编号存疑的分组不进 parse（避免整次解析失败），只报告。"""
    invoker = FakeInvoker(_dedupe_results())
    one_shot = FakeOneShot(
        json.dumps(
            {
                "groups": [
                    {"main": "ISSUE-DOC-0001", "sources": ["ISSUE-DOC-9999"], "reason": "编号不存在", "confidence": "high"},
                    {"main": "ISSUE-DOC-0002", "sources": ["ISSUE-DOC-0002"], "reason": "自己合并自己", "confidence": "high"},
                ]
            },
            ensure_ascii=False,
        ),
    )
    deps = make_deps(invoker, one_shot)
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools[REQUIREMENT_DOC_DEDUPE_TOOL_NAME].handler(
            RequirementDocDedupeInput(documentId="doc-1")
        )
    )
    assert result["ok"] is True and result["mergedCount"] == 0
    assert len(result["skippedGroups"]) == 2
    assert compare_actions(invoker) == ["documents/review/get", "ai/prepare-doc-dedupe"]
    assert "未改动任何已落库数据" in result["message"]


def test_doc_dedupe_needs_two_issues() -> None:
    results = _dedupe_results()
    results["documents/review/get"]["issues"] = [results["documents/review/get"]["issues"][0]]
    invoker = FakeInvoker(results)
    deps = make_deps(invoker, FakeOneShot("不应被调用"))
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools[REQUIREMENT_DOC_DEDUPE_TOOL_NAME].handler(
            RequirementDocDedupeInput(documentId="doc-1")
        )
    )
    assert result["ok"] is True
    assert "无需去重" in result["message"]
    assert compare_actions(invoker) == ["documents/review/get"]


# --------------------------- 文档评审（t-1212：单维度合并落库） ---------------------------


def _review_prepare_results(dimensions: list[dict[str, Any]]) -> dict[str, Any]:
    """评审工具链路前半段（占位查询 + 提示词准备）的桩返回。"""
    return {
        "ai/page-runs": {"ok": True, "runs": [], "serverNow": "2026-01-01T00:00:00Z"},
        "ai/prepare-doc-review": {
            "ok": True,
            "documentId": "doc-1",
            "documentName": "登录 PRD",
            "dimensions": dimensions,
            "systemPrompt": "sys",
            "prompt": "usr",
        },
    }


def _single_dim_output(dim_name: str, title: str) -> str:
    """单维度评审模型输出（与 build_single_dim_review_prompt 的输出约定一致）。"""
    return json.dumps(
        {
            "item": dim_name,
            "result": "warn",
            "score": 80,
            "note": "存在待补齐项",
            "issues": [
                {
                    "title": title,
                    "location": "全文",
                    "severity": "medium",
                    "description": "描述",
                    "suggestion": "建议",
                }
            ],
        },
        ensure_ascii=False,
    )


def _review_apply_result(review_id: str, score: int, issues: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "ok": True,
        "review": {"id": review_id, "score": score, "aiConclusion": "pass_with_issues"},
        "issues": issues,
    }


def _apply_payloads(invoker: FakeInvoker) -> list[dict[str, Any]]:
    return [payload for action, payload in invoker.calls if action == "documents/review/apply-ai"]


def test_review_generate_single_dimension_applies_as_dimension_merge() -> None:
    """单维度评审走合并路径：apply 带 mergeExisting + dimensionResults（t-1212 回归）。

    缺陷形态：对话侧逐维度连跑 N 个维度时，apply 只带 rawText 走整份替换（INSERT 新评审行），
    把之前维度合并好的评审整个顶掉——最终报告只剩最后一个维度。
    """
    dims = [{"id": "dim-1", "name": "需求清晰度与完整性"}, {"id": "dim-8", "name": "重复与冲突"}]
    invoker = FakeInvoker(_review_prepare_results(dims))
    invoker.set(
        "documents/review/apply-ai", _review_apply_result("drev-2", 80, [{"title": "验收标准冲突"}])
    )
    model_text = _single_dim_output("重复与冲突", "验收标准冲突")
    deps = make_deps(invoker, FakeOneShot(model_text))
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools[REQUIREMENT_REVIEW_GENERATE_TOOL_NAME].handler(
            RequirementReviewGenerateInput(documentId="doc-1", dimensionId="dim-8")
        )
    )
    assert result["ok"] is True
    assert result["reviewId"] == "drev-2"
    payloads = _apply_payloads(invoker)
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["documentId"] == "doc-1"
    assert payload["language"] == "zh"
    assert payload["model"] == "mock-model"
    assert payload["mergeExisting"] is True
    assert payload["dimensionResults"] == [
        {"dimensionId": "dim-8", "dimensionName": "重复与冲突", "rawText": model_text}
    ]
    # 单维度不再走整份替换通道（rawText 只出现在 dimensionResults 内）
    assert "rawText" not in payload


def test_review_generate_single_dimension_without_prepared_name_falls_back_to_dim_id() -> None:
    """prepared.dimensions 缺名称时 dimensionName 回落为维度 id，合并键不落空。"""
    dims = [{"id": "dim-8"}]
    invoker = FakeInvoker(_review_prepare_results(dims))
    invoker.set("documents/review/apply-ai", _review_apply_result("drev-1", 80, []))
    deps = make_deps(invoker, FakeOneShot(_single_dim_output("重复与冲突", "口径冲突")))
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools[REQUIREMENT_REVIEW_GENERATE_TOOL_NAME].handler(
            RequirementReviewGenerateInput(documentId="doc-1", dimensionId="dim-8")
        )
    )
    assert result["ok"] is True
    payload = _apply_payloads(invoker)[0]
    assert payload["dimensionResults"][0]["dimensionName"] == "dim-8"


def test_review_generate_full_run_keeps_whole_replace_semantics() -> None:
    """全维度评审（无 dimensionId）保持整份替换语义：apply 只带 rawText，不带 merge 键。"""
    dims = [
        {"id": "dim-1", "name": "需求清晰度与完整性"},
        {"id": "dim-2", "name": "一致性"},
    ]
    invoker = FakeInvoker(_review_prepare_results(dims))
    invoker.set("documents/review/apply-ai", _review_apply_result("drev-full", 76, []))
    model_text = json.dumps(
        {
            "conclusion": "pass_with_issues",
            "summary": "整体可用",
            "checklist": [{"item": "需求清晰度与完整性", "result": "pass", "score": 90}],
            "issues": [],
        },
        ensure_ascii=False,
    )
    deps = make_deps(invoker, FakeOneShot(model_text))
    tools = build(tools=build_requirement_tools(deps=deps))
    result = _run(
        tools[REQUIREMENT_REVIEW_GENERATE_TOOL_NAME].handler(
            RequirementReviewGenerateInput(documentId="doc-1")
        )
    )
    assert result["ok"] is True
    assert result["reviewId"] == "drev-full"
    payloads = _apply_payloads(invoker)
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["rawText"] == model_text
    assert "mergeExisting" not in payload
    assert "dimensionResults" not in payload


# --------------------------- 纯函数 ---------------------------


def test_pick_full_baseline_variants() -> None:
    versions = versions_list()
    # 排除目标与已归档，取 createdAt 最早
    assert _pick_full_baseline(versions, "pv-2") == "pv-1"
    # 目标本身已是最早版本 → 空串（绝不拿更新的版本当基线）
    assert _pick_full_baseline(versions, "pv-1") == ""
    # 目标本身是唯一候选 → 空串
    assert _pick_full_baseline([{"id": "pv-1", "status": "active", "createdAt": "2026-01-01T00:00:00Z"}], "pv-1") == ""
    # 全部归档 → 空串
    assert (
        _pick_full_baseline(
            [{"id": "pv-1", "status": "archived", "createdAt": "2026-01-01T00:00:00Z"}], "pv-2"
        )
        == ""
    )
    # createdAt 不可解析时按列表顺序取第一项（页面时间缺失时同口径）
    assert (
        _pick_full_baseline(
            [{"id": "pv-a", "status": "active"}, {"id": "pv-b", "status": "active"}], "pv-target"
        )
        == "pv-a"
    )


def test_filter_dedupe_groups_variants() -> None:
    known = ["A", "B", "C"]
    raw = json.dumps(
        {
            "groups": [
                {"main": "A", "sources": ["B", "B"], "reason": "去重来源", "confidence": "high"},
                {"main": "X", "sources": ["B"], "reason": "未知主条目", "confidence": "high"},
                {"main": "A", "sources": ["C"], "reason": "主条目已被消费", "confidence": "high"},
                "not-a-dict",
            ]
        },
        ensure_ascii=False,
    )
    safe, skipped = _filter_dedupe_groups(raw, known)
    assert safe == [{"main": "A", "sources": ["B"], "reason": "去重来源"}]
    assert len(skipped) == 2
    # 非列表 / 非 JSON 输出：全部跳过（不抛）
    safe2, skipped2 = _filter_dedupe_groups("模型胡言乱语", known)
    assert safe2 == [] and skipped2 == []
    # sources 上限与插件 parse 层同口径
    big = json.dumps({"groups": [{"main": "A", "sources": ["B", "C"], "reason": "r", "confidence": "high"}]}, ensure_ascii=False)
    safe3, _ = _filter_dedupe_groups(big, known)
    assert safe3[0]["sources"] == ["B", "C"]


def test_dedupe_ignores_confidence_for_legacy_full_apply() -> None:
    """部分分组标注、部分未标注：未标注的按保守口径不自动合并（saw_confidence 生效）。"""
    known = ["A", "B", "C", "D"]
    raw = json.dumps(
        {
            "groups": [
                {"main": "A", "sources": ["B"], "reason": "标注了", "confidence": "high"},
                {"main": "C", "sources": ["D"], "reason": "没标注"},
            ]
        },
        ensure_ascii=False,
    )
    safe, skipped = _filter_dedupe_groups(raw, known)
    assert [g["main"] for g in safe] == ["A"]
    assert skipped[0]["main"] == "C" and "置信度不足" in skipped[0]["why"]


def test_commit_impact_and_dedupe_inputs_require_fields() -> None:
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        RequirementCommitImpactInput()
    with pytest.raises(pydantic.ValidationError):
        RequirementDocDedupeInput()
    with pytest.raises(pydantic.ValidationError):
        RequirementCodeCompareInput(mode="bogus")


def test_requirement_document_import_and_upload_version_tools() -> None:
    import base64 as _b64

    invoker = FakeInvoker(
        {
            "documents/import": {
                "ok": True,
                "document": {
                    "id": "doc-1",
                    "name": "需求A",
                    "docType": "PRD",
                    "projectVersionId": "pv-1",
                    "currentVersion": "V1",
                    "activeVersion": {"id": "dv-1", "versionLabel": "V1"},
                },
                "versionId": "dv-1",
                "createdModules": 2,
                "createdRequirements": 5,
                "warnings": ["已自动跳过空白章节"],
            },
            "documents/upload-version": {
                "ok": True,
                "document": {"id": "doc-1", "name": "需求A"},
                "versionId": "dv-2",
                "versionLabel": "V2",
                "changeKind": "minor",
                "changeRatio": 0.25,
                "addedModules": 1,
                "addedRequirements": 2,
                "deletedModules": 0,
                "refreshedModules": 1,
                "revivedModules": 0,
            },
        }
    )
    tools = build(build_requirement_tools(deps=make_deps(invoker, FakeOneShot("x"))))
    import_tool = tools[REQUIREMENT_DOCUMENT_IMPORT_TOOL_NAME]
    upload_tool = tools[REQUIREMENT_DOCUMENT_UPLOAD_VERSION_TOOL_NAME]
    assert import_tool.approval == "always" and import_tool.mode == "写"
    assert upload_tool.approval == "always" and upload_tool.mode == "写"
    assert REQUIREMENT_DOCUMENT_IMPORT_TOOL_NAME in REQUIREMENT_TOOL_NAMES
    assert REQUIREMENT_DOCUMENT_UPLOAD_VERSION_TOOL_NAME in REQUIREMENT_WRITE_TOOL_NAMES

    body = "# 用户注册\n输入手机号与验证码完成注册。"
    imported = _run(
        import_tool.handler(
            import_tool.input_model(
                content=body,
                filename="prd.md",
                name="需求A",
                projectVersionId="pv-1",
                docType="PRD",
                versionLabel="V1",
            )
        )
    )
    assert imported["ok"] is True
    assert imported["document"]["id"] == "doc-1"
    assert imported["document"]["activeVersionId"] == "dv-1"
    assert imported["versionId"] == "dv-1"
    assert imported["createdModules"] == 2 and imported["createdRequirements"] == 5
    assert imported["warnings"] == ["已自动跳过空白章节"]
    action, payload = invoker.calls[-1]
    assert action == "documents/import"
    assert payload["filename"] == "prd.md"
    assert _b64.b64decode(payload["fileBase64"]).decode("utf-8") == body
    assert payload["name"] == "需求A" and payload["projectVersionId"] == "pv-1"
    assert payload["autoSplitModules"] is True and payload["autoSplitRequirements"] is True

    # fileBase64 路径：二进制文件按原样透传，必须带 filename
    pdf_bytes = b"%PDF-1.7 fake"
    file_res = _run(
        import_tool.handler(
            import_tool.input_model(
                filename="spec.pdf",
                fileBase64=_b64.b64encode(pdf_bytes).decode("ascii"),
                autoSplitModules=False,
                autoSplitRequirements=False,
            )
        )
    )
    assert file_res["ok"] is True
    action, payload = invoker.calls[-1]
    assert action == "documents/import"
    assert payload["fileBase64"] == _b64.b64encode(pdf_bytes).decode("ascii")
    assert payload["autoSplitModules"] is False and payload["autoSplitRequirements"] is False

    uploaded = _run(
        upload_tool.handler(
            upload_tool.input_model(
                documentId="doc-1",
                content="# 用户注册 V2\n新增短信登录。",
                filename="prd-v2.md",
                versionLabel="V2",
                changeNote="补充短信登录",
                autoSplitNewModules=True,
            )
        )
    )
    assert uploaded["ok"] is True
    assert uploaded["versionId"] == "dv-2" and uploaded["versionLabel"] == "V2"
    assert uploaded["changeKind"] == "minor" and uploaded["changeRatio"] == 0.25
    assert uploaded["addedModules"] == 1 and uploaded["addedRequirements"] == 2
    assert uploaded["refreshedModules"] == 1
    action, payload = invoker.calls[-1]
    assert action == "documents/upload-version"
    assert payload["documentId"] == "doc-1"
    assert payload["autoSplitNewModules"] is True
    assert payload["changeNote"] == "补充短信登录"

    # 内容二选一与缺失校验：在入参层拒绝，且不触发插件动作
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        RequirementDocumentImportInput()
    with pytest.raises(pydantic.ValidationError):
        RequirementDocumentImportInput(content="正文", fileBase64="eA==")
    with pytest.raises(pydantic.ValidationError):
        RequirementDocumentUploadVersionInput(content="正文")
    # fileBase64 缺 filename：可读错误且不调用插件
    calls_before = len(invoker.calls)
    missing_name = _run(
        import_tool.handler(
            import_tool.input_model(fileBase64=_b64.b64encode(pdf_bytes).decode("ascii"))
        )
    )
    assert missing_name["ok"] is False and missing_name["code"] == "invalid_filename"
    assert len(invoker.calls) == calls_before

    # 插件侧拒绝（权限 / 解析 / 体积）：原码透出可读错误
    invoker.set(
        "documents/import",
        ServiceError("plugin_denied_by_project", "当前用户没有在该项目使用该插件的权限。", http_status=403),
    )
    denied = _run(
        import_tool.handler(import_tool.input_model(content="# 标题", filename="x.md"))
    )
    assert denied["ok"] is False and denied["code"] == "plugin_denied_by_project"
    assert "没有在该项目使用该插件" in denied["message"]
