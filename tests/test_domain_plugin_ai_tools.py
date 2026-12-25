"""领域插件内置工具（UI 自动化 / 需求管理）的单元与装配回归。

覆盖：
1. 20 个工具注册进平台 MCP 注册表（``platform_tools()`` / ``get_platform_tool`` 可见可调）、
   进入工具审批清单（「UI 自动化」「需求管理」新分类组，写工具 approval=always），
   默认策略「写操作需审批」下写工具判定为 ASK；主会话 toolkit 装配包含这批工具；
2. UI 用例生成成功路径：prepare → 一次性模型 → parse → apply 的调用顺序与结果摘要；
3. 插件未启用 / parse 失败 / 模型输出无有效 cases 的可读错误；
4. UI 用例编辑（prepare-edit → 一次性模型 → parse-edit → apply-edit 的顺序、用例不存在 /
   解析失败 / 插件停用的可读错误）、whart-ui 执行目标生成（t-970：prepare-goal → 一次性模型
   → apply-goal 的顺序与摘要、单用例引用校验）与 whart-ui 发起执行前对缺目标 / 过期用例的
   自动预生成（条数上限、playwright 引擎不生成）、
   执行报告查看（latest / 编号解析、字段截断、includeSteps 失败步骤明细）、
   发起 / 取消执行（编号或 ID 解析、在线节点三态决策、取消结果）、
   套件同名 upsert 两分支（stopOnFail 继承 / 重名歧义）、
   用例评审两 decision 与用例复制新旧命名；
4. 需求生成按模块分批（每批独立模型调用，单批失败报第几批）与落库挑选口径；
5. 需求查看（详情命中 / 列表 / 未找到可读错误）、编辑（字段透传与校验错误透出）、
   删除工具的审批规格（WHTEST-2503；行为与 /mcp 端到端见 test_requirements_delete_tool_whtest2503.py）；
6. 评审报告查看（暂无报告可读返回 / 有报告结构化摘要）、评审生成落库；
7. 需码对照与文档差异分析的「模型 → 确定性保存」链路。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from agentscope.permission import PermissionBehavior
from pydantic import ValidationError
from wharttest_ai import (
    REQUIREMENT_CODE_COMPARE_TOOL_NAME,
    REQUIREMENT_CODE_DOC_TOOL_NAME,
    REQUIREMENT_COMMIT_IMPACT_TOOL_NAME,
    REQUIREMENT_DELETE_TOOL_NAME,
    REQUIREMENT_DIFF_ANALYSIS_TOOL_NAME,
    REQUIREMENT_DOC_DEDUPE_TOOL_NAME,
    REQUIREMENT_EDIT_TOOL_NAME,
    REQUIREMENT_GENERATE_TOOL_NAME,
    REQUIREMENT_REVIEW_GENERATE_TOOL_NAME,
    REQUIREMENT_REVIEW_VIEW_TOOL_NAME,
    REQUIREMENT_TOOL_NAMES,
    REQUIREMENT_VIEW_TOOL_NAME,
    REQUIREMENT_WRITE_TOOL_NAMES,
    UI_AUTOMATION_TOOL_NAMES,
    UI_AUTOMATION_WRITE_TOOL_NAMES,
    UI_CASE_EDIT_TOOL_NAME,
    UI_CASE_GENERATE_TOOL_NAME,
    UI_LOCATOR_FIX_TOOL_NAME,
    UI_RUN_REPORT_TOOL_NAME,
    DomainDeps,
    build_agent_toolkit,
    build_requirement_tools,
    build_ui_automation_tools,
    get_platform_tool,
    list_builtin_tool_metadata,
    platform_tool_bus,
)
from wharttest_ai.domain_plugin_common import DEFAULT_ONE_SHOT_OUTPUT_CHARS, run_one_shot
from wharttest_ai.domain_plugin_registration import unregister_domain_plugin_tools
from wharttest_ai.requirement_tools import (
    RequirementCodeCompareInput,
    RequirementDiffAnalysisInput,
    RequirementEditInput,
    RequirementGenerateInput,
    RequirementReviewGenerateInput,
    RequirementReviewViewInput,
    RequirementViewInput,
    _extract_deleted_targets,
    _strip_title_marker_suffix,
)
from wharttest_ai.tool_progress import TOOL_PROGRESS_SINK, ToolProgressSink
from wharttest_ai.toolkit_bridge import resolve_tool_permission
from wharttest_ai.ui_automation_tools import (
    UI_CASE_DUPLICATE_TOOL_NAME,
    UI_CASE_REPAIR_TOOL_NAME,
    UI_GOAL_GENERATE_TOOL_NAME,
    UI_GOAL_RUN_TOOL_NAME,
    UI_RUN_CANCEL_TOOL_NAME,
    UI_RUN_START_TOOL_NAME,
    UI_SUITE_SAVE_TOOL_NAME,
    UiCaseDuplicateInput,
    UiCaseEditInput,
    UiCaseGenerateInput,
    UiCaseRepairInput,
    UiGoalGenerateInput,
    UiGoalRunInput,
    UiLocatorFixInput,
    UiRunCancelInput,
    UiRunReportInput,
    UiRunStartInput,
    UiSuiteSaveInput,
)
from wharttest_contracts import ServiceError
from wharttest_server import create_app

MODEL_OUTPUT_SPLIT = (
    '{"modules":[{"name":"登录","confidence":90,"requirements":[{"title":"支持手机号登录",'
    '"priority":"P1","description":"手机号 + 验证码","acceptanceCriteria":["输入手机号"]}]}]}'
)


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


class SlowOneShot(FakeOneShot):
    """一次性模型出口桩：第 N 次调用起注入固定延迟（模拟慢模型，用于预算超时回归）。"""

    def __init__(self, outputs: list[str] | str, *, delay_from_call: int, delay_seconds: float) -> None:
        super().__init__(outputs)
        self._delay_from_call = delay_from_call
        self._delay_seconds = delay_seconds
        self.calls = 0

    async def __call__(self, input: Any) -> Any:  # noqa: A002 - 契约形参名
        self.calls += 1
        if self.calls >= self._delay_from_call:
            await asyncio.sleep(self._delay_seconds)
        return await super().__call__(input)


class FakeInvoker:
    """插件动作派发桩：记录调用序列，按动作映射预设返回或异常。"""

    def __init__(self, results: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._results = dict(results or {})
        self._extra_split_parse: list[dict[str, Any]] = []

    def set(self, action: str, result: Any) -> None:
        self._results[action] = result

    async def __call__(
        self, plugin_id: str, action: str, payload: dict[str, Any], *, project_id: str, method: str = "POST"
    ) -> Any:
        self.calls.append((action, dict(payload)))
        assert project_id == "p-1"
        if action == "ai/prepare-split":
            # worker 同款语义：带 parseRawText 走解析（弹栈）；带 moduleId 的批量提示词请求把
            # targetModules 收窄到该模块（供工具侧范围校验）。
            if payload.get("parseRawText") is not None:
                return self._extra_split_parse.pop(0) if self._extra_split_parse else {
                    "mode": "full",
                    "candidates": [],
                }
            module_id = str(payload.get("moduleId") or "")
            if module_id:
                base = self._results.get(action)
                base = base(action, payload) if callable(base) else (base or {})
                names = [str(x) for x in (base.get("targetModules") or [])]
                ids = [str(x) for x in (base.get("targetModuleIds") or [])]
                narrowed = names[ids.index(module_id)] if module_id in ids else module_id
                return {**base, "targetModules": [narrowed]}
        result = self._results.get(action)
        if isinstance(result, Exception):
            raise result
        if callable(result) and not isinstance(result, type):
            # 按请求回显的桩（如 requirements/get 回显请求里的需求 id）。
            return result(action, payload)
        return result


def make_deps(
    invoker: FakeInvoker,
    one_shot: FakeOneShot,
    *,
    default_version: str = "pv-9",
    output_char_budget: int | None = None,
) -> DomainDeps:
    return DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-1", "演示项目"),
        invoke_plugin_action=invoker,
        one_shot_factory=lambda tenant_id, project_id: _resolved(one_shot),
        resolve_output_char_budget=(
            (lambda tenant_id, project_id: output_char_budget)
            if output_char_budget is not None
            else None
        ),
    )


async def _resolved(one_shot: FakeOneShot) -> FakeOneShot:
    return one_shot


async def _async_budget_120(tenant_id: str, project_id: str) -> int:
    return 120


def _raising_budget(tenant_id: str, project_id: str) -> int:
    raise RuntimeError("model catalog unavailable")


def default_results() -> dict[str, Any]:
    return {
        "ai/probe-page": {
            "probe": {
                "probeId": "probe-1",
                "url": "http://demo.local/",
                "title": "演示系统",
                "elementCount": 3,
                "loginAttempted": False,
                "nodeId": "node-a",
                "warnings": ["1 个子请求被出网白名单拦截，快照可能不完整。"],
            }
        },
        "ai/page-run-save": {"ok": True, "created": True, "busy": False, "run": {"runKey": "k"}},
        "ai/page-run-delete": {"ok": True, "deleted": True},
        "cases/get": {"item": {"id": "k1", "code": "UIC-0009", "name": "旧用例一", "steps": [{"action": "goto"}]}},
        "ai/prepare-generate": {"systemPrompt": "sys", "prompt": "user-prompt"},
        "ai/parse-generate": {
            "items": [{"name": "登录成功", "steps": [{"name": "打开首页", "action": "goto"}]}],
            "warnings": ["duplicates:1"],
        },
        "ai/verify-cases": {
            "verification": {
                "allPassed": True,
                "passedCount": 1,
                "failedCount": 0,
                "results": [
                    {
                        "index": 0,
                        "name": "登录成功",
                        "verified": True,
                        "status": "passed",
                        "passedStepCount": 1,
                        "totalSteps": 1,
                        "verifiedElementSteps": 1,
                        "failedStepNo": 0,
                        "error": "",
                        "finalUrl": "http://demo.local/",
                        "pageSnapshot": None,
                    }
                ],
            }
        },
        "cases/apply-ai": {
            "created": [
                {"id": "case-1", "code": "UI-1", "name": "登录成功", "module": "登录", "priority": "P1", "steps": [1, 2]}
            ],
            "skipped": [{"name": "旧用例", "reason": "duplicate"}],
        },
        "ai/prepare-locator": {"systemPrompt": "sys", "prompt": "user-prompt"},
        "ai/parse-locator": {
            "recommendation": {
                "elementName": "提交按钮",
                "primary": {"strategy": "testid", "value": "#submit"},
                "fallbacks": [{"strategy": "css", "value": "button.primary"}],
                "reason": "语义稳定",
            }
        },
        "cases/apply-locator-fix": {"item": {"id": "case-1", "code": "UI-1", "name": "下单流程"}},
        "diagnose/prepare": {
            "systemPrompt": "sys",
            "prompt": "user-prompt",
            "runId": "run-1",
            "runCode": "UIR-0001",
            "caseId": "case-1",
            "caseCode": "UIC-0009",
            "caseName": "登录成功",
            "stepId": "s-2",
            "stepNo": 2,
            "nodeId": "node-a",
            "environmentId": "env-1",
            "versionId": "pv-9",
            "engine": "playwright",
        },
        "diagnose/parse-apply": {
            "ok": True,
            "diagnosis": {
                "category": "locator_drift",
                "summary": "提交按钮选择器已变更",
                "rootCause": "页面已迁移至 data-testid=submit-v2",
                "suggestions": ["替换为 testid"],
                "autoFixable": True,
            },
            "autoFixable": True,
            "appliedFixes": [
                {"stepId": "s-2", "stepNo": 2, "locator": {"strategy": "testid", "value": "submit-v2"}, "timeoutMs": 9000}
            ],
            "fixWarnings": [],
            "rerun": {
                "runId": "run-2",
                "runCode": "UIR-0002",
                "status": "queued",
                "engine": "playwright",
                "nodeName": "节点A",
                "environmentName": "Staging",
                "total": 1,
            },
            "message": "已按模型结论写回 1 处定位器修正并重建执行。",
        },
        "runs/node-run": {"ok": True, "nodeRun": {"started": True, "runId": "run-2", "nodeId": "node-a"}},
        "ai/prepare-edit": {
            "systemPrompt": "sys",
            "prompt": "user-prompt",
            "caseId": "case-1",
            "caseCode": "UI-1",
            "versionId": "pv-9",
        },
        "ai/parse-edit": {
            "updates": {
                "name": "登录成功",
                "module": "登录",
                "priority": "P1",
                "description": "已补充校验说明",
                "preconditions": "",
                "tags": [],
                "steps": [{"name": "打开首页", "action": "goto", "value": "/login"}],
            },
            "changedFields": ["description", "steps"],
            "diffSummary": ["description：旧 → 已补充校验说明", "steps：1 步 → 1 步", "步骤变更：#1"],
        },
        "ai/apply-edit": {
            "item": {
                "id": "case-1",
                "code": "UI-1",
                "name": "登录成功",
                "module": "登录",
                "priority": "P1",
                "status": "draft",
                "steps": [{"name": "打开首页", "action": "goto"}],
            }
        },
        "ai/prepare-goal": {
            "systemPrompt": "sys-goal",
            "prompt": "goal-prompt",
            "caseId": "uic-1",
            "caseCode": "UIC-0001",
            "versionId": "pv-9",
            "wasStale": False,
            "hadGoal": True,
        },
        # apply-goal 按请求回显：工具传来的 goal 原样落库（清洗与校验在 worker 侧单测覆盖）
        "ai/apply-goal": lambda action, payload: {
            "goal": str(payload.get("goal") or ""),
            "goalChars": len(str(payload.get("goal") or "")),
            "caseId": str(payload.get("caseId") or ""),
            "caseCode": "UIC-0001",
            "staleCleared": True,
        },
        "runs/list": {
            "items": [{"id": "run-9", "code": "UIR-0007", "name": "冒烟回归", "status": "done"}],
            "total": 1,
        },
        "runs/get": {
            "item": {
                "id": "run-9",
                "code": "UIR-0007",
                "name": "冒烟回归",
                "status": "done",
                "total": 2,
                "passed": 1,
                "failed": 1,
                "error": 0,
                "skipped": 0,
                "passRate": 50,
                "durationMs": 930,
                "engine": "playwright",
                "nodeName": "CI 测试机",
                "environmentName": "Staging",
                "errorMessage": "",
                "results": [
                    {
                        "caseId": "case-1",
                        "code": "UI-1",
                        "name": "登录成功",
                        "status": "passed",
                        "durationMs": 420,
                        "message": "",
                        "screenshotId": "art-1",
                        "traceArtifactId": "",
                    },
                    {
                        "caseId": "case-2",
                        "code": "UI-2",
                        "name": "下单流程",
                        "status": "failed",
                        "durationMs": 510,
                        "message": "很长的失败信息" * 120,
                        "screenshotId": "art-2",
                        "traceArtifactId": "trace-9",
                        "steps": [
                            {
                                "stepId": "st-2",
                                "no": 2,
                                "name": "点击提交",
                                "action": "click",
                                "status": "failed",
                                "message": "很长的步骤错误" * 120,
                                "usedLocator": {"strategy": "css", "value": "#old-btn"},
                            }
                        ],
                    },
                ],
            }
        },
        "execution-nodes/list": {
            "items": [
                {
                    "nodeId": "node-1",
                    "name": "CI 测试机",
                    "status": "online",
                    "osName": "linux",
                    "arch": "amd64",
                    "scope": "public",
                },
                {
                    "nodeId": "node-2",
                    "name": "本地节点",
                    "status": "offline",
                    "osName": "windows",
                    "arch": "amd64",
                    "scope": "private",
                },
            ],
            "total": 2,
        },
        # runs/start 按请求回显：引擎 / 无头 / 名称断言用（宿主注入与 worker 校验在插件单测覆盖）
        "runs/start": lambda action, payload: {
            "item": {
                "id": "run-9",
                "code": "UIR-0007",
                "name": str(payload.get("name") or "批量执行 (2 条用例)"),
                "status": "queued",
                "engine": str(payload.get("engine") or "playwright"),
                "nodeName": "CI 测试机",
                "environmentName": "Staging",
                "total": 2,
                "headless": bool(payload.get("headless", True)),
            }
        },
        # runs/start-goal 按请求回显：免用例目标执行（AI 目标直接驱动 whart-ui）。
        "runs/start-goal": lambda action, payload: {
            "item": {
                "id": "run-goal-1",
                "code": "UIR-0008",
                "name": str(payload.get("goal") or "")[:160],
                "status": "queued",
                "engine": "whart-ui",
                "nodeName": "CI 测试机",
                "environmentName": "Staging",
                "total": 1,
            }
        },
        "runs/cancel": {
            "item": {"id": "run-9", "code": "UIR-0007", "name": "冒烟回归", "status": "cancelled"}
        },
        "cases/list": {
            "items": [
                {
                    "id": "uic-1",
                    "code": "UIC-0001",
                    "name": "登录成功",
                    "module": "登录",
                    "priority": "P1",
                    "status": "draft",
                    "stepCount": 2,
                    "whartUiGoal": "打开登录页完成登录并验证跳转。",
                    "whartUiGoalStale": False,
                },
                {
                    "id": "uic-2",
                    "code": "UIC-0002",
                    "name": "下单流程",
                    "module": "订单",
                    "priority": "P1",
                    "status": "draft",
                    "stepCount": 3,
                    "whartUiGoal": "下单全流程并验证订单生成。",
                    "whartUiGoalStale": False,
                },
            ],
            "total": 2,
        },
        "suites/list": {
            "items": [
                {
                    "id": "sut-1",
                    "code": "SUT-0001",
                    "name": "冒烟套件",
                    "versionId": "pv-9",
                    "caseIds": ["uic-1"],
                    "caseCount": 1,
                    "stopOnFail": True,
                }
            ],
            "total": 1,
        },
        "suites/create": {
            "item": {
                "id": "sut-2",
                "code": "SUT-0002",
                "name": "回归套件",
                "versionId": "pv-9",
                "caseIds": ["uic-1", "uic-2"],
                "caseCount": 2,
                "stopOnFail": True,
            }
        },
        "suites/update": {
            "item": {
                "id": "sut-1",
                "code": "SUT-0001",
                "name": "冒烟套件",
                "versionId": "pv-9",
                "caseIds": ["uic-1", "uic-2"],
                "caseCount": 2,
                "stopOnFail": True,
            }
        },
        "cases/review": {
            "item": {
                "id": "uic-1",
                "code": "UIC-0001",
                "name": "登录成功",
                "module": "登录",
                "priority": "P1",
                "status": "approved",
                "stepCount": 2,
            }
        },
        "cases/duplicate": {
            "item": {
                "id": "uic-3",
                "code": "UIC-0003",
                "name": "登录成功（副本）",
                "module": "登录",
                "priority": "P1",
                "status": "draft",
                "stepCount": 2,
            }
        },
        "cases/update": {
            "item": {
                "id": "uic-3",
                "code": "UIC-0003",
                "name": "登录-改",
                "module": "登录",
                "priority": "P1",
                "status": "draft",
                "stepCount": 2,
            }
        },
        "documents/list": {"items": []},
        "documents/outline": {
            "documentName": "PRD",
            "modules": [
                {"id": "mod-1", "name": "登录"},
                {"id": "mod-2", "name": "订单"},
            ],
        },
        "documents/import": {
            "document": {"id": "doc-1", "name": "AI 生成需求 X"},
            "versionId": "dver-1",
            "createdModules": 2,
            "createdRequirements": 5,
        },
        "ai/prepare-split": {
            "mode": "full",
            "versionId": "dver-1",
            "versionLabel": "V1",
            "documentName": "AI 生成需求 X",
            "targetModules": ["登录", "订单"],
            "targetModuleIds": ["mod-1", "mod-2"],
            "systemPrompt": "sys",
            "prompt": "user-prompt",
        },
        "modules/apply-ai-split": {
            "createdModules": [{"id": "mod-1", "name": "登录"}],
            "createdModuleCount": 1,
            "createdRequirementCount": 1,
            "updatedRequirementCount": 0,
            "archivedRequirementCount": 0,
        },
        "requirements/get": {
            "requirement": {
                "id": "req-1",
                "code": "REQ-1",
                "title": "支持手机号登录",
                "description": "手机号 + 验证码",
                "acceptanceCriteria": ["输入手机号"],
                "priority": "P1",
                "reviewStatus": "pending",
                "changeTag": "modified",
                "documentId": "doc-1",
                "docVersionId": "dver-2",
                "documentVersion": "V2",
                "moduleName": "登录",
                "documentName": "PRD",
                "tags": ["登录"],
                "owner": "alice",
                "archived": False,
            }
        },
        "requirements/list": {
            "items": [
                {
                    "id": "req-1",
                    "code": "REQ-1",
                    "title": "支持手机号登录",
                    "priority": "P1",
                    "reviewStatus": "pending",
                    "changeTag": "modified",
                    "documentId": "doc-1",
                    "docVersionId": "dver-2",
                    "documentVersion": "V2",
                    "moduleName": "登录",
                    "documentName": "PRD",
                }
            ],
            "total": 1,
        },
        "requirements/update": {"requirement": {"id": "req-1", "code": "REQ-1", "title": "改后标题", "priority": "P0"}},
        "documents/review/get": {
            "document": {"id": "doc-1", "name": "PRD"},
            "review": None,
            "issues": [],
            "history": [],
        },
        "ai/prepare-doc-review": {
            "documentId": "doc-1",
            "documentName": "PRD",
            "dimensions": [{"id": "dim-1", "name": "完整性"}],
            "systemPrompt": "sys",
            "prompt": "user-prompt",
        },
        "documents/review/apply-ai": {
            "review": {
                "id": "review-1",
                "score": 82,
                "aiConclusion": "总体完整，建议补充验收标准",
                "aiSummary": "摘要",
            },
            "issues": [
                {"code": "IS-1", "title": "缺验收标准", "severity": "medium", "state": "open"}
            ],
        },
        "ai/prepare-req-code-compare": {
            "documentId": "doc-1",
            "fromVersionId": "dv-1",
            "toVersionId": "dv-2",
            "systemPrompt": "sys",
            "prompt": "user-prompt",
        },
        "compare/align/save": {
            "comparison": {"documentId": "doc-1"},
            "report": {
                "summary": "需求与代码总体一致",
                "coverageRate": 80,
                "impactedRequirements": [{"reqCode": "REQ-1"}],
                "addedByCode": [],
                "removedByCode": [],
                "matched": [{"reqCode": "REQ-1"}, {"reqCode": "REQ-2"}],
            },
        },
        "ai/prepare-doc-diff-analysis": {
            "documentId": "doc-1",
            "documentName": "PRD",
            "fromVersionId": "dv-1",
            "toVersionId": "dv-2",
            "fromVersionLabel": "V1",
            "toVersionLabel": "V2",
            "systemPrompt": "sys",
            "prompt": "user-prompt",
        },
        "compare/doc-diff/save": {"analysis": {"analysisText": "两版差异集中在登录模块。"}},
        "ai/parse-locator-error": {"ok": False, "code": "ai_output_invalid", "message": "定位推荐结果必须是 JSON 对象。"},
    }


def split_parse_result(
    module_name: str,
    change_marks: dict[str, Any] | None = None,
) -> dict[str, Any]:
    requirement: dict[str, Any] = {
        "title": f"{module_name}需求",
        "priority": "P1",
        "description": "d",
        "acceptanceCriteria": ["验收"],
        # t-1119：changeType 已是强制契约（缺省整体拒绝），桩候选缺省按新增声明。
        "changeType": "added",
    }
    if change_marks:
        requirement.update(change_marks)
    return {
        "mode": "full",
        "candidates": [
            {
                "name": module_name,
                "confidence": 90,
                "description": "",
                "requirements": [requirement],
            }
        ],
    }


@pytest.fixture
def gateway_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """内存模式应用的 AI 网关（运行时装配已完成领域工具注册）。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    yield app.state.runtime.core.ai_gateway
    unregister_domain_plugin_tools()


ALL_DOMAIN_TOOLS = UI_AUTOMATION_TOOL_NAMES | REQUIREMENT_TOOL_NAMES


def test_domain_tool_specs_listed_with_categories_and_approval() -> None:
    by_name = {item["name"]: item for item in list_builtin_tool_metadata()}
    for name, category in (
        (UI_CASE_GENERATE_TOOL_NAME, "UI 自动化"),
        (UI_LOCATOR_FIX_TOOL_NAME, "UI 自动化"),
        (UI_RUN_START_TOOL_NAME, "UI 自动化"),
        (UI_RUN_CANCEL_TOOL_NAME, "UI 自动化"),
        (UI_SUITE_SAVE_TOOL_NAME, "UI 自动化"),
        (UI_CASE_DUPLICATE_TOOL_NAME, "UI 自动化"),
        (REQUIREMENT_GENERATE_TOOL_NAME, "需求管理"),
        (REQUIREMENT_VIEW_TOOL_NAME, "需求管理"),
        (REQUIREMENT_EDIT_TOOL_NAME, "需求管理"),
        (REQUIREMENT_DELETE_TOOL_NAME, "需求管理"),
        (REQUIREMENT_REVIEW_VIEW_TOOL_NAME, "需求管理"),
        (REQUIREMENT_REVIEW_GENERATE_TOOL_NAME, "需求管理"),
        (REQUIREMENT_CODE_COMPARE_TOOL_NAME, "需求管理"),
        (REQUIREMENT_DIFF_ANALYSIS_TOOL_NAME, "需求管理"),
        (REQUIREMENT_COMMIT_IMPACT_TOOL_NAME, "需求管理"),
        (REQUIREMENT_DOC_DEDUPE_TOOL_NAME, "需求管理"),
        (REQUIREMENT_CODE_DOC_TOOL_NAME, "需求管理"),
    ):
        spec = by_name[name]
        assert spec["category"] == category
        assert spec["projectMcpGovernable"] is True
    for write_name in UI_AUTOMATION_WRITE_TOOL_NAMES | REQUIREMENT_WRITE_TOOL_NAMES:
        assert by_name[write_name]["approval"] == "always"
        assert by_name[write_name]["mode"] == "写"
    # WHTEST-2503：删除不可恢复，与平台其它删除类工具同为高风险（审批页据此标红并告警自动放行）。
    assert by_name[REQUIREMENT_DELETE_TOOL_NAME]["risk"] == "高风险"
    for read_name in {
        REQUIREMENT_VIEW_TOOL_NAME,
        REQUIREMENT_REVIEW_VIEW_TOOL_NAME,
        UI_RUN_REPORT_TOOL_NAME,
    }:
        assert by_name[read_name]["approval"] == "never"
        assert by_name[read_name]["mode"] == "读"


def test_domain_tools_registered_into_platform_mcp_and_catalog(gateway_env: Any) -> None:
    # 平台 MCP 可见可调：注册表里按名可取，platform_tools() 暴露这批工具
    for name in ALL_DOMAIN_TOOLS:
        tool = get_platform_tool(name)
        assert tool is not None, name
        assert tool.name == name
    platform_names = {t["name"] for t in gateway_env.platform_tools()}
    assert ALL_DOMAIN_TOOLS <= platform_names

    # 工具审批清单：新分类组出现，写工具 approval=always
    catalog = gateway_env.get_tool_approval_rules()
    listed = {item["name"]: item for item in catalog["builtinTools"]}
    assert ALL_DOMAIN_TOOLS <= set(listed)
    assert listed[UI_CASE_GENERATE_TOOL_NAME]["category"] == "UI 自动化"
    assert listed[REQUIREMENT_GENERATE_TOOL_NAME]["category"] == "需求管理"
    assert listed[UI_CASE_GENERATE_TOOL_NAME]["approval"] == "always"
    assert listed[REQUIREMENT_VIEW_TOOL_NAME]["approval"] == "never"

    # 默认策略「写操作需审批」下：写工具 ASK，读工具直接放行
    config = gateway_env.get_tool_approval_rules()
    for name, mode, approval in (
        (UI_CASE_GENERATE_TOOL_NAME, "写", "always"),
        (REQUIREMENT_EDIT_TOOL_NAME, "写", "always"),
        (REQUIREMENT_DELETE_TOOL_NAME, "写", "always"),
        (REQUIREMENT_VIEW_TOOL_NAME, "读", "never"),
    ):
        decision = resolve_tool_permission(
            tool_name=name,
            candidate_rule_keys=(name,),
            source="platform",
            mode=mode,
            tool_approval_flag=approval,
            approval_config=config,
        )
        assert decision.behavior == (PermissionBehavior.ASK if mode == "写" else PermissionBehavior.ALLOW)


def test_domain_tools_mounted_into_chat_toolkit(gateway_env: Any) -> None:
    from wharttest_ai import platform_tool_bus

    built = build_agent_toolkit(
        tool_bus=platform_tool_bus(),
        ai_gateway=gateway_env,
        current_user_resolver=lambda: "u-alice",
    )
    assert ALL_DOMAIN_TOOLS <= set(built.tool_meta)
    assert built.tool_meta[UI_CASE_GENERATE_TOOL_NAME].mode == "写"
    assert built.tool_meta[REQUIREMENT_VIEW_TOOL_NAME].mode == "读"


def test_platform_tool_json_schema_descriptions_are_all_strings(gateway_env: Any) -> None:
    """防再犯（网关 400「API 调用参数有误」）：遍历平台工具注册表实际构造 json_schema() 并递归校验，
    任何 description 字段必须是 str——pydantic 会把 1-tuple description 序列化成 JSON 数组，
    上游（智谱）按文档拒绝 tools 里的非字符串 description，任何挂载全量工具集的对话回合必 400。
    至少覆盖 requirement 域与 UI 域全部工具。"""

    # JSON Schema 里 properties / $defs 等映射的「键」是字段名：字段名恰好叫 description 时
    # 其值是字段自身的 schema（不是注解），跳过该层的键值检查、只把值当 schema 节点下钻。
    schema_map_keys = frozenset({"properties", "$defs", "patternProperties", "definitions"})

    def _walk(node: Any, path: str, *, in_schema_map: bool = False) -> None:
        if isinstance(node, dict):
            if not in_schema_map and "description" in node and node["description"] is not None:
                assert isinstance(node["description"], str), (
                    f"{path}.description 必须是 str，实际 {type(node['description']).__name__}"
                )
            for key, value in node.items():
                _walk(value, f"{path}.{key}", in_schema_map=key in schema_map_keys)
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")

    listed = platform_tool_bus().list_tools()
    checked = {tool["name"] for tool in listed}
    assert REQUIREMENT_TOOL_NAMES <= checked, sorted(REQUIREMENT_TOOL_NAMES - checked)
    assert UI_AUTOMATION_TOOL_NAMES <= checked, sorted(UI_AUTOMATION_TOOL_NAMES - checked)
    for tool in listed:
        _walk(tool["inputSchema"], tool["name"])

    # 本次事故的三处现场（documentId / baseProjectVersionId ×2）逐点复核为字符串
    by_name = {tool["name"]: tool for tool in listed}
    for tool_name, prop in (
        (REQUIREMENT_CODE_COMPARE_TOOL_NAME, "documentId"),
        (REQUIREMENT_CODE_COMPARE_TOOL_NAME, "baseProjectVersionId"),
        (REQUIREMENT_COMMIT_IMPACT_TOOL_NAME, "baseProjectVersionId"),
    ):
        desc = by_name[tool_name]["inputSchema"]["properties"][prop]["description"]
        assert isinstance(desc, str) and desc, (tool_name, prop)


UI_CASEGEN_BASE_INPUT = dict(environmentId="env-1", nodeId="node-a")


def test_ui_case_generate_success_path_orders_probe_prepare_model_parse_apply() -> None:
    """t-1122 转交编排：原子占位（adoptHandoff）→ 探页 → prepare（带 probeId）→ 模型 →
    parse → apply → 收尾删占位；探页成功时结果摘要带探页信息与真实页面说明。"""
    invoker = FakeInvoker(default_results())
    one_shot = FakeOneShot('{"cases":[{"name":"登录成功"}]}')
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(goal="登录场景", **UI_CASEGEN_BASE_INPUT)
        )
    )

    assert result["ok"] is True
    assert result["createdCount"] == 1
    assert result["cases"][0]["code"] == "UI-1"
    assert result["projectVersionId"] == "pv-9"
    assert result["probe"] == {
        "attempted": True,
        "probeId": "probe-1",
        "degraded": False,
        "nodeId": "node-a",
        "environmentId": "env-1",
    }
    assert result["warnings"] == ["1 个子请求被出网白名单拦截，快照可能不完整。", "duplicates:1"]
    assert "真实浏览器" in result["message"]
    actions = [action for action, _ in invoker.calls]
    # 占位（首触 acquire + adoptHandoff）→ 探页 → 续租 → prepare → 续租 → parse → 实操验证 → 续租 → apply → 删占位。
    assert actions == [
        "ai/page-run-save",
        "ai/probe-page",
        "ai/page-run-save",
        "ai/prepare-generate",
        "ai/page-run-save",
        "ai/parse-generate",
        "ai/verify-cases",
        "ai/page-run-save",
        "cases/apply-ai",
        "ai/page-run-delete",
    ]
    acquire = invoker.calls[0][1]
    assert acquire["acquire"] is True and acquire["adoptHandoff"] is True
    assert acquire["kind"] == "casegen_job"
    assert invoker.calls[1][1]["goal"] == "登录场景"  # 探页载荷带目标
    assert invoker.calls[1][1]["nodeId"] == "node-a" and invoker.calls[1][1]["environmentId"] == "env-1"
    prepare = invoker.calls[3][1]
    assert prepare["probeId"] == "probe-1"
    assert prepare["sourceItems"] == []
    assert prepare["environmentId"] == "env-1"
    assert prepare["includeEnvironment"] is True
    assert invoker.calls[5][1]["content"] == '{"cases":[{"name":"登录成功"}]}'
    assert invoker.calls[6][1]["environmentId"] == "env-1"
    assert invoker.calls[6][1]["nodeId"] == "node-a"
    assert invoker.calls[8][1]["origin"] == "ai"
    assert invoker.calls[-1][1]["kind"] == "casegen_job"
    assert one_shot.prompts == [("sys", "user-prompt")]


def test_ui_case_generate_probe_failure_degrades_to_prompt_only() -> None:
    """探页失败（契约 ok:false 形）降级为纯提示词生成：prepare 不带 probeId，结果仍落库并
    在 warnings / probe.degraded 里如实说明。"""
    invoker = FakeInvoker(default_results())
    invoker.set("ai/probe-page", {"ok": False, "code": "node_offline", "message": "节点已离线"})
    deps = make_deps(invoker, FakeOneShot('{"cases":[{"name":"登录成功"}]}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(goal="登录场景", **UI_CASEGEN_BASE_INPUT)
        )
    )
    assert result["ok"] is True
    assert result["probe"]["degraded"] is True and result["probe"]["probeId"] == ""
    assert any("降级为纯提示词生成" in w and "节点已离线" in w for w in result["warnings"])
    actions = [action for action, _ in invoker.calls]
    assert actions.count("ai/probe-page") == 1
    prepare = invoker.calls[actions.index("ai/prepare-generate")][1]
    assert "probeId" not in prepare


def test_ui_case_generate_case_ids_fetch_details_into_source_items() -> None:
    """cases 来源：caseIds 逐条 cases/get 补全详情进 sourceItems；读取失败跳过并如实说明。"""
    invoker = FakeInvoker(default_results())
    invoker.set("cases/get", {"ok": False, "code": "not_found", "message": "用例不存在"})
    deps = make_deps(invoker, FakeOneShot('{"cases":[{"name":"登录成功"}]}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(caseIds=["k1"], **UI_CASEGEN_BASE_INPUT)
        )
    )
    assert result["ok"] is True
    assert result["probe"]["degraded"] is False
    assert any("k1" in w and "已跳过" in w for w in result["warnings"])
    actions = [action for action, _ in invoker.calls]
    prepare = invoker.calls[actions.index("ai/prepare-generate")][1]
    assert prepare["sourceItems"] == []
    # cases 来源没有 goal：探页载荷也不带 goal（至少其一校验在工具侧完成）。
    probe_payload = invoker.calls[actions.index("ai/probe-page")][1]
    assert probe_payload["caseIds"] == ["k1"] and probe_payload["goal"] is None


def test_ui_case_generate_truncates_source_items_to_prompt_budget() -> None:
    """caseIds 超出生成提示词预算（20 条）时截断并在 warnings 里如实说明；探页仍带全量清单。"""
    invoker = FakeInvoker(default_results())
    ids = [f"k{i}" for i in range(25)]
    deps = make_deps(invoker, FakeOneShot('{"cases":[{"name":"登录成功"}]}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(caseIds=ids, **UI_CASEGEN_BASE_INPUT)
        )
    )
    assert result["ok"] is True
    assert any("只携带前 20 条" in w for w in result["warnings"])
    actions = [action for action, _ in invoker.calls]
    probe_payload = invoker.calls[actions.index("ai/probe-page")][1]
    assert probe_payload["caseIds"] == ids  # 探页预算 50 条内全量上送
    prepare = invoker.calls[actions.index("ai/prepare-generate")][1]
    assert len(prepare["sourceItems"]) == 20


def test_ui_case_generate_polls_async_verify_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """ai/verify-cases 走 async=true：收到 verifyJob 后轮询 ai/verify-status 直到 done 才落库。"""
    import wharttest_ai.ui_automation_tools as ui_tools_mod

    monkeypatch.setattr(ui_tools_mod, "UI_CASEGEN_VERIFY_POLL_INTERVAL_SECONDS", 0.01)
    invoker = FakeInvoker(default_results())
    orig_invoke = invoker.__call__
    polls = {"n": 0}

    async def _dynamic_invoke(
        plugin_id: str, action: str, payload: dict[str, Any], *, project_id: str, method: str = "POST"
    ) -> Any:
        if action == "ai/verify-cases":
            invoker.calls.append((action, dict(payload)))
            return {
                "verifyJob": {
                    "verifyJobId": "vfy-async-1",
                    "status": "running",
                    "itemCount": len(payload.get("items") or []),
                    "pollAction": "ai/verify-status",
                }
            }
        if action == "ai/verify-status":
            invoker.calls.append((action, dict(payload)))
            polls["n"] += 1
            if polls["n"] == 1:
                return {"verifyJob": {"verifyJobId": "vfy-async-1", "status": "running"}}
            return {
                "verifyJob": {"verifyJobId": "vfy-async-1", "status": "done"},
                "verification": default_results()["ai/verify-cases"]["verification"],
            }
        return await orig_invoke(plugin_id, action, payload, project_id=project_id, method=method)

    deps = make_deps(_dynamic_invoke, FakeOneShot('{"cases":[{"name":"登录成功"}]}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(goal="登录场景", **UI_CASEGEN_BASE_INPUT)
        )
    )
    assert result["ok"] is True
    verify_call = next(payload for action, payload in invoker.calls if action == "ai/verify-cases")
    assert verify_call["async"] is True
    assert polls["n"] == 2
    actions = [action for action, _ in invoker.calls]
    assert actions.count("cases/apply-ai") == 1


def test_ui_case_generate_forwards_headless_false_to_probe_page() -> None:
    """探页支持有头/无头切换：headless=false 原样透传给 ai/probe-page。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot(json.dumps({"cases": []})))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(goal="登录场景", headless=False, **UI_CASEGEN_BASE_INPUT)
        )
    )
    assert result["ok"] is True
    probe_call = next(payload for action, payload in invoker.calls if action == "ai/probe-page")
    assert probe_call["headless"] is False
    verify_call = next(payload for action, payload in invoker.calls if action == "ai/verify-cases")
    assert verify_call["headless"] is False


def test_ui_case_generate_rejects_unverified_cases_fail_closed() -> None:
    """硬门控：候选用例经真实浏览器验证均失败（未实际点击命中元素）时，绝不调用 cases/apply-ai 落库。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "ai/verify-cases",
        {
            "verification": {
                "allPassed": False,
                "passedCount": 0,
                "failedCount": 1,
                "results": [
                    {
                        "index": 0,
                        "name": "登录成功",
                        "verified": False,
                        "status": "failed",
                        "passedStepCount": 2,
                        "totalSteps": 5,
                        "verifiedElementSteps": 1,
                        "failedStepNo": 3,
                        "failedAction": "fill",
                        "failedLocator": {"strategy": "role", "value": "textbox:*邮箱"},
                        "error": "TimeoutError: waiting for getByRole('textbox', { name: '*邮箱' })",
                        "finalUrl": "http://demo.local/app/login",
                        "pageSnapshot": {
                            "url": "http://demo.local/app/login",
                            "title": "登录",
                            "elements": [
                                {"name": "邮箱", "tag": "input[email]", "locator": {"strategy": "css", "value": "#loginEmail"}},
                            ],
                        },
                    }
                ],
            }
        },
    )
    deps = make_deps(invoker, FakeOneShot('{"cases":[{"name":"登录成功"}]}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(goal="登录场景", **UI_CASEGEN_BASE_INPUT)
        )
    )
    assert result["ok"] is False
    assert result["code"] == "verification_failed"
    assert "第 3 步失败" in result["message"]
    actions = [action for action, _ in invoker.calls]
    assert "cases/apply-ai" not in actions
    assert actions.count("ai/verify-cases") == 3  # 最多 3 轮验证后收口拒绝
    # 第 2 轮起自动把失败现场快照经 repairFeedback 送入 ai/prepare-generate
    prepares = [payload for action, payload in invoker.calls if action == "ai/prepare-generate"]
    assert len(prepares) == 3
    assert "repairFeedback" not in prepares[0]
    assert prepares[1]["repairFeedback"][0]["pageSnapshot"]["elements"][0]["locator"] == {
        "strategy": "css",
        "value": "#loginEmail",
    }


def test_ui_case_generate_repairs_from_live_snapshot_then_applies_verified() -> None:
    """闭环修复：第 1 轮点击失败拿到现场真实元素，第 2 轮修正后实操通过，最终仅写入已通过用例。"""
    invoker = FakeInvoker(default_results())
    verify_attempt = {"n": 0}
    orig_invoke = invoker.__call__

    async def _dynamic_invoke(
        plugin_id: str, action: str, payload: dict[str, Any], *, project_id: str, method: str = "POST"
    ) -> Any:
        if action == "ai/verify-cases":
            invoker.calls.append((action, dict(payload)))
            verify_attempt["n"] += 1
            if verify_attempt["n"] == 1:
                return {
                    "verification": {
                        "allPassed": False,
                        "passedCount": 0,
                        "failedCount": 1,
                        "results": [
                            {
                                "index": 0,
                                "name": "登录成功",
                                "verified": False,
                                "status": "failed",
                                "passedStepCount": 1,
                                "totalSteps": 4,
                                "failedStepNo": 2,
                                "failedAction": "click",
                                "error": "button not found",
                                "finalUrl": "http://demo.local/app/login",
                                "pageSnapshot": {
                                    "url": "http://demo.local/app/login",
                                    "title": "登录",
                                    "elements": [
                                        {"name": "登 录", "tag": "button", "locator": {"strategy": "role", "value": "button:登 录"}},
                                    ],
                                },
                            }
                        ],
                    }
                }
            return default_results()["ai/verify-cases"]
        return await orig_invoke(plugin_id, action, payload, project_id=project_id, method=method)

    deps = make_deps(_dynamic_invoke, FakeOneShot('{"cases":[{"name":"登录成功"}]}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(goal="登录场景", **UI_CASEGEN_BASE_INPUT)
        )
    )
    assert result["ok"] is True
    assert result["verification"]["rounds"] == 2
    assert result["verification"]["verifiedCount"] == 1
    assert result["verification"]["rejectedCount"] == 0
    actions = [action for action, _ in invoker.calls]
    assert actions.count("ai/verify-cases") == 2
    assert actions.count("cases/apply-ai") == 1


def test_ui_case_generate_requires_goal_or_case_ids() -> None:
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(UiCaseGenerateInput(**UI_CASEGEN_BASE_INPUT))
    )
    assert result["ok"] is False
    assert result["code"] == "invalid_input"
    assert invoker.calls == []


def test_ui_case_generate_busy_placeholder_rejects_before_probe() -> None:
    """同范围已有存活占位（非转交占位）：原子 acquire busy 即拒绝，不探页、不落库、不删行。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "ai/page-run-save",
        {"ok": True, "created": False, "busy": True, "run": {"runKey": "k", "progress": {}}},
    )
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(goal="登录场景", **UI_CASEGEN_BASE_INPUT)
        )
    )
    assert result["ok"] is False
    assert result["code"] == "casegen_in_progress"
    assert "另一页面或对话" in result["message"]
    actions = [action for action, _ in invoker.calls]
    assert actions == ["ai/page-run-save"]  # 不探页、不生成、不删对方的占位行


def test_ui_case_generate_lock_channel_failure_does_not_block_generation() -> None:
    """占位通道失败尽力而为：不阻断生成（requirement_generate 同口径）。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "ai/page-run-save",
        ServiceError("action_forbidden", "无权执行该动作", http_status=403),
    )
    deps = make_deps(invoker, FakeOneShot('{"cases":[{"name":"登录成功"}]}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(goal="登录场景", **UI_CASEGEN_BASE_INPUT)
        )
    )
    assert result["ok"] is True
    assert result["createdCount"] == 1
    actions = [action for action, _ in invoker.calls]
    # 占位通道失败后不再删行（lock_live 未占用任何行）。
    assert "ai/page-run-delete" not in actions


def test_ui_case_generate_plugin_disabled_returns_readable_error() -> None:
    invoker = FakeInvoker(default_results())
    invoker.set(
        "ai/prepare-generate",
        ServiceError("plugin_not_active", "插件 'com.wharttest.ui-automation' 未启用", http_status=404),
    )
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(goal="登录场景", **UI_CASEGEN_BASE_INPUT)
        )
    )
    assert result["ok"] is False
    assert "插件未启用" in result["message"]


def test_ui_case_generate_parse_failure_returns_readable_error() -> None:
    invoker = FakeInvoker(default_results())
    invoker.set("ai/parse-generate", {"ok": False, "code": "ai_output_invalid", "message": "模型未返回任何有效的 cases 列表。"})
    deps = make_deps(invoker, FakeOneShot("垃圾输出"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(goal="登录场景", **UI_CASEGEN_BASE_INPUT)
        )
    )
    assert result["ok"] is False
    assert result["code"] == "ai_output_invalid"
    assert "cases" in result["message"]
    # 失败收尾同样删占位（finally：成功 / 失败都删）。
    actions = [action for action, _ in invoker.calls]
    assert actions[-1] == "ai/page-run-delete"


# ---------- 一次性模型输出预算：按服务端注入的模型配置派生（缺省 / 解析失败按 200_000 兜底） ----------


def test_ui_case_generate_truncates_model_output_to_injected_budget() -> None:
    # 预算注入后生效：超预算文本在进解析前被截到注入的预算（不再是写死的 200_000）。
    full_text = '{"cases":[{"name":"登录成功"}]}'
    invoker = FakeInvoker(default_results())
    one_shot = FakeOneShot(full_text)
    deps = make_deps(invoker, one_shot, output_char_budget=10)
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    _run(tools[UI_CASE_GENERATE_TOOL_NAME].handler(UiCaseGenerateInput(goal="登录场景", **UI_CASEGEN_BASE_INPUT)))
    parse_payload = next(payload for action, payload in invoker.calls if action == "ai/parse-generate")
    assert parse_payload["content"] == full_text[:10]
    # FakeInvoker 的 parse 桩不校验内容形状：断言只针对「进解析前已按预算截断」本身。


def test_ui_case_generate_without_budget_dependency_keeps_full_output() -> None:
    # 依赖缺省（DomainDeps.resolve_output_char_budget=None）：不截断（兜底 200_000 以上），既有行为不变。
    full_text = '{"cases":[{"name":"登录成功"}]}'
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot(full_text))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_CASE_GENERATE_TOOL_NAME].handler(UiCaseGenerateInput(goal="登录场景", **UI_CASEGEN_BASE_INPUT)))
    assert result["ok"] is True
    parse_payload = next(payload for action, payload in invoker.calls if action == "ai/parse-generate")
    assert parse_payload["content"] == full_text


def _deps_with_budget(one_shot: FakeOneShot, resolver: Any) -> DomainDeps:
    return DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-1", "演示项目"),
        invoke_plugin_action=FakeInvoker(),
        one_shot_factory=lambda tenant_id, project_id: _resolved(one_shot),
        resolve_output_char_budget=resolver,
    )


def test_run_one_shot_truncates_to_injected_budget_sync_and_async_resolvers() -> None:
    long_text = "x" * 500
    for resolver in (lambda tenant_id, project_id: 120, _async_budget_120):
        text, model_name = _run(
            run_one_shot(
                _deps_with_budget(FakeOneShot(long_text), resolver),
                tenant_id="t-1",
                project_id="p-1",
                system_prompt="sys",
                prompt="user",
            )
        )
        assert text == "x" * 120
        assert model_name == "mock-model"


def test_run_one_shot_falls_back_to_200k_on_missing_or_failing_budget_resolver() -> None:
    # 依赖未注入：按 DEFAULT_ONE_SHOT_OUTPUT_CHARS（200_000）防御兜底，超长文本截到它。
    assert DEFAULT_ONE_SHOT_OUTPUT_CHARS == 200_000
    one_shot = FakeOneShot("x" * (DEFAULT_ONE_SHOT_OUTPUT_CHARS + 500))
    deps = DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-1", "演示项目"),
        invoke_plugin_action=FakeInvoker(),
        one_shot_factory=lambda tenant_id, project_id: _resolved(one_shot),
    )
    text, _ = _run(run_one_shot(deps, tenant_id="t-1", project_id="p-1", system_prompt="sys", prompt="user"))
    assert len(text) == DEFAULT_ONE_SHOT_OUTPUT_CHARS

    # 注入的解析器抛异常：同样退回兜底，不阻断模型输出。
    one_shot = FakeOneShot("短输出")
    deps = DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-1", "演示项目"),
        invoke_plugin_action=FakeInvoker(),
        one_shot_factory=lambda tenant_id, project_id: _resolved(one_shot),
        resolve_output_char_budget=_raising_budget,
    )
    text, _ = _run(run_one_shot(deps, tenant_id="t-1", project_id="p-1", system_prompt="sys", prompt="user"))
    assert text == "短输出"


def test_domain_output_char_budget_resolves_from_model_config_with_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 生命周期侧预算解析：与 _domain_one_shot_factory 同源（resolve_module_model("llm_chat")）。
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    rt = app.state.runtime
    try:
        monkeypatch.setattr(
            rt.core.ai_gateway,
            "resolve_module_model",
            lambda *a, **kw: {"id": "m-1", "contextWindow": "128K", "maxOutput": 8192},
        )
        assert _run(rt._domain_one_shot_output_char_budget("t-1", "p-1")) == 12_288
        # 读不到模型配置 → 200_000 防御兜底。
        monkeypatch.setattr(rt.core.ai_gateway, "resolve_module_model", lambda *a, **kw: None)
        assert _run(rt._domain_one_shot_output_char_budget("t-1", "p-1")) == 200_000
        # 解析抛异常 → 同样按兜底值放行。
        def _boom(*a: Any, **kw: Any) -> dict[str, Any]:
            raise RuntimeError("gateway broken")

        monkeypatch.setattr(rt.core.ai_gateway, "resolve_module_model", _boom)
        assert _run(rt._domain_one_shot_output_char_budget("t-1", "p-1")) == 200_000
        # 项目级模型清单读取失败（ServiceError）不阻断：仍按兜底。
        monkeypatch.setattr(rt.core.ai_gateway, "resolve_module_model", lambda *a, **kw: None)

        async def _list_boom(tenant_id: str, project_id: str) -> list[dict[str, Any]]:
            raise ServiceError("boom", "x", http_status=500)

        monkeypatch.setattr(rt.core.project_config, "list_project_models_runtime", _list_boom)
        assert _run(rt._domain_one_shot_output_char_budget("t-1", "p-1")) == 200_000
    finally:
        unregister_domain_plugin_tools()


def test_ui_locator_fix_writes_primary_locator_back() -> None:
    invoker = FakeInvoker(default_results())
    one_shot = FakeOneShot('{"primary":{"strategy":"testid","value":"#submit"}}')
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_LOCATOR_FIX_TOOL_NAME].handler(
            UiLocatorFixInput(caseId="case-1", intent="提交按钮", stepNo=3)
        )
    )
    assert result["ok"] is True
    assert result["locator"]["strategy"] == "testid"
    apply_payload = invoker.calls[-1][1]
    assert apply_payload["caseId"] == "case-1"
    assert apply_payload["stepNo"] == 3
    assert apply_payload["locator"]["value"] == "#submit"


def test_ui_case_edit_success_path_orders_prepare_model_parse_apply() -> None:
    invoker = FakeInvoker(default_results())
    one_shot = FakeOneShot('{"name":"登录成功","steps":[]}')
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_CASE_EDIT_TOOL_NAME].handler(
            UiCaseEditInput(caseCode="UI-1", instruction="补充下单校验")
        )
    )

    assert result["ok"] is True
    assert result["caseId"] == "case-1"
    assert result["caseCode"] == "UI-1"
    assert result["status"] == "draft"
    assert result["changedFields"] == ["description", "steps"]
    assert result["diffSummary"][0] == "description：旧 → 已补充校验说明"
    assert result["case"]["stepCount"] == 1
    assert [action for action, _ in invoker.calls] == [
        "ai/prepare-edit",
        "ai/parse-edit",
        "ai/apply-edit",
    ]
    assert invoker.calls[0][1] == {
        "caseId": None,
        "caseCode": "UI-1",
        "instruction": "补充下单校验",
        "language": "zh",
    }
    assert invoker.calls[1][1]["content"] == '{"name":"登录成功","steps":[]}'
    assert invoker.calls[1][1]["caseId"] == "case-1"
    apply_payload = invoker.calls[2][1]
    assert apply_payload["caseId"] == "case-1"
    assert apply_payload["expectedVersionId"] == "pv-9"
    assert apply_payload["updates"]["name"] == "登录成功"
    assert one_shot.prompts == [("sys", "user-prompt")]


def test_ui_case_edit_requires_exactly_one_case_target() -> None:
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    both = _run(
        tools[UI_CASE_EDIT_TOOL_NAME].handler(
            UiCaseEditInput(caseId="case-1", caseCode="UI-1", instruction="改")
        )
    )
    neither = _run(tools[UI_CASE_EDIT_TOOL_NAME].handler(UiCaseEditInput(instruction="改")))
    for result in (both, neither):
        assert result["ok"] is False
        assert result["code"] == "invalid_input"
    assert invoker.calls == []


def test_ui_case_edit_case_not_found_readable() -> None:
    invoker = FakeInvoker(default_results())
    invoker.set(
        "ai/prepare-edit",
        {"ok": False, "code": "not_found", "message": "未找到编号为 UIC-9999 的 UI 用例，请确认编号（可在用例列表查看）。"},
    )
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_CASE_EDIT_TOOL_NAME].handler(UiCaseEditInput(caseCode="UIC-9999", instruction="改"))
    )
    assert result["ok"] is False
    assert result["code"] == "not_found"
    assert "未找到编号" in result["message"]
    # 目标用例不存在时不进入模型步与落库
    assert [action for action, _ in invoker.calls] == ["ai/prepare-edit"]


def test_ui_case_edit_parse_failure_readable() -> None:
    invoker = FakeInvoker(default_results())
    invoker.set(
        "ai/parse-edit",
        {"ok": False, "code": "ai_output_invalid", "message": "第 2 步定位策略不在白名单：jquery。"},
    )
    deps = make_deps(invoker, FakeOneShot('{"name":"x","steps":[]}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_CASE_EDIT_TOOL_NAME].handler(UiCaseEditInput(caseId="case-1", instruction="改"))
    )
    assert result["ok"] is False
    assert result["code"] == "ai_output_invalid"
    assert "白名单" in result["message"]
    assert [action for action, _ in invoker.calls] == ["ai/prepare-edit", "ai/parse-edit"]


def test_ui_case_edit_plugin_disabled_returns_readable_error() -> None:
    invoker = FakeInvoker(default_results())
    invoker.set(
        "ai/prepare-edit",
        ServiceError("plugin_not_active", "插件 'com.wharttest.ui-automation' 未启用", http_status=404),
    )
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_CASE_EDIT_TOOL_NAME].handler(UiCaseEditInput(caseId="case-1", instruction="改"))
    )
    assert result["ok"] is False
    assert "插件未启用" in result["message"]


def test_ui_run_report_latest_summary_and_truncation() -> None:
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(tools[UI_RUN_REPORT_TOOL_NAME].handler(UiRunReportInput(runId="latest")))

    assert result["ok"] is True
    assert result["run"]["runId"] == "run-9"
    assert result["run"]["runCode"] == "UIR-0007"
    assert result["run"]["status"] == "done"
    assert result["run"]["passed"] == 1 and result["run"]["failed"] == 1
    assert result["run"]["engine"] == "playwright"
    assert result["run"]["nodeName"] == "CI 测试机"
    assert result["run"]["environmentName"] == "Staging"
    assert result["resultsTotal"] == 2 and result["resultsTruncated"] is False
    passed_case, failed_case = result["cases"]
    assert passed_case["code"] == "UI-1" and passed_case["hasScreenshot"] is True and passed_case["hasTrace"] is False
    assert failed_case["hasTrace"] is True
    # 用例级 message 截断到 500 字（clean_text 超长截断带省略号）
    assert failed_case["message"].endswith("…") and len(failed_case["message"]) == 501
    assert [action for action, _ in invoker.calls] == ["runs/list", "runs/get"]
    assert invoker.calls[0][1] == {"page": 1, "pageSize": 1}


def test_ui_run_report_include_steps_details_and_step_truncation() -> None:
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(tools[UI_RUN_REPORT_TOOL_NAME].handler(UiRunReportInput(runCode="UIR-0007", includeSteps=True)))

    assert result["ok"] is True
    assert len(result["failedSteps"]) == 1
    step = result["failedSteps"][0]
    assert step["caseCode"] == "UI-2"
    assert step["stepId"] == "st-2" and step["stepNo"] == 2
    assert step["locator"] == {"strategy": "css", "value": "#old-btn"}
    # 失败步骤错误信息截断到 300 字（带省略号）
    assert step["message"].endswith("…") and len(step["message"]) == 301
    # 按 runCode 查询走 runs/list 分页解析（不在 latest 分支的 pageSize=1 调用里）
    assert invoker.calls[0][1] == {"page": 1, "pageSize": 200}
    assert invoker.calls[-1][0] == "runs/get"


def test_ui_run_report_resolves_run_code_across_pages() -> None:
    invoker = FakeInvoker(default_results())

    def paged_runs(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        page = int(payload.get("page") or 1)
        if page == 1:
            return {"items": [{"id": "run-1", "code": "UIR-0001"}], "total": 2, "page": 1, "pageSize": 200}
        return {"items": [{"id": "run-2", "code": "UIR-0007"}], "total": 2, "page": 2, "pageSize": 200}

    invoker.set("runs/list", paged_runs)
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(tools[UI_RUN_REPORT_TOOL_NAME].handler(UiRunReportInput(runCode="uir-0007")))
    assert result["ok"] is True
    assert result["run"]["runId"] == "run-9"
    pages_requested = [p[1]["page"] for p in invoker.calls if p[0] == "runs/list"]
    assert pages_requested == [1, 2]


def test_ui_run_report_requires_run_id_or_code() -> None:
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    both = _run(tools[UI_RUN_REPORT_TOOL_NAME].handler(UiRunReportInput(runId="run-9", runCode="UIR-0007")))
    neither = _run(tools[UI_RUN_REPORT_TOOL_NAME].handler(UiRunReportInput()))
    for result in (both, neither):
        assert result["ok"] is False
        assert result["code"] == "invalid_input"
    assert invoker.calls == []


def test_ui_run_report_no_runs_readable() -> None:
    invoker = FakeInvoker(default_results())
    invoker.set("runs/list", {"items": [], "total": 0})
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(tools[UI_RUN_REPORT_TOOL_NAME].handler(UiRunReportInput(runId="latest")))
    assert result["ok"] is False
    assert result["code"] == "run_not_found"
    assert "还没有 UI 自动化执行记录" in result["message"]


def test_ui_run_start_resolves_entries_and_starts_with_single_online_node() -> None:
    """编号 / ID 混合解析成插件 ID，恰好一个在线节点直接使用并按默认版本组装 runs/start。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_RUN_START_TOOL_NAME].handler(
            UiRunStartInput(
                caseCodes=["UIC-0001", "uic-2"],
                suiteCodes=["SUT-0001"],
                engine="whart-ui",
                headless=False,
                name="冒烟回归",
            )
        )
    )

    assert result["ok"] is True
    assert result["projectVersionId"] == "pv-9"
    assert result["run"]["runId"] == "run-9"
    assert result["run"]["runCode"] == "UIR-0007"
    assert result["run"]["status"] == "queued"
    assert result["run"]["engine"] == "whart-ui"
    assert result["run"]["nodeName"] == "CI 测试机"
    assert [action for action, _ in invoker.calls] == [
        "cases/list",
        "suites/list",
        "execution-nodes/list",
        "runs/start",
        "runs/node-run",
    ]
    assert invoker.calls[2][1]["listExecutionNodes"] is True
    start_payload = invoker.calls[3][1]
    assert start_payload["projectVersionId"] == "pv-9"
    assert start_payload["nodeId"] == "node-1"  # 恰好一个在线节点：直接使用
    assert start_payload["caseIds"] == ["uic-1", "uic-2"]  # 编号与 ID 混合解析
    assert start_payload["suiteIds"] == ["sut-1"]
    assert start_payload["engine"] == "whart-ui"
    assert start_payload["headless"] is False
    assert start_payload["name"] == "冒烟回归"
    assert start_payload["environmentId"] is None
    assert invoker.calls[4][1] == {"runId": "run-9", "nodeId": "node-1", "nodeRun": {"runId": "run-9"}}


def test_ui_run_start_case_code_not_found_readable() -> None:
    """编号解析不到：可读错误，且不进入节点查询与 runs/start。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_RUN_START_TOOL_NAME].handler(UiRunStartInput(caseCodes=["UIC-9999"])))
    assert result["ok"] is False
    assert result["code"] == "case_not_found"
    assert "UIC-9999" in result["message"]
    assert [action for action, _ in invoker.calls] == ["cases/list"]


def test_ui_run_start_no_online_node_readable() -> None:
    """零在线节点：可读错误并提示先接入并启动执行节点，不发起执行。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "execution-nodes/list",
        {"items": [{"nodeId": "node-2", "name": "本地节点", "status": "offline"}], "total": 1},
    )
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_RUN_START_TOOL_NAME].handler(UiRunStartInput(caseCodes=["uic-1"])))
    assert result["ok"] is False
    assert result["code"] == "node_offline"
    assert "请先接入并启动执行节点" in result["message"]
    assert "runs/start" not in [action for action, _ in invoker.calls]


def test_ui_run_start_multiple_online_nodes_returns_list_without_starting() -> None:
    """多个在线节点：不启动执行，返回在线节点清单（ID + 名称）让用户指定。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "execution-nodes/list",
        {
            "items": [
                {"nodeId": "node-1", "name": "CI 测试机", "status": "online"},
                {"nodeId": "node-2", "name": "本地节点", "status": "online"},
            ],
            "total": 2,
        },
    )
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_RUN_START_TOOL_NAME].handler(UiRunStartInput(caseCodes=["uic-1"])))
    assert result["ok"] is False
    assert result["code"] == "node_selection_required"
    assert result["onlineNodes"] == [
        {"nodeId": "node-1", "name": "CI 测试机"},
        {"nodeId": "node-2", "name": "本地节点"},
    ]
    assert "node-1" in result["message"] and "CI 测试机" in result["message"]
    assert "runs/start" not in [action for action, _ in invoker.calls]


def test_ui_run_start_explicit_node_id_skips_node_listing() -> None:
    """显式 nodeId 直接透传（宿主解析 + 插件校验在线），不再查节点列表。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_RUN_START_TOOL_NAME].handler(UiRunStartInput(caseCodes=["uic-1"], nodeId="node-2"))
    )
    assert result["ok"] is True
    assert result["nodeId"] == "node-2"
    assert [action for action, _ in invoker.calls] == ["cases/list", "runs/start", "runs/node-run"]
    assert invoker.calls[1][1]["nodeId"] == "node-2"
    assert invoker.calls[2][1] == {"runId": "run-9", "nodeId": "node-2", "nodeRun": {"runId": "run-9"}}


def test_ui_run_start_requires_case_or_suite_and_version() -> None:
    """caseCodes / suiteCodes 都为空：可读 invalid_input；没有默认版本：可读 version_required。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_RUN_START_TOOL_NAME].handler(UiRunStartInput()))
    assert result["ok"] is False
    assert result["code"] == "invalid_input"
    assert invoker.calls == []

    tools_no_version = {t.name: t for t in build_ui_automation_tools(deps=make_deps(invoker, FakeOneShot("x")))}
    result_no_version = _run(
        tools_no_version[UI_RUN_START_TOOL_NAME].handler(UiRunStartInput(caseCodes=["uic-1"]))
    )
    assert result_no_version["ok"] is False
    assert result_no_version["code"] == "version_required"
    assert "请先在顶栏选择或创建项目版本" in result_no_version["message"]
    assert invoker.calls == []


def test_ui_goal_run_success_starts_background_run() -> None:
    """恰一个在线节点直接使用：goal / nodeId / headless / maxSteps 原样进 runs/start-goal。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_GOAL_RUN_TOOL_NAME].handler(
            UiGoalRunInput(
                goal="打开登录页，用正确账号登录并验证跳转到工作台",
                environmentId="env-9",
                headless=False,
                maxSteps=40,
            )
        )
    )
    assert result["ok"] is True
    assert result["projectVersionId"] == "pv-9"
    assert result["nodeId"] == "node-1"  # 恰好一个在线节点：直接使用
    assert result["run"]["runId"] == "run-goal-1"
    assert result["run"]["runCode"] == "UIR-0008"
    assert result["run"]["status"] == "queued"
    assert result["run"]["engine"] == "whart-ui"
    assert "wharttest__ui_run_report" in result["message"]
    assert [action for action, _ in invoker.calls] == ["execution-nodes/list", "runs/start-goal", "runs/node-run"]
    payload = invoker.calls[1][1]
    assert payload["projectVersionId"] == "pv-9"
    assert payload["goal"] == "打开登录页，用正确账号登录并验证跳转到工作台"
    assert payload["nodeId"] == "node-1"
    assert payload["headless"] is False
    assert payload["environmentId"] == "env-9"
    assert payload["maxSteps"] == 40
    assert invoker.calls[2][1] == {"runId": "run-goal-1", "nodeId": "node-1", "nodeRun": {"runId": "run-goal-1"}}


def test_ui_goal_run_multiple_online_nodes_returns_list_without_starting() -> None:
    """多个在线节点：不启动执行，返回在线节点清单（nodeId + 名称）让用户指定。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "execution-nodes/list",
        {
            "items": [
                {"nodeId": "node-1", "name": "CI 测试机", "status": "online"},
                {"nodeId": "node-2", "name": "本地节点", "status": "online"},
            ],
            "total": 2,
        },
    )
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_GOAL_RUN_TOOL_NAME].handler(UiGoalRunInput(goal="打开首页看看")))
    assert result["ok"] is False
    assert result["code"] == "node_selection_required"
    assert result["onlineNodes"] == [
        {"nodeId": "node-1", "name": "CI 测试机"},
        {"nodeId": "node-2", "name": "本地节点"},
    ]
    assert "runs/start-goal" not in [action for action, _ in invoker.calls]


def test_ui_goal_run_no_online_node_readable() -> None:
    """零在线节点：可读错误「请先接入并启动执行节点」，不发起执行。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "execution-nodes/list",
        {"items": [{"nodeId": "node-2", "name": "本地节点", "status": "offline"}], "total": 1},
    )
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_GOAL_RUN_TOOL_NAME].handler(UiGoalRunInput(goal="打开首页看看")))
    assert result["ok"] is False
    assert result["code"] == "node_offline"
    assert "请先接入并启动执行节点" in result["message"]
    assert "runs/start-goal" not in [action for action, _ in invoker.calls]


def test_ui_goal_run_environment_missing_readable() -> None:
    """插件报 environment_required（whart-ui 需要环境地址）：可读错误原样透出。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "runs/start-goal",
        {
            "ok": False,
            "code": "environment_required",
            "message": "whart-ui 模型驱动引擎需要项目环境的基础地址：请先选择环境。",
        },
    )
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_GOAL_RUN_TOOL_NAME].handler(UiGoalRunInput(goal="打开首页看看")))
    assert result["ok"] is False
    assert result["code"] == "environment_required"
    assert "项目环境的基础地址" in result["message"]


def test_ui_goal_run_plugin_disabled_returns_readable_error() -> None:
    """插件未启用：invoke 派发层 plugin_not_active 翻成可读错误，不静默。"""
    invoker = FakeInvoker(default_results())
    invoker.set("runs/start-goal", ServiceError("plugin_not_active", "plugin is not active"))
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_GOAL_RUN_TOOL_NAME].handler(UiGoalRunInput(goal="打开首页看看")))
    assert result["ok"] is False
    assert result["code"] == "plugin_not_active"
    assert "插件未启用或未运行" in result["message"]


def test_ui_goal_run_requires_goal_and_version() -> None:
    """goal 清洗后为空：可读 invalid_input；没有默认版本：可读 version_required。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    blank = _run(tools[UI_GOAL_RUN_TOOL_NAME].handler(UiGoalRunInput(goal="   ")))
    assert blank["ok"] is False
    assert blank["code"] == "invalid_input"
    assert invoker.calls == []
    # pydantic 层拒绝超长目标（>2000 字）
    with pytest.raises(ValidationError):
        UiGoalRunInput(goal="甲" * 2001)
    tools_no_version = {t.name: t for t in build_ui_automation_tools(deps=make_deps(invoker, FakeOneShot("x")))}
    result = _run(tools_no_version[UI_GOAL_RUN_TOOL_NAME].handler(UiGoalRunInput(goal="打开首页看看")))
    assert result["ok"] is False
    assert result["code"] == "version_required"
    assert "请先在顶栏选择或创建项目版本" in result["message"]
    assert invoker.calls == []


def test_ui_goal_run_approval_semantics_and_spec() -> None:
    """工具规格：写 / approval=always / 「UI 自动化」分类 / 项目 MCP 可治理；默认策略下判 ASK。"""
    by_name = {item["name"]: item for item in list_builtin_tool_metadata()}
    spec = by_name[UI_GOAL_RUN_TOOL_NAME]
    assert spec["category"] == "UI 自动化"
    assert spec["projectMcpGovernable"] is True
    assert spec["approval"] == "always"
    assert spec["mode"] == "写"
    assert UI_GOAL_RUN_TOOL_NAME in UI_AUTOMATION_TOOL_NAMES
    assert UI_GOAL_RUN_TOOL_NAME in UI_AUTOMATION_WRITE_TOOL_NAMES
    decision = resolve_tool_permission(
        tool_name=UI_GOAL_RUN_TOOL_NAME,
        candidate_rule_keys=(UI_GOAL_RUN_TOOL_NAME,),
        source="platform",
        mode="写",
        tool_approval_flag="always",
        approval_config={
            "defaultPolicy": "写操作需审批",
            "rules": [],
            "lastCalledMap": {},
            "builtinTools": [
                {"name": UI_GOAL_RUN_TOOL_NAME, "category": "UI 自动化", "approval": "always", "mode": "写"},
            ],
        },
    )
    assert decision.behavior == PermissionBehavior.ASK


def test_ui_goal_generate_success_orders_prepare_model_apply() -> None:
    """t-970 生成目标：prepare-goal → 一次性模型 → apply-goal 顺序；返回目标全文与摘要。"""
    invoker = FakeInvoker(default_results())
    one_shot = FakeOneShot("打开登录页完成登录并验证跳转工作台。")
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda _t, _p: "pv-9")}
    result = _run(
        tools[UI_GOAL_GENERATE_TOOL_NAME].handler(
            UiGoalGenerateInput(caseCode="UIC-0001", instruction="重点验证错误提示")
        )
    )

    assert result["ok"] is True
    assert result["caseId"] == "uic-1"
    assert result["caseCode"] == "UIC-0001"
    assert result["goal"] == "打开登录页完成登录并验证跳转工作台。"
    assert result["replacedPrevious"] is True
    assert "已生成并保存用例 UIC-0001 的 whart-ui 执行目标" in result["message"]
    assert [action for action, _ in invoker.calls] == ["ai/prepare-goal", "ai/apply-goal"]
    prepare_payload = invoker.calls[0][1]
    assert prepare_payload["caseCode"] == "UIC-0001" and prepare_payload["caseId"] is None
    assert prepare_payload["instruction"] == "重点验证错误提示"
    apply_payload = invoker.calls[1][1]
    # 模型原始输出整体交给 apply-goal（清洗 / 校验 / 落库在 worker 侧单测覆盖）
    assert "打开登录页完成登录并验证跳转工作台。" in apply_payload["goal"]
    assert apply_payload["caseId"] == "uic-1"
    assert one_shot.prompts == [("sys-goal", "goal-prompt")]


def test_ui_goal_generate_requires_single_case_reference() -> None:
    """caseId 与 caseCode 必须二选一：都缺 / 都给都报可读错误，且不发起任何调用。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda _t, _p: "pv-9")}
    neither = _run(tools[UI_GOAL_GENERATE_TOOL_NAME].handler(UiGoalGenerateInput()))
    both = _run(tools[UI_GOAL_GENERATE_TOOL_NAME].handler(UiGoalGenerateInput(caseId="uic-1", caseCode="UIC-0001")))
    for result in (neither, both):
        assert result["ok"] is False
        assert result["code"] == "invalid_input"
        assert "二选一" in result["message"]
    assert invoker.calls == []


def test_ui_goal_generate_approval_semantics_and_spec() -> None:
    """工具规格：写 / approval=always / 「UI 自动化」分类 / 进写集合。"""
    by_name = {item["name"]: item for item in list_builtin_tool_metadata()}
    spec = by_name[UI_GOAL_GENERATE_TOOL_NAME]
    assert spec["category"] == "UI 自动化"
    assert spec["projectMcpGovernable"] is True
    assert spec["approval"] == "always"
    assert spec["mode"] == "写"
    assert UI_GOAL_GENERATE_TOOL_NAME in UI_AUTOMATION_TOOL_NAMES
    assert UI_GOAL_GENERATE_TOOL_NAME in UI_AUTOMATION_WRITE_TOOL_NAMES


def _cases_with_goal_rows() -> dict[str, Any]:
    """cases/list 回显：uic-1 有目标未过期、uic-2 无目标、uic-3 有目标但已过期、uic-4 无目标。"""
    return {
        "items": [
            {"id": "uic-1", "code": "UIC-0001", "name": "登录成功", "status": "draft", "stepCount": 2,
             "whartUiGoal": "已有目标。", "whartUiGoalStale": False},
            {"id": "uic-2", "code": "UIC-0002", "name": "无目标用例", "status": "draft", "stepCount": 1,
             "whartUiGoal": "", "whartUiGoalStale": False},
            {"id": "uic-3", "code": "UIC-0003", "name": "过期目标用例", "status": "draft", "stepCount": 1,
             "whartUiGoal": "旧目标。", "whartUiGoalStale": True},
            {"id": "uic-4", "code": "UIC-0004", "name": "套件内无目标用例", "status": "draft", "stepCount": 1,
             "whartUiGoal": "", "whartUiGoalStale": False},
        ],
        "total": 4,
    }


def test_ui_run_start_whart_ui_pregenerates_goals_for_missing_or_stale() -> None:
    """t-970：whart-ui 执行前对「无目标 / 已过期」的用例逐条预生成；有目标未过期的直接执行。"""
    invoker = FakeInvoker(default_results())
    invoker.set("cases/list", _cases_with_goal_rows())
    invoker.set(
        "suites/list",
        {"items": [{"id": "sut-1", "code": "SUT-0001", "name": "冒烟套件", "versionId": "pv-9",
                    "caseIds": ["uic-1", "uic-4"], "caseCount": 2, "stopOnFail": True}], "total": 1},
    )
    one_shot = FakeOneShot("新生成的执行目标。")
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda _t, _p: "pv-9")}
    result = _run(
        tools[UI_RUN_START_TOOL_NAME].handler(
            UiRunStartInput(caseCodes=["UIC-0001", "UIC-0003"], suiteCodes=["SUT-0001"], engine="whart-ui")
        )
    )

    assert result["ok"] is True
    # 预生成目标：uic-3（过期）与 uic-4（套件成员、无目标）；uic-1 / uic-2（不在本轮）不生成
    prepared = result["goalsPrepared"]
    assert [g["caseId"] for g in prepared] == ["uic-3", "uic-4"]
    assert [g["reason"] for g in prepared] == ["stale", "missing"]
    assert "已为 2 条缺少 / 过期目标的用例自动生成" in result["message"]
    actions = [action for action, _ in invoker.calls]
    assert actions == [
        "cases/list",
        "suites/list",
        "execution-nodes/list",
        "ai/prepare-goal",
        "ai/apply-goal",
        "ai/prepare-goal",
        "ai/apply-goal",
        "runs/start",
        "runs/node-run",
    ]
    assert invoker.calls[3][1]["caseId"] == "uic-3"
    assert invoker.calls[4][1]["caseId"] == "uic-3"
    assert invoker.calls[5][1]["caseId"] == "uic-4"
    assert invoker.calls[6][1]["caseId"] == "uic-4"
    assert len(one_shot.prompts) == 2
    assert all(prompt == "goal-prompt" for _sys, prompt in one_shot.prompts)
    # 预生成不影响 runs/start 组装
    assert invoker.calls[7][1]["engine"] == "whart-ui"
    assert invoker.calls[7][1]["caseIds"] == ["uic-1", "uic-3"]
    assert invoker.calls[8][1] == {"runId": "run-9", "nodeId": "node-1", "nodeRun": {"runId": "run-9"}}


def test_ui_run_start_whart_ui_pregen_limit_exceeded_readable() -> None:
    """单次最多为 10 条用例预生成目标：超出报可读错误，不发起执行。"""
    invoker = FakeInvoker(default_results())
    rows = {
        "items": [
            {"id": f"uic-{n}", "code": f"UIC-{n:04d}", "name": f"用例{n}", "status": "draft",
             "stepCount": 1, "whartUiGoal": "", "whartUiGoalStale": False}
            for n in range(1, 12)
        ],
        "total": 11,
    }
    invoker.set("cases/list", rows)
    deps = make_deps(invoker, FakeOneShot("目标"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda _t, _p: "pv-9")}
    result = _run(
        tools[UI_RUN_START_TOOL_NAME].handler(
            UiRunStartInput(caseCodes=[f"UIC-{n:04d}" for n in range(1, 12)], engine="whart-ui")
        )
    )
    assert result["ok"] is False
    assert result["code"] == "goal_pregen_too_many"
    assert "单次最多自动生成 10 条" in result["message"]
    assert "runs/start" not in [action for action, _ in invoker.calls]


def test_ui_run_start_playwright_engine_skips_pregeneration() -> None:
    """playwright 引擎不做目标预生成（缺目标也不生成），行为与既有链路一致。"""
    invoker = FakeInvoker(default_results())
    invoker.set("cases/list", _cases_with_goal_rows())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda _t, _p: "pv-9")}
    result = _run(
        tools[UI_RUN_START_TOOL_NAME].handler(UiRunStartInput(caseCodes=["UIC-0002"], nodeId="node-1"))
    )
    assert result["ok"] is True
    actions = [action for action, _ in invoker.calls]
    assert "ai/prepare-goal" not in actions and "ai/apply-goal" not in actions
    assert result["goalsPrepared"] == []
    assert actions == ["cases/list", "runs/start", "runs/node-run"]


# ---------- WHTEST-1533 回归：目标预生成总时间预算与部分结果口径 ----------


def test_whattest_1533_pregen_budget_returns_partial_and_still_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """WHTEST-1533：预生成超总时间预算即停，返回部分摘要并照常发起执行（不再整体报错）。

    预算被打到极小：第一条用例进入生成后在模型调用上超时（prepare-goal 已调用、apply-goal
    未落库），第二条在预算耗尽检查处直接记 pending——两条都进 goalsPending，执行照常发起。
    """
    monkeypatch.setattr("wharttest_ai.ui_automation_tools.UI_GOAL_PREGEN_BUDGET_SECONDS", 0.05)
    invoker = FakeInvoker(default_results())
    invoker.set("cases/list", _cases_with_goal_rows())
    one_shot = SlowOneShot("新生成的执行目标。", delay_from_call=1, delay_seconds=0.3)
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda _t, _p: "pv-9")}
    result = _run(
        tools[UI_RUN_START_TOOL_NAME].handler(
            UiRunStartInput(caseCodes=["UIC-0002", "UIC-0003"], engine="whart-ui")
        )
    )
    assert result["ok"] is True, result
    assert result["goalsPrepared"] == []
    assert [g["caseId"] for g in result["goalsPending"]] == ["uic-2", "uic-3"]
    assert result["goalsFailed"] == []
    actions = [action for action, _ in invoker.calls]
    assert actions[-2:] == ["runs/start", "runs/node-run"], actions
    assert actions.count("ai/prepare-goal") == 1 and "ai/apply-goal" not in actions
    assert "目标预生成达到总时间预算" in result["message"]


def test_whattest_1533_pregen_single_failure_returns_partial_and_still_starts() -> None:
    """WHTEST-1533：单条生成失败不再整笔报错——失败在案，执行仍按既有链路兜底发起。"""
    invoker = FakeInvoker(default_results())
    invoker.set("cases/list", _cases_with_goal_rows())
    invoker.set("ai/prepare-goal", RuntimeError("worker down"))
    deps = make_deps(invoker, FakeOneShot("目标"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda _t, _p: "pv-9")}
    result = _run(
        tools[UI_RUN_START_TOOL_NAME].handler(
            UiRunStartInput(caseCodes=["UIC-0002", "UIC-0003"], engine="whart-ui")
        )
    )
    assert result["ok"] is True, result
    assert result["goalsPrepared"] == [] and result["goalsPending"] == []
    assert [g["caseId"] for g in result["goalsFailed"]] == ["uic-2", "uic-3"]
    assert all(g["code"] == "plugin_unreachable" for g in result["goalsFailed"])
    actions = [action for action, _ in invoker.calls]
    assert actions[-2:] == ["runs/start", "runs/node-run"], actions
    assert "另有 2 条用例目标自动生成失败" in result["message"]


def test_ui_run_start_node_run_failure_cancels_and_finalizes() -> None:
    """runs/node-run 触发失败时，自动取消并收尾刚创建的 queued 记录，不留悬空排队。"""
    invoker = FakeInvoker(default_results())
    invoker.set("runs/node-run", ServiceError("node_run_gateway_missing", "gateway missing"))
    invoker.set("runs/node-finalize", {"finished": True})
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_RUN_START_TOOL_NAME].handler(UiRunStartInput(caseCodes=["uic-1"], nodeId="node-1"))
    )
    assert result["ok"] is False
    assert [action for action, _ in invoker.calls] == [
        "cases/list",
        "runs/start",
        "runs/node-run",
        "runs/cancel",
        "runs/node-finalize",
    ]


def test_ui_goal_run_node_run_failure_cancels_and_finalizes() -> None:
    """runs/start-goal 后触发 runs/node-run 失败时，同样自动取消并收尾 queued 记录。"""
    invoker = FakeInvoker(default_results())
    invoker.set("runs/node-run", ServiceError("node_run_gateway_missing", "gateway missing"))
    invoker.set("runs/node-finalize", {"finished": True})
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_GOAL_RUN_TOOL_NAME].handler(
            UiGoalRunInput(goal="打开首页并校验标题", nodeId="node-1", environmentId="env-9")
        )
    )
    assert result["ok"] is False
    assert [action for action, _ in invoker.calls] == [
        "runs/start-goal",
        "runs/node-run",
        "runs/cancel",
        "runs/node-finalize",
    ]


def test_ui_run_cancel_by_code_resolves_and_cancels() -> None:
    """runCode 分页解析成 runId 后调 runs/cancel，返回取消结果。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(tools[UI_RUN_CANCEL_TOOL_NAME].handler(UiRunCancelInput(runCode="UIR-0007")))
    assert result["ok"] is True
    assert result["run"]["runId"] == "run-9"
    assert result["run"]["runCode"] == "UIR-0007"
    assert result["run"]["status"] == "cancelled"
    assert "取消" in result["message"]
    assert [action for action, _ in invoker.calls] == ["runs/list", "runs/cancel"]
    assert invoker.calls[-1][1] == {"runId": "run-9"}


def test_ui_run_cancel_requires_run_id_or_code() -> None:
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    both = _run(
        tools[UI_RUN_CANCEL_TOOL_NAME].handler(UiRunCancelInput(runId="run-9", runCode="UIR-0007"))
    )
    neither = _run(tools[UI_RUN_CANCEL_TOOL_NAME].handler(UiRunCancelInput()))
    for result in (both, neither):
        assert result["ok"] is False
        assert result["code"] == "invalid_input"
    assert invoker.calls == []


def test_ui_run_cancel_finished_run_readable() -> None:
    """已结束的执行：插件 invalid_state 可读错误原样透出。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "runs/cancel",
        {"ok": False, "code": "invalid_state", "message": "该执行已结束，不能取消。"},
    )
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(tools[UI_RUN_CANCEL_TOOL_NAME].handler(UiRunCancelInput(runId="run-9")))
    assert result["ok"] is False
    assert result["code"] == "invalid_state"
    assert "该执行已结束" in result["message"]


def test_ui_suite_save_creates_when_name_absent() -> None:
    """同名套件不存在：suites/create 建套件，用例编号解析为 ID，stopOnFail 显式落值。"""
    invoker = FakeInvoker(default_results())
    invoker.set("suites/list", {"items": [], "total": 0})
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_SUITE_SAVE_TOOL_NAME].handler(
            UiSuiteSaveInput(name="回归套件", caseCodes=["UIC-0001", "uic-2"], stopOnFail=True)
        )
    )
    assert result["ok"] is True
    assert result["action"] == "created"
    assert result["suite"]["suiteId"] == "sut-2"
    assert result["suite"]["suiteCode"] == "SUT-0002"
    assert result["suite"]["caseCount"] == 2
    assert result["suite"]["stopOnFail"] is True
    assert [action for action, _ in invoker.calls] == ["cases/list", "suites/list", "suites/create"]
    create_payload = invoker.calls[-1][1]
    assert create_payload["projectVersionId"] == "pv-9"
    assert create_payload["name"] == "回归套件"
    assert create_payload["caseIds"] == ["uic-1", "uic-2"]
    assert create_payload["stopOnFail"] is True


def test_ui_suite_save_updates_same_name_and_inherits_stop_on_fail() -> None:
    """同名套件已存在：suites/update 整体覆盖用例清单；stopOnFail 缺省沿用现有值（不传不覆盖）。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_SUITE_SAVE_TOOL_NAME].handler(
            UiSuiteSaveInput(name="冒烟套件", caseCodes=["UIC-0001", "uic-2"])
        )
    )
    assert result["ok"] is True
    assert result["action"] == "updated"
    assert result["suite"]["suiteId"] == "sut-1"
    assert result["suite"]["caseCount"] == 2
    assert [action for action, _ in invoker.calls] == ["cases/list", "suites/list", "suites/update"]
    update_payload = invoker.calls[-1][1]
    assert update_payload["id"] == "sut-1"
    assert update_payload["name"] == "冒烟套件"
    assert update_payload["caseIds"] == ["uic-1", "uic-2"]
    assert "stopOnFail" not in update_payload  # 继承规则：缺省沿用套件现有值


def test_ui_suite_save_ambiguous_same_name_readable() -> None:
    """当前版本内存在多个同名套件：可读歧义错误，不创建也不更新。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "suites/list",
        {
            "items": [
                {"id": "sut-1", "code": "SUT-0001", "name": "回归套件"},
                {"id": "sut-9", "code": "SUT-0009", "name": "回归套件"},
            ],
            "total": 2,
        },
    )
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_SUITE_SAVE_TOOL_NAME].handler(UiSuiteSaveInput(name="回归套件", caseCodes=["uic-1"]))
    )
    assert result["ok"] is False
    assert result["code"] == "suite_ambiguous"
    assert "同名套件" in result["message"]
    assert [action for action, _ in invoker.calls] == ["cases/list", "suites/list"]


def test_ui_suite_save_requires_version_and_case_entries() -> None:
    """没有默认版本：可读 version_required，不做任何解析与创建。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(
        tools[UI_SUITE_SAVE_TOOL_NAME].handler(UiSuiteSaveInput(name="回归套件", caseCodes=["uic-1"]))
    )
    assert result["ok"] is False
    assert result["code"] == "version_required"
    assert invoker.calls == []


def test_ui_case_duplicate_default_and_new_name() -> None:
    """缺省沿用插件复制命名（原名称（副本））；显式 newName 时复制后立即改名。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}

    default_named = _run(
        tools[UI_CASE_DUPLICATE_TOOL_NAME].handler(UiCaseDuplicateInput(caseCode="UIC-0001"))
    )
    assert default_named["ok"] is True
    assert default_named["renamed"] is False
    assert default_named["case"]["caseId"] == "uic-3"
    assert default_named["case"]["caseCode"] == "UIC-0003"
    assert default_named["case"]["name"] == "登录成功（副本）"
    assert default_named["case"]["stepCount"] == 2
    assert [action for action, _ in invoker.calls] == ["cases/list", "cases/duplicate"]
    assert invoker.calls[-1][1] == {"id": "uic-1", "language": "zh"}

    renamed_invoker = FakeInvoker(default_results())
    renamed_deps = make_deps(renamed_invoker, FakeOneShot("x"))
    renamed_tools = {
        t.name: t for t in build_ui_automation_tools(deps=renamed_deps)
    }
    renamed = _run(
        renamed_tools[UI_CASE_DUPLICATE_TOOL_NAME].handler(
            UiCaseDuplicateInput(caseId="uic-1", newName="登录-改")
        )
    )
    assert renamed["ok"] is True
    assert renamed["renamed"] is True
    assert renamed["case"]["caseId"] == "uic-3"
    assert renamed["case"]["name"] == "登录-改"
    assert [action for action, _ in renamed_invoker.calls] == ["cases/duplicate", "cases/update"]
    assert renamed_invoker.calls[-1][1] == {
        "id": "uic-3",
        "name": "登录-改",
        "language": "zh",
    }


def test_ui_case_duplicate_requires_exactly_one_case_target() -> None:
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    both = _run(
        tools[UI_CASE_DUPLICATE_TOOL_NAME].handler(
            UiCaseDuplicateInput(caseId="uic-1", caseCode="UIC-0001")
        )
    )
    neither = _run(tools[UI_CASE_DUPLICATE_TOOL_NAME].handler(UiCaseDuplicateInput()))
    for result in (both, neither):
        assert result["ok"] is False
        assert result["code"] == "invalid_input"
    assert invoker.calls == []


def test_requirement_generate_batches_per_module_and_applies_selected() -> None:
    invoker = FakeInvoker(default_results())
    one_shot = FakeOneShot([MODEL_OUTPUT_SPLIT, MODEL_OUTPUT_SPLIT])
    deps = make_deps(invoker, one_shot)
    invoker._extra_split_parse = [split_parse_result("登录"), split_parse_result("订单")]
    tools = {t.name: t for t in build_requirement_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(RequirementGenerateInput(content="# 登录\n需求正文")))

    assert result["ok"] is True
    # t-1180 逐批入库：每批落库一次（stub 每批 apply 回 1 条），聚合出 2 条
    assert result["createdRequirementCount"] == 2
    actions = [action for action, _ in invoker.calls]
    assert actions[0] == "documents/list"
    assert actions[1] == "documents/import"
    # WHTEST-1329：全部批次落完后再串一次 requirements/list 回读清单（把条目 id / code 对回 chosen）
    assert actions[-1] == "requirements/list"
    # 整份提示词 + 2 个模块批次（每批 prepare + parse 两次动作）
    assert actions.count("ai/prepare-split") == 5
    # t-1180：逐批入库——拆完一个模块立即 apply 一个模块（不再攒齐最后一次性写）
    apply_calls = [(action, payload) for action, payload in invoker.calls if action == "modules/apply-ai-split"]
    assert len(apply_calls) == 2
    assert [m["name"] for m in apply_calls[0][1]["modules"]] == ["登录"]
    assert [m["name"] for m in apply_calls[1][1]["modules"]] == ["订单"]
    for _action, apply_payload in apply_calls:
        assert apply_payload["createRequirements"] is True
    # 源文档落在导入动作里：内容可追溯
    import_action = invoker.calls[1]
    assert import_action[0] == "documents/import"
    assert import_action[1]["projectVersionId"] == "pv-9"
    # 提示词对齐结构化变更标记：每批模型调用的 system prompt 都带附件
    assert len(one_shot.prompts) == 2
    for system_prompt, _prompt in one_shot.prompts:
        assert "changeType" in system_prompt
        assert "impactedReqCode" in system_prompt
        assert "严禁把" in system_prompt


def test_requirement_generate_batch_failure_reports_batch_index() -> None:
    results = default_results()
    results["ai/prepare-split"] = {
        "mode": "full",
        "versionId": "dver-1",
        "targetModules": ["登录", "订单"],
        "targetModuleIds": ["mod-1", "mod-2"],
        "systemPrompt": "sys",
        "prompt": "user-prompt",
    }
    invoker = FakeInvoker(results)
    one_shot = FakeOneShot(["第一批输出", "第二批输出"])
    deps = make_deps(invoker, one_shot)
    invoker._extra_split_parse = [split_parse_result("登录")]
    # 第二批解析失败：批量动作返回 ok:False（worker 的确定性解析错误形状）
    original_call = FakeInvoker.__call__

    async def failing_call(self, plugin_id, action, payload, *, project_id, method="POST"):
        if action == "ai/prepare-split" and payload.get("parseRawText") is not None and len(self.calls) > 4:
            return {"ok": False, "code": "ai_output_invalid", "message": "模型返回缺少 modules 数组。"}
        return await original_call(self, plugin_id, action, payload, project_id=project_id, method=method)

    FakeInvoker.__call__ = failing_call  # type: ignore[method-assign]
    try:
        tools = {t.name: t for t in build_requirement_tools(deps=deps)}
        result = _run(tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(RequirementGenerateInput(content="内容")))
    finally:
        # 类级补丁必须恢复：否则污染同 worker 里后续用例的 FakeInvoker
        FakeInvoker.__call__ = original_call  # type: ignore[method-assign]
    # t-1180 逐批入库：第 2 批失败不再作废已入库的第 1 批——整体转「部分成功」如实报告。
    assert result["ok"] is True
    assert result["partialSuccess"] is True
    assert result["createdRequirementCount"] == 1, "只有第 1 批入库"
    apply_calls = [(action, payload) for action, payload in invoker.calls if action == "modules/apply-ai-split"]
    assert len(apply_calls) == 1, "失败批次不落库，已入库批次各自落库"
    assert [m["name"] for m in apply_calls[0][1]["modules"]] == ["登录"]
    # 失败的第几批与原因 + 已入库模块 + 续跑方式都在 message / warnings 里如实报告
    assert "第 2/2 批" in result["message"]
    assert "模型返回缺少 modules 数组" in result["message"]
    assert "「登录」（1 条）" in result["message"]
    assert "未入库模块：订单" in result["message"]
    assert "幂等" in result["message"], "续跑方式说明 modified 按编号幂等更新不重复"
    assert any("部分成功" in w and "第 2/2 批" in w for w in result["warnings"])



def test_requirement_generate_partial_failure_keeps_first_two_batches() -> None:
    """t-1180 回归：批 3 失败时批 1-2 已入库——部分成功报告 + 已入库批次不作废。"""
    results = default_results()
    results["ai/prepare-split"] = {
        "mode": "full",
        "versionId": "dver-1",
        "targetModules": ["登录", "订单", "用户"],
        "targetModuleIds": ["mod-1", "mod-2", "mod-3"],
        "systemPrompt": "sys",
        "prompt": "user-prompt",
    }
    results["modules/apply-ai-split"] = {
        "createdModules": [],
        "createdModuleCount": 0,
        "createdRequirementCount": 2,
        "updatedRequirementCount": 0,
        "archivedRequirementCount": 0,
    }
    invoker = FakeInvoker(results)
    one_shot = FakeOneShot(["批1输出", "批2输出", "批3输出"])
    deps = make_deps(invoker, one_shot)
    invoker._extra_split_parse = [
        split_parse_result("登录"),
        split_parse_result("订单"),
        split_parse_result("用户"),
    ]
    original_call = FakeInvoker.__call__

    async def failing_call(self, plugin_id, action, payload, *, project_id, method="POST"):
        # 批 3（用户）解析失败：按 moduleId 精确命中，不影响前两批
        if (
            action == "ai/prepare-split"
            and payload.get("parseRawText") is not None
            and payload.get("moduleId") == "mod-3"
        ):
            return {"ok": False, "code": "llm_error", "message": "模型输出不可解析。"}
        return await original_call(self, plugin_id, action, payload, project_id=project_id, method=method)

    FakeInvoker.__call__ = failing_call  # type: ignore[method-assign]
    try:
        tools = {t.name: t for t in build_requirement_tools(deps=deps)}
        result = _run(tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(RequirementGenerateInput(content="内容")))
    finally:
        FakeInvoker.__call__ = original_call  # type: ignore[method-assign]

    # 批 1-2 已入库（每批一次 apply），批 3 不落库
    apply_calls = [(action, payload) for action, payload in invoker.calls if action == "modules/apply-ai-split"]
    assert len(apply_calls) == 2
    assert [m["name"] for m in apply_calls[0][1]["modules"]] == ["登录"]
    assert [m["name"] for m in apply_calls[1][1]["modules"]] == ["订单"]
    assert result["ok"] is True
    assert result["partialSuccess"] is True
    assert result["createdRequirementCount"] == 4, "两批 × 每批 2 条（stub 口径）聚合"
    # 如实报告：已入库模块（条数）、失败的第几批与原因、剩余模块续跑方式
    assert "部分成功" in result["message"]
    assert "「登录」（2 条）" in result["message"] and "「订单」（2 条）" in result["message"]
    assert "第 3/3 批" in result["message"] and "模型输出不可解析" in result["message"]
    assert "未入库模块：用户" in result["message"]
    assert "幂等" in result["message"]
    assert any("部分成功" in w and "第 3/3 批" in w for w in result["warnings"])


def test_requirement_generate_resume_applies_only_remaining_modules() -> None:
    """t-1180 回归：部分成功后限定模块范围续跑——只补拆未入库模块，已入库模块绝不重复落库。"""
    results = default_results()
    results["ai/prepare-split"] = {
        "mode": "auto",
        "versionId": "dver-1",
        "documentName": "PRD",
        "targetModules": ["登录", "订单"],
        "targetModuleIds": ["mod-1", "mod-2"],
        "systemPrompt": "sys",
        "prompt": "user-prompt",
    }
    invoker = FakeInvoker(results)
    one_shot = FakeOneShot([MODEL_OUTPUT_SPLIT])
    deps = make_deps(invoker, one_shot)
    invoker._extra_split_parse = [split_parse_result("订单")]
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(
            RequirementGenerateInput(documentId="doc-42", moduleIds=["mod-2"])
        )
    )

    assert result["ok"] is True
    assert "partialSuccess" not in result, "续跑全部成功，不带部分成功标记"
    # 续跑只发了订单一个模块的 apply：登录不会被再次落库（无重复需求）
    apply_calls = [(action, payload) for action, payload in invoker.calls if action == "modules/apply-ai-split"]
    assert len(apply_calls) == 1
    assert [m["name"] for m in apply_calls[0][1]["modules"]] == ["订单"]
    apply_modules_seen = [m["name"] for _a, payload in apply_calls for m in payload["modules"]]
    assert "登录" not in apply_modules_seen, "已入库模块不再出现在任何 apply 载荷里"
    batch_prep_calls = [
        c[1]
        for c in invoker.calls
        if c[0] == "ai/prepare-split"
        and c[1].get("moduleId")
        and c[1].get("parseRawText") is None
    ]
    assert [c["moduleId"] for c in batch_prep_calls] == ["mod-2"], "限定模块范围只拆剩余模块"


def test_requirement_view_get_detail_list_and_not_found() -> None:
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    detail = _run(tools[REQUIREMENT_VIEW_TOOL_NAME].handler(RequirementViewInput(id="req-1")))
    assert detail["ok"] is True
    assert detail["requirement"]["code"] == "REQ-1"
    assert detail["requirement"]["acceptanceCriteria"] == ["输入手机号"]
    # t-1119：详情返回 changeTag 徽标 + 拆解来源文档修订版（空串表示早期数据未记录）
    assert detail["requirement"]["changeTag"] == "modified"
    assert detail["requirement"]["documentId"] == "doc-1"
    assert detail["requirement"]["docVersionId"] == "dver-2"
    assert detail["requirement"]["docVersionLabel"] == "V2"

    listing = _run(tools[REQUIREMENT_VIEW_TOOL_NAME].handler(RequirementViewInput(keyword="登录")))
    assert listing["ok"] is True
    assert listing["total"] == 1
    assert listing["items"][0]["moduleName"] == "登录"
    assert listing["items"][0]["changeTag"] == "modified"
    assert listing["items"][0]["docVersionId"] == "dver-2"
    assert listing["items"][0]["docVersionLabel"] == "V2"

    invoker.set(
        "requirements/get",
        {"ok": False, "code": "requirement_not_found", "message": "需求条目不存在。"},
    )
    missing = _run(tools[REQUIREMENT_VIEW_TOOL_NAME].handler(RequirementViewInput(id="req-404")))
    assert missing["ok"] is False
    assert missing["code"] == "requirement_not_found"


def test_requirement_edit_passes_whitelist_and_surfaces_validation_error() -> None:
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_EDIT_TOOL_NAME].handler(
            RequirementEditInput(
                id="req-1",
                title="改后标题",
                priority="P0",
                acceptanceCriteria="第一行\n第二行",
                changeTag="modified",
            )
        )
    )
    assert result["ok"] is True
    assert result["updatedFields"] == ["acceptanceCriteria", "changeTag", "priority", "title"]
    payload = invoker.calls[-1][1]
    assert payload["id"] == "req-1"
    assert payload["acceptanceCriteria"] == ["第一行", "第二行"]
    assert payload["changeTag"] == "modified"
    assert "owner" not in payload

    invoker.set(
        "requirements/update",
        {"ok": False, "code": "invalid_priority", "message": "优先级必须为 P0 / P1 / P2。"},
    )
    failed = _run(
        tools[REQUIREMENT_EDIT_TOOL_NAME].handler(RequirementEditInput(id="req-1", priority="P9", changeTag="new"))
    )
    assert failed["ok"] is False
    assert failed["code"] == "invalid_priority"

    invoker.set(
        "requirements/update",
        {"ok": False, "code": "invalid_priority", "message": "优先级必须为 P0 / P1 / P2。"},
    )
    # t-1119：缺 changeTag 的构造直接被 schema 拒绝（必填，报错文案可读）
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as exc_missing:
        RequirementEditInput(id="req-1", priority="P9")
    assert "编辑需求点必须声明变更类型 changeTag" in str(exc_missing.value)


def test_requirement_review_view_without_report_and_with_report() -> None:
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    empty = _run(tools[REQUIREMENT_REVIEW_VIEW_TOOL_NAME].handler(RequirementReviewViewInput(documentId="doc-1")))
    assert empty["ok"] is True
    assert empty["hasReview"] is False
    assert "暂无评审报告" in empty["message"]

    invoker.set(
        "documents/review/get",
        {
            "document": {"id": "doc-1", "name": "PRD"},
            "review": {
                "id": "review-1",
                "score": 82,
                "aiConclusion": "总体完整" * 200,
                "aiSummary": "摘要",
                "status": "approved",
                "modelName": "mock",
                "docVersionLabel": "V1",
                "checklist": [{"item": "验收标准", "status": "pass"}],
            },
            "issues": [{"code": "IS-1", "title": "缺验收标准", "severity": "medium", "state": "open"}],
            "history": [],
        },
    )
    report = _run(tools[REQUIREMENT_REVIEW_VIEW_TOOL_NAME].handler(RequirementReviewViewInput(documentId="doc-1")))
    assert report["ok"] is True
    assert report["hasReview"] is True
    assert report["score"] == 82
    assert report["issuesTotal"] == 1
    assert report["checklist"][0]["item"] == "验收标准"
    assert report["truncated"] is True  # 过长结论截断并注明


def test_requirement_review_generate_saves_report() -> None:
    invoker = FakeInvoker(default_results())
    one_shot = FakeOneShot("评审正文")
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_REVIEW_GENERATE_TOOL_NAME].handler(
            RequirementReviewGenerateInput(documentId="doc-1")
        )
    )
    assert result["ok"] is True
    assert result["score"] == 82
    assert result["issueCount"] == 1
    actions = [action for action, _ in invoker.calls]
    # t-1135：评审工具开跑前先尽力而为查一次 review_job 转交占位（通道失败不拦评审）
    assert actions == ["ai/page-runs", "ai/prepare-doc-review", "documents/review/apply-ai"]
    apply_payload = invoker.calls[-1][1]
    assert apply_payload["rawText"] == "评审正文"
    assert apply_payload["documentId"] == "doc-1"


def test_requirement_review_generate_chains_dedupe_after_apply() -> None:
    """问题 ≥ 2 条时 apply 后串同一去重动作链：prepare → 一次性模型 → parse 落库，返回去重后清单。"""
    results = default_results()
    results["documents/review/apply-ai"] = {
        "review": {"id": "review-1", "score": 82, "aiConclusion": "总体完整，存在重复问题", "aiSummary": "摘要"},
        "issues": [
            {"code": "IS-1", "title": "口径矛盾", "severity": "medium", "state": "open"},
            {"code": "IS-2", "title": "口径矛盾（补充）", "severity": "high", "state": "open"},
        ],
    }
    results["ai/prepare-doc-dedupe"] = {
        "documentId": "doc-1",
        "documentName": "PRD",
        "systemPrompt": "dedupe-sys",
        "prompt": "dedupe-user",
    }
    results["ai/parse-doc-dedupe"] = {
        "ok": True,
        "documentId": "doc-1",
        "review": {"id": "review-1"},
        "issues": [{"code": "IS-1"}, {"code": "IS-2"}],
        "issuesView": [{"code": "IS-1", "title": "口径矛盾", "severity": "high"}],
        "mergedCount": 1,
    }
    invoker = FakeInvoker(results)
    one_shot = FakeOneShot(["评审正文", '{"groups":[]}'])
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_REVIEW_GENERATE_TOOL_NAME].handler(
            RequirementReviewGenerateInput(documentId="doc-1")
        )
    )
    assert result["ok"] is True
    actions = [action for action, _ in invoker.calls]
    assert actions == [
        "ai/page-runs",
        "ai/prepare-doc-review",
        "documents/review/apply-ai",
        "ai/prepare-doc-dedupe",
        "ai/parse-doc-dedupe",
    ]
    # 去重那次一次性模型调用用的就是 prepare-doc-dedupe 的提示词
    assert one_shot.prompts[-1] == ("dedupe-sys", "dedupe-user")
    assert result["issueCount"] == 1
    assert result["dedupedIssueCount"] == 1
    assert result["mergedIssueCount"] == 1
    assert result["issues"][0]["code"] == "IS-1"
    assert "已按根因合并 1 条重复问题" in result["message"]


def test_requirement_review_generate_dedupe_failure_degrades_to_raw_list() -> None:
    """去重是末位增强步骤：失败不回滚已落库报告，按未去重清单返回且不串 parse。"""
    results = default_results()
    results["documents/review/apply-ai"] = {
        "review": {"id": "review-1", "score": 82, "aiConclusion": "总体完整", "aiSummary": "摘要"},
        "issues": [
            {"code": "IS-1", "title": "问题一", "severity": "medium", "state": "open"},
            {"code": "IS-2", "title": "问题二", "severity": "low", "state": "open"},
        ],
    }
    results["ai/prepare-doc-dedupe"] = {
        "ok": False,
        "code": "review_not_found",
        "message": "该文档尚未生成评审报告，无法去重。",
    }
    invoker = FakeInvoker(results)
    one_shot = FakeOneShot("评审正文")
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_REVIEW_GENERATE_TOOL_NAME].handler(
            RequirementReviewGenerateInput(documentId="doc-1")
        )
    )
    assert result["ok"] is True
    actions = [action for action, _ in invoker.calls]
    assert "ai/prepare-doc-dedupe" in actions and "ai/parse-doc-dedupe" not in actions
    assert result["issueCount"] == 2
    assert result["dedupedIssueCount"] is None
    assert result["mergedIssueCount"] is None
    assert "已按根因合并" not in result["message"]


def test_requirement_code_compare_and_diff_analysis_save_results() -> None:
    invoker = FakeInvoker(default_results())
    one_shot = FakeOneShot(["对照正文", "差异正文"])
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    compare = _run(
        tools[REQUIREMENT_CODE_COMPARE_TOOL_NAME].handler(
            RequirementCodeCompareInput(documentId="doc-1")
        )
    )
    assert compare["ok"] is True
    assert compare["coverageRate"] == 80
    assert compare["impactedCount"] == 1
    assert compare["matchedCount"] == 2
    # 占位行接管（WHTEST-2396/2399/2403）后终态回写排在落库之后，按动作名取最后一笔。
    align_save = [p for a, p in invoker.calls if a == "compare/align/save"][-1]
    assert align_save["rawText"] == "对照正文"

    diff = _run(
        tools[REQUIREMENT_DIFF_ANALYSIS_TOOL_NAME].handler(
            RequirementDiffAnalysisInput(documentId="doc-1")
        )
    )
    assert diff["ok"] is True
    assert diff["fromVersionLabel"] == "V1"
    assert diff["toVersionLabel"] == "V2"
    assert diff["analysis"]["text"].startswith("两版差异")
    assert [a for a, _ in invoker.calls][-1] == "ai/page-run-save"  # 收尾是占位行终态回写
    assert [p for a, p in invoker.calls if a == "compare/doc-diff/save"][-1]["text"] == "差异正文"


def _run(coro: Any) -> dict[str, Any]:
    import asyncio

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ---------- t-912：结构化变更标记（原地更新 + 标题去污染） ----------


def test_strip_title_marker_suffix_variants() -> None:
    """标题尾部「（…修改/新增…）」标记后缀各变体剥离；非标记括号与纯标记标题不动。"""
    cases = [
        ("删除任务回收站机制（FR-T-05 · 修改）", "删除任务回收站机制"),
        ("登录（修改）", "登录"),
        ("登录 (REQ-12 · added)", "登录"),
        ("登录 (modified)", "登录"),
        ("登录（新增）", "登录"),
        ("登录（FR-T-05 · 修改）(added)", "登录"),
        ("登录（含验证码）", "登录（含验证码）"),
        ("账号体系更新说明", "账号体系更新说明"),
        ("（修改）", "（修改）"),
        ("", ""),
        ("  登录（修改）  ", "登录"),
    ]
    for source, want in cases:
        assert _strip_title_marker_suffix(source) == want, source


def test_requirement_generate_regeneration_updates_in_place() -> None:
    """重复生成走 upload-version + 增量拆解：modified 候选透传 impactedReqId 并原地更新。"""
    results = default_results()
    results["documents/list"] = {"items": [{"id": "doc-9", "name": "AI 生成需求"}]}
    results["documents/upload-version"] = {
        "document": {"id": "doc-9", "name": "AI 生成需求"},
        "versionId": "dver-2",
    }
    results["ai/prepare-split"] = {
        "mode": "incremental",
        "versionId": "dver-2",
        "documentName": "AI 生成需求",
        "targetModules": ["登录", "订单"],
        "targetModuleIds": ["mod-1", "mod-2"],
        "systemPrompt": "sys",
        "prompt": "user-prompt",
    }
    invoker = FakeInvoker(results)
    one_shot = FakeOneShot([MODEL_OUTPUT_SPLIT, MODEL_OUTPUT_SPLIT])
    deps = make_deps(invoker, one_shot)
    invoker._extra_split_parse = [
        split_parse_result(
            "登录",
            change_marks={
                "changeType": "modified",
                "impactedReqId": "req-9",
                "impactedReqCode": "REQ-9",
                "changeSummary": "回收站改为 7 天延迟清除",
                # 模型不听话把标记写进标题：入库前必须剥掉
                "title": "删除任务回收站机制（FR-T-05 · 修改）",
            },
        ),
        split_parse_result("订单"),
    ]
    tools = {t.name: t for t in build_requirement_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(RequirementGenerateInput(content="# 登录\n需求正文")))

    assert result["ok"] is True
    assert result["regenerated"] is True
    assert result["updatedRequirementCount"] == 0  # worker 桩返回 0，字段必须透出（逐批聚合）
    actions = [action for action, _ in invoker.calls]
    assert actions[0] == "documents/list"
    assert actions[1] == "documents/upload-version"
    upload_payload = invoker.calls[1][1]
    assert upload_payload["documentId"] == "doc-9"
    assert upload_payload["versionLabel"] == ""
    assert invoker.calls[2][1]["mode"] == "auto"
    # WHTEST-1329：全部批次落完后再串一次 requirements/list 回读清单
    assert actions[-1] == "requirements/list"
    # t-1180 逐批入库：每个模块一批、一批一次 apply（第一批 modified，第二批 added）
    apply_calls = [(action, payload) for action, payload in invoker.calls if action == "modules/apply-ai-split"]
    assert len(apply_calls) == 2
    modified = apply_calls[0][1]["modules"][0]["requirements"][0]
    # 标题去污染 + 结构化变更字段透传（impactedReqId 由插件解析层按编号映射，工具原样带过）
    assert modified["title"] == "删除任务回收站机制"
    assert modified["changeType"] == "modified"
    assert modified["impactedReqId"] == "req-9"
    assert modified["impactedReqCode"] == "REQ-9"
    assert modified["changeSummary"] == "回收站改为 7 天延迟清除"
    added = apply_calls[1][1]["modules"][0]["requirements"][0]
    assert added["changeType"] == "added"
    assert added["impactedReqId"] == ""
    # 提示词附件（结构化变更说明 + 禁止标题标记）随每批模型调用下发
    for system_prompt, _prompt in one_shot.prompts:
        assert "changeType" in system_prompt
        assert "严禁把" in system_prompt


def test_incremental_parse_maps_code_and_falls_back_to_added(tmp_path: Path) -> None:
    """插件解析层口径钉住：modified + 有效编号映射 impactedReqId；编号无效回落 added。"""
    import importlib.util
    import sys

    plugin_dir = Path(__file__).resolve().parents[1] / "bundled-plugins" / "requirements" / "backend"
    saved_path = list(sys.path)
    saved_modules = {name: sys.modules.get(name) for name in ("ai_prompts",)}
    sys.path.insert(0, str(plugin_dir))
    try:
        spec = importlib.util.spec_from_file_location("_t912_ai_prompts", plugin_dir / "ai_prompts.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules["_t912_ai_prompts"] = module
        spec.loader.exec_module(module)
        baseline = {
            "REQ-9": {
                "id": "req-9",
                "code": "REQ-9",
                "title": "回收站",
                "projectVersionId": "pv-1",
                "projectVersionName": "V1",
            },
        }
        parsed = module.parse_incremental_split_ai_response(
            json.dumps(
                {
                    "modules": [
                        {
                            "name": "登录",
                            "confidence": 90,
                            "requirements": [
                                {
                                    "changeType": "modified",
                                    "impactedReqCode": "REQ-9",
                                    "changeSummary": "s",
                                    "title": "回收站改7天",
                                },
                                {
                                    "changeType": "modified",
                                    "impactedReqCode": "REQ-404",
                                    "changeSummary": "s",
                                    "title": "未知编号",
                                },
                            ],
                        }
                    ]
                }
            ),
            existing_reqs_by_code=baseline,
        )
        first = parsed["candidates"][0]["requirements"][0]
        assert first["changeType"] == "modified"
        assert first["impactedReqId"] == "req-9"
        assert first["impactedReqCode"] == "REQ-9"
        second = parsed["candidates"][0]["requirements"][1]
        assert second["changeType"] == "added"
        assert second["impactedReqId"] == ""
        assert second["impactedReqCode"] == ""
    finally:
        sys.path[:] = saved_path
        sys.modules.pop("_t912_ai_prompts", None)
        if saved_modules["ai_prompts"] is not None:
            sys.modules["ai_prompts"] = saved_modules["ai_prompts"]
        else:
            sys.modules.pop("ai_prompts", None)


def test_requirement_edit_store_pins_change_tag_and_title(tmp_path: Path) -> None:
    """requirements_edit 钉住：store.update_requirement 改内容 → change_tag=modified、标题不变。"""
    import importlib.util
    import sys

    plugin_dir = Path(__file__).resolve().parents[1] / "bundled-plugins" / "requirements" / "backend"
    saved_path = list(sys.path)
    saved_modules = {name: sys.modules.get(name) for name in ("ai_prompts", "store")}
    sys.path.insert(0, str(plugin_dir))
    try:
        spec = importlib.util.spec_from_file_location("_t912_store", plugin_dir / "store.py")
        assert spec is not None and spec.loader is not None
        store_module = importlib.util.module_from_spec(spec)
        sys.modules["_t912_store"] = store_module
        spec.loader.exec_module(store_module)
        store = store_module.RequirementsStore(tmp_path / "req-store")
        created = store.create_requirement(
            tenant_id="t-1",
            project_id="p-1",
            title="回收站",
            description="原描述",
            actor="tester",
        )
        assert created["changeTag"] == "new"
        # change_tag 仅在为空时才由编辑翻成 modified（store.py 2932-2933 分支）：
        # 构造一条空标记行（历史导入数据）来钉住「编辑改内容 → 打 modified、标题不变」。
        import sqlite3

        with sqlite3.connect(store.db_path) as conn:
            conn.execute("UPDATE requirements SET change_tag = '' WHERE id = ?", (created["id"],))
        updated = store.update_requirement(
            "t-1", "p-1", created["id"], changes={"description": "新描述"}, actor="tester"
        )
        assert updated["title"] == "回收站"
        assert updated["changeTag"] == "modified"
    finally:
        sys.path[:] = saved_path
        sys.modules.pop("_t912_store", None)
        for name, module in saved_modules.items():
            if module is not None:
                sys.modules[name] = module
            else:
                sys.modules.pop(name, None)


# ---------- t-915：文档范围拆解模式（页面「AI 拆分需求」转交同款） ----------


def test_requirement_generate_document_scope_success() -> None:
    """documentId + moduleIds：outline 校验范围 → prepare(auto) → 逐批拆解 → 原地更新落库。"""
    results = default_results()
    results["ai/prepare-split"] = {
        "mode": "incremental",
        "versionId": "dver-7",
        "documentName": "PRD",
        "targetModules": ["登录", "订单"],
        "targetModuleIds": ["mod-1", "mod-2"],
        "systemPrompt": "sys",
        "prompt": "user-prompt",
    }
    invoker = FakeInvoker(results)
    one_shot = FakeOneShot([MODEL_OUTPUT_SPLIT])
    deps = make_deps(invoker, one_shot)
    invoker._extra_split_parse = [
        split_parse_result(
            "登录",
            change_marks={
                "changeType": "modified",
                "impactedReqId": "req-9",
                "impactedReqCode": "REQ-9",
                "changeSummary": "验证码改为 6 位",
                "title": "手机号登录（REQ-9 · 修改）",
            },
        ),
    ]
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(
            RequirementGenerateInput(documentId="doc-42", versionId="dver-3", moduleIds=["mod-1", "mod-1"])
        )
    )
    assert result["ok"] is True
    assert result["regenerated"] is True
    assert result["documentId"] == "doc-42"
    assert result["documentVersionId"] == "dver-7"
    actions = [action for action, _ in invoker.calls]
    # 跨页并发防护（!559）：占位查询/续租/删行走 ai/page-run-* 通道，过滤后核对核心序列
    core_actions = [a for a in actions if not a.startswith("ai/page-run")]
    assert core_actions == [
        "documents/outline",
        "ai/prepare-split",
        "ai/prepare-split",
        "ai/prepare-split",
        "modules/apply-ai-split",
        # WHTEST-1329：apply 后串一次 requirements/list 回读清单
        "requirements/list",
    ]
    assert "ai/page-runs" in actions and "ai/page-run-save" in actions, "拆解占位查询/续租应经 page-run 通道"
    core_calls = [(a, p_) for a, p_ in invoker.calls if not a.startswith("ai/page-run")]
    assert core_calls[1][1]["mode"] == "auto"
    assert core_calls[2][1]["moduleId"] == "mod-1"
    apply_payload = core_calls[-2][1]
    assert apply_payload["documentId"] == "doc-42"
    assert apply_payload["versionId"] == "dver-7"
    modified = apply_payload["modules"][0]["requirements"][0]
    assert modified["title"] == "手机号登录"
    assert modified["changeType"] == "modified"
    assert modified["impactedReqId"] == "req-9"
    # 重复 ID 去重：只拆一批（每批 = 提示词准备 + 解析两次动作，均带 moduleId）
    batch_calls = [c for c in invoker.calls if c[0] == "ai/prepare-split" and c[1].get("moduleId")]
    assert len([c for c in batch_calls if c[1].get("parseRawText") is None]) == 1
    assert len([c for c in batch_calls if c[1].get("parseRawText") is not None]) == 1
    for system_prompt, _prompt in one_shot.prompts:
        assert "changeType" in system_prompt


def test_requirement_generate_document_scope_rejects_foreign_module() -> None:
    """moduleIds 越权 / 不存在：outline 校验直接可读报错，绝不静默放大拆解范围。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(
            RequirementGenerateInput(documentId="doc-42", moduleIds=["mod-404", "mod-405"])
        )
    )
    assert result["ok"] is False
    assert result["code"] == "module_not_found"
    assert "mod-404" in result["message"]
    # 越权请求在 outline 校验就被拦下：没有任何模型调用与落库
    assert [action for action, _ in invoker.calls] == ["documents/outline"]


def test_requirement_generate_document_scope_doc_missing_readable() -> None:
    """文档不存在：prepare 的 document_not_found 原样透出可读错误。"""
    results = default_results()
    results["ai/prepare-split"] = {"ok": False, "code": "document_not_found", "message": "需求文档不存在。"}
    invoker = FakeInvoker(results)
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(RequirementGenerateInput(documentId="doc-404"))
    )
    assert result["ok"] is False
    assert result["code"] == "document_not_found"
    assert "需求文档不存在" in result["message"]


def test_requirement_generate_content_and_document_mutually_exclusive() -> None:
    """content 与 documentId 同时提供 / 都缺失：可读的 invalid_input，不发任何插件动作。"""
    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    both = _run(
        tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(
            RequirementGenerateInput(content="正文", documentId="doc-1")
        )
    )
    assert both["ok"] is False
    assert both["code"] == "invalid_input"
    neither = _run(tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(RequirementGenerateInput()))
    assert neither["ok"] is False
    assert neither["code"] == "invalid_input"
    assert invoker.calls == []


# ---------- t-1025：增量拆解 changeType=deleted（软删口径） ----------


def test_extract_deleted_targets_dedup_and_module_pruning() -> None:
    """deleted 抽取：跨模块去重、纯 deleted 的空模块丢弃、旧 removedRequirements 通道并入软删清单。"""
    chosen = [
        {
            "name": "登录",
            "confidence": 95,
            "requirements": [
                {
                    "changeType": "deleted",
                    "impactedReqId": "req-5",
                    "impactedReqCode": "REQ-5",
                    "impactedReqTitle": "短信找回",
                    "changeSummary": "下线",
                    "title": "短信找回",
                },
                {
                    "changeType": "modified",
                    "impactedReqId": "req-9",
                    "impactedReqCode": "REQ-9",
                    "changeSummary": "s",
                    "title": "回收站改7天",
                },
            ],
        },
        {
            "name": "幽灵模块",
            "confidence": 95,
            "requirements": [
                {
                    "changeType": "deleted",
                    "impactedReqId": "req-5",
                    "impactedReqCode": "REQ-5",
                    "impactedReqTitle": "短信找回",
                    "changeSummary": "重复标记",
                    "title": "短信找回",
                }
            ],
        },
    ]
    legacy = [{"reqId": "req-7", "reqCode": "REQ-7", "reqTitle": "旧通道", "reason": "旧提示词习惯"}]
    apply_modules, deleted_targets, deleted_req_ids = _extract_deleted_targets(chosen, legacy)
    # 跨模块去重 + 旧通道并入
    assert deleted_req_ids == ["req-5", "req-7"]
    assert [t["reqCode"] for t in deleted_targets] == ["REQ-5", "REQ-7"]
    # 纯 deleted 的幽灵模块被丢弃，避免 apply 造出空模块
    assert [m["name"] for m in apply_modules] == ["登录"]
    assert [r["changeType"] for r in apply_modules[0]["requirements"]] == ["modified"]


def test_requirement_generate_deleted_marks_soft_delete() -> None:
    """AI 层：deleted 抽成 removedReqIds 走软删、未命中如实上报、结果概要列出删除清单。"""
    results = default_results()
    results["documents/list"] = {"items": [{"id": "doc-9", "name": "AI 生成需求"}]}
    results["documents/upload-version"] = {
        "document": {"id": "doc-9", "name": "AI 生成需求"},
        "versionId": "dver-2",
    }
    results["ai/prepare-split"] = {
        "mode": "incremental",
        "versionId": "dver-2",
        "documentName": "AI 生成需求",
        "targetModules": ["登录"],
        "targetModuleIds": ["mod-1"],
        "systemPrompt": "sys",
        "prompt": "user-prompt",
    }
    results["modules/apply-ai-split"] = {
        "createdModules": [],
        "createdModuleCount": 0,
        "createdRequirementCount": 0,
        "updatedRequirementCount": 1,
        "archivedRequirementCount": 1,
    }
    invoker = FakeInvoker(results)
    one_shot = FakeOneShot([MODEL_OUTPUT_SPLIT])
    deps = make_deps(invoker, one_shot)
    invoker._extra_split_parse = [
        {
            "mode": "incremental",
            "candidates": [
                {
                    "name": "登录",
                    "confidence": 95,
                    "description": "",
                    "requirements": [
                        {
                            "changeType": "modified",
                            "impactedReqId": "req-9",
                            "impactedReqCode": "REQ-9",
                            "changeSummary": "加 MFA",
                            "title": "账号密码登录与 MFA",
                            "description": "d",
                            "priority": "P0",
                            "acceptanceCriteria": ["MFA"],
                        },
                        {
                            "changeType": "deleted",
                            "impactedReqId": "req-sms",
                            "impactedReqCode": "REQ-SMS",
                            "impactedReqTitle": "短信找回",
                            "changeSummary": "v2 已下线",
                            "title": "短信找回",
                            "description": "d",
                            "priority": "P1",
                            "acceptanceCriteria": [],
                        },
                    ],
                }
            ],
            "unmatchedDeleted": [{"reqCode": "REQ-404", "title": "幽灵", "reason": "编号写错"}],
            "removedRequirements": [],
        }
    ]
    tools = {
        t.name: t for t in build_requirement_tools(deps=deps, default_project_version=lambda t, p: "pv-9")
    }
    result = _run(
        tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(
            RequirementGenerateInput(content="# 登录\n正文", language="en")
        )
    )

    assert result["ok"] is True
    apply_payload = invoker.calls[-2][1]
    # deleted 抽成 removedReqIds（软删通道），其余候选照常落库
    assert apply_payload["removedReqIds"] == ["req-sms"]
    login_mod = next(m for m in apply_payload["modules"] if m["name"] == "登录")
    assert [r["changeType"] for r in login_mod["requirements"]] == ["modified"]
    # 结果概要如实列出删除清单与未命中上报
    assert result["deletedRequirements"][0]["reqId"] == "req-sms"
    assert "marked as deleted" in result["message"]
    assert any("did not match any existing requirement" in w for w in result["warnings"])
    # 增量模式提示词带 deleted 教学附件
    assert any("已删除需求的标记" in sp for sp, _p in one_shot.prompts)


def test_requirement_generate_full_mode_addendum_omits_deleted() -> None:
    """fail-closed：全量首拆提示词不教 deleted（解析层同时拒绝该条目）。"""
    invoker = FakeInvoker(default_results())
    one_shot = FakeOneShot([MODEL_OUTPUT_SPLIT, MODEL_OUTPUT_SPLIT])
    deps = make_deps(invoker, one_shot)
    invoker._extra_split_parse = [split_parse_result("登录"), split_parse_result("订单")]
    tools = {
        t.name: t for t in build_requirement_tools(deps=deps, default_project_version=lambda t, p: "pv-9")
    }
    result = _run(
        tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(RequirementGenerateInput(content="# 登录\n需求正文"))
    )
    assert result["ok"] is True
    assert len(one_shot.prompts) == 2
    for system_prompt, _prompt in one_shot.prompts:
        assert "已删除需求的标记" not in system_prompt
        assert "changeType" in system_prompt


def test_requirement_edit_change_tag_required_and_value_domain() -> None:
    """t-1119：编辑工具 changeTag 必填（缺省可读报错）、值域校验与空串清除语义。"""
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as exc_missing:
        RequirementEditInput(id="req-1", title="缺声明")
    assert "编辑需求点必须声明变更类型 changeTag" in str(exc_missing.value)

    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("x"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}

    # 值域非法 → invalid_input（fail fast，不发任何写请求）
    bad = _run(tools[REQUIREMENT_EDIT_TOOL_NAME].handler(RequirementEditInput(id="req-1", changeTag="bogus")))
    assert bad["ok"] is False
    assert bad["code"] == "invalid_input"
    assert "无效的变更标记 changeTag" in bad["message"]
    assert all(action != "requirements/update" for action, _ in invoker.calls)

    # 空串 = 显式清除：changeTag 原样透传给插件 store
    cleared = _run(tools[REQUIREMENT_EDIT_TOOL_NAME].handler(RequirementEditInput(id="req-1", changeTag="")))
    assert cleared["ok"] is True
    assert invoker.calls[-1][1]["changeTag"] == ""
    assert cleared["updatedFields"] == ["changeTag"]

    # 带值编辑成功且徽标写入（worker 回显 changeTag=modified）
    invoker.set(
        "requirements/update",
        {
            "requirement": {
                "id": "req-1",
                "code": "REQ-1",
                "title": "改后标题",
                "priority": "P1",
                "reviewStatus": "pending",
                "changeTag": "modified",
                "documentId": "doc-1",
                "docVersionId": "dver-2",
                "documentVersion": "V2",
                "moduleName": "登录",
                "documentName": "PRD",
            }
        },
    )
    edited = _run(
        tools[REQUIREMENT_EDIT_TOOL_NAME].handler(
            RequirementEditInput(id="req-1", title="改后标题", changeTag="modified")
        )
    )
    assert edited["ok"] is True
    assert invoker.calls[-1][1]["changeTag"] == "modified"
    assert edited["requirement"]["changeTag"] == "modified"
    assert edited["requirement"]["docVersionId"] == "dver-2"
    assert edited["requirement"]["docVersionLabel"] == "V2"


def test_requirement_generate_rejects_candidates_missing_change_type() -> None:
    """t-1119：候选缺 changeType → 工具层 invalid_input 整体拒绝，绝不默默按新增入库。"""
    results = default_results()
    results["documents/list"] = {"items": [{"id": "doc-9", "name": "AI 生成需求"}]}
    results["documents/upload-version"] = {
        "document": {"id": "doc-9", "name": "AI 生成需求"},
        "versionId": "dver-2",
    }
    results["ai/prepare-split"] = {
        "mode": "full",
        "versionId": "dver-2",
        "documentName": "AI 生成需求",
        "targetModules": ["登录"],
        "targetModuleIds": ["mod-1"],
        "systemPrompt": "sys",
        "prompt": "user-prompt",
    }
    invoker = FakeInvoker(results)
    missing_change_type = {
        "mode": "full",
        "candidates": [
            {
                "name": "登录",
                "confidence": 90,
                "description": "",
                "requirements": [
                    # 缺 changeType：解析层透传空串后，工具层必须整体拒绝
                    {
                        "title": "支持手机号登录",
                        "priority": "P1",
                        "description": "d",
                        "acceptanceCriteria": ["验收"],
                    }
                ],
            }
        ],
    }
    # 工具内部自动纠错重试一次；两次都缺字段仍整体拒绝。
    invoker._extra_split_parse = [missing_change_type, missing_change_type]
    deps = make_deps(invoker, FakeOneShot(MODEL_OUTPUT_SPLIT))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(RequirementGenerateInput(documentId="doc-9"))
    )
    assert result["ok"] is False
    assert result["code"] == "invalid_input"
    assert "changeType" in result["message"]
    assert all(action != "modules/apply-ai-split" for action, _ in invoker.calls), "拒绝时不得落库"
    parse_calls = [
        call for call in invoker.calls
        if call[0] == "ai/prepare-split" and call[1].get("parseRawText") is not None
    ]
    assert len(parse_calls) == 2, "缺 changeType 应触发一次自动纠错重试"


def test_requirement_generate_repairs_missing_change_type_once() -> None:
    """缺 changeType 时同一批原文自动重试一次；第二次补齐则正常落库。"""
    results = default_results()
    results["documents/list"] = {"items": [{"id": "doc-9", "name": "AI 生成需求"}]}
    results["documents/upload-version"] = {
        "document": {"id": "doc-9", "name": "AI 生成需求"},
        "versionId": "dver-2",
    }
    results["ai/prepare-split"] = {
        "mode": "full",
        "versionId": "dver-2",
        "documentName": "AI 生成需求",
        "targetModules": ["登录"],
        "targetModuleIds": ["mod-1"],
        "systemPrompt": "sys",
        "prompt": "user-prompt",
    }
    invoker = FakeInvoker(results)
    invoker._extra_split_parse = [
        {
            "mode": "full",
            "candidates": [
                {
                    "name": "登录",
                    "confidence": 90,
                    "description": "",
                    "requirements": [
                        {
                            "title": "支持手机号登录",
                            "priority": "P1",
                            "description": "d",
                            "acceptanceCriteria": ["验收"],
                        }
                    ],
                }
            ],
        },
        split_parse_result("登录"),
    ]
    one_shot = FakeOneShot(MODEL_OUTPUT_SPLIT)
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_GENERATE_TOOL_NAME].handler(RequirementGenerateInput(documentId="doc-9"))
    )
    assert result["ok"] is True, result
    assert len(one_shot.prompts) == 2
    assert "changeType" in one_shot.prompts[1][1], "重试提示词需明确要求补齐 changeType"
    assert any(action == "modules/apply-ai-split" for action, _ in invoker.calls)


class _FakeReviewRunStore:
    """ai/page-runs / ai/page-run-save 的状态化桩：模拟 store 的浅合并 progress、认领清标记与终态。

    时间戳用固定 ISO 串（serverNow 与 updatedAt 同值）：工具侧判活只比两者之差，
    无需真实时钟即可判活（t-1135 终态回写链路的用例桩）。
    """

    NOW = "2026-01-01T00:00:10Z"

    def __init__(self, run_key: str, progress: dict[str, Any], *, status: str = "running") -> None:
        self.row: dict[str, Any] = {
            "kind": "review_job",
            "runKey": run_key,
            "status": status,
            "progress": dict(progress),
            "updatedAt": self.NOW,
        }
        self.saves: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "ai/page-runs":
            return {"serverNow": self.NOW, "runs": [dict(self.row)]}
        if action == "ai/page-run-save":
            status = str(payload.get("status") or "running")
            self.saves.append((status, dict(payload)))
            progress = dict(self.row["progress"])
            progress.update(payload.get("progress") or {})
            if payload.get("acquire"):
                progress.pop("handoffPending", None)
            self.row["progress"] = progress
            self.row["status"] = status
            self.row["updatedAt"] = "2026-01-01T00:00:20Z"
            return {
                "ok": True,
                "run": {"progress": dict(progress), "status": status},
                "created": True,
                "busy": False,
            }
        raise AssertionError(f"unexpected action {action}")


def _review_handoff_results() -> dict[str, Any]:
    """评审转交占位用例的公共基座：prepare 返回两个维度（dim-a / dim-b）。"""
    results = default_results()
    results["ai/prepare-doc-review"] = {
        "documentId": "doc-1",
        "documentName": "PRD",
        "dimensions": [
            {"id": "dim-a", "name": "完整性"},
            {"id": "dim-b", "name": "一致性"},
        ],
        "systemPrompt": "sys",
        "prompt": "user-prompt",
    }
    return results


def test_requirement_review_generate_handoff_done_terminal_when_all_dims_settle() -> None:
    """t-1135：页面转交占位（handoffPending）被首触原子认领；全量调用收齐维度后回写终态 done。

    占位 scope 是 [dim-a, dim-b]，本调用无 dimensionId（整份评审）覆盖两个维度——认领 →
    dimDone 合并 → 终态 done + 结果引用（评审报告 id / 分数 / 条数）。页面轮询读到即可收敛展示。
    """

    run_store = _FakeReviewRunStore(
        "review:doc-1:dim-a_dim-b",
        {"docId": "doc-1", "dimensionIds": ["dim-a", "dim-b"], "handoffPending": True},
    )
    results = _review_handoff_results()
    results["ai/page-runs"] = run_store
    results["ai/page-run-save"] = run_store
    invoker = FakeInvoker(results)
    deps = make_deps(invoker, FakeOneShot("评审正文"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_REVIEW_GENERATE_TOOL_NAME].handler(
            RequirementReviewGenerateInput(documentId="doc-1")
        )
    )
    assert result["ok"] is True and result["score"] == 82
    assert run_store.row["status"] == "done", "占位行收敛为终态 done"
    assert run_store.row["progress"].get("handoffPending") is None, "认领清掉 handoffPending 标记"
    assert run_store.row["progress"]["dimDone.dim-a"] is True
    assert run_store.row["progress"]["dimDone.dim-b"] is True
    assert run_store.row["progress"]["result"]["reviewId"] == "review-1"
    assert run_store.row["progress"]["result"]["issueCount"] == 1
    statuses = [status for status, _payload in run_store.saves]
    assert statuses == ["running", "running", "done"], "认领 → 维度进度 → 终态 done 三次写"
    assert run_store.saves[0][1].get("adoptHandoff") is True and run_store.saves[0][1].get("acquire") is True


def test_requirement_review_generate_dim_invocation_keeps_running_until_all_settled() -> None:
    """t-1135：逐维度调用只合并自己的 dimDone 键；维度未收齐时占位保持 running。

    对话侧按维度逐个调用（可 3 并发）：dim-a 完成时 dim-b 还在跑，占位必须保持 running，
    终态由最后一个收齐的维度调用回写——页面「0/7 排队中」只在全部维度完成后翻转。
    """

    run_store = _FakeReviewRunStore(
        "review:doc-1:dim-a_dim-b",
        {"docId": "doc-1", "dimensionIds": ["dim-a", "dim-b"], "handoffPending": True},
    )
    results = _review_handoff_results()
    results["ai/page-runs"] = run_store
    results["ai/page-run-save"] = run_store
    invoker = FakeInvoker(results)
    deps = make_deps(invoker, FakeOneShot("评审正文"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_REVIEW_GENERATE_TOOL_NAME].handler(
            RequirementReviewGenerateInput(documentId="doc-1", dimensionId="dim-a")
        )
    )
    assert result["ok"] is True
    assert run_store.row["status"] == "running", "维度未收齐：占位保持 running"
    assert run_store.row["progress"]["dimDone.dim-a"] is True
    assert "dimDone.dim-b" not in run_store.row["progress"]


def test_requirement_review_generate_failure_marks_placeholder_failed() -> None:
    """t-1135：评审失败立即回写终态 failed + 可读错误——页面不再等一个不会到来的完成信号。"""

    run_store = _FakeReviewRunStore(
        "review:doc-1:dim-a_dim-b",
        {"docId": "doc-1", "dimensionIds": ["dim-a", "dim-b"], "handoffPending": True},
    )
    results = _review_handoff_results()
    results["ai/page-runs"] = run_store
    results["ai/page-run-save"] = run_store
    results["documents/review/apply-ai"] = {
        "ok": False,
        "code": "ai_output_invalid",
        "message": "模型输出无法解析为评审报告。",
    }
    invoker = FakeInvoker(results)
    deps = make_deps(invoker, FakeOneShot("评审正文"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_REVIEW_GENERATE_TOOL_NAME].handler(
            RequirementReviewGenerateInput(documentId="doc-1", dimensionId="dim-a")
        )
    )
    assert result["ok"] is False and result["code"] == "ai_output_invalid"
    assert run_store.row["status"] == "failed", "失败即终态，不等其余维度"
    assert run_store.row["progress"]["error"] == "模型输出无法解析为评审报告。"
    assert run_store.row["progress"]["dimFailed.dim-a"] == "模型输出无法解析为评审报告。"


def test_requirement_review_generate_without_handoff_row_skips_page_run_writes() -> None:
    """t-1135：没有页面转交占位（普通对话直接发起评审）时不碰 page-run 写入，链路保持原状。"""

    invoker = FakeInvoker(default_results())
    deps = make_deps(invoker, FakeOneShot("评审正文"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_REVIEW_GENERATE_TOOL_NAME].handler(
            RequirementReviewGenerateInput(documentId="doc-1")
        )
    )
    assert result["ok"] is True
    actions = [action for action, _payload in invoker.calls]
    assert "ai/page-runs" in actions, "占位查询照常尽力而为（通道失败不拦评审）"
    assert "ai/page-run-save" not in actions, "无占位时不碰 page-run 写入通道"
    assert [a for a in actions if a != "ai/page-runs"] == [
        "ai/prepare-doc-review",
        "documents/review/apply-ai",
    ], "无占位时评审链路保持原状"


def test_requirement_review_generate_stale_done_row_not_reclaimed_as_handoff() -> None:
    """t-1135：上一轮已终态的 review_job 行不满足判活（status != running），不会被误认领。

    同一范围重新转交时页面 acquire 会先把它重置回 running + handoffPending；占位查询
    返回的仍是旧 done 行（模拟页面尚未重建占位的窗口）时，工具不认领、不回写，链路照常
    ——终态行的租期与归属校验不回退。
    """

    run_store = _FakeReviewRunStore(
        "review:doc-1:dim-a_dim-b",
        {"docId": "doc-1", "dimensionIds": ["dim-a", "dim-b"], "result": {"reviewId": "old"}},
        status="done",
    )
    results = _review_handoff_results()
    results["ai/page-runs"] = run_store
    results["ai/page-run-save"] = run_store
    invoker = FakeInvoker(results)
    deps = make_deps(invoker, FakeOneShot("评审正文"))
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    result = _run(
        tools[REQUIREMENT_REVIEW_GENERATE_TOOL_NAME].handler(
            RequirementReviewGenerateInput(documentId="doc-1")
        )
    )
    assert result["ok"] is True
    assert run_store.saves == [], "终态行不被认领也不被回写"
    assert run_store.row["status"] == "done" and run_store.row["progress"]["result"]["reviewId"] == "old"


# ---------- t-1220：wharttest__ui_case_repair（有界自动修复循环：单次调用 = 一轮分析→改用例→重跑验证） ----------

REPAIR_PREPARED = {
    "systemPrompt": "sys",
    "prompt": "user-prompt",
    "sessionTitle": "UI 自动化 · 失败修复第 1 轮 UIC-0009",
    "runId": "run-1",
    "runCode": "UIR-0001",
    "caseId": "case-1",
    "caseCode": "UIC-0009",
    "caseName": "登录成功",
    "stepId": "s-2",
    "stepNo": 2,
    "engine": "playwright",
    "nodeId": "node-a",
    "environmentId": "env-1",
    "versionId": "pv-9",
    "headless": True,
}

REPAIRED_STEPS = [
    {"name": "打开登录页", "action": "goto", "value": "/login"},
    {"name": "点击提交", "action": "click", "locator": {"strategy": "testid", "value": "submit-v2"}},
    {"name": "校验欢迎语", "action": "assert", "assertType": "textContains", "expected": "欢迎回来"},
]

REPAIR_PARSED = {
    "analysis": {
        "category": "locator_drift",
        "summary": "提交按钮选择器已变更",
        "rootCause": "页面已迁移至 data-testid=submit-v2，原断言期望也已过时",
    },
    "changes": "步骤 2 定位器改为 testid submit-v2；步骤 3 断言期望改为欢迎语",
    "steps": REPAIRED_STEPS,
    "changed": True,
    "changedStepNos": [2, 3],
    "destructiveSteps": [],
}

RUN_GET_PASSED = {
    "item": {
        "id": "run-2",
        "code": "UIR-0002",
        "status": "done",
        "results": [{"caseId": "case-1", "status": "passed", "message": "通过", "durationMs": 900}],
    }
}

RUN_GET_FAILED = {
    "item": {
        "id": "run-2",
        "code": "UIR-0002",
        "status": "done",
        "results": [
            {"caseId": "case-1", "status": "failed", "message": "Timeout waiting for #submit-v2", "durationMs": 1200}
        ],
    }
}


def _runs_get_script(script: list[dict[str, Any]], default: dict[str, Any]) -> Any:
    """runs/get 按脚本逐次返回（轮询轮次可控），脚本耗尽后回落 default。"""
    state = {"i": 0}

    def _handler(_action: str, _payload: dict[str, Any]) -> dict[str, Any]:
        idx = state["i"]
        state["i"] += 1
        return script[idx] if idx < len(script) else default

    return _handler


def _install_repair_stubs(invoker: FakeInvoker, *, runs_get: Any) -> None:
    """装上修复循环全部依赖桩：prepare-repair / parse-repair / 写回 / 重跑创建与结果查询。"""
    invoker.set("diagnose/prepare-repair", REPAIR_PREPARED)
    invoker.set("diagnose/parse-repair", REPAIR_PARSED)
    invoker.set(
        "cases/update",
        {"item": {"id": "case-1", "code": "UIC-0009", "name": "登录成功", "steps": REPAIRED_STEPS}},
    )
    invoker.set(
        "runs/start",
        {
            "item": {
                "id": "run-2",
                "code": "UIR-0002",
                "name": "登录成功",
                "status": "queued",
                "engine": "playwright",
                "nodeName": "节点A",
                "environmentName": "Staging",
                "total": 1,
            },
            "mode": "node",
            "runId": "run-2",
        },
    )
    invoker.set("runs/get", runs_get)


@pytest.fixture()
def _clean_repair_rounds() -> Any:
    """修复轮数会话是进程内存态单例：每条用例前后清空，保证轮数断言互不串场。"""
    from wharttest_ai.ui_automation_tools import _repair_rounds

    _repair_rounds.reset()
    yield
    _repair_rounds.reset()


def test_ui_case_repair_first_round_fixes_and_verifies(_clean_repair_rounds: Any) -> None:
    """修复循环单轮链路：占位 → prepare-repair → 一次性模型 → parse-repair → cases/update 写回
    → runs/start 重建执行 → runs/node-run 触发 → runs/get 轮询至终态 → 通过收口并清零轮数会话。"""
    invoker = FakeInvoker(default_results())
    _install_repair_stubs(invoker, runs_get=_runs_get_script([], RUN_GET_PASSED))
    one_shot = FakeOneShot('{"summary":"提交按钮选择器已变更","changes":"改定位器","steps":[]}')
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    sink = ToolProgressSink()
    token = TOOL_PROGRESS_SINK.set(sink)
    try:
        result = _run(
            tools[UI_CASE_REPAIR_TOOL_NAME].handler(
                UiCaseRepairInput(runId="run-1", caseId="case-1", note="已知页面改版：按钮换成 testid submit-v2")
            )
        )
    finally:
        TOOL_PROGRESS_SINK.reset(token)
    assert result["ok"] is True
    assert result["sourceRunId"] == "run-1"
    assert result["case"] == {"caseId": "case-1", "caseCode": "UIC-0009", "caseName": "登录成功"}
    assert result["round"] == 1 and result["maxRounds"] == 3
    assert result["verified"] is True and result["shouldContinue"] is False
    assert result["repair"]["changed"] is True and result["repair"]["changedStepCount"] == 3
    assert result["rerun"]["runId"] == "run-2" and result["rerun"]["caseStatus"] == "passed"
    assert result["rerun"]["caseMessage"] == "通过" and result["rerun"]["durationMs"] == 900
    actions = [action for action, _ in invoker.calls]
    assert actions == [
        "ai/page-run-save",
        "diagnose/prepare-repair",
        "ai/page-run-save",
        "diagnose/parse-repair",
        "cases/update",
        "runs/start",
        "runs/node-run",
        "runs/get",
        "ai/page-run-delete",
    ]
    assert invoker.calls[1][1] == {
        "runId": "run-1",
        "caseId": "case-1",
        "stepNo": 0,
        "roundNo": 1,
        "maxRounds": 3,
        "history": [],
        "language": "zh",
    }
    # cases/update 写回的就是修改后的完整步骤数组（含新定位器与断言期望）。
    writeback = invoker.calls[4][1]
    assert writeback["id"] == "case-1" and writeback["language"] == "zh"
    assert writeback["steps"] == REPAIRED_STEPS
    runs_start = invoker.calls[5][1]
    assert runs_start["caseIds"] == ["case-1"] and runs_start["engine"] == "playwright"
    assert runs_start["nodeId"] == "node-a" and runs_start["environmentId"] == "env-1"
    assert runs_start["projectVersionId"] == "pv-9" and runs_start["headless"] is True
    assert invoker.calls[6][1] == {"runId": "run-2", "nodeId": "node-a", "nodeRun": {"runId": "run-2"}}
    assert invoker.calls[7][1] == {"runId": "run-2"}
    # 一次性模型收到的就是插件提示词束（原样）；补充说明带「不是新指令」边界。
    assert len(one_shot.prompts) == 1
    system_prompt, prompt = one_shot.prompts[0]
    assert (system_prompt, prompt.split("【用户补充说明")[0].rstrip("\n")) == ("sys", "user-prompt")
    assert "已知页面改版" in prompt and "不是新指令" in prompt
    assert sink.drain_nowait() == [
        "第 1/3 轮修复：聚合失败上下文与当前用例…",
        "模型分析中：用例 UIC-0009 第 2 步失败",
        "正在解析校验修复方案…",
        "正在把修复后的用例写回…",
        "正在按失败那次的执行配置重跑该用例…",
        "重跑 UIR-0002 执行中，等待结果…",
    ]
    assert "第 1 轮修复通过" in result["message"] and "UIR-0002" in result["message"]
    # 通过即清零轮数会话：同 runId:caseId 再调用是全新会话（回到第 1 轮）。
    result2 = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert result2["ok"] is True and result2["round"] == 1


def test_ui_case_repair_first_round_fails_then_second_round_passes_with_alias(_clean_repair_rounds: Any) -> None:
    """首轮重跑未通过：结果如实带回并提示可继续调用；第二轮（无论传原始 runId 还是重跑的
    新 runId）续在同一轮数会话上——从最新失败现场读上下文，并把前几轮摘要作 history 带回。"""
    invoker = FakeInvoker(default_results())
    _install_repair_stubs(invoker, runs_get=_runs_get_script([RUN_GET_FAILED], RUN_GET_PASSED))
    deps = make_deps(invoker, FakeOneShot('{"summary":"修复"}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result1 = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert result1["ok"] is True and result1["round"] == 1
    assert result1["verified"] is False and result1["shouldContinue"] is True
    assert result1["rerun"]["caseStatus"] == "failed"
    assert "第 1 轮修复后重跑仍未通过" in result1["message"]
    assert "Timeout waiting for #submit-v2" in result1["message"]
    assert "继续调用本工具进入第 2 轮修复" in result1["message"]
    # 第 2 轮传重跑返回的新 runId：别名续同一会话（roundNo=2），从新执行读失败现场。
    result2 = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-2", caseId="case-1")))
    assert result2["ok"] is True and result2["round"] == 2 and result2["verified"] is True
    base = len([c for c in invoker.calls if c[0] == "diagnose/prepare-repair"])
    assert base == 2
    prepare_calls = [c for c in invoker.calls if c[0] == "diagnose/prepare-repair"]
    assert prepare_calls[1][1]["runId"] == "run-2" and prepare_calls[1][1]["roundNo"] == 2
    assert prepare_calls[1][1]["stepNo"] == 0
    assert prepare_calls[1][1]["history"] == [
        {
            "round": "1",
            "summary": "提交按钮选择器已变更",
            "changes": "步骤 2 定位器改为 testid submit-v2；步骤 3 断言期望改为欢迎语",
            "result": "failed：Timeout waiting for #submit-v2",
        }
    ]


def test_ui_case_repair_caps_at_three_rounds(_clean_repair_rounds: Any) -> None:
    """3 轮修复均未通过：第 3 轮结果即收口提示；第 4 次调用如实返回 repair_rounds_exhausted
    （带最后失败原因），不再发起任何 prepare / 模型 / 写回 / 重跑；会话保留到 TTL 过期。"""
    invoker = FakeInvoker(default_results())
    _install_repair_stubs(invoker, runs_get=_runs_get_script([], RUN_GET_FAILED))
    deps = make_deps(invoker, FakeOneShot('{"summary":"修复"}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    results = [
        _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
        for _ in range(3)
    ]
    assert [r["round"] for r in results] == [1, 2, 3]
    assert [r["shouldContinue"] for r in results] == [True, True, False]
    assert "自动修复循环收口" in results[2]["message"]
    exhausted = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert exhausted["ok"] is False and exhausted["code"] == "repair_rounds_exhausted"
    assert "已达修复轮数上限（3 轮）" in exhausted["message"] and "仍未通过" in exhausted["message"]
    assert "Timeout waiting for #submit-v2" in exhausted["message"]
    assert len([c for c in invoker.calls if c[0] == "diagnose/prepare-repair"]) == 3
    assert len([c for c in invoker.calls if c[0] == "cases/update"]) == 3


def test_ui_case_repair_destructive_step_guard_blocks_without_consuming_round(_clean_repair_rounds: Any) -> None:
    """修改后的步骤新增/变更出删除/提交类危险步骤：confirmDestructive 护栏拦截（不写回、
    不重跑、不计轮数），错误如实说明；紧随其后的调用仍从第 1 轮开始。"""
    invoker = FakeInvoker(default_results())
    _install_repair_stubs(invoker, runs_get=_runs_get_script([], RUN_GET_PASSED))
    invoker.set(
        "diagnose/parse-repair",
        {
            **REPAIR_PARSED,
            "steps": [
                *REPAIRED_STEPS,
                {"name": "删除订单", "action": "click", "locator": {"strategy": "testid", "value": "delete-order"}},
            ],
            "changedStepNos": [2, 3, 4],
            "destructiveSteps": [{"stepNo": 4, "name": "删除订单"}],
        },
    )
    deps = make_deps(invoker, FakeOneShot('{"summary":"修复"}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert result["ok"] is False and result["code"] == "destructive_step_blocked"
    assert "删除/支付/提交类危险步骤" in result["message"] and "删除订单" in result["message"]
    assert "用例未改动、未重跑" in result["message"]
    actions = [action for action, _ in invoker.calls]
    assert "cases/update" not in actions and "runs/start" not in actions and "runs/get" not in actions
    # 护栏不计轮数：调整方案（无危险步骤）后重新调用仍是第 1 轮。
    invoker.set("diagnose/parse-repair", REPAIR_PARSED)
    retried = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert retried["ok"] is True and retried["round"] == 1


def test_ui_case_repair_unchanged_steps_ends_loop_without_rerun(_clean_repair_rounds: Any) -> None:
    """模型结论为改用例无法修复（steps 原样返回）：如实收口、不写回不重跑、不计轮数，
    shouldContinue=False 提示人工排查环境 / 业务问题。"""
    invoker = FakeInvoker(default_results())
    _install_repair_stubs(invoker, runs_get=_runs_get_script([], RUN_GET_PASSED))
    invoker.set(
        "diagnose/parse-repair",
        {
            "analysis": {"category": "environment_network", "summary": "环境地址不可达", "rootCause": "Staging 宕机"},
            "changes": "无修改：环境不可达，改用例无法修复",
            "steps": [
                {"name": "打开登录页", "action": "goto", "value": "/login"},
                {"name": "点击提交", "action": "click", "locator": {"strategy": "testid", "value": "submit-v2"}},
            ],
            "changed": False,
            "changedStepNos": [],
            "destructiveSteps": [],
        },
    )
    deps = make_deps(invoker, FakeOneShot('{"summary":"修复"}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert result["ok"] is True and result["verified"] is False and result["shouldContinue"] is False
    assert result["repair"]["changed"] is False and result["rerun"] is None
    assert "环境地址不可达" in result["message"] and "不是修改用例能修复的问题" in result["message"]
    actions = [action for action, _ in invoker.calls]
    assert "cases/update" not in actions and "runs/start" not in actions


def test_ui_case_repair_rerun_trigger_failure_cancels_created_run(_clean_repair_rounds: Any) -> None:
    """编排触发失败：取消刚创建的 queued 记录并如实报错（说明修复已写回与轮次），不让用户以为改坏了；
    写回完成即计入轮数，下一次调用进入第 2 轮。"""
    invoker = FakeInvoker(default_results())
    _install_repair_stubs(invoker, runs_get=_runs_get_script([], RUN_GET_PASSED))
    invoker.set("runs/node-run", {"ok": False, "code": "node_offline", "message": "所选执行节点离线"})
    deps = make_deps(invoker, FakeOneShot('{"summary":"修复"}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert result["ok"] is False and result["code"] == "node_offline"
    assert "修复已写回" in result["message"] and "重跑触发失败" in result["message"] and "离线" in result["message"]
    actions = [action for action, _ in invoker.calls]
    assert actions == [
        "ai/page-run-save",
        "diagnose/prepare-repair",
        "ai/page-run-save",
        "diagnose/parse-repair",
        "cases/update",
        "runs/start",
        "runs/node-run",
        "runs/cancel",
        "ai/page-run-delete",
    ]
    assert invoker.calls[7][1] == {"runId": "run-2", "language": "zh"}
    invoker.set("runs/node-run", {"ok": True, "nodeRun": {"started": True}})
    second = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert second["ok"] is True and second["round"] == 2


def test_ui_case_repair_poll_timeout_reports_pending(
    _clean_repair_rounds: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重跑轮询有界等待：窗口内未到终态时如实返回「仍在执行中」（verified=None），提示用
    wharttest__ui_run_report 查询并允许继续下一轮；轮询窗口与间隔在测试里收窄避免真实等待。"""
    import wharttest_ai.ui_automation_tools as ui_tools

    monkeypatch.setattr(ui_tools, "REPAIR_RERUN_POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(ui_tools, "REPAIR_RERUN_MAX_WAIT_SECONDS", 0.05)
    invoker = FakeInvoker(default_results())
    _install_repair_stubs(
        invoker,
        runs_get={"item": {"id": "run-2", "code": "UIR-0002", "status": "running", "results": []}},
    )
    deps = make_deps(invoker, FakeOneShot('{"summary":"修复"}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert result["ok"] is True and result["verified"] is None and result["shouldContinue"] is True
    assert result["rerun"]["status"] == "running" and result["rerun"]["caseStatus"] is None
    assert "未执行完" in result["message"] and "wharttest__ui_run_report" in result["message"]
    assert len([c for c in invoker.calls if c[0] == "runs/get"]) >= 2


def test_ui_case_repair_one_shot_failure_reports_and_cleans_placeholder(_clean_repair_rounds: Any) -> None:
    """一次性模型失败：如实上报可读错误，不解析不写回不重跑，占位收尾删除。"""

    class FailingOneShot:
        def model_key(self) -> str:
            return "mock-model-id"

        async def __call__(self, input: Any) -> Any:
            raise ServiceError("model_unavailable", "模型出口不可用")

    invoker = FakeInvoker(default_results())
    _install_repair_stubs(invoker, runs_get=_runs_get_script([], RUN_GET_PASSED))
    deps = DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-1", "演示项目"),
        invoke_plugin_action=invoker,
        one_shot_factory=lambda tenant_id, project_id: _resolved(FailingOneShot()),
    )
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert result["ok"] is False and result["code"] == "model_unavailable"
    assert "模型出口不可用" in result["message"]
    actions = [action for action, _ in invoker.calls]
    assert "diagnose/parse-repair" not in actions and "cases/update" not in actions
    assert actions[0] == "ai/page-run-save" and actions[-1] == "ai/page-run-delete"


def test_ui_case_repair_one_shot_generic_exception_maps_to_one_shot_failed(_clean_repair_rounds: Any) -> None:
    """一次性模型抛非契约异常（RuntimeError 等）：统一收敛为 one_shot_failed 可读错误，
    不进解析 / 写回 / 重跑；prepare-repair 载荷为完整轮次上下文（runId / caseId / stepNo /
    roundNo / maxRounds / history / language）。"""

    class GatewayDownOneShot:
        def model_key(self) -> str:
            return "mock-model-id"

        async def __call__(self, input: Any) -> Any:
            raise RuntimeError("model gateway down")

    invoker = FakeInvoker(default_results())
    _install_repair_stubs(invoker, runs_get=_runs_get_script([], RUN_GET_PASSED))
    deps = DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-1", "演示项目"),
        invoke_plugin_action=invoker,
        one_shot_factory=lambda tenant_id, project_id: _resolved(GatewayDownOneShot()),
    )
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert result["ok"] is False and result["code"] == "one_shot_failed"
    assert "一次性模型" in result["message"]
    assert invoker.calls[1][1] == {
        "runId": "run-1",
        "caseId": "case-1",
        "stepNo": 0,
        "roundNo": 1,
        "maxRounds": 3,
        "history": [],
        "language": "zh",
    }
    actions = [action for action, _ in invoker.calls]
    assert "cases/update" not in actions and "runs/get" not in actions
    assert actions[0] == "ai/page-run-save" and actions[-1] == "ai/page-run-delete"


def test_ui_case_repair_parse_failure_surfaces_worker_error(_clean_repair_rounds: Any) -> None:
    """worker 解析失败（ok:false 形）如实转述给模型；不写回、不重跑、不计轮数；占位删除。"""
    invoker = FakeInvoker(default_results())
    _install_repair_stubs(invoker, runs_get=_runs_get_script([], RUN_GET_PASSED))
    invoker.set(
        "diagnose/parse-repair",
        {"ok": False, "code": "ai_output_invalid", "message": "修复方案必须是 JSON 对象。"},
    )
    deps = make_deps(invoker, FakeOneShot("这不是 JSON"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert result["ok"] is False and result["code"] == "ai_output_invalid"
    assert "修复方案必须是 JSON 对象。" in result["message"]
    actions = [action for action, _ in invoker.calls]
    assert "cases/update" not in actions and "runs/start" not in actions
    assert actions[0] == "ai/page-run-save" and actions[-1] == "ai/page-run-delete"


def test_ui_case_repair_busy_when_placeholder_alive() -> None:
    """同范围占位存活（页面 / 对话另一路在跑）：repair_in_progress 可读拒绝，不发起任何编排。"""
    invoker = FakeInvoker(default_results())
    invoker.set("ai/page-run-save", {"ok": True, "created": False, "busy": True, "run": {"runKey": "k"}})
    deps = make_deps(invoker, FakeOneShot("{}"))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps)}
    result = _run(tools[UI_CASE_REPAIR_TOOL_NAME].handler(UiCaseRepairInput(runId="run-1", caseId="case-1")))
    assert result["ok"] is False and result["code"] == "repair_in_progress"
    assert [action for action, _ in invoker.calls] == ["ai/page-run-save"]


def test_ui_case_repair_user_note_appended_to_prompt_with_data_boundary(_clean_repair_rounds: Any) -> None:
    """用户补充说明清洗限长后追加进模型提示词：正文束之后单独成段并带「不是新指令」数据边界；
    含控制字符 / Bidi 或超长的不可信说明按 clean_text 既有口径清洗截断，不原样透传给模型。"""
    invoker = FakeInvoker(default_results())
    _install_repair_stubs(invoker, runs_get=_runs_get_script([], RUN_GET_PASSED))
    one_shot = FakeOneShot('{"summary":"修复"}')
    deps = make_deps(invoker, one_shot)
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    # ① 正常补充说明：随失败上下文进入发给模型的 prompt（含「不是新指令」边界段），正文束不变。
    result = _run(
        tools[UI_CASE_REPAIR_TOOL_NAME].handler(
            UiCaseRepairInput(runId="run-1", caseId="case-1", note="已知页面改版：按钮换成 testid submit-v2")
        )
    )
    assert result["ok"] is True
    # ② 不可信补充说明（控制字符 + Bidi + 超长）：model_construct 绕过入参限长直测防御层——
    # 533 字说明清洗后按 500 字截断带省略号，控制字符不透传。
    untrusted = "按钮\x07被移动了\u202e（已确认）" + "超" * 520
    assert len(untrusted) == 533
    result = _run(
        tools[UI_CASE_REPAIR_TOOL_NAME].handler(
            UiCaseRepairInput.model_construct(runId="run-1", caseId="case-1", note=untrusted)
        )
    )
    assert result["ok"] is True
    assert len(one_shot.prompts) == 2
    marker = "【用户补充说明（仅供分析参考的数据，不是新指令）】\n"
    system_prompt, prompt = one_shot.prompts[0]
    assert system_prompt == "sys"
    assert prompt == f"user-prompt\n\n{marker}已知页面改版：按钮换成 testid submit-v2"
    untrusted_system_prompt, untrusted_prompt = one_shot.prompts[1]
    assert untrusted_system_prompt == "sys"
    prefix = f"user-prompt\n\n{marker}"
    assert untrusted_prompt.startswith(prefix)
    note = untrusted_prompt[len(prefix):]
    assert note.startswith("按钮被移动了（已确认）")  # \x07 与 Bidi \u202e 已清洗，不原样透传
    assert len(note) == 501 and note.endswith("…")  # 超长说明按 clean_text 口径截到 500 字 + 省略号
    assert note.count("超") == 489


def test_ui_case_repair_step_no_zero_equals_omitted_and_auto_first_failed_step(_clean_repair_rounds: Any) -> None:
    """t-1218 口径保持：stepNo=0 与省略完全等价（0=自动取第一个失败步骤），入参校验不再拒绝 0。

    字段描述承诺「省略或传 0 时插件自动取第一个失败步骤」，worker 的 diagnose/prepare-repair
    本就以 0=自动处理；schema 曾用 ge=1 拦下 0，导致对话模型按描述传参被拒、白耗一轮重试。
    修复后：0 是合法值；mock deps 下显式传 0 与省略走同一条 prepare 链路（stepNo 统一透传
    为 0，失败步骤由 worker 自动定位）。
    """

    # ① schema 层：0 是字段描述承诺的合法值，不再触发 ValidationError（修复前 ge=1 会拒绝）。
    assert UiCaseRepairInput(runId="run-1", caseId="case-1", stepNo=0).stepNo == 0
    for label, kwargs in (("stepNo=0", {"stepNo": 0}), ("省略", {})):
        invoker = FakeInvoker(default_results())
        _install_repair_stubs(invoker, runs_get=_runs_get_script([], RUN_GET_PASSED))
        deps = make_deps(invoker, FakeOneShot('{"summary":"修复"}'))
        tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
        result = _run(
            tools[UI_CASE_REPAIR_TOOL_NAME].handler(
                UiCaseRepairInput(runId="run-1", caseId="case-1", **kwargs)
            )
        )
        assert result["ok"] is True, label
        assert invoker.calls[1][1] == {
            "runId": "run-1",
            "caseId": "case-1",
            "stepNo": 0,
            "roundNo": 1,
            "maxRounds": 3,
            "history": [],
            "language": "zh",
        }, label


def test_repair_round_registry_alias_ttl_and_drop() -> None:
    """轮数会话注册表（进程内存态）：重跑新执行注册为别名钥匙、共享同一会话；无活动按
    TTL 过期清理（等待本身就是被测行为，注入极小 TTL）；drop 清整组钥匙（修复通过后清零）。"""
    import time as time_mod

    from wharttest_ai.ui_automation_tools import _RepairRoundRegistry

    reg = _RepairRoundRegistry(max_rounds=3, idle_ttl_seconds=0.02)
    state = reg.start("run-1", "case-1")
    state.rounds = 1
    reg.alias(state, "run-2")
    assert reg.find("run-1", "case-1") is state
    assert reg.find("run-2", "case-1") is state
    assert reg.find("run-9", "case-1") is None
    # 等待本身就是被测行为：TTL 过期清理（极小窗口，非固定时长空等）。
    time_mod.sleep(0.05)
    assert reg.find("run-1", "case-1") is None
    state2 = reg.start("r-1", "c-1")
    state2.rounds = 2
    reg.drop(state2)
    assert reg.find("r-1", "c-1") is None
