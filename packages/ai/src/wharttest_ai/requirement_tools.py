"""需求管理域内置工具（``wharttest__requirement_*``，CONTRACTS-v1 C9）。

把需求管理插件里「AI 生成 / 评审 / 对照后落库」与「查看 / 编辑 / 删除」的既有动作封装成平台内置工具，
让主会话 / 快捷对话 / 平台 MCP 客户端都能使用。模型只产文本；提示词组装、结果解析校验与落库
全部走插件 worker 的确定性动作（真实动作名与入参以 bundled-plugins/requirements/backend/worker.py 为准）：

- 生成：content 落成《AI 生成需求》文档（首次 documents/import；重复生成对同一文档
  documents/upload-version 新修订版）→ ``ai/prepare-split``（full / auto→incremental，按模块
  滚动切批、单次调用至多 12 批，超限如实截断并在结果 warnings 里说明续跑方式）→ 每批一次性模型
  补全（单批失败报可读错误并说明第几批）→ ``ai/prepare-split
  parseRawText`` 逐批解析 → **逐批入库（t-1180：拆完一个模块落一个模块）**：每批候选解析校验
  通过后立即经 ``modules/apply-ai-split`` 落库（added 建新需求，modified
  （经插件解析层按编号映射 impactedReqId）原地更新并打 modified 徽标；单批内部仍原子）；
  某批失败不再作废已入库批次——中止并如实报告已入库模块 / 失败批次 / 剩余模块续跑方式；
  工具侧提示词补结构化变更标记说明并严禁把「（…修改）」类标记写进标题，入库前剥掉标题尾部标记后缀；
- 查看：``requirements/get``（按 id / code 看单条）或 ``requirements/list``（关键词 /
  模块 / 优先级 / 评审状态 / 项目版本过滤）；
- 编辑：``requirements/update``（字段白名单透传，校验错误原样透出）；
- 删除：``requirements/coords`` 先按 ID 核对并取 code / title（不存在的进 missing；一条都不存在按
  ``requirement_not_found`` 拒绝）→ ``requirements/batch`` ``batchAction=delete`` 永久删除（连评审
  记录与变更历史，不可恢复）→ 通知测试用例插件 ``cases/notify-requirement-change`` 给关联用例打
  「需求已删除」标（弱依赖：未安装 / 未授权 / 不可达时跳过，不影响已落库的删除）；
- 评审报告查看：``documents/review/get``（文档维度存取，无报告返回可读「暂无」）；
- 评审生成：``ai/prepare-doc-review`` → 一次性模型补全 → ``documents/review/apply-ai``
  （确定性解析 + 落评审报告与问题清单），apply 后追加末位去重链（``ai/prepare-doc-dedupe``
  → 一次性模型 → ``ai/parse-doc-dedupe``，失败降级为未去重清单）；返回的 issueCount 是
  去重后展示条数（mergedIssueCount 为合并掉的重复问题数）；
- 需码对照：``ai/prepare-req-code-compare`` → 一次性模型补全 → ``compare/align/save``
  （确定性解析 + 按文档 × 修订对落报告）；
- 差异分析：``ai/prepare-doc-diff-analysis`` → 一次性模型补全 → ``compare/doc-diff/save``
  （按文档 × 修订对落分析文本）。
- 逐提交代码变更差异分析：``ai/prepare-commit-impact``（命中缓存直接回结果）→ deps 按提交取
  文件改动（服务端既有单提交取数，逐页取全）→ 一次性模型补全（大提交按插件分析计划逐批 +
  逐轮汇总）→ ``code/commit-impact/save`` 落库；逐提交失败不中断整批；
- 版本差异说明（页面「AI 差异说明」转交同款）：deps 先按 GET 口径读同一服务——已有未过期
  文档直接复用（缓存命中，绝不绕开缓存重新生成）；缺 / 过期才走 POST 侧生成（deps 注入的
  ``generate_project_change_doc``：与路由同一条 ``CoreProjectConfigService.change_doc``，
  按周段缓存只补缺的段、汇总一次调用，``regenerate=False``），权限与页面同口径（project.view）
  在服务端注入方核验，服务层错误按原码透出。
- 文档查重合并：``ai/prepare-doc-dedupe`` → 一次性模型补全（附件补置信度标注口径）→
  工具侧保守阈值过滤（编号存疑 / 置信度不足的分组只报告不合并）→ ``ai/parse-doc-dedupe``
  确定性校验并落库。

写工具一律 approval=always；一次性模型补全不落任何对话会话记录。
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import Field, model_validator
from wharttest_contracts import ServiceError

from .domain_plugin_common import (
    DomainActionError,
    DomainDeps,
    ProjectScopedToolInput,
    clean_lines,
    clean_text,
    invoke_action,
    payload_project_id,
    resolve_project_or_error,
    run_one_shot,
)
from .tool_progress import (
    PROGRESS_TEXT_MAX_CHARS,
    TOOL_PROGRESS_SINK,
    ToolProgressSink,
    report_tool_progress,
)
from .tools import ToolDefinition, define_tool, in_platform_mcp_call_channel

logger = logging.getLogger("wharttest.ai.requirement_tools")

REQUIREMENTS_PLUGIN_ID = "com.wharttest.requirements"
# 测试用例插件：需求删除后通知它给关联用例打「需求已删除」标（页面删除同口径的弱依赖）。
TEST_CASES_PLUGIN_ID = "com.wharttest.test-cases"

REQUIREMENT_GENERATE_TOOL_NAME = "wharttest__requirement_generate"
REQUIREMENT_JOB_GET_TOOL_NAME = "wharttest__requirement_job_get"
REQUIREMENT_DOCUMENT_IMPORT_TOOL_NAME = "wharttest__requirement_document_import"
REQUIREMENT_DOCUMENT_UPLOAD_VERSION_TOOL_NAME = "wharttest__requirement_document_upload_version"
REQUIREMENT_VIEW_TOOL_NAME = "wharttest__requirement_view"
REQUIREMENT_EDIT_TOOL_NAME = "wharttest__requirement_edit"
REQUIREMENT_DELETE_TOOL_NAME = "wharttest__requirement_delete"
REQUIREMENT_REVIEW_VIEW_TOOL_NAME = "wharttest__requirement_review_view"
REQUIREMENT_REVIEW_GENERATE_TOOL_NAME = "wharttest__requirement_review_generate"
REQUIREMENT_CODE_COMPARE_TOOL_NAME = "wharttest__requirement_code_compare"
REQUIREMENT_DIFF_ANALYSIS_TOOL_NAME = "wharttest__requirement_diff_analysis"
REQUIREMENT_COMMIT_IMPACT_TOOL_NAME = "wharttest__requirement_commit_impact"
REQUIREMENT_DOC_DEDUPE_TOOL_NAME = "wharttest__requirement_doc_dedupe"
REQUIREMENT_CODE_DOC_TOOL_NAME = "wharttest__requirement_code_doc"

REQUIREMENT_WRITE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        REQUIREMENT_GENERATE_TOOL_NAME,
        REQUIREMENT_DOCUMENT_IMPORT_TOOL_NAME,
        REQUIREMENT_DOCUMENT_UPLOAD_VERSION_TOOL_NAME,
        REQUIREMENT_EDIT_TOOL_NAME,
        REQUIREMENT_DELETE_TOOL_NAME,
        REQUIREMENT_REVIEW_GENERATE_TOOL_NAME,
        REQUIREMENT_CODE_COMPARE_TOOL_NAME,
        REQUIREMENT_DIFF_ANALYSIS_TOOL_NAME,
        REQUIREMENT_COMMIT_IMPACT_TOOL_NAME,
        REQUIREMENT_DOC_DEDUPE_TOOL_NAME,
        REQUIREMENT_CODE_DOC_TOOL_NAME,
    }
)
REQUIREMENT_READ_TOOL_NAMES: frozenset[str] = frozenset(
    {REQUIREMENT_VIEW_TOOL_NAME, REQUIREMENT_REVIEW_VIEW_TOOL_NAME, REQUIREMENT_JOB_GET_TOOL_NAME}
)
REQUIREMENT_TOOL_NAMES: frozenset[str] = REQUIREMENT_WRITE_TOOL_NAMES | REQUIREMENT_READ_TOOL_NAMES

# 需求文档 import 的派生名带时间戳：同内容重复生成不撞 documents 的名称唯一约束。
_MAX_CONTENT_CHARS = 60_000
# 「全部模块按批拆解」滚动方案——每个模块一批独立模型调用；WHTEST-1403：单次工具调用
# 重新加批数护栏（页面转交对话执行一次只带全量范围，模型侧没有用户交互点，不限批会让
# 大文档一次调用串行发起任意次模型补全）。超限截断必须在结果 warnings 里如实说明剩了
# 哪些模块、怎么续跑（页面与对话侧同款口径：明确范围重新拆解即可补齐剩余模块）。
# 批间互不依赖，任何一批失败即中止并如实说明第几批，绝不静默丢掉尾部模块。
# 默认勾选口径与页面一致：有需求且置信度 >= 60 的模块候选才落库。
_APPLY_MIN_CONFIDENCE = 60
# 单次工具调用允许的最大批数（每批一个模块）：超出部分本次不拆，在 warnings 里如实截断说明。
_MAX_SPLIT_BATCHES = 12
_MAX_LIST_ITEMS = 50
# 单次删除的条数上限：与插件 store 批量删除的入参上限同口径——超出部分 store 会静默丢弃，
# 所以必须在工具入口拦住；删除前核对用的 coords 批量读上限是 200，留有余量。
_MAX_DELETE_IDS = 100
# 工具生成的需求文档固定名（项目内唯一）：重复生成时对它 upload-version 走增量拆解。
_AI_DOC_NAME = "AI 生成需求"
_MAX_REVIEW_ISSUES = 20
_MAX_TEXT_EXCERPT = 1500
# 逐提交影响分析的防护口径：单次工具调用至多分析 N 个提交（每个提交至少一次模型补全，
# 大提交按插件分析计划多批多轮）；超出部分如实截断并在 warnings 里说明续跑方式。
_COMMIT_IMPACT_SHORT_SHA = 7
_MAX_COMMIT_IMPACT_COMMITS = 10
_MAX_COMMIT_IMPACT_ROUNDS = 64  # 逐轮汇总轮数兜底，与页面 analyze 循环同口径
# 评审问题查重的保守自动应用阈值：只有显式标注 confidence=high 且编号全部可校验的分组
# 才自动合并；置信度不足 / 编号存疑的分组只报告不合并（组数 / 来源数上限与插件 parse 层同口径）。
_DEDUPE_AUTO_CONFIDENCE = "high"
_MAX_DEDUPE_GROUPS = 24
_MAX_DEDUPE_SOURCES = 12
# 去重提示词的置信度标注附件（工具侧追加，幂等）：模型逐组自评置信度，工具按它做保守阈值。
_DEDUPE_CONFIDENCE_ADDENDUM_ZH = (
    "\n\n【置信度标注（严格遵守）】\n"
    "- groups 里每个分组必须额外输出 confidence 字段，取值只能是 high / medium / low。\n"
    "- 只有当多个条目描述的是同一根因、合并后不会丢失任何独立问题、且没有语义冲突时才标 high。\n"
    "- 表述相似但根因可能不同、或合并会掩盖独立差异的，一律标 medium 或 low（宁可不合并）。\n"
    "- 只输出合法 JSON，不要输出任何额外说明文字。\n"
)
_DEDUPE_CONFIDENCE_ADDENDUM_EN = (
    "\n\n[Confidence annotation (strict)]\n"
    "- Every group must carry an extra confidence field: high / medium / low.\n"
    "- Use high only when the entries share one root cause, merging loses no distinct issue,\n"
    "- and there is no semantic conflict.\n"
    "- When wording is similar but the root cause may differ, or merging would mask a difference, use medium or low.\n"
    "- Output ONLY valid JSON with no extra prose.\n"
)

REQUIREMENT_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": REQUIREMENT_GENERATE_TOOL_NAME,
        "label": "需求管理 · 生成需求",
        "mode": "写",
        "approval": "always",
        "category": "需求管理",
        "risk": "中风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "从需求文档正文或目标描述生成需求条目并落库：content 先落成需求文档（可追溯），"
            "插件 ai/prepare-split 按模块滚动切批（单次调用至多 12 批，超限截断并在结果 warnings 说明续跑方式），每批一次性模型补全并解析校验，"
            "拆完一个模块立即经 modules/apply-ai-split 落库一个模块（逐批入库）；某批失败不作废已入库"
            "批次，如实报告已入库模块与剩余模块续跑方式。远程 MCP 通道改为立即返回任务句柄（accepted + jobId），"
            "用 wharttest__requirement_job_get 轮询进度与结果。写操作，默认需用户审批。"
        ),
    },
    {
        "name": REQUIREMENT_JOB_GET_TOOL_NAME,
        "label": "需求管理 · 查询生成任务",
        "mode": "读",
        "approval": "never",
        "category": "需求管理",
        "risk": "低风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "查询远程 MCP 通道发起的需求生成异步任务（wharttest__requirement_generate）的进度与最终结果："
            "传入 jobId，running 时返回最新进度与耗时，completed / failed 返回与同步生成一致的结果或错误。"
        ),
    },
    {
        "name": REQUIREMENT_DOCUMENT_IMPORT_TOOL_NAME,
        "label": "需求管理 · 导入需求文档",
        "mode": "写",
        "approval": "always",
        "category": "需求管理",
        "risk": "中风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "导入一份新的需求文档（写操作，默认需用户审批）：正文传 content（工具按 UTF-8 转文件），"
            "或传 filename + fileBase64 上传 md / txt / pdf / docx 等文件（单文件不超过 20 MB）；"
            "可选 name / docType / versionLabel / projectVersionId / changeNote 与自动拆模块 / 需求开关。"
            "只导入文档并返回 documentId / versionId，不调用模型拆解；需要拆需求时再用 "
            "wharttest__requirement_generate 传 documentId。"
        ),
    },
    {
        "name": REQUIREMENT_DOCUMENT_UPLOAD_VERSION_TOOL_NAME,
        "label": "需求管理 · 上传需求文档新修订版",
        "mode": "写",
        "approval": "always",
        "category": "需求管理",
        "risk": "中风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "给已有需求文档上传新修订版（写操作，默认需用户审批）：documentId 必填，正文传 content 或"
            "传 filename + fileBase64；返回 changeRatio / changeKind 与新增模块 / 需求计数。"
            "只上传新版本，不调用模型拆解；需要增量拆需求时再用 wharttest__requirement_generate 传 documentId。"
        ),
    },
    {
        "name": REQUIREMENT_VIEW_TOOL_NAME,
        "label": "需求管理 · 查看需求",
        "mode": "读",
        "approval": "never",
        "category": "需求管理",
        "risk": "低风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "查看当前项目的需求条目：传 id（或 code）看单条详情（含验收标准），"
            "否则按关键词 / 模块 / 优先级 / 评审状态 / 项目版本搜索分页列表。"
        ),
    },
    {
        "name": REQUIREMENT_EDIT_TOOL_NAME,
        "label": "需求管理 · 编辑需求",
        "mode": "写",
        "approval": "always",
        "category": "需求管理",
        "risk": "中风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "按 id 更新需求条目字段（标题 / 描述 / 验收标准 / 优先级 / 评审状态 / 负责人 / 标签 / "
            "所属文档与模块 / 项目版本）。只透传给出的字段，插件侧做校验并把校验错误原样返回。"
            "写操作，默认需用户审批。"
        ),
    },
    {
        "name": REQUIREMENT_DELETE_TOOL_NAME,
        "label": "需求管理 · 删除需求",
        "mode": "写",
        "approval": "always",
        "category": "需求管理",
        "risk": "高风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "按 ID 永久删除需求条目（一次 1–100 条，连同评审记录与变更历史，不可恢复），"
            "并通知测试用例插件给关联用例打上「需求已删除」标记。破坏性写操作，默认必经人工审批确认；"
            "只想下架、以后可能恢复的请用页面的「归档」，不要用本工具。"
        ),
    },
    {
        "name": REQUIREMENT_REVIEW_VIEW_TOOL_NAME,
        "label": "需求管理 · 查看评审报告",
        "mode": "读",
        "approval": "never",
        "category": "需求管理",
        "risk": "低风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "查看某需求文档已有的 AI 评审报告与结论：评分 / 结论 / 摘要 / 检查项与问题清单"
            "（按文档存取，最近一次为准；过长正文截断并注明）。没有报告时返回可读的「暂无评审报告」。"
        ),
    },
    {
        "name": REQUIREMENT_REVIEW_GENERATE_TOOL_NAME,
        "label": "需求管理 · 文档评审",
        "mode": "写",
        "approval": "always",
        "category": "需求管理",
        "risk": "中风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "对需求文档执行 AI 评审并落库：插件 ai/prepare-doc-review 组装评审提示词（按启用维度）→ "
            "一次性模型补全 → documents/review/apply-ai 确定性解析并保存评审报告与问题清单；"
            "带 dimensionId 的单维度评审与既有报告按维度合并（保留其它维度与已处理问题），"
            "不带 dimensionId 的整份评审按整份替换落库；"
            "apply 后追加末位去重链（ai/prepare-doc-dedupe → 模型 → ai/parse-doc-dedupe）；"
            "返回的 issueCount 为去重后展示条数。写操作，默认需用户审批。"
        ),
    },
    {
        "name": REQUIREMENT_CODE_COMPARE_TOOL_NAME,
        "label": "需求管理 · 需码对照",
        "mode": "写",
        "approval": "always",
        "category": "需求管理",
        "risk": "中风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "需求与代码 / 文档修订差异对照并落库：插件 ai/prepare-req-code-compare 组装对照提示词"
            "（incremental：文档两个修订版的章节差异 + 选中版本对的代码变更集联合核对，未带有效"
            "版本对时仅文档修订差异；full：基线以来累计代码变更；code_only：仅代码变更）→ "
            "一次性模型补全 → compare/align/save 确定性解析并保存报告。写操作，默认需用户审批。"
        ),
    },
    {
        "name": REQUIREMENT_DIFF_ANALYSIS_TOOL_NAME,
        "label": "需求管理 · 文档差异分析",
        "mode": "写",
        "approval": "always",
        "category": "需求管理",
        "risk": "中风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "需求文档两个修订版的 AI 差异分析并落库：插件 ai/prepare-doc-diff-analysis 只喂两版差异"
            "（章节 + 变更行）→ 一次性模型补全 → compare/doc-diff/save 按文档 × 修订对保存分析文本。"
            "写操作，默认需用户审批。"
        ),
    },
    {
        "name": REQUIREMENT_COMMIT_IMPACT_TOOL_NAME,
        "label": "需求管理 · 提交影响分析",
        "mode": "写",
        "approval": "always",
        "category": "需求管理",
        "risk": "中风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "逐提交的代码变更差异分析并落库：取目标版本相对基线的提交清单（可指定单个提交），"
            "对每个提交经服务端取该提交的文件改动（含代码 diff）→ 插件 ai/prepare-commit-impact"
            "组装提示词 → 一次性模型补全 → code/commit-impact/save 落库；单次至多 10 个提交，"
            "逐提交失败不中断整批。写操作，默认需用户审批。"
        ),
    },
    {
        "name": REQUIREMENT_DOC_DEDUPE_TOOL_NAME,
        "label": "需求管理 · 评审问题查重合并",
        "mode": "写",
        "approval": "always",
        "category": "需求管理",
        "risk": "中风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "对已有评审报告的问题清单做 AI 查重合并：ai/prepare-doc-dedupe 组装去重提示词 →"
            "一次性模型补全（要求逐组标注置信度）→ 工具侧保守阈值过滤（编号存疑或置信度不足的"
            "分组只报告不合并）→ ai/parse-doc-dedupe 确定性校验并落库。返回合并数量与明细。"
            "写操作，默认需用户审批。"
        ),
    },
    {
        "name": REQUIREMENT_CODE_DOC_TOOL_NAME,
        "label": "需求管理 · 版本差异说明",
        "mode": "写",
        "approval": "always",
        "category": "需求管理",
        "risk": "中风险",
        "scope": "requirements",
        "projectMcpGovernable": True,
        "description": (
            "生成目标项目版本相对起始版本的代码差异说明（页面「AI 差异说明」转交同款）：与"
            "POST /versions/{id}/changeset/doc 同一条领域服务路径——先按 GET 口径读同一服务，"
            "已有未过期文档直接复用（缓存命中不重新生成）；缺 / 过期才生成，按周段缓存只补缺的"
            "段、文档一次汇总后落库。写操作，默认需用户审批。"
        ),
    },
)


def _error_result(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


def _excerpt(text: Any, limit: int = _MAX_TEXT_EXCERPT) -> dict[str, Any]:
    """长正文的摘要片段：超长截断并在输出里注明 truncated。"""
    value = clean_text(text, max_len=limit + 1)
    if len(value) <= limit:
        return {"text": value, "truncated": False}
    return {"text": value[:limit].rstrip() + "…", "truncated": True}


def _require_document(payload: Any) -> str:
    doc_id = clean_text(getattr(payload, "documentId", None), max_len=80)
    if not doc_id:
        raise DomainActionError("invalid_input", "缺少 documentId：请先提供需求文档 ID。")
    return doc_id


def _dict(value: Any) -> dict[str, Any]:
    """形状防御：非 dict 一律按空 dict 处理（worker 结果字段不可信形状）。"""
    return value if isinstance(value, dict) else {}


class RequirementGenerateInput(ProjectScopedToolInput):
    """Input schema for wharttest__requirement_generate.

    两种模式二选一：
    - content 导入模式：content 落成《AI 生成需求》文档后拆解；
    - 文档范围模式（页面「AI 拆分需求」转交同款）：documentId（+ 可选 versionId 指定文档修订版、
      moduleIds 限定模块范围）直接复用 ai/prepare-split 既有参数对已有文档拆解。
    """

    content: str | None = Field(
        default=None,
        max_length=_MAX_CONTENT_CHARS,
        description=(
            "需求文档正文或目标描述（导入模式必填，最长 60000 字符；与 documentId 二选一）。"
            "结构化 Markdown（带标题层级）会先按标题自动切模块再逐模块拆解；自由文本则由模型一次性划分模块与需求。"
        ),
    )
    documentId: str | None = Field(
        default=None,
        max_length=80,
        description=(
            "文档范围模式：已有需求文档 ID（与 content 二选一）。对它做 AI 拆解（多修订版自动走增量"
            "拆解，modified 命中已有需求编号时原地更新并打「修改」徽标）。"
        ),
    )
    versionId: str | None = Field(
        default=None,
        max_length=80,
        description="文档范围模式可选：文档修订版本 ID；省略时用该文档最新修订版。",
    )
    moduleIds: list[str] | None = Field(
        default=None,
        max_length=30,
        description=(
            "文档范围模式可选：限定拆解的模块 ID 列表（页面弹窗选择的范围）；省略时拆解文档全部模块，"
            "文档还没有模块时整份一次拆解。"
        ),
    )
    projectVersionId: str | None = Field(
        default=None,
        description="可选（仅导入模式生效）：需求归属的项目版本 ID。省略时使用目标项目的最新未归档版本。",
    )
    language: Literal["zh", "en"] = Field(default="zh", description="生成需求的文案语言。")


class _RequirementDocumentFileInput(ProjectScopedToolInput):
    """需求文档上传工具的公共入参：content 与 fileBase64 二选一。"""

    filename: str | None = Field(
        default=None,
        max_length=255,
        description=(
            "文件名（含扩展名，如 prd.md / 需求说明.docx / 规格.pdf）。使用 content 时省略默认 "
            "requirement.md；使用 fileBase64 时必填。"
        ),
    )
    content: str | None = Field(
        default=None,
        description=(
            "需求文档正文（纯文本 / Markdown）。与 fileBase64 二选一：由工具按 UTF-8 编码后上传；"
            "非纯文本格式请用 fileBase64。"
        ),
    )
    fileBase64: str | None = Field(
        default=None,
        description=(
            "需求文档文件内容的 Base64（支持 PDF / DOCX 等任意插件可解析格式，单个文件不超过 20 MB）。"
            "与 content 二选一。"
        ),
    )
    language: Literal["zh", "en"] = Field(default="zh", description="文档解析 / 提示语言。")
    projectVersionId: str | None = Field(
        default=None,
        max_length=80,
        description="可选：文档归属的项目版本 ID；省略时由服务端按当前/默认版本处理。",
    )
    moduleLevel: int | None = Field(
        default=None,
        ge=1,
        le=6,
        description="可选：按标题拆分模块时使用的标题层级（1-6）；省略用服务端默认。",
    )

    @model_validator(mode="after")
    def _require_single_file_source(self) -> _RequirementDocumentFileInput:
        has_content = self.content is not None and bool(self.content.strip())
        has_file = bool(str(self.fileBase64 or "").strip())
        if has_content and has_file:
            raise ValueError(
                "content 与 fileBase64 只能二选一：文本正文传 content，文件字节传 fileBase64。"
            )
        if not has_content and not has_file:
            raise ValueError(
                "缺少需求文档内容：请提供 content（文本正文）或 fileBase64（文件 Base64）之一。"
            )
        return self


class RequirementDocumentImportInput(_RequirementDocumentFileInput):
    """Input schema for wharttest__requirement_document_import."""

    name: str | None = Field(
        default=None,
        max_length=140,
        description="可选：文档显示名称；省略时取文件名去掉扩展名。",
    )
    docType: str = Field(
        default="PRD",
        max_length=40,
        description="可选：文档类型，默认 PRD（例如 PRD / SRS / 用户故事）。",
    )
    versionLabel: str = Field(
        default="V1",
        max_length=40,
        description="可选：文档版本标签，默认 V1。",
    )
    changeNote: str = Field(default="", max_length=500, description="可选：变更说明。")
    autoSplitModules: bool = Field(
        default=True,
        description="是否按标题自动拆分模块，默认 true。",
    )
    autoSplitRequirements: bool = Field(
        default=True,
        description="是否随模块自动拆分基础需求条目，默认 true。",
    )


class RequirementDocumentUploadVersionInput(_RequirementDocumentFileInput):
    """Input schema for wharttest__requirement_document_upload_version."""

    documentId: str = Field(
        ...,
        min_length=1,
        max_length=80,
        description="目标需求文档 ID（先用 list_requirement_documents 或 read 工具确认真实文档 ID）。",
    )
    versionLabel: str = Field(
        default="",
        max_length=40,
        description="可选：新修订版版本标签；省略时服务端自动生成。",
    )
    changeNote: str = Field(default="", max_length=500, description="可选：本次修订说明。")
    autoSplitNewModules: bool = Field(
        default=False,
        description="是否自动拆分新修订版新增的模块，默认 false。",
    )
    autoSplitRequirements: bool = Field(
        default=True,
        description="是否自动拆分新修订版中的基础需求条目，默认 true。",
    )


class RequirementJobGetInput(ProjectScopedToolInput):
    """Input schema for wharttest__requirement_job_get."""

    jobId: str = Field(
        ...,
        min_length=1,
        max_length=80,
        description="wharttest__requirement_generate 在远程 MCP 通道返回的异步任务 ID。",
    )


_REQ_GEN_JOB_TTL_SECONDS = 3600.0
_REQ_GEN_JOB_MAX_ENTRIES = 200


@dataclass
class _ReqGenJob:
    job_id: str
    tenant_id: str
    user_id: str
    project_id: str
    project_version_id: str
    status: str = "running"  # running | completed | failed
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None
    progress: str = "任务已受理，正在启动…"
    result: dict[str, Any] | None = None
    task: asyncio.Task[None] | None = None


class _ReqGenJobProgressSink(ToolProgressSink):
    """把后台拆解任务的 report_tool_progress 写入 _ReqGenJob.progress（不占队列内存）。"""

    def __init__(self, job: _ReqGenJob) -> None:
        super().__init__()
        self._job = job

    def push(self, text: str) -> None:
        if self.closed:
            return
        clean = " ".join(str(text or "").split())
        if not clean:
            return
        self._job.progress = clean[:PROGRESS_TEXT_MAX_CHARS]


_REQ_GEN_JOBS_LOCK = threading.Lock()
_REQ_GEN_JOBS: dict[str, _ReqGenJob] = {}


def _prune_req_gen_jobs_locked(now: float) -> None:
    expired = [
        jid
        for jid, j in _REQ_GEN_JOBS.items()
        if j.finished_at is not None and now - j.finished_at >= _REQ_GEN_JOB_TTL_SECONDS
    ]
    for jid in expired:
        _REQ_GEN_JOBS.pop(jid, None)
    if len(_REQ_GEN_JOBS) > _REQ_GEN_JOB_MAX_ENTRIES:
        finished = sorted(
            ((j.finished_at or 0.0, jid) for jid, j in _REQ_GEN_JOBS.items() if j.finished_at is not None),
            key=lambda item: item[0],
        )
        for _ts, jid in finished:
            if len(_REQ_GEN_JOBS) <= _REQ_GEN_JOB_MAX_ENTRIES:
                break
            _REQ_GEN_JOBS.pop(jid, None)


def _caller_user_id(deps: DomainDeps) -> str:
    fn = deps.current_user_id
    if callable(fn):
        try:
            uid = str(fn() or "").strip()
            if uid:
                return uid
        except Exception:  # noqa: BLE001
            pass
    return "u-admin"


class RequirementViewInput(ProjectScopedToolInput):
    """Input schema for wharttest__requirement_view."""

    id: str | None = Field(
        default=None,
        max_length=80,
        description="可选：需求条目 ID；提供时（或提供 code 时）返回单条详情。",
    )
    code: str | None = Field(
        default=None,
        max_length=40,
        description="可选：需求编号（如 REQ-012）；与 id 二选一。",
    )
    keyword: str | None = Field(
        default=None,
        max_length=120,
        description="列表搜索关键词（按编号 / 标题 / 描述等匹配）；id / code 缺省时生效。",
    )
    moduleId: str | None = Field(default=None, max_length=80, description="可选：按模块 ID 过滤。")
    priority: str | None = Field(
        default=None, max_length=8, description="可选：按优先级过滤（P0 / P1 / P2）。"
    )
    reviewStatus: str | None = Field(
        default=None,
        max_length=20,
        description="可选：按评审状态过滤（插件当前支持的取值见需求列表页面）。",
    )
    projectVersionId: str | None = Field(
        default=None, max_length=80, description="可选：按项目版本过滤；省略则返回全部版本。"
    )
    page: int = Field(default=1, ge=1, le=10000, description="页码，默认 1。")
    pageSize: int = Field(default=20, ge=1, le=50, description="每页条数（1-50），默认 20。")


class RequirementEditInput(ProjectScopedToolInput):
    """Input schema for wharttest__requirement_edit."""

    id: str = Field(..., min_length=1, max_length=80, description="要更新的需求条目 ID。")
    title: str | None = Field(default=None, max_length=200, description="新标题；不传则不修改。")
    description: str | None = Field(
        default=None, max_length=20000, description="新描述；不传则不修改。"
    )
    acceptanceCriteria: str | list[str] | None = Field(
        default=None,
        description=(
            "验收标准：字符串（按行拆分）或字符串列表；空列表表示清空。不传则不修改。"
        ),
    )
    priority: str | None = Field(
        default=None, max_length=8, description="优先级 P0 / P1 / P2；插件侧校验，错误原样返回。"
    )
    reviewStatus: str | None = Field(
        default=None,
        max_length=20,
        description="评审状态（取值以插件校验为准，如 draft / pending / approved / rejected）。",
    )
    owner: str | None = Field(default=None, max_length=60, description="负责人显示名。")
    tags: str | list[str] | None = Field(
        default=None, description="标签：逗号分隔字符串或字符串列表（最多 12 个）。"
    )
    documentId: str | None = Field(default=None, max_length=80, description="所属需求文档 ID（空串解除绑定）。")
    moduleId: str | None = Field(default=None, max_length=80, description="所属模块 ID（空串解除绑定）。")
    projectVersionId: str | None = Field(
        default=None, max_length=80, description="归属项目版本 ID（需同时给 projectVersionName 才改名）。"
    )
    projectVersionName: str | None = Field(
        default=None, max_length=120, description="归属项目版本显示名（与 projectVersionId 配套）。"
    )
    changeTag: str = Field(
        ...,
        max_length=16,
        description=(
            "必填：本次编辑写入的变更标记（与页面「变更」徽标同口径）。"
            "取值 new（新增）/ modified（修改）/ deleted（已删除）；空串 \"\" 表示显式清除变更标记。"
            "不传会被拒绝——编辑需求点必须显式声明变更类型。"
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _require_change_tag_declared(cls, data: Any) -> Any:
        # t-1119：编辑必须显式声明变更类型——缺字段给出可读文案（而非框架泛化的
        # Field required），值域与清除语义由 _edit 与插件 store 侧再校验。
        if isinstance(data, dict) and "changeTag" not in data:
            raise ValueError(
                "编辑需求点必须声明变更类型 changeTag：new（新增）/ modified（修改）/ "
                "deleted（已删除）；空串 \"\" 表示清除变更标记。"
            )
        return data


class RequirementDeleteInput(ProjectScopedToolInput):
    """Input schema for wharttest__requirement_delete."""

    requirementIds: list[str] = Field(
        ...,
        min_length=1,
        max_length=_MAX_DELETE_IDS,
        description=(
            "要永久删除的需求条目 ID 列表（1-100 个，来自 wharttest__requirement_view 的结果；"
            "重复的只算一次）。"
        ),
    )


class RequirementReviewViewInput(ProjectScopedToolInput):
    """Input schema for wharttest__requirement_review_view."""

    documentId: str = Field(..., min_length=1, max_length=80, description="需求文档 ID（评审报告按文档存取）。")


class RequirementReviewGenerateInput(ProjectScopedToolInput):
    """Input schema for wharttest__requirement_review_generate."""

    documentId: str = Field(..., min_length=1, max_length=80, description="要评审的需求文档 ID。")
    dimensionId: str | None = Field(
        default=None,
        max_length=80,
        description="可选：只按单个评审维度评审；省略时按项目全部启用维度一次性评审。",
    )
    language: Literal["zh", "en"] = Field(default="zh", description="评审报告语言。")


class RequirementCodeCompareInput(ProjectScopedToolInput):
    """Input schema for wharttest__requirement_code_compare.

    三种模式（与对照工作台同口径）：
    - incremental（默认）：文档两个修订版的差异 + 选中版本对的代码变更联合对照（documentId
      必填；baseProjectVersionId / targetProjectVersionId 带有效版本对（源≠目标）时同时取该
      范围的代码变更集与差异说明参与核对，不带或同值时仅文档修订对照——单版本项目页面
      选择器默认同值）；
    - full：项目基线（缺省取最早的非归档版本）→ 目标版本的累计代码变更对照，
      baseProjectVersionId 可省略由服务端推导；documentId 可选（带上时同时核对文档全文）；
    - code_only：只比两个项目版本之间的代码变更（baseProjectVersionId / targetProjectVersionId
      必填，不传 documentId）。
    """

    mode: Literal["incremental", "full", "code_only"] = Field(
        default="incremental",
        description=(
            "对照模式：incremental 文档修订对 + 选中版本对的代码变更（默认）/ "
            "full 项目基线以来的累计变更 / code_only 只比代码变更。"
        ),
    )
    documentId: str | None = Field(
        default=None,
        max_length=80,
        description=(
            "需求文档 ID：incremental 模式必填（按该文档两个修订版的差异对照，fromVersionId /"
            "toVersionId 缺省取最新两版）；full 模式可选（带上时同时核对文档全文）；code_only 不传。"
        ),
    )
    fromVersionId: str | None = Field(default=None, max_length=80, description="可选：起始修订版 ID。")
    toVersionId: str | None = Field(default=None, max_length=80, description="可选：目标修订版 ID。")
    baseProjectVersionId: str | None = Field(
        default=None,
        max_length=80,
        description=(
            "起始项目版本 ID：code_only 必填；full 可选（省略时取项目里最早的非归档版本作基线）；"
            "incremental 可选（页面转交时携带页面选中的版本对，随报告落库供页面按版本对回读；"
            "带有效版本对（源≠目标）时同时取该范围的代码变更集参与对照）。"
        ),
    )
    targetProjectVersionId: str | None = Field(
        default=None,
        max_length=80,
        description=(
            "目标项目版本 ID：full / code_only 模式必填；incremental 可选（页面转交时携带页面"
            "选中的版本对，随报告落库供页面按版本对回读；带有效版本对时同时取该范围的代码"
            "变更集参与对照）。"
        ),
    )
    language: Literal["zh", "en"] = Field(default="zh", description="对照报告语言。")


class RequirementDiffAnalysisInput(ProjectScopedToolInput):
    """Input schema for wharttest__requirement_diff_analysis."""

    documentId: str = Field(..., min_length=1, max_length=80, description="需求文档 ID。")
    fromVersionId: str | None = Field(default=None, max_length=80, description="可选：起始修订版 ID（缺省取次新版）。")
    toVersionId: str | None = Field(default=None, max_length=80, description="可选：目标修订版 ID（缺省取最新版）。")
    language: Literal["zh", "en"] = Field(default="zh", description="差异分析语言。")


class RequirementCommitImpactInput(ProjectScopedToolInput):
    """Input schema for wharttest__requirement_commit_impact."""

    targetProjectVersionId: str = Field(
        min_length=1,
        max_length=80,
        description="目标项目版本 ID：分析它相对基线的提交。",
    )
    baseProjectVersionId: str | None = Field(
        default=None,
        max_length=80,
        description=(
            "可选：起始项目版本 ID（提交范围 = 它 → 目标版本）；省略时取项目里最早的非归档版本作基线。"
        ),
    )
    repoId: str | None = Field(
        default=None,
        max_length=80,
        description="可选：只分析这个仓库的提交（配合 sha 可精确到单个提交）。",
    )
    sha: str | None = Field(
        default=None,
        max_length=64,
        description="可选：单个提交的 SHA（40 位十六进制，可只给前几位——按变更集里的提交清单前缀匹配）。",
    )
    language: Literal["zh", "en"] = Field(default="zh", description="分析报告语言。")


class RequirementDocDedupeInput(ProjectScopedToolInput):
    """Input schema for wharttest__requirement_doc_dedupe."""

    documentId: str = Field(
        ...,
        min_length=1,
        max_length=80,
        description="需求文档 ID（对它最近一次评审报告的问题清单做查重合并）。",
    )
    language: Literal["zh", "en"] = Field(default="zh", description="去重提示词语言。")


class RequirementCodeDocInput(ProjectScopedToolInput):
    """Input schema for wharttest__requirement_code_doc.

    参数与页面「AI 差异说明」按钮的选择同口径：versionId = 页面目标版本下拉（current），
    base = 页面起始版本下拉；language 决定文档语言（服务端按 版本对 × 语言 一行存取）。
    """

    versionId: str = Field(
        ...,
        min_length=1,
        max_length=80,
        description="目标项目版本 ID（生成它相对起始版本的差异说明）。",
    )
    base: str = Field(
        ...,
        min_length=1,
        max_length=80,
        description="起始项目版本 ID（对比基线，与页面的基线选择一致）。",
    )
    language: Literal["zh", "en"] = Field(default="zh", description="差异说明语言（zh / en）。")


def _summarize_requirement(item: Any, *, detail: bool = False) -> dict[str, Any]:
    data = item if isinstance(item, dict) else {}
    out: dict[str, Any] = {
        "id": clean_text(data.get("id"), max_len=80),
        "code": clean_text(data.get("code"), max_len=40),
        "title": clean_text(data.get("title"), max_len=200),
        "priority": clean_text(data.get("priority"), max_len=8),
        "reviewStatus": clean_text(data.get("reviewStatus"), max_len=20),
        # t-1119：变更徽标随查询返回（new / modified / deleted，空 = 无变更）——
        # 对话模型据此核实拆解入库后的徽标状态，不再凭空推断。
        "changeTag": clean_text(data.get("changeTag"), max_len=16),
        # t-1119：拆解来源文档与修订版——「该需求点拆自哪个文档修订版」；
        # docVersionLabel 为修订版名（doc_versions.version_label，worker 侧 JOIN 提供），
        # docVersionId / docVersionLabel 空串表示早期数据未记录或未绑定修订版。
        "documentId": clean_text(data.get("documentId"), max_len=80),
        "docVersionId": clean_text(data.get("docVersionId"), max_len=80),
        "docVersionLabel": clean_text(data.get("documentVersion") or data.get("docVersionLabel"), max_len=40),
        "moduleName": clean_text(data.get("moduleName"), max_len=80),
        "documentName": clean_text(data.get("documentName"), max_len=140),
    }
    if detail:
        out["description"] = clean_text(data.get("description"), max_len=4000)
        out["acceptanceCriteria"] = clean_lines(data.get("acceptanceCriteria"), max_items=10)
        out["tags"] = clean_lines(data.get("tags"), max_items=12, max_len=40)
        out["owner"] = clean_text(data.get("owner"), max_len=60)
        out["archived"] = bool(data.get("archived"))
        # 模块版本化（t-1120）：需求点本就带 docVersionId，详情一并透出，模块标记见大纲工具。
        out["docVersionId"] = clean_text(data.get("docVersionId"), max_len=80)
    return out


# 标题里的变更标记后缀：中英括号 + 60 字内的「修改 / 新增 / 删除 / 变更 / 更新」或英文
# added / modified / removed / updated 标记（可带编号前缀，如「FR-T-05 · 修改」）。
# 只剥尾部一处、可叠加剥多层；括号内容不含标记关键字的一律不动（如「登录（含验证码）」）。
_TITLE_MARKER_RE = re.compile(
    r"[\s\u00a0]*[（(][^（）()]{0,60}?[（(]?\s*(?:修改|新增|删除|变更|更新|added|modified|removed|updated)"
    r"[\s\u00a0]*[^（）()]{0,60}?[）)]\s*$",
    re.IGNORECASE,
)


def _strip_title_marker_suffix(title: Any) -> str:
    """剥掉标题尾部的「（…修改/新增…）」类变更标记后缀，返回干净标题（纯函数，供用例直测）。

    循环剥到不再变化为止（处理叠加后缀）；若剥完为空（标题本身就是标记）则原样返回，
    绝不返回空标题。
    """
    cleaned = str(title or "").strip()
    while True:
        stripped = _TITLE_MARKER_RE.sub("", cleaned).strip()
        if not stripped or stripped == cleaned:
            return cleaned
        cleaned = stripped


# 拆解模型调用的结构化变更标记附件：与插件 ai_prompts.py 增量提示词同语义（工具侧补齐，
# full 模式也带说明 + 显式禁止把标记写进 title——根因修复：模型把「（FR-T-05 · 修改）」写进
# 标题正是因为提示词没教 changeType 字段）。
_SPLIT_CHANGE_ADDENDUM = (
    "\n\n【结构化变更标记（严格遵守）】\n"
    "- 每条需求必须输出 changeType 字段：added（全新功能点）或 modified（修改 / 扩展已有需求规则）。\n"
    "- changeType=modified 时必须填写 impactedReqCode 为「已有需求清单」中的精确编号（如 REQ-012），"
    "并在 changeSummary 用一句话说明具体变更点；编号无效或缺失时按新增（added）处理。\n"
    "- changeSummary 只描述与旧版的具体差异，不要复述需求本身。\n"
    "- 严禁把「（修改）/（新增）/（FR-xx · 修改）/ (modified)」等任何变更标记写进 title 文本——"
    "变更标记只允许出现在 changeType / impactedReqCode / changeSummary 字段，title 永远是干净的需求名称。\n"
    "- 不要重复输出未发生变化的旧需求。\n"
)

# 增量拆解专用附件（t-1025）：教模型用 changeType=deleted 直接标记不再存在的旧需求——
# 该口径经用户拍板推翻旧「只上报不归档」设计。仅随增量模式追加（全量首拆没有基线清单，
# 解析层对 deleted fail-closed 拒绝该条目），安全口径：只认精确编号、拿不准宁漏勿错删。
_SPLIT_DELETED_ADDENDUM = (
    "\n\n【已删除需求的标记（仅增量拆解，严格遵守）】\n"
    "- 仅当本次拆解存在更早修订版作基线、且新修订版明确不再包含某条旧需求时，"
    "才允许在 modules[].requirements[] 里输出 changeType=\"deleted\"。\n"
    "- changeType=deleted 时 impactedReqCode 必须填「已有需求清单」中的精确编号（如 REQ-012），"
    "changeSummary 用一句话说明该需求为何不再存在；title 沿用旧需求标题，无需新的验收标准。\n"
    "- 编号无效或拿不准时宁可不输出该条（严禁凭猜测标记删除）。\n"
    "- 不要再用 removedRequirements 字段：删除一律通过 changeType=deleted 输出。\n"
)

# 缺 changeType 时的一次自动纠正重试：不改变 t-1119「必须显式声明」契约，
# 只让模型在同批原文上按失败原因重出一份完整候选，避免单条漏字段直接废掉整批。
_SPLIT_CHANGE_REPAIR_NOTE = (
    "\n\n【上次输出校验失败，请修正后重新输出完整结果】\n"
    "- 上一次输出中至少一条需求缺少 changeType 字段：每条需求必须显式输出"
    " changeType=added / modified（增量拆解还可 deleted），不允许缺省。\n"
    "- 请重新输出本次范围内全部模块与需求的完整 JSON 结果，title 保持干净，"
    "不要把变更标记写进标题。\n"
)


def _append_change_addendum(system_prompt: str, *, incremental: bool = False) -> str:
    """把结构化变更标记附件追加到拆解提示词（幂等：已含附件不重复追加）。

    incremental=True（存在更早修订版作基线）时追加教 changeType=deleted 的安全口径；
    全量首拆不追加——全量解析层对 deleted fail-closed（拒绝该条目）。
    """
    base_prompt = str(system_prompt or "")
    if "结构化变更标记" in base_prompt:
        return base_prompt
    addendum = _SPLIT_CHANGE_ADDENDUM + (_SPLIT_DELETED_ADDENDUM if incremental else "")
    return base_prompt.rstrip() + addendum


# 与页面 ui/pageRuns.js 的 LEASE_MS 同口径（150 秒）：page-run 行 updated_at 超过租期视为
# 孤儿行（发起方已不在续租），不再算「进行中」（WHTEST-1385 跨页并发拆解防护共用此判定）。
_PAGE_RUN_LEASE_SECONDS = 150


def _page_run_updated_at_ms(row: dict[str, Any]) -> int:
    """page-run 行的 updated_at 毫秒：兼容毫秒 / 秒数字与 ISO 字符串（store 写 %Y-%m-%dT%H:%M:%SZ）。"""
    text = str(row.get("updatedAt") or row.get("startedAt") or "").strip()
    if not text:
        return 0
    if text.replace(".", "").isdigit():
        value = float(text)
        return int(value if value > 1e11 else value * 1000)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0
    return int(parsed.timestamp() * 1000)


def _page_run_is_live(row: dict[str, Any], now_ms: int) -> bool:
    """page-run 行是否仍在租期内（与页面 isLiveRun 同口径：只有 running 且租期未过才算进行中）。"""
    if str(row.get("status") or "") != "running":
        return False
    updated_ms = _page_run_updated_at_ms(row)
    if not updated_ms:
        return False
    now = now_ms or int(datetime.now().timestamp() * 1000)
    return now - updated_ms <= _PAGE_RUN_LEASE_SECONDS * 1000


def _split_run_key(document_id: str, version_id: str, module_ids: list[str]) -> str:
    """拆解并发占位的范围钥匙：与页面 splitRunKey 同构 documentId:versionId:模块范围。

    模块范围取去重排序后的 id 串（页面转交只传 0/1 个模块，两边逐字符一致），空范围 = all。
    """
    scope = ",".join(sorted(dict.fromkeys(module_ids))) if module_ids else "all"
    return f"{document_id}:{version_id}:{scope}"


# ---------- 转交占位行的工具侧接管（WHTEST-2396 / 2399 / 2403 平台级收口） ----------
#
# 第一性约束：占位行（ai_page_runs）的存活租期只能由「真正在跑的事实源」续约。全量转交
# （WHTEST-1524）后事实源是对话侧工具，不是发起页 iframe——页面心跳既撑不住切页（iframe
# 被销毁，2403 的 Loading 丢失），也感知不到回合被停止（2399 的 Loading 永挂），而工具从不
# 回写终态还让停止后的行永远 running，服务端 acquire 判 busy 挡死重发起（2396）。
# 对照家族四个工具（差异分析 / 需码对照 / 提交影响 / 差异说明）接入拆解 / 评审工具已有的
# 同一范式：开跑原子认领（acquire + adoptHandoff）→ 长任务期间后台续租 → 收尾回写终态
# （done / failed / cancelled）。页面挂载对账据此恢复 / 收敛 / 清孤儿；停止后行是终态，
# 不再 busy，可立即重新发起。

_HANDOFF_RENEW_SECONDS = 30.0  # 续租节拍（租期 150 秒容 4 拍丢失）；与页面心跳同量级

# 与页面 analysisHandoffBusy 同语义的可读拒绝：同范围已有另一页面 / 对话在跑。
_HANDOFF_BUSY_MESSAGE = "同一范围的分析已在另一页面或对话进行中，请等它完成后再发起。"
# 中断回写进占位行 progress.error 的静态文案（页面撤 Loading 后展示）。
_HANDOFF_CANCELLED_MESSAGE = "对话已中断，本次分析未完成，可重新发起。"


def _doc_diff_run_key(document_id: str, from_version_id: str, to_version_id: str) -> str:
    """差异分析转交占位键：与页面 handoffRefresh.docDiffRunKey（AH.runKey 冒号连接）逐字符一致。"""
    return f"doc_diff:{document_id}:{from_version_id}:{to_version_id}"


def _code_doc_run_key(version_id: str, base_id: str, language: str) -> str:
    """差异说明转交占位键：与页面 handoffRefresh.codeDocRunKey 逐字符一致（语言进键）。"""
    return f"code_doc:{version_id}:{base_id}:{language}"


def _compare_align_run_key(
    *,
    mode: str,
    document_id: str,
    from_version_id: str,
    to_version_id: str,
    base_pv_id: str,
    target_pv_id: str,
) -> str:
    """需码对照转交占位键：与页面 CompareWorkbench.getAlignKey 逐字符一致（kind=compare_align）。

    full: ``full|{docId}|{toVersionId}|{targetPvId}``；incremental / code_only:
    ``incremental|{docId}|{fromId}|{toId}|{basePvId}|{targetPvId}``（缺段用空串占位，
    页面无文档对 / 无代码对时同样是空段）。
    """
    if mode == "full":
        return f"full|{document_id}|{to_version_id}|{target_pv_id}"
    return f"incremental|{document_id}|{from_version_id}|{to_version_id}|{base_pv_id}|{target_pv_id}"


def _commit_impact_run_key(commit: dict[str, Any], base_pv_id: str, target_pv_id: str) -> str:
    """提交影响转交占位键：与页面 runImpact 的 runKey 逐字符一致。

    ``commit:{repoKey}@{完整小写sha}:{basePvId}->{targetPvId}``；repoKey 优先仓库 id
    （``id:{repoId}``），没有 id 才退仓库名（与页面 CI.repoKeyOf 同口径）。
    """
    repo_id = str(commit.get("repoId") or "").strip()
    repo_key = f"id:{repo_id}" if repo_id else f"name:{str(commit.get('repoName') or '').strip()}"
    sha = str(commit.get("sha") or "").strip().lower()
    return f"commit:{repo_key}@{sha}:{base_pv_id}->{target_pv_id}"


class _HandoffRun:
    """对话侧工具对一条转交占位行的接管句柄：原子认领 → 后台续租 → 终态回写（全程尽力而为）。

    - ``claim()``：服务端原子 acquire + adoptHandoff（页面转交占位由认领清标记 + 刷新租期，
      直接对话调用则新建行）。返回 True = 同范围已有存活占位（本次未占用任何行，调用方拒绝）；
      False = 认领成功并开始续租；None = 占位通道失败（尽力而为，不阻断分析，页面按既有租期
      机制收敛）。
    - ``settle(status, error=...)``：终态回写，恰好一次；认领失败（busy / 通道异常）时是空操作
      ——行属于对方的进行中展示，不能动。终态行不被后续 running 心跳复活（store 层收口）。
    - 续租协程在认领成功后启动、终态回写时停止；工具因取消 / 异常退出时由 except 路径回写
      cancelled / failed 后收尾，续租协程随之终止。
    """

    def __init__(self, deps: DomainDeps, *, kind: str, action_label: str) -> None:
        self._deps = deps
        self._kind = str(kind)
        self._action_label = str(action_label)
        self._run_key = ""
        self._project_id = ""
        self._owned = False
        self._settled = False
        self._renew_task: asyncio.Task[None] | None = None

    async def claim(self, *, run_key: str, project_id: str) -> bool | None:
        if self._run_key:
            # 防御：一个句柄只认领一次；重复调用按通道失败处理（不阻断主流程）。
            return None
        self._run_key = str(run_key)
        self._project_id = str(project_id)
        try:
            result = await invoke_action(
                self._deps,
                REQUIREMENTS_PLUGIN_ID,
                "ai/page-run-save",
                {
                    "kind": self._kind,
                    "runKey": self._run_key,
                    "progress": {},
                    "acquire": True,
                    "adoptHandoff": True,
                },
                project_id=self._project_id,
                action_label=self._action_label,
            )
        except Exception:  # noqa: BLE001 - 占位通道失败不阻断分析；页面按租期机制收敛
            return None
        busy = bool(result.get("busy")) if isinstance(result, dict) else False
        self._owned = not busy
        if self._owned:
            self._renew_task = asyncio.create_task(self._renew_loop())
        return busy

    async def _renew_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(_HANDOFF_RENEW_SECONDS)
            except asyncio.CancelledError:
                raise
            try:
                await invoke_action(
                    self._deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "ai/page-run-save",
                    {"kind": self._kind, "runKey": self._run_key, "progress": {}},
                    project_id=self._project_id,
                    action_label=f"{self._action_label}续租",
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 单拍续租失败继续下一拍；行按租期兜底
                continue

    async def settle(self, status: str, *, error: str = "") -> None:
        """终态回写（done / failed / cancelled + 可读错误），恰好一次；未认领成功时是空操作。"""
        if self._renew_task is not None:
            task, self._renew_task = self._renew_task, None
            try:
                task.cancel()
            except RuntimeError:
                # 跨事件循环的取消请求（理论上只在异常收尾路径出现）：放弃续租协程即可，
                # 不让它挡住终态回写。
                pass
            try:
                await task  # 干净收割续租协程（取消是预期路径）
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - 续租协程的意外异常不遮蔽终态回写
                pass
        if not self._owned or self._settled:
            return
        self._settled = True
        progress: dict[str, Any] = {"handoffPending": False}
        if error:
            progress["error"] = str(error)
        try:
            await invoke_action(
                self._deps,
                REQUIREMENTS_PLUGIN_ID,
                "ai/page-run-save",
                {"kind": self._kind, "runKey": self._run_key, "progress": progress, "status": str(status)},
                project_id=self._project_id,
                action_label=f"{self._action_label}终态回写",
            )
        except Exception:  # noqa: BLE001 - 回写失败行按租期过期，不遮蔽工具本来的结果 / 异常
            logger.warning("%s 终态回写失败（行按租期过期）：%s", self._action_label, str(status))


def _build_split_batch_plan(prep: dict[str, Any]) -> list[dict[str, str]] | None:
    """与页面同口径的分批计划：模块数 >= 2 且 id / name 逐项对齐才按模块分批，否则整份一次调用。"""
    names = prep.get("targetModules")
    ids = prep.get("targetModuleIds")
    if not isinstance(names, list) or not isinstance(ids, list) or len(names) < 2 or len(ids) != len(names):
        return None
    plan: list[dict[str, str]] = []
    for idx, name_raw in enumerate(names):
        name = clean_text(name_raw, max_len=60)
        mod_id = clean_text(ids[idx], max_len=80)
        if not name or not mod_id:
            return None
        plan.append({"moduleId": mod_id, "name": name})
    return plan or None


def _pick_apply_modules(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """确定性挑选落库候选：有需求且置信度达标的模块；模块内需求全量带选中标记。"""
    chosen: list[dict[str, Any]] = []
    for cand in candidates:
        reqs = cand.get("requirements") if isinstance(cand.get("requirements"), list) else []
        if not reqs:
            continue
        try:
            confidence = int(cand.get("confidence") or 0)
        except (TypeError, ValueError):
            confidence = 0
        if confidence < _APPLY_MIN_CONFIDENCE:
            continue
        chosen.append({**cand, "requirements": reqs})
    return chosen


def _extract_deleted_targets(
    chosen: list[dict[str, Any]],
    removed_suggestions: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """把候选里的 changeType=deleted 条目抽出来走软删通道，其余候选照常落库（t-1025）。

    返回 ``(apply_modules, deleted_targets, deleted_req_ids)``：
    - apply_modules：剔除 deleted 条目后的落库模块（清空的模块丢弃，避免造出空模块）；
    - deleted_targets：软删清单（id / code / title / 理由），供结果概要如实展示；
    - deleted_req_ids：去重后的需求 id，经 removedReqIds 复用导入 diff 的软删口径
      （store.apply_ai_split 的 removed_req_ids 循环：只软删活跃行、保留 history）。
    旧 removedRequirements 通道（模型按旧提示词习惯输出）也一并并入软删清单，
    不再「只上报不归档」。
    """
    apply_modules: list[dict[str, Any]] = []
    deleted_targets: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for cand in chosen:
        reqs = cand.get("requirements") if isinstance(cand.get("requirements"), list) else []
        kept: list[dict[str, Any]] = []
        for r in reqs:
            if not isinstance(r, dict):
                continue
            if str(r.get("changeType") or "").strip().lower() == "deleted":
                rid = clean_text(r.get("impactedReqId"), max_len=80)
                if rid and rid not in seen_ids:
                    seen_ids.add(rid)
                    deleted_targets.append(
                        {
                            "reqId": rid,
                            "reqCode": clean_text(r.get("impactedReqCode"), max_len=40),
                            "reqTitle": clean_text(r.get("impactedReqTitle"), max_len=160)
                            or clean_text(r.get("title"), max_len=160),
                            "summary": clean_text(r.get("changeSummary"), max_len=300),
                        }
                    )
                continue
            kept.append(r)
        if kept:
            apply_modules.append({**cand, "requirements": kept})
    for removed in removed_suggestions:
        rid = clean_text(removed.get("reqId"), max_len=80)
        if rid and rid not in seen_ids:
            seen_ids.add(rid)
            deleted_targets.append(
                {
                    "reqId": rid,
                    "reqCode": clean_text(removed.get("reqCode"), max_len=40),
                    "reqTitle": clean_text(removed.get("reqTitle"), max_len=160),
                    "summary": clean_text(removed.get("reason"), max_len=300),
                }
            )
    deleted_req_ids = [t["reqId"] for t in deleted_targets]
    return apply_modules, deleted_targets, deleted_req_ids


def _deleted_result_note(language: str) -> str:
    """软删口径的结果说明（i18n zh/en 成对）：已删除 = 存档态标签，列表保留可见。"""
    if language == "en":
        return (
            'The "deleted" state is an archived tag: rows stay visible in the list '
            "and can be found via the deleted change-tag filter."
        )
    return "该状态为存档态标签：列表保留可见，可用变更筛选查看。"


def _unmatched_deleted_warning(missed_code: str, *, language: str) -> str:
    """deleted 编号未命中活跃基线的如实上报文案（zh/en 成对）。"""
    code = missed_code or "?"
    if language == "en":
        return (
            f'Deleted marker for code "{code}" did not match any existing requirement; '
            "skipped (prefer missing over a wrong deletion)."
        )
    return f"删除标记编号「{code}」未命中已有需求，已跳过（宁漏勿错删）。"


# ---------------------------------------------------------------------------
# 服务端只读取数依赖（版本变更集 / 差异说明 / 单提交改动 / 版本清单）与推导口径。
# 全部只读、按租户 × 项目上下文取数；未注入或失败一律转可读 DomainActionError，不抛穿。
# ---------------------------------------------------------------------------


async def _call_readonly_dep(
    dep: Callable[..., Any] | None,
    *args: Any,
    unavailable_code: str,
    unavailable_message: str,
    failure_code: str,
    failure_message: str,
    label: str,
) -> Any:
    """调用服务端注入的只读取数依赖：未注入 / 失败都收敛为可读 ``DomainActionError``。"""
    if dep is None:
        raise DomainActionError(unavailable_code, unavailable_message)
    try:
        raw = dep(*args)
        return await raw if inspect.isawaitable(raw) else raw
    except ServiceError as exc:
        raise DomainActionError(str(exc.code or failure_code), str(exc.message or failure_message)) from None
    except Exception as exc:  # noqa: BLE001 - 取数失败收敛为可读错误，堆栈只进日志
        logger.warning("%s失败：%s", label, type(exc).__name__)
        raise DomainActionError(failure_code, failure_message) from None


def _pick_full_baseline(versions: Any, target_pv_id: str) -> str:
    """项目最早且早于目标版本的非归档版本 id（全量对照 / 逐提交分析的推导基线）。

    与页面 getFullBaselinePvId 同口径：排除目标版本与已归档版本，按创建时间最早取；
    若目标版本有合法 createdAt，则仅保留严格早于目标的候选（目标本身已是最早版本时返回空串，
    防止拿更新的版本作基线产生反向 diff）；全部不可解析时按列表顺序取第一项。
    没有候选返回空串。
    """
    items = [item for item in (versions if isinstance(versions, list) else []) if isinstance(item, dict)]
    others = [
        item
        for item in items
        if str(item.get("id") or "").strip()
        and str(item.get("id")).strip() != target_pv_id
        and str(item.get("status") or "") != "archived"
        and not item.get("archivedAt")
    ]
    if not others:
        return ""

    def _epoch_ms(item: dict[str, Any]) -> int:
        text = str(item.get("createdAt") or "").strip()
        if text.replace(".", "").isdigit():
            value = float(text)
            return int(value if value > 1e11 else value * 1000)
        try:
            return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return 0

    target_item = next(
        (item for item in items if str(item.get("id") or "").strip() == target_pv_id),
        None,
    )
    target_epoch = _epoch_ms(target_item) if target_item is not None else 0
    if target_epoch:
        earlier = [(epoch, item) for item in others if 0 < (epoch := _epoch_ms(item)) < target_epoch]
        return str(min(earlier, key=lambda pair: pair[0])[1].get("id")).strip() if earlier else ""
    dated = [(epoch, item) for item in others if (epoch := _epoch_ms(item))]
    if dated:
        return str(min(dated, key=lambda pair: pair[0])[1].get("id")).strip()
    return str(others[0].get("id")).strip()


def _version_name_map(versions: Any) -> dict[str, str]:
    """版本 id → 显示名（保存载荷里的 baseProjectVersionName / targetProjectVersionName 用）。"""
    return {
        str(item.get("id") or "").strip(): str(item.get("name") or "").strip()
        for item in (versions if isinstance(versions, list) else [])
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    }


def _changeset_lists(changeset: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """变更集里的提交 / 文件清单（形状防御：非 dict 条目丢弃，与页面 asChangeset 同口径）。"""
    raw_commits = changeset.get("commits")
    raw_files = changeset.get("files")
    commits = [c for c in (raw_commits if isinstance(raw_commits, list) else []) if isinstance(c, dict)]
    files = [f for f in (raw_files if isinstance(raw_files, list) else []) if isinstance(f, dict)]
    return commits, files


def _changeset_not_ready_message(changeset: dict[str, Any]) -> str:
    """变更集不是 ready 时的可读说明：带上首个失败原因码（静态文案，不含远端返回字节）。"""
    reason = clean_text(changeset.get("reason"), max_len=120)
    for failed in changeset.get("failed") or []:
        if isinstance(failed, dict) and str(failed.get("code") or "").strip():
            reason = reason or clean_text(failed.get("code"), max_len=120)
            break
    detail = f"（原因：{reason}）" if reason else ""
    return (
        "版本变更集当前不可读，无法对照代码变更：请先在版本控制页确认基线与目标版本的锚点"
        f"已完成同步后重试{detail}。"
    )


def _split_no_output_reason(
    *,
    candidate_count: int,
    picked_count: int,
    scope_names: list[str],
    language: str,
) -> str:
    """ai_output_invalid 的原因细分（WHTEST-1567）：区分「没拆出候选」与「拆出了但置信度
    不足」，并带上拆解范围，调用方（对话侧模型 / 页面）不用再猜失败在哪一层。"""
    scope = "、".join(scope_names[:8]) if scope_names else "全部模块"
    if language == "en":
        scope_note = f" (scope: {scope})"
        if candidate_count <= 0:
            return f"The model produced no requirement candidates{scope_note}."
        return (
            f"{candidate_count} module candidate(s) came back but none reached the confidence"
            f" bar for persistence{scope_note}."
        )
    scope_note = f"（范围：{scope}）"
    if candidate_count <= 0:
        return f"模型没有拆出任何需求候选{scope_note}。"
    return (
        f"拆出了 {candidate_count} 个模块候选，但没有一个达到落库置信度阈值{scope_note}。"
    )


def _clean_candidate_modules(raw: Any) -> list[dict[str, Any]]:
    """清洗聚合后的模块候选（模型不可信输出已在插件侧解析过，这里只做限长与形状归一）。"""
    out: list[dict[str, Any]] = []
    for cand in raw if isinstance(raw, list) else []:
        if not isinstance(cand, dict):
            continue
        name = clean_text(cand.get("name"), max_len=60)
        if not name:
            continue
        try:
            confidence = max(0, min(100, int(cand.get("confidence") or 0)))
        except (TypeError, ValueError):
            confidence = 0
        out.append(
            {
                "name": name,
                "description": clean_text(cand.get("description"), max_len=300),
                "confidence": confidence,
                "advice": clean_text(cand.get("advice"), max_len=16),
                "requirements": _clean_candidate_requirements(cand.get("requirements")),
            }
        )
    return out


def _clean_candidate_requirements(raw: Any) -> list[dict[str, Any]]:
    """清洗需求候选：标题剥变更标记后缀 + 结构化变更字段透传（changeType / impactedReqId /
    impactedReqCode / changeSummary 已在插件解析层按编号映射成 impactedReqId，这里原样带过
    给 modules/apply-ai-split：modified 走原地更新打 modified 徽标，deleted 由
    _extract_deleted_targets 抽出走 removedReqIds 软删通道）。

    t-1119：changeType 必须显式声明（added / modified / deleted）——模型漏报不再被默默
    按新增吞掉，而是 invalid_input 快速失败，从源头杜绝变更徽标漏打。"""
    out: list[dict[str, Any]] = []
    for req in raw if isinstance(raw, list) else []:
        if not isinstance(req, dict):
            continue
        title = _strip_title_marker_suffix(clean_text(req.get("title"), max_len=120))
        if not title:
            continue
        change_type = clean_text(req.get("changeType"), max_len=16).strip().lower()
        if change_type not in ("added", "modified", "deleted"):
            raise DomainActionError(
                "invalid_input",
                "模型候选缺少变更类型 changeType：每条需求必须显式输出"
                " added（新增）/ modified（修改）/ deleted（删除），不允许缺省——"
                f"缺失条目标题：{title}",
            )
        out.append(
            {
                "title": title,
                "description": clean_text(req.get("description"), max_len=1000) or title,
                "priority": clean_text(req.get("priority"), max_len=8) or "P1",
                "acceptanceCriteria": clean_lines(req.get("acceptanceCriteria"), max_items=10),
                "changeType": change_type,
                "impactedReqId": clean_text(req.get("impactedReqId"), max_len=80),
                "impactedReqCode": clean_text(req.get("impactedReqCode"), max_len=40),
                "changeSummary": clean_text(req.get("changeSummary"), max_len=300),
            }
        )
    return out




def _active_outline_modules(outline: Any) -> list[dict[str, Any]]:
    """documents/outline 的模块列表 → 本轮拆解范围候选（t-1120）。

    升版对账后 outline 会带模块版本标记：已删除模块（deleted=true）不作为拆解范围候选，
    既不进 scope 校验白名单、也不进拆批计划；id 缺失的条目一律丢弃。
    """
    modules: list[dict[str, Any]] = []
    raw = outline.get("modules") if isinstance(outline, dict) else None
    for m in raw or []:
        if not isinstance(m, dict) or bool(m.get("deleted")):
            continue
        mod_id = clean_text(m.get("id"), max_len=80)
        if not mod_id:
            continue
        modules.append({"id": mod_id, "name": clean_text(m.get("name"), max_len=60)})
    return modules


async def _backfilled_requirement_lines(
    deps: DomainDeps,
    *,
    project_id: str,
    document_id: str,
    chosen: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """落库后回读清单，把条目 id / code 对回本批 chosen（WHTEST-1329）。

    apply-ai-split 只回计数不回条目；没有 id，对话里后续「把第 X 条改成…」就无法用
    wharttest__requirement_edit 落到具体条目。按「模块名 + 标题」对回（大小写不敏感；
    回读失败只影响上下文提示，不推翻已落库结果）。
    """
    req_id_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        listed = await invoke_action(
            deps,
            REQUIREMENTS_PLUGIN_ID,
            "requirements/list",
            {"documentId": document_id, "page": 1, "pageSize": _MAX_LIST_ITEMS},
            project_id=project_id,
            action_label="需求落库清单回读",
        )
        for item in listed.get("items") or []:
            if not isinstance(item, dict):
                continue
            key = (
                clean_text(item.get("moduleName"), max_len=60).casefold(),
                clean_text(item.get("title"), max_len=120).casefold(),
            )
            if key not in req_id_by_key:
                req_id_by_key[key] = {
                    "id": clean_text(item.get("id"), max_len=80),
                    "code": clean_text(item.get("code"), max_len=40),
                }
    except Exception as exc:  # noqa: BLE001 - 回读失败只影响上下文提示，不推翻已落库结果
        logger.warning("需求落库清单回读失败：%s", type(exc).__name__)

    lines: list[dict[str, Any]] = []
    for mod in chosen:
        mod_name = clean_text(mod.get("name"), max_len=60)
        reqs: list[dict[str, Any]] = []
        for r in mod.get("requirements") or []:
            if str(r.get("changeType") or "").strip().lower() == "deleted":
                # 已删除条目不是可编辑的新需求，不进回读清单（软删结果在 deletedRequirements 里展示）
                continue
            ref = req_id_by_key.get((mod_name.casefold(), clean_text(r.get("title"), max_len=120).casefold()), {})
            reqs.append(
                {
                    "id": ref.get("id", ""),
                    "code": ref.get("code", ""),
                    "title": clean_text(r.get("title"), max_len=120),
                    "priority": clean_text(r.get("priority"), max_len=8),
                    "changeType": clean_text(r.get("changeType"), max_len=16) or "added",
                    "impactedReqCode": clean_text(r.get("impactedReqCode"), max_len=40),
                    "changeSummary": clean_text(r.get("changeSummary"), max_len=300),
                }
            )
        lines.append({"module": mod_name, "requirements": reqs})
    return lines




@dataclass
class _SplitBatchesResult:
    """``_run_split_batches`` 的滚动结果：候选四件套语义不变，其余为逐批入库聚合（t-1180）。

    - applied_*：已入库批次的聚合（模块名 / 条数 / 实际发给 apply 的模块条目 / 软删清单与 id、
      以及 created / updated / created_modules / archived 计数）；``apply=False`` 时恒为空 / 0。
    - failed_*：某批失败且已有入库批次时的「部分成功」终态（failed_label 为空 = 全部批次成功
      或首批即败整体抛错）；remaining_modules 为失败批次及其后未入库的模块名（续跑范围）。
    """

    candidates: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    removed_suggestions: list[dict[str, Any]] = field(default_factory=list)
    unmatched_deleted: list[dict[str, Any]] = field(default_factory=list)
    applied_modules: list[str] = field(default_factory=list)
    applied_counts: dict[str, int] = field(default_factory=dict)
    applied_entries: list[dict[str, Any]] = field(default_factory=list)
    applied_deleted_targets: list[dict[str, Any]] = field(default_factory=list)
    applied_deleted_ids: list[str] = field(default_factory=list)
    created: int = 0
    updated: int = 0
    created_modules: int = 0
    archived: int = 0
    failed_label: str = ""
    failed_code: str = ""
    failed_message: str = ""
    remaining_modules: list[str] = field(default_factory=list)


def _applied_batches_text(
    applied_modules: list[str],
    applied_counts: dict[str, int],
    *,
    language: str,
) -> str:
    """已入库模块的短摘要（「模块（N 条）」清单），供部分成功 message / warning 复用。"""
    if language == "en":
        return ", ".join(f"{name} ({applied_counts.get(name, 0)})" for name in applied_modules)
    return "、".join(f"「{name}」（{applied_counts.get(name, 0)} 条）" for name in applied_modules)


def _partial_split_message(
    *,
    applied_modules: list[str],
    applied_counts: dict[str, int],
    failed_label: str,
    failed_reason: str,
    remaining_modules: list[str],
    language: str,
) -> str:
    """部分成功（某批失败、已入库批次保留）的如实报告：已入库哪些模块（条数）、
    失败的第几批与原因、剩余模块如何续跑（限定模块范围重跑即可补齐，modified 按编号幂等）。"""
    applied_text = _applied_batches_text(applied_modules, applied_counts, language=language)
    remaining = remaining_modules or []
    remaining_txt = (
        "、".join(remaining[:10]) + ("…" if len(remaining) > 10 else "") if remaining else "无"
    )
    if language == "en":
        return (
            f"Partial success: applied batches [{applied_text}] were saved; "
            f"{failed_label} failed ({failed_reason}); modules not imported yet: {remaining_txt}. "
            "To finish, rerun the split selecting only those remaining modules "
            "(modified entries update in place by requirement id and will not duplicate)."
        )
    return (
        f"部分成功：已入库并保存 {applied_text}；{failed_label}失败（{failed_reason}），"
        f"未入库模块：{remaining_txt}。续跑方式：重新拆解并在模块范围里只选这些未入库模块即可补齐"
        "（modified 按需求编号幂等更新，不会产生重复需求）。"
    )


def _is_missing_change_type_error(exc: DomainActionError) -> bool:
    return exc.code == "invalid_input" and "changeType" in exc.message and "缺少" in exc.message


async def _run_split_model_and_parse(
    deps: DomainDeps,
    *,
    tenant_id: str,
    project_id: str,
    system_prompt: str,
    prompt: str,
    parse_payload: dict[str, Any],
    action_label: str,
) -> dict[str, Any]:
    text, _model_name = await run_one_shot(
        deps,
        tenant_id=tenant_id,
        project_id=project_id,
        system_prompt=system_prompt,
        prompt=prompt,
    )
    return await invoke_action(
        deps,
        REQUIREMENTS_PLUGIN_ID,
        "ai/prepare-split",
        {**parse_payload, "parseRawText": text},
        project_id=project_id,
        action_label=action_label,
    )


async def _run_split_batches(
    deps: DomainDeps,
    *,
    tenant_id: str,
    project_id: str,
    doc_id: str,
    prep: dict[str, Any],
    plan: list[dict[str, str]],
    language: str,
    expect_scoped: bool = True,
    touch_lock: Callable[[], Awaitable[None]] | None = None,
    fallback_version_id: str = "",
    apply: bool = False,
    whole_document: bool = False,
) -> _SplitBatchesResult:
    """逐批（每批一个模块）模型补全 + 解析 + 逐批落库（t-1180：拆完一个模块落一个模块）。

    WHTEST-1403：单次调用至多 ``_MAX_SPLIT_BATCHES`` 批，超出部分不拆并在 warnings 里如实
    说明截断与续跑方式。每批候选解析校验通过后立即按该批候选调用一次 ``modules/apply-ai-split``
    （apply 口径不变：added/modified、置信度达标，单批内部仍原子）——某批失败不再作废已入库
    批次：中止并转「部分成功」报告（已入库模块与条数、失败的第几批与原因、剩余模块续跑方式
    经 warnings 与 failed_* 字段如实带回）；尚无任何入库批次时保持旧口径整体抛错。
    ``apply=False`` 保持旧「只拆不落」行为（供无落库语义的调用方复用）。删除标记（changeType=deleted）
    按批随该批 apply 走 removedReqIds 软删通道；编号未命中活跃基线的删除标记只如实上报不应用。
    ``whole_document=True``（t-1345）：本次是整份文档范围的拆解运行（moduleIds 为空自动切批），
    逐批 apply 随批带 documentScope=True——store 侧把旧修订版变更标记的清除范围放开到全文档，
    已被移除（软删、不进任何批次）模块名下旧修订版需求的旧徽标也要清掉；多批互不清新标
    （清除只命中 doc_version_id != 目标修订版，本运行新写的标都在目标修订版名下）。
    """
    outcome = _SplitBatchesResult()
    candidates = outcome.candidates
    warnings = outcome.warnings
    removed_suggestions = outcome.removed_suggestions
    unmatched_deleted = outcome.unmatched_deleted
    total = len(plan)
    run_plan = plan
    if total > _MAX_SPLIT_BATCHES:
        run_plan = plan[:_MAX_SPLIT_BATCHES]
        skipped = plan[_MAX_SPLIT_BATCHES:]
        skipped_names = "、".join(str(b.get("name") or b.get("moduleId") or "?") for b in skipped[:10])
        warnings.append(
            f"单次工具调用最多拆 {_MAX_SPLIT_BATCHES} 个模块（本次计划 {total} 个），"
            f"已只拆前面的 {_MAX_SPLIT_BATCHES} 个，剩余 {len(skipped)} 个模块未拆：{skipped_names}。"
            "续跑方式：重新对同一文档发起拆解并在模块范围里明确指定这些剩余模块，"
            "即可只补拆它们（已完成模块不会重复入库）。"
        )
        total = len(run_plan)

    def _abort_or_record(
        exc: DomainActionError,
        label: str,
        failed_module: str,
        remaining_plan: list[dict[str, str]],
    ) -> None:
        # 批次失败：尚无任何入库批次时按旧口径整体抛错；已有入库批次则转部分成功并中止滚动。
        # 未入库范围含失败批次本身（它的模块没写进去）及其后全部批次。
        if not outcome.applied_modules:
            raise DomainActionError(exc.code, f"需求拆解{label}失败：{exc.message}") from None
        outcome.failed_label = label
        outcome.failed_code = exc.code
        outcome.failed_message = exc.message
        outcome.remaining_modules = [
            failed_module,
            *(str(b.get("name") or b.get("moduleId") or "?") for b in remaining_plan),
        ]
        # 部分成功文案由调用方统一拼装并写入 warnings / message（此处只记结构化字段）。

    for idx, batch in enumerate(run_plan, 1):
        if touch_lock is not None:
            # 每批开跑前续租并发占位：长拆解期间让「进行中」对其它页面 / 对话保持可见（WHTEST-1385）
            await touch_lock()
        label = f"第 {idx}/{total} 批（模块「{batch['name']}」）"
        # 对话流进度心跳（tool.progress，fail-quiet）：长拆解期间让用户看见「还在干活」。
        await report_tool_progress(f"拆解中 {label}")
        batch_removed: list[dict[str, Any]] = []
        batch_prep: dict[str, Any] = {}
        batch_candidates: list[dict[str, Any]] = []
        try:
            batch_prep = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "ai/prepare-split",
                {
                    "documentId": doc_id,
                    "versionId": clean_text(prep.get("versionId"), max_len=80),
                    "moduleId": batch["moduleId"],
                    "mode": clean_text(prep.get("mode"), max_len=16) or "full",
                    "language": language,
                },
                project_id=project_id,
                action_label=f"需求拆解提示词准备（{label}）",
            )
            if expect_scoped:
                # 与页面同款防线：模块被改名 / 删除后服务端会退回整份文档范围，那就不是
                # 「这一批只拆这个模块」了——宁失败不发错范围的请求。
                scope = [str(x).strip() for x in (batch_prep.get("targetModules") or [])]
                if scope != [batch["name"]]:
                    raise DomainActionError(
                        "split_scope_changed",
                        f"模块范围校验失败：「{batch['name']}」已不在该文档中（可能被改名或删除），请刷新范围后重试。",
                    )
            batch_system_prompt = _append_change_addendum(
                str(batch_prep.get("systemPrompt") or ""),
                # 增量拆解才教 deleted（全量首拆没有基线清单，解析层 fail-closed 拒绝）
                incremental=(clean_text(batch_prep.get("mode"), max_len=16) or "full") == "incremental",
            )
            batch_prompt = str(batch_prep.get("prompt") or "")
            batch_parse_payload = {
                "documentId": doc_id,
                "versionId": clean_text(batch_prep.get("versionId"), max_len=80),
                "moduleId": batch["moduleId"],
                "mode": clean_text(batch_prep.get("mode"), max_len=16) or "full",
                "language": language,
            }
            parsed = await _run_split_model_and_parse(
                deps,
                tenant_id=tenant_id,
                project_id=project_id,
                system_prompt=batch_system_prompt,
                prompt=batch_prompt,
                parse_payload=batch_parse_payload,
                action_label=f"需求拆解结果解析（{label}）",
            )
            try:
                batch_candidates = _clean_candidate_modules(parsed.get("candidates"))
            except DomainActionError as exc:
                if not _is_missing_change_type_error(exc):
                    raise
                parsed = await _run_split_model_and_parse(
                    deps,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    system_prompt=batch_system_prompt,
                    prompt=batch_prompt + _SPLIT_CHANGE_REPAIR_NOTE,
                    parse_payload=batch_parse_payload,
                    action_label=f"需求拆解结果解析（{label}，缺 changeType 重试）",
                )
                batch_candidates = _clean_candidate_modules(parsed.get("candidates"))
            for missed in parsed.get("unmatchedDeleted") or []:
                if not isinstance(missed, dict):
                    continue
                missed_code = clean_text(missed.get("reqCode"), max_len=40)
                unmatched_deleted.append(
                    {
                        "reqCode": missed_code,
                        "title": clean_text(missed.get("title"), max_len=160),
                        "reason": clean_text(missed.get("reason"), max_len=300),
                    }
                )
                warnings.append(
                    f"{label}：删除标记编号「{missed_code or '?'}」未命中已有需求，已跳过（宁漏勿错删）。"
                    if language != "en"
                    else f"{label}: deleted marker for code \"{missed_code or '?'}\" did not match any "
                    "existing requirement; skipped (prefer missing over a wrong deletion)."
                )
            for removed in parsed.get("removedRequirements") or []:
                if isinstance(removed, dict) and clean_text(
                    removed.get("reqId") or removed.get("reqCode"), max_len=80
                ):
                    entry = {
                        "reqId": clean_text(removed.get("reqId"), max_len=80),
                        "reqCode": clean_text(removed.get("reqCode"), max_len=40),
                        "reqTitle": clean_text(removed.get("reqTitle"), max_len=160),
                        "reason": clean_text(removed.get("reason"), max_len=300),
                    }
                    removed_suggestions.append(entry)
                    batch_removed.append(entry)
        except DomainActionError as exc:
            _abort_or_record(
                exc,
                label,
                str(batch.get("name") or batch.get("moduleId") or "?"),
                run_plan[idx:],
            )
            break  # 已有入库批次：中止滚动，剩余模块经 failed/remaining 如实报告
        if not batch_candidates:
            warnings.append(f"{label}没有拆出需求候选。")
            continue
        candidates.extend(batch_candidates)
        if not apply:
            continue
        # —— 逐批入库（t-1180）：本批解析校验通过后立即落库，不再攒齐最后一次性写 ——
        batch_chosen = _pick_apply_modules(batch_candidates)
        batch_apply_modules, batch_deleted_targets, batch_deleted_ids = _extract_deleted_targets(
            batch_chosen,
            batch_removed,
        )
        if not batch_apply_modules and not batch_deleted_ids:
            warnings.append(
                f"{label}候选未达落库置信度阈值，本批未写入（不影响其它批次）。"
                if language != "en"
                else f"{label}: no candidate reached the persistence confidence bar; batch skipped.",
            )
            continue
        batch_applied = await invoke_action(
            deps,
            REQUIREMENTS_PLUGIN_ID,
            "modules/apply-ai-split",
            {
                "documentId": doc_id,
                "versionId": clean_text(batch_prep.get("versionId"), max_len=80) or fallback_version_id,
                "modules": batch_apply_modules,
                "removedReqIds": batch_deleted_ids,
                "createRequirements": True,
                # t-1345：整份文档范围的拆解运行随批声明 documentScope——store 侧把旧修订版
                # 变更标记的清除范围放开到全文档（已移除模块不进任何批次，旧徽标也要清）。
                **({"documentScope": True} if whole_document else {}),
            },
            project_id=project_id,
            action_label=f"需求落库（{label}）",
        )
        batch_created = int(batch_applied.get("createdRequirementCount") or 0)
        batch_updated = int(batch_applied.get("updatedRequirementCount") or 0)
        outcome.created += batch_created
        outcome.updated += batch_updated
        outcome.created_modules += int(batch_applied.get("createdModuleCount") or 0)
        outcome.archived += int(batch_applied.get("archivedRequirementCount") or 0)
        batch_name = str(batch.get("name") or batch.get("moduleId") or "?")
        outcome.applied_modules.append(batch_name)
        outcome.applied_counts[batch_name] = batch_created + batch_updated
        outcome.applied_entries.extend(batch_apply_modules)
        outcome.applied_deleted_targets.extend(batch_deleted_targets)
        outcome.applied_deleted_ids.extend(batch_deleted_ids)
        # 进度心跳与实际落库时机对齐：每批落库后即时上报（≤200 字截断口径由 sink 收口）。
        await report_tool_progress(f"已入库 {label}（新增 {batch_created} 条、更新 {batch_updated} 条）")
    # WHTEST-1378 / 1382：全部批次滚动跑完，没有「仅拆前 N 批」的恒截断，也就不再需要截断提示。
    return outcome


async def _split_existing_document(
    deps: DomainDeps,
    *,
    tenant_id: str,
    project_id: str,
    document_id: str,
    version_id: str,
    module_ids: list[str],
    language: str,
) -> dict[str, Any]:
    """文档范围模式：对已有需求文档做 AI 拆解并落库（页面「AI 拆分需求」转交同款链路）。

    复用插件 ai/prepare-split 既有参数（documentId / versionId / moduleId / mode=auto）：
    多修订版自动走增量拆解（结构化变更标记），逐批 one-shot → 解析 → 逐批 apply-ai-split 落库
    （t-1180：拆完一个模块落一个模块，某批失败不影响已入库批次）；
    moduleIds 先经 documents/outline 校验归属（越权 / 不存在的模块 ID 直接可读报错，绝不静默放大范围）。
    """
    outline = await invoke_action(
        deps,
        REQUIREMENTS_PLUGIN_ID,
        "documents/outline",
        {"documentId": document_id, "versionId": version_id or None},
        project_id=project_id,
        action_label="需求文档结构查询",
    )
    doc_name = clean_text(outline.get("documentName"), max_len=140)
    # 模块版本化（t-1120）：outline 已带版本标记，拆解范围只取活跃模块（已删除的不进候选）。
    doc_modules = _active_outline_modules(outline)
    module_ids = list(dict.fromkeys(module_ids))
    if module_ids:
        known = {m["id"]: m["name"] for m in doc_modules}
        unknown = [mid for mid in module_ids if mid not in known]
        if unknown:
            raise DomainActionError(
                "module_not_found",
                "以下模块不属于文档《"
                + (doc_name or document_id)
                + "》或不存在："
                + "、".join(unknown[:10])
                + "。请用页面弹窗重新选择模块范围。",
            )
    prep = await invoke_action(
        deps,
        REQUIREMENTS_PLUGIN_ID,
        "ai/prepare-split",
        {
            "documentId": document_id,
            "versionId": version_id or None,
            "mode": "auto",
            "language": language,
        },
        project_id=project_id,
        action_label="需求拆解提示词准备",
    )
    doc_ver_id = clean_text(prep.get("versionId"), max_len=80)

    # WHTEST-1385：跨页并发拆解防护（对话侧库级兜底）。发起页面已在 page-runs 通道登记
    # kind=split_job 的进行中占位（钥匙见 _split_run_key，行按发起人隔离）；同范围已有存活占位
    #（另一页面 / 另一对话正在拆同一范围）即拒绝，双页并发只允许一方入库。本工具开跑即
    # 接管续租、收尾（成功 / 失败）删行；查询 / 续租 / 删行全程尽力而为：page-run 通道不可
    # 用时不拦正常拆解（页面发起侧已有一道同款防护）。
    split_run_key = _split_run_key(document_id, doc_ver_id, module_ids)
    split_lock_live = False

    async def _split_lock_touch(*, acquire: bool = False, adopt_handoff: bool = False) -> bool | None:
        """占位续租；``acquire=True`` 走服务端原子占位（WHTEST-1402）。

        返回 busy 状态：True = 同范围已有存活占位（本次未占用任何行）；False = 占位成功；
        None = 占位通道失败（尽力而为，不阻断拆解）。busy 时绝不删行：那行属于对方的
        进行中展示，删了会破坏另一页面 / 对话的「AI 拆解中」恢复。
        ``adopt_handoff=True``（首触专用）：存活行是页面转交占位（handoffPending）时由
        服务端原子认领（清标记 + 刷新租期），不再误判 busy——否则转交后 150 秒租期内
        重试必被 split_in_progress 拒，拆解永远起不来。
        """
        nonlocal split_lock_live
        try:
            result = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "ai/page-run-save",
                {
                    "kind": "split_job",
                    "runKey": split_run_key,
                    "progress": {"docName": doc_name},
                    "acquire": bool(acquire),
                    "adoptHandoff": bool(adopt_handoff),
                },
                project_id=project_id,
                action_label="拆解进行中占位续租",
            )
            busy = bool(result.get("busy")) if isinstance(result, dict) else False
            split_lock_live = not busy
            return busy
        except DomainActionError:
            # 续租失败不阻断拆解：占位只是并发提示，行按租期过期后防护自然解除
            split_lock_live = False
            return None

    async def _split_lock_release() -> None:
        nonlocal split_lock_live
        if not split_lock_live:
            return
        split_lock_live = False
        try:
            await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "ai/page-run-delete",
                {"kind": "split_job", "runKey": split_run_key},
                project_id=project_id,
                action_label="拆解进行中占位清理",
            )
        except DomainActionError:
            pass  # 删行失败无碍：占位行按租期过期

    try:
        runs = await invoke_action(
            deps,
            REQUIREMENTS_PLUGIN_ID,
            "ai/page-runs",
            {"kind": "split_job"},
            project_id=project_id,
            action_label="拆解进行中占位查询",
        )
        now_ms = _page_run_updated_at_ms({"updatedAt": runs.get("serverNow")})
        for row in runs.get("runs") or []:
            if not isinstance(row, dict) or str(row.get("kind") or "") != "split_job":
                continue
            if str(row.get("runKey") or "") != split_run_key:
                continue
            if _page_run_is_live(row, now_ms):
                # 页面转交占位（handoffPending）就是等本工具首触 acquire 认领的：跳过拒绝，
                # 由下面的原子 acquire 接管（同一锁区间认领 + 清标记）；其余存活行照旧拒绝。
                row_progress = row.get("progress")
                if isinstance(row_progress, dict) and row_progress.get("handoffPending"):
                    continue
                raise DomainActionError(
                    "split_in_progress",
                    "同一文档范围的拆解已在另一页面或对话进行中，本次已拒绝（未写入任何数据）。"
                    "请等那一次完成后再试，或改选其它模块范围。",
                )
    except DomainActionError as exc:
        if str(getattr(exc, "code", "")) == "split_in_progress":
            raise
        # 占位查询通道失败不拦正常拆解（页面发起侧已有一道同款防护）
        logger.warning("拆解占位查询失败（不拦截本次拆解）：%s", exc)
    except Exception:  # noqa: BLE001 - 同上：尽力而为
        pass
    # WHTEST-1402：首次占位走服务端原子 acquire——「先查询后写入」的竞态窗口（查询与
    # save 之间插入同范围另一请求）由此收口：谁后到谁 busy，绝不出现双方都开跑。
    # adopt_handoff=True：页面转交占位（handoffPending）由服务端原子认领，不再误判 busy
    # （否则转交后 150 秒租期内重试必被 split_in_progress 拒）。busy 时抛同一文案拒绝
    # （未写入任何需求数据；占位行不是本次创建的，不删）。
    first_touch_busy = await _split_lock_touch(acquire=True, adopt_handoff=True)
    if first_touch_busy:
        raise DomainActionError(
            "split_in_progress",
            "同一文档范围的拆解已在另一页面或对话进行中，本次已拒绝（未写入任何数据）。"
            "请等那一次完成后再试，或改选其它模块范围。",
        )

    try:
        candidates: list[dict[str, Any]] = []
        warnings: list[str] = []
        removed_suggestions: list[dict[str, Any]] = []
        unmatched_deleted: list[dict[str, Any]] = []
        batch_outcome: _SplitBatchesResult | None = None
        plan: list[dict[str, str]] = []
        if module_ids:
            # 显式模块范围：逐模块成批（页面按模块分批同款），名称取自文档结构。
            known = {m["id"]: m["name"] for m in doc_modules}
            plan = [{"moduleId": mid, "name": known.get(mid) or mid} for mid in module_ids]
            batch_outcome = await _run_split_batches(
                deps,
                tenant_id=tenant_id,
                project_id=project_id,
                doc_id=document_id,
                prep=prep,
                plan=plan,
                language=language,
                touch_lock=_split_lock_touch,
                fallback_version_id=doc_ver_id,
                apply=True,
            )
        else:
            plan = _build_split_batch_plan(prep)
            if plan:
                batch_outcome = await _run_split_batches(
                    deps,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    doc_id=document_id,
                    prep=prep,
                    plan=plan,
                    language=language,
                    touch_lock=_split_lock_touch,
                    fallback_version_id=doc_ver_id,
                    apply=True,
                    # t-1345：moduleIds 为空 = 整份文档范围——旧修订版变更标记按全文档清除
                    whole_document=True,
                )
            else:
                single_system_prompt = _append_change_addendum(
                    str(prep.get("systemPrompt") or ""),
                    incremental=(clean_text(prep.get("mode"), max_len=16) or "full") == "incremental",
                )
                single_prompt = str(prep.get("prompt") or "")
                single_parse_payload = {
                    "documentId": document_id,
                    "versionId": doc_ver_id,
                    "mode": clean_text(prep.get("mode"), max_len=16) or "full",
                    "language": language,
                }
                parsed = await _run_split_model_and_parse(
                    deps,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    system_prompt=single_system_prompt,
                    prompt=single_prompt,
                    parse_payload=single_parse_payload,
                    action_label="需求拆解结果解析",
                )
                try:
                    candidates = _clean_candidate_modules(parsed.get("candidates"))
                except DomainActionError as exc:
                    if not _is_missing_change_type_error(exc):
                        raise
                    parsed = await _run_split_model_and_parse(
                        deps,
                        tenant_id=tenant_id,
                        project_id=project_id,
                        system_prompt=single_system_prompt,
                        prompt=single_prompt + _SPLIT_CHANGE_REPAIR_NOTE,
                        parse_payload=single_parse_payload,
                        action_label="需求拆解结果解析（缺 changeType 重试）",
                    )
                    candidates = _clean_candidate_modules(parsed.get("candidates"))
                for missed in parsed.get("unmatchedDeleted") or []:
                    if isinstance(missed, dict):
                        unmatched_deleted.append(
                            {
                                "reqCode": clean_text(missed.get("reqCode"), max_len=40),
                                "title": clean_text(missed.get("title"), max_len=160),
                                "reason": clean_text(missed.get("reason"), max_len=300),
                            }
                        )
                for removed in parsed.get("removedRequirements") or []:
                    if isinstance(removed, dict) and clean_text(
                        removed.get("reqId") or removed.get("reqCode"), max_len=80
                    ):
                        removed_suggestions.append(
                            {
                                "reqId": clean_text(removed.get("reqId"), max_len=80),
                                "reqCode": clean_text(removed.get("reqCode"), max_len=40),
                                "reqTitle": clean_text(removed.get("reqTitle"), max_len=160),
                                "reason": clean_text(removed.get("reason"), max_len=300),
                            }
                        )
        for missed in unmatched_deleted:
            warnings.append(_unmatched_deleted_warning(str(missed.get("reqCode") or ""), language=language))
        partial_message = ""
        if batch_outcome is not None:
            # 逐批入库（t-1180）：候选已在滚动循环里按批落库，这里只做聚合与部分成功收敛。
            candidates = batch_outcome.candidates
            warnings.extend(batch_outcome.warnings)
            removed_suggestions = batch_outcome.removed_suggestions
            apply_modules = batch_outcome.applied_entries
            deleted_targets = batch_outcome.applied_deleted_targets
            deleted_req_ids = batch_outcome.applied_deleted_ids
            if not apply_modules and not deleted_req_ids and not batch_outcome.failed_label:
                raise DomainActionError(
                    "ai_output_invalid",
                    _split_no_output_reason(
                        candidate_count=len(candidates),
                        picked_count=0,
                        scope_names=[str(b.get("name") or "") for b in plan],
                        language=language,
                    )
                    + "请调整拆解范围或补充需求描述后重试。",
                )
            applied = {
                "createdRequirementCount": batch_outcome.created,
                "updatedRequirementCount": batch_outcome.updated,
                "createdModuleCount": batch_outcome.created_modules,
                "archivedRequirementCount": batch_outcome.archived,
            }
            if batch_outcome.failed_label:
                # 部分成功：已入库批次保留，失败批次与续跑方式如实进 message 与 warnings。
                partial_message = _partial_split_message(
                    applied_modules=batch_outcome.applied_modules,
                    applied_counts=batch_outcome.applied_counts,
                    failed_label=batch_outcome.failed_label,
                    failed_reason=batch_outcome.failed_message,
                    remaining_modules=batch_outcome.remaining_modules,
                    language=language,
                )
                warnings.append(partial_message)
        else:
            chosen = _pick_apply_modules(candidates)
            apply_modules, deleted_targets, deleted_req_ids = _extract_deleted_targets(chosen, removed_suggestions)
            if not apply_modules and not deleted_req_ids:
                raise DomainActionError(
                    "ai_output_invalid",
                    _split_no_output_reason(
                        candidate_count=len(candidates),
                        picked_count=len(chosen),
                        scope_names=[str(b.get("name") or "") for b in plan] if plan else [],
                        language=language,
                    )
                    + "请调整拆解范围或补充需求描述后重试。",
                )
            await report_tool_progress("正在写入需求库…")
            applied = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "modules/apply-ai-split",
                {
                    "documentId": document_id,
                    "versionId": doc_ver_id,
                    "modules": apply_modules,
                    "removedReqIds": deleted_req_ids,
                    "createRequirements": True,
                    # t-1345：整份文档范围（无切批计划）一次性落库同样声明 documentScope
                    "documentScope": True,
                },
                project_id=project_id,
                action_label="需求落库",
            )
    finally:
        await _split_lock_release()
    created_reqs = int(applied.get("createdRequirementCount") or 0)
    updated_reqs = int(applied.get("updatedRequirementCount") or 0)
    created_mods = int(applied.get("createdModuleCount") or 0)
    deleted_applied = int(applied.get("archivedRequirementCount") or 0)
    requirement_lines = await _backfilled_requirement_lines(
        deps, project_id=project_id, document_id=document_id, chosen=apply_modules
    )
    result: dict[str, Any] = {
        "ok": True,
        "projectId": project_id,
        "documentId": document_id,
        "documentName": doc_name,
        "documentVersionId": doc_ver_id,
        "regenerated": True,
        "createdModuleCount": created_mods,
        "createdRequirementCount": created_reqs,
        "updatedRequirementCount": updated_reqs,
        "modules": requirement_lines,
        "warnings": warnings,
    }
    # t-1025：删除不再「只上报」——软删条目如实列出；removedSuggestions 旧字段退役
    if deleted_targets:
        result["deletedRequirements"] = deleted_targets[:50]
        result["deletedRequirementsNote"] = _deleted_result_note(language)
    if updated_reqs:
        result["message"] = (
            f"已生成并保存 {created_reqs} 条新增需求、原地更新 {updated_reqs} 条已有需求"
            f"（已打「修改」徽标，{created_mods} 个新模块），源文档《{doc_name or document_id}》可在需求管理里追溯。"
        )
    else:
        result["message"] = (
            f"已生成并保存 {created_reqs} 条需求（{created_mods} 个新模块），"
            f"源文档《{doc_name or document_id}》可在需求管理里追溯。"
        )
    if deleted_applied:
        result["message"] += (
            f"已将 {deleted_applied} 条旧需求标记为「已删除」（详见 deletedRequirements）。"
            if language != "en"
            else (
                f" {deleted_applied} old requirement(s) were marked as deleted "
                "(see deletedRequirements)."
            )
        )
    if partial_message:
        # 部分成功（t-1180）：某批失败但已入库批次保留——message 换成如实报告版本。
        result["message"] = partial_message
        result["partialSuccess"] = True
    result["editHint"] = (
        "每条需求都带了入库后的 id 与编号：用户要求修改某条内容时，用它的 id 调用"
        " wharttest__requirement_edit 直接更新，不要重新拆解。"
    )
    return result


def _append_dedupe_confidence_addendum(system_prompt: str, *, language: str) -> str:
    """把置信度标注附件追加到去重提示词（幂等：已含附件不重复追加）。"""
    base_prompt = str(system_prompt or "")
    if "confidence" in base_prompt:
        return base_prompt
    addendum = _DEDUPE_CONFIDENCE_ADDENDUM_EN if language == "en" else _DEDUPE_CONFIDENCE_ADDENDUM_ZH
    return base_prompt.rstrip() + addendum


def _extract_json_object(text: str) -> dict[str, Any]:
    """从模型输出里宽松取第一个 JSON 对象（不可信输出：取不到 / 解析失败返回空 dict）。"""
    raw = str(text or "")
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        obj = json.loads(raw[start : end + 1])
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def _filter_dedupe_groups(
    raw_text: str, known_codes: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """保守阈值过滤（纯函数，供直测）：从模型输出提取合并分组，只有「编号全部存在于本次评审、
    无合并环、且（模型标注了置信度时）显式标注 confidence=high」的分组才进自动应用清单；
    其余进 skipped 只报告不合并。模型完全没标注置信度时按页面同款全量应用——附件被模型忽略
    不应让去重失效；只要出现了置信度标注，未标或低标的分组一律不自动合并。
    """
    known = {code.strip() for code in known_codes if code.strip()}
    rows = _extract_json_object(raw_text).get("groups")
    rows = rows if isinstance(rows, list) else []
    saw_confidence = any(
        str(row.get("confidence") or "").strip() for row in rows if isinstance(row, dict)
    )
    def _skip(main: str, sources: list[str], reason: str, why: str) -> None:
        skipped.append({"main": main, "sources": sources, "reason": reason, "why": why})

    safe: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    consumed: set[str] = set()
    for row in rows[:_MAX_DEDUPE_GROUPS]:
        if not isinstance(row, dict):
            continue
        main = str(row.get("main") or "").strip()
        raw_sources = row.get("sources")
        sources = [str(s or "").strip() for s in (raw_sources if isinstance(raw_sources, list) else [])]
        sources = list(dict.fromkeys(s for s in sources if s))[:_MAX_DEDUPE_SOURCES]
        reason = str(row.get("reason") or "").strip()[:300]
        confidence = str(row.get("confidence") or "").strip().lower()
        if not main or main not in known:
            _skip(main, sources, reason, "主条目编号不在本次评审清单里")
            continue
        if not sources:
            _skip(main, sources, reason, "来源编号为空")
            continue
        if main in sources:
            _skip(main, sources, reason, "主条目编号同时出现在来源里（合并环）")
            continue
        if any(source not in known for source in sources):
            _skip(main, sources, reason, "来源编号不在本次评审清单里")
            continue
        if main in consumed or any(source in consumed for source in sources):
            _skip(main, sources, reason, "编号已在其它分组中出现（避免合并环）")
            continue
        if saw_confidence and confidence != _DEDUPE_AUTO_CONFIDENCE:
            _skip(main, sources, reason, f"置信度不足（{confidence or '未标注'}），只报告不自动合并")
            continue
        consumed.add(main)
        consumed.update(sources)
        safe.append({"main": main, "sources": sources, "reason": reason})
    return safe, skipped


def _repo_key_of(commit: dict[str, Any]) -> str:
    """仓库标识（页面 repoKeyOf 同口径）：id 优先、解除关联后退名称；fork 共享历史按仓库分行。"""
    repo_id = str(commit.get("repoId") or "").strip()
    if repo_id:
        return f"id:{repo_id}"
    return f"name:{str(commit.get("repoName") or "").strip()}"


def _legacy_file_evidence(
    changeset_commits: list[dict[str, Any]],
    changeset_files: list[dict[str, Any]],
    changeset_truncated: bool,
    commit: dict[str, Any],
) -> dict[str, Any]:
    """按版本变更集归属的文件证据（页面 fileEvidence 同口径）：变更集没有截断且该仓库在范围里
    只有这一条提交时，变更集文件才能归属给本次提交；否则一条都不给（免得把别的提交的改动算到
    这一次头上）。逐提交取数成功后这套证据会被 changeset 证据覆盖。
    """
    key = _repo_key_of(commit)
    siblings = [c for c in changeset_commits if _repo_key_of(c) == key]
    attributable = not changeset_truncated and len(siblings) == 1
    files = [
        {"path": str(f.get("path") or ""), "status": str(f.get("status") or "modified")}
        for f in changeset_files
        if attributable and _repo_key_of(f) == key and str(f.get("path") or "")
    ]
    return {
        "commitCountInRepo": len(siblings),
        "files": files,
        "basisAttributable": attributable,
    }


def _commit_impact_request(
    commit: dict[str, Any],
    *,
    evidence: dict[str, Any],
    base_pv_id: str,
    target_pv_id: str,
    base_pv_name: str,
    target_pv_name: str,
    language: str,
) -> dict[str, Any]:
    """页面 buildRequest 同款逐字段白名单投影：作者 / 提交者姓名邮箱、父提交 SHA 一律不下发；
    文件证据（变更集归属的路径清单）由调用方在取数后合并进来。
    """
    commit_time = commit.get("commitTime")
    parents = commit.get("parents")
    request: dict[str, Any] = {
        "commitSha": str(commit.get("sha") or "").strip().lower(),
        "repoId": str(commit.get("repoId") or "").strip(),
        "repoName": str(commit.get("repoName") or "").strip(),
        "commitSummary": clean_text(commit.get("summary"), max_len=300),
        "commitTime": commit_time
        if isinstance(commit_time, int) and not isinstance(commit_time, bool)
        else None,
        "parentCount": len(parents) if isinstance(parents, list) else 0,
        "commitCountInRepo": int(evidence.get("commitCountInRepo") or 0),
        "files": list(evidence.get("files") or []),
        "baseProjectVersionId": base_pv_id,
        "targetProjectVersionId": target_pv_id,
        "baseProjectVersionName": base_pv_name,
        "targetProjectVersionName": target_pv_name,
        "language": "en" if language == "en" else "zh",
        "force": False,
    }
    if evidence.get("basisAttributable") and evidence.get("truncated"):
        request["filesTruncated"] = True
    return request


async def _analyze_commit_impact(
    deps: DomainDeps,
    *,
    tenant_id: str,
    project_id: str,
    commit: dict[str, Any],
    changeset_commits: list[dict[str, Any]],
    changeset_files: list[dict[str, Any]],
    changeset_truncated: bool,
    base_pv_id: str,
    target_pv_id: str,
    base_pv_name: str,
    target_pv_name: str,
    language: str,
) -> dict[str, Any]:
    """单个提交的影响分析整链（页面 analyze 同款）：deps 取该提交的文件改动 → prepare（命中
    缓存直接回结果）→ 一次性模型补全（大提交按插件分析计划逐批 + 逐轮汇总）→ save 落库。
    取数失败按退回口径继续（fallbackCode/fallbackReason 随请求走）；prepare / 模型 / save 失败
    抛 ``DomainActionError`` 由调用方按提交隔离。
    """
    repo_id = str(commit.get("repoId") or "").strip()
    repo_name = str(commit.get("repoName") or "").strip()
    sha = str(commit.get("sha") or "").strip().lower()
    short_sha = sha[:_COMMIT_IMPACT_SHORT_SHA] or "?"
    label = f"{repo_name or repo_id or "?"}@{short_sha}"
    if not repo_id or not sha:
        raise DomainActionError(
            "invalid_input", f"提交 {label} 缺少仓库 ID 或完整提交 SHA，无法取文件改动。"
        )
    evidence = _legacy_file_evidence(changeset_commits, changeset_files, changeset_truncated, commit)
    request = _commit_impact_request(
        commit,
        evidence=evidence,
        base_pv_id=base_pv_id,
        target_pv_id=target_pv_id,
        base_pv_name=base_pv_name,
        target_pv_name=target_pv_name,
        language=language,
    )
    try:
        fetched = await _call_readonly_dep(
            deps.fetch_commit_changes,
            tenant_id,
            project_id,
            repo_id,
            sha,
            unavailable_code="commit_changes_unavailable",
            unavailable_message="单提交文件改动取数能力当前不可用：服务端未注入取数依赖。",
            failure_code="commit_changes_failed",
            failure_message=f"提交 {label} 的文件改动取数失败，请稍后重试。",
            label="单提交文件改动取数",
        )
        raw_files = fetched.get("files") if isinstance(fetched, dict) else None
        request["fileBasis"] = "commit"
        request["evidence"] = "changeset"
        request["files"] = [f for f in (raw_files if isinstance(raw_files, list) else []) if isinstance(f, dict)]
        request["filesTruncated"] = bool(fetched.get("truncated")) if isinstance(fetched, dict) else False
        files_total = fetched.get("filesTotal") if isinstance(fetched, dict) else None
        if isinstance(files_total, int) and not isinstance(files_total, bool) and files_total >= 0:
            request["filesTotal"] = files_total
        truncation_reason = fetched.get("truncationReason") if isinstance(fetched, dict) else ""
        if truncation_reason:
            request["truncationReason"] = clean_text(truncation_reason, max_len=200)
    except DomainActionError as exc:
        # 退回口径（页面同款）：文件证据按请求走的原因码标注，服务端在结果里写明，分析继续。
        request["fallbackCode"] = "failed"
        request["fallbackReason"] = clean_text(exc.message, max_len=200)
    prep = await invoke_action(
        deps,
        REQUIREMENTS_PLUGIN_ID,
        "ai/prepare-commit-impact",
        request,
        project_id=project_id,
        action_label=f"提交影响分析提示词准备（{label}）",
    )
    if prep.get("cached") is True:
        analysis = prep.get("analysis") if isinstance(prep.get("analysis"), dict) else {}
        changed_paths = [
            {
                "path": clean_text(f.get("path"), max_len=300),
                "status": clean_text(f.get("status") or "modified", max_len=32),
            }
            for f in (request.get("files") or [])[:50]
            if isinstance(f, dict) and clean_text(f.get("path"), max_len=300)
        ]
        return {
            "repoId": repo_id,
            "repoName": repo_name,
            "sha": short_sha,
            "fullSha": sha,
            "summary": request["commitSummary"],
            "status": "cached",
            "fileCount": len(request.get("files") or []),
            "files": changed_paths,
            "analysis": _excerpt(analysis.get("content"), 1200),
        }
    plan = prep.get("plan") if isinstance(prep.get("plan"), dict) else None
    steps = [s for s in ((plan or {}).get("steps") or []) if isinstance(s, dict)]
    batched = bool(plan is not None and steps and not plan.get("single"))
    step_outputs: list[dict[str, Any]] = []
    model_name = ""
    raw_text = ""
    if batched and plan is not None:
        # 大提交：逐批「取提示词 → 调模型」摘录要点，再逐轮汇总成一份（服务端按同一份文件改动
        # 重算计划并逐步核对，少一步都拒绝落库）。
        for step in steps:
            pack = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "ai/prepare-commit-impact",
                {
                    **request,
                    "step": step.get("group"),
                    "batchCount": plan.get("batchCount"),
                    "units": step.get("units"),
                },
                project_id=project_id,
                action_label=f"提交影响分析分批提示词（{label}）",
            )
            text, model_name = await run_one_shot(
                deps,
                tenant_id=tenant_id,
                project_id=project_id,
                system_prompt=str(pack.get("systemPrompt") or ""),
                prompt=str(pack.get("prompt") or ""),
            )
            step_outputs.append(
                {
                    "round": 0,
                    "group": step.get("group"),
                    "kind": "batch",
                    "units": step.get("units"),
                    "text": text,
                }
            )
        notes = list(step_outputs)
        for round_no in range(1, _MAX_COMMIT_IMPACT_ROUNDS + 1):
            probe = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "ai/prepare-commit-impact",
                {**request, "step": {"round": round_no, "group": 0}, "notes": notes},
                project_id=project_id,
                action_label=f"提交影响分析汇总提示词（{label}）",
            )
            info = probe.get("step") if isinstance(probe.get("step"), dict) else {}
            if str(info.get("kind") or "merge") != "reduce":
                raw_text, model_name = await run_one_shot(
                    deps,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    system_prompt=str(probe.get("systemPrompt") or ""),
                    prompt=str(probe.get("prompt") or ""),
                )
                break
            raw_groups = info.get("groups")
            group_count = raw_groups if isinstance(raw_groups, int) and raw_groups >= 1 else 1
            merged: list[dict[str, Any]] = []
            for group in range(group_count):
                pack = (
                    probe
                    if group == 0
                    else await invoke_action(
                        deps,
                        REQUIREMENTS_PLUGIN_ID,
                        "ai/prepare-commit-impact",
                        {**request, "step": {"round": round_no, "group": group}, "notes": notes},
                        project_id=project_id,
                        action_label=f"提交影响分析汇总提示词（{label}）",
                    )
                )
                text, model_name = await run_one_shot(
                    deps,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    system_prompt=str(pack.get("systemPrompt") or ""),
                    prompt=str(pack.get("prompt") or ""),
                )
                pack_step = pack.get("step") if isinstance(pack.get("step"), dict) else {}
                raw_sources = pack_step.get("sources")
                merged.append(
                    {
                        "round": round_no,
                        "group": group,
                        "kind": "reduce",
                        "sources": [s for s in (raw_sources if isinstance(raw_sources, list) else [])],
                        "text": text,
                    }
                )
            step_outputs.extend(merged)
            notes = merged
    else:
        raw_text, model_name = await run_one_shot(
            deps,
            tenant_id=tenant_id,
            project_id=project_id,
            system_prompt=str(prep.get("systemPrompt") or ""),
            prompt=str(prep.get("prompt") or ""),
        )
    save_payload: dict[str, Any] = {
        **request,
        "docSetFingerprint": clean_text(prep.get("docSetFingerprint"), max_len=80),
        "evidenceKey": clean_text(prep.get("evidenceKey"), max_len=200),
        "rawText": raw_text,
        "model": model_name,
    }
    if batched:
        save_payload["steps"] = step_outputs
    saved = await invoke_action(
        deps,
        REQUIREMENTS_PLUGIN_ID,
        "code/commit-impact/save",
        save_payload,
        project_id=project_id,
        action_label=f"提交影响分析落库（{label}）",
    )
    analysis = saved.get("analysis") if isinstance(saved.get("analysis"), dict) else {}
    changed_paths = [
        {
            "path": clean_text(f.get("path"), max_len=300),
            "status": clean_text(f.get("status") or "modified", max_len=32),
        }
        for f in (request.get("files") or [])[:50]
        if isinstance(f, dict) and clean_text(f.get("path"), max_len=300)
    ]
    return {
        "repoId": repo_id,
        "repoName": repo_name,
        "sha": short_sha,
        "fullSha": sha,
        "summary": request["commitSummary"],
        "status": "saved",
        "fileCount": len(request.get("files") or []),
        "files": changed_paths,
        "analysis": _excerpt(analysis.get("content"), 1200),
    }


def build_requirement_tools(

    *,
    deps: DomainDeps,
    default_project_version: Any = None,
) -> list[ToolDefinition]:
    """Build the requirement domain tools bound to server-injected dependencies."""

    async def _default_version(tenant_id: str, project_id: str) -> str:
        if default_project_version is None:
            return ""
        raw = default_project_version(tenant_id, project_id)
        if hasattr(raw, "__await__"):
            raw = await raw
        return str(raw or "").strip()

    async def _resolve_project(requested_project_id: str | None = None) -> tuple[str, str, str]:
        return resolve_project_or_error(deps, requested_project_id)

    async def _generate(payload: RequirementGenerateInput) -> dict[str, Any]:
        async def _run_generate_core(
            payload: RequirementGenerateInput,
            *,
            tenant_id: str,
            project_id: str,
            pv_id: str,
            doc_scope_id: str,
            content: str,
        ) -> dict[str, Any]:
            if doc_scope_id:
                return await _split_existing_document(
                    deps,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    document_id=doc_scope_id,
                    version_id=clean_text(payload.versionId, max_len=80),
                    module_ids=[
                        clean_text(m, max_len=80)
                        for m in (payload.moduleIds or [])
                        if clean_text(m, max_len=80)
                    ],
                    language=payload.language,
                )
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            # 重复生成复用同一份《AI 生成需求》文档：已有 → upload-version 新修订版，
            # ai/prepare-split mode=auto 落进增量拆解（插件提示词教 changeType /
            # impactedReqCode / changeSummary，解析层按编号把 impactedReqCode 映射成
            # impactedReqId），apply-ai-split 对 modified 命中项原地更新并打 modified
            # 徽标；首次生成才 documents/import（全文按 added 入库）。
            listed_docs = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "documents/list",
                {},  # WHTEST-1366：不按项目版本过滤——《AI 生成需求》全版本按名查找，命中即复用；
                # 带版本过滤会在用户切换版本后找不到既有文档，再 import 就撞文档名唯一约束。
                project_id=project_id,
                action_label="需求文档查询",
            )
            existing_doc = next(
                (
                    item
                    for item in (listed_docs.get("items") if isinstance(listed_docs.get("items"), list) else [])
                    if isinstance(item, dict)
                    and str(item.get("name") or "").strip().lower() == _AI_DOC_NAME.lower()
                ),
                None,
            )
            file_payload = {
                "filename": f"ai-generated-{stamp}.md",
                "fileBase64": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                "projectVersionId": pv_id,
                "language": payload.language,
            }
            if existing_doc is not None:
                doc_id = clean_text(existing_doc.get("id"), max_len=80)
                uploaded = await invoke_action(
                    deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "documents/upload-version",
                    {
                        "documentId": doc_id,
                        **file_payload,
                        "versionLabel": "",
                        "changeNote": "AI 重新生成（wharttest__requirement_generate）",
                    },
                    project_id=project_id,
                    action_label="需求文档新修订版上传",
                )
                doc_data = uploaded.get("document") if isinstance(uploaded.get("document"), dict) else {}
                doc_ver_id = clean_text(uploaded.get("versionId"), max_len=80)
                split_mode = "auto"
                regenerated = True
            else:
                imported = await invoke_action(
                    deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "documents/import",
                    {
                        **file_payload,
                        "name": _AI_DOC_NAME,
                        "docType": "PRD",
                        "versionLabel": "V1",
                    },
                    project_id=project_id,
                    action_label="需求文档导入",
                )
                doc_data = imported.get("document") if isinstance(imported.get("document"), dict) else {}
                doc_id = clean_text(doc_data.get("id"), max_len=80)
                doc_ver_id = clean_text(imported.get("versionId"), max_len=80)
                split_mode = "full"
                regenerated = False
            if not doc_id:
                raise DomainActionError("import_invalid", "需求文档导入结果缺少文档 ID。")
            prep = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "ai/prepare-split",
                {
                    "documentId": doc_id,
                    "versionId": doc_ver_id,
                    "mode": split_mode,
                    "language": payload.language,
                },
                project_id=project_id,
                action_label="需求拆解提示词准备",
            )
            candidates: list[dict[str, Any]] = []
            warnings: list[str] = []
            removed_suggestions: list[dict[str, Any]] = []
            unmatched_deleted: list[dict[str, Any]] = []
            batch_outcome: _SplitBatchesResult | None = None
            plan = _build_split_batch_plan(prep)
            if plan:
                batch_outcome = await _run_split_batches(
                    deps,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    doc_id=doc_id,
                    prep=prep,
                    plan=plan,
                    language=payload.language,
                    fallback_version_id=doc_ver_id,
                    apply=True,
                    # t-1345：内容整份重新生成同样没有模块范围 = 整份文档运行，全文档清旧标
                    whole_document=True,
                )
                candidates = batch_outcome.candidates
                warnings = list(batch_outcome.warnings)
                removed_suggestions = batch_outcome.removed_suggestions
                unmatched_deleted = batch_outcome.unmatched_deleted
            else:
                text, _model_name = await run_one_shot(
                    deps,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    system_prompt=_append_change_addendum(
                        str(prep.get("systemPrompt") or ""),
                        incremental=(clean_text(prep.get("mode"), max_len=16) or split_mode) == "incremental",
                    ),
                    prompt=str(prep.get("prompt") or ""),
                )
                parsed = await invoke_action(
                    deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "ai/prepare-split",
                    {
                        "documentId": doc_id,
                        "versionId": clean_text(prep.get("versionId"), max_len=80) or doc_ver_id,
                        "mode": clean_text(prep.get("mode"), max_len=16) or split_mode,
                        "parseRawText": text,
                        "language": payload.language,
                    },
                    project_id=project_id,
                    action_label="需求拆解结果解析",
                )
                candidates = _clean_candidate_modules(parsed.get("candidates"))
                for missed in parsed.get("unmatchedDeleted") or []:
                    if isinstance(missed, dict):
                        unmatched_deleted.append(
                            {
                                "reqCode": clean_text(missed.get("reqCode"), max_len=40),
                                "title": clean_text(missed.get("title"), max_len=160),
                                "reason": clean_text(missed.get("reason"), max_len=300),
                            }
                        )
                for removed in parsed.get("removedRequirements") or []:
                    if isinstance(removed, dict) and clean_text(
                        removed.get("reqId") or removed.get("reqCode"), max_len=80
                    ):
                        removed_suggestions.append(
                            {
                                "reqId": clean_text(removed.get("reqId"), max_len=80),
                                "reqCode": clean_text(removed.get("reqCode"), max_len=40),
                                "reqTitle": clean_text(removed.get("reqTitle"), max_len=160),
                                "reason": clean_text(removed.get("reason"), max_len=300),
                            }
                        )
            for missed in unmatched_deleted:
                warnings.append(_unmatched_deleted_warning(str(missed.get("reqCode") or ""), language=payload.language))
            partial_message = ""
            if batch_outcome is not None:
                # 逐批入库（t-1180）：候选已在滚动循环里按批落库，这里只做聚合与部分成功收敛。
                apply_modules = batch_outcome.applied_entries
                deleted_targets = batch_outcome.applied_deleted_targets
                deleted_req_ids = batch_outcome.applied_deleted_ids
                if not apply_modules and not deleted_req_ids and not batch_outcome.failed_label:
                    raise DomainActionError(
                        "ai_output_invalid",
                        "模型没有拆出可落库的需求候选（或置信度过低），请补充更明确的需求描述后重试。",
                    )
                applied = {
                    "createdRequirementCount": batch_outcome.created,
                    "updatedRequirementCount": batch_outcome.updated,
                    "createdModuleCount": batch_outcome.created_modules,
                    "archivedRequirementCount": batch_outcome.archived,
                }
                if batch_outcome.failed_label:
                    # 部分成功：已入库批次保留，失败批次与续跑方式如实进 message 与 warnings。
                    partial_message = _partial_split_message(
                        applied_modules=batch_outcome.applied_modules,
                        applied_counts=batch_outcome.applied_counts,
                        failed_label=batch_outcome.failed_label,
                        failed_reason=batch_outcome.failed_message,
                        remaining_modules=batch_outcome.remaining_modules,
                        language=payload.language,
                    )
                    warnings.append(partial_message)
            else:
                chosen = _pick_apply_modules(candidates)
                apply_modules, deleted_targets, deleted_req_ids = _extract_deleted_targets(chosen, removed_suggestions)
                if not apply_modules and not deleted_req_ids:
                    raise DomainActionError(
                        "ai_output_invalid",
                        "模型没有拆出可落库的需求候选（或置信度过低），请补充更明确的需求描述后重试。",
                    )
                await report_tool_progress("正在写入需求库…")
                applied = await invoke_action(
                    deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "modules/apply-ai-split",
                    {
                        "documentId": doc_id,
                        "versionId": clean_text(prep.get("versionId"), max_len=80) or doc_ver_id,
                        "modules": apply_modules,
                        "removedReqIds": deleted_req_ids,
                        "createRequirements": True,
                        # t-1345：内容整份重新生成（无切批计划）同样按整份文档清旧标
                        "documentScope": True,
                    },
                    project_id=project_id,
                    action_label="需求落库",
                )
            created_reqs = int(applied.get("createdRequirementCount") or 0)
            updated_reqs = int(applied.get("updatedRequirementCount") or 0)
            created_mods = int(applied.get("createdModuleCount") or 0)
            deleted_applied = int(applied.get("archivedRequirementCount") or 0)
            requirement_lines = await _backfilled_requirement_lines(
                deps, project_id=project_id, document_id=doc_id, chosen=apply_modules
            )
            doc_name = clean_text(doc_data.get("name"), max_len=140) or _AI_DOC_NAME
            result = {
                "ok": True,
                "projectId": project_id,
                "documentId": doc_id,
                "documentName": doc_name,
                "projectVersionId": pv_id,
                "regenerated": regenerated,
                "createdModuleCount": created_mods,
                "createdRequirementCount": created_reqs,
                "updatedRequirementCount": updated_reqs,
                "modules": requirement_lines,
                "warnings": warnings,
            }
            # t-1025：删除不再「只上报」——软删条目如实列出；removedSuggestions 旧字段退役
            if deleted_targets:
                result["deletedRequirements"] = deleted_targets[:50]
                result["deletedRequirementsNote"] = _deleted_result_note(payload.language)
            if updated_reqs:
                result["message"] = (
                    f"已生成并保存 {created_reqs} 条新增需求、原地更新 {updated_reqs} 条已有需求"
                    f"（已打「修改」徽标，{created_mods} 个新模块），源文档《{doc_name}》可在需求管理里追溯。"
                )
            else:
                result["message"] = (
                    f"已生成并保存 {created_reqs} 条需求（{created_mods} 个新模块），"
                    f"源文档《{doc_name}》可在需求管理里追溯。"
                )
            if deleted_applied:
                result["message"] += (
                    f"已将 {deleted_applied} 条旧需求标记为「已删除」（详见 deletedRequirements）。"
                    if payload.language != "en"
                    else (
                        f" {deleted_applied} old requirement(s) were marked as deleted "
                        "(see deletedRequirements)."
                    )
                )
            if partial_message:
                # 部分成功（t-1180）：某批失败但已入库批次保留——message 换成如实报告版本。
                result["message"] = partial_message
                result["partialSuccess"] = True
            result["editHint"] = (
                "每条需求都带了入库后的 id 与编号：用户要求修改某条内容时，用它的 id 调用"
                " wharttest__requirement_edit 直接更新，不要重新拆解。"
            )
            return result


        try:
            tenant_id, project_id, _project_name = await _resolve_project(payload_project_id(payload))
            pv_id = clean_text(payload.projectVersionId, max_len=80) or await _default_version(
                tenant_id, project_id
            )
            doc_scope_id = clean_text(payload.documentId, max_len=80)
            content = (payload.content or "").strip()
            if doc_scope_id and content:
                raise DomainActionError(
                    "invalid_input",
                    "content 与 documentId 二选一：请只提供一种拆解来源。",
                )
            if not doc_scope_id and not content:
                raise DomainActionError(
                    "invalid_input", "请提供 content（导入模式）或 documentId（文档范围模式）。"
                )
            if in_platform_mcp_call_channel():
                # 远程 MCP 通道：外部客户端的单次读取超时不可控（常见 30s），阻塞执行必被掐断。
                # 项目与入参已在上方同步校验并锁定；立即返回任务句柄，由调用方用
                # wharttest__requirement_job_get 轮询进度与结果。
                job_id = f"reqgen-{secrets.token_hex(8)}"
                user_id = _caller_user_id(deps)
                job = _ReqGenJob(
                    job_id=job_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    project_id=project_id,
                    project_version_id=pv_id,
                )
                with _REQ_GEN_JOBS_LOCK:
                    _prune_req_gen_jobs_locked(time.monotonic())
                    _REQ_GEN_JOBS[job_id] = job

                async def _run_bg() -> None:
                    sink = _ReqGenJobProgressSink(job)
                    sink_token = TOOL_PROGRESS_SINK.set(sink)
                    try:
                        res = await _run_generate_core(
                            payload,
                            tenant_id=tenant_id,
                            project_id=project_id,
                            pv_id=pv_id,
                            doc_scope_id=doc_scope_id,
                            content=content,
                        )
                        job.result = res
                        job.status = "completed" if res.get("ok") else "failed"
                        job.progress = str(
                            res.get("message") or ("已完成" if job.status == "completed" else "失败")
                        )[:PROGRESS_TEXT_MAX_CHARS]
                    except asyncio.CancelledError:
                        job.status = "failed"
                        job.result = _error_result("requirement_generate_cancelled", "需求生成任务已取消。")
                        job.progress = "需求生成任务已取消。"
                        raise
                    except DomainActionError as exc:
                        job.status = "failed"
                        job.result = _error_result(exc.code, exc.message)
                        job.progress = str(exc.message or exc.code)[:PROGRESS_TEXT_MAX_CHARS]
                    except Exception as exc:  # noqa: BLE001 - 后台异常只进日志与任务状态
                        logger.warning("requirement_generate 后台任务执行失败：%s", type(exc).__name__)
                        job.status = "failed"
                        job.result = _error_result("requirement_generate_failed", "需求生成失败，请稍后重试。")
                        job.progress = "需求生成失败，请稍后重试。"
                    finally:
                        sink.closed = True
                        job.finished_at = time.monotonic()
                        try:
                            TOOL_PROGRESS_SINK.reset(sink_token)
                        except ValueError:
                            pass

                job.task = asyncio.create_task(_run_bg())
                return {
                    "ok": True,
                    "accepted": True,
                    "status": "running",
                    "jobId": job_id,
                    "projectId": project_id,
                    "projectVersionId": pv_id,
                    "message": (
                        "需求生成任务已在后台启动（远程 MCP 通道不阻塞等待，避免客户端读超时）。"
                        "请使用 wharttest__requirement_job_get 传入 jobId（建议每 10–20 秒一次）轮询进度；"
                        "status 为 completed / failed 即终态并返回完整结果或错误。"
                    ),
                }
            return await _run_generate_core(
                payload,
                tenant_id=tenant_id,
                project_id=project_id,
                pv_id=pv_id,
                doc_scope_id=doc_scope_id,
                content=content,
            )
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_generate 执行失败：%s", type(exc).__name__)
            return _error_result("requirement_generate_failed", "需求生成失败，请稍后重试。")

    async def _job_get(payload: RequirementJobGetInput) -> dict[str, Any]:
        try:
            explicit_pid = payload_project_id(payload)
            tenant_id, resolved_pid, _project_name = await _resolve_project(explicit_pid)
            job_id = clean_text(payload.jobId, max_len=80)
            user_id = _caller_user_id(deps)
            with _REQ_GEN_JOBS_LOCK:
                _prune_req_gen_jobs_locked(time.monotonic())
                job = _REQ_GEN_JOBS.get(job_id)
            if (
                job is None
                or job.tenant_id != tenant_id
                or job.user_id != user_id
                or (explicit_pid is not None and job.project_id != resolved_pid)
            ):
                return _error_result(
                    "job_not_found",
                    "任务不存在、已过期或当前账号无权查看；若服务已重启，可用 wharttest__requirement_view 核对落库结果。",
                )
            # 确认调用者此刻仍对任务所属项目有可见权（撤权 / 删除后 fail-closed）。
            await _resolve_project(job.project_id)
            if job.status == "running":
                return {
                    "ok": True,
                    "jobId": job.job_id,
                    "projectId": job.project_id,
                    "projectVersionId": job.project_version_id,
                    "status": "running",
                    "progress": job.progress,
                    "elapsedSeconds": round(max(0.0, time.monotonic() - job.started_at), 1),
                    "message": "仍在生成中：请稍后用同一 jobId 再次轮询 wharttest__requirement_job_get。",
                }
            if job.status == "completed":
                out = dict(job.result or {})
                out["ok"] = True
                out["jobId"] = job.job_id
                out["projectId"] = job.project_id
                out["status"] = "completed"
                return out
            out = dict(job.result or _error_result("requirement_generate_failed", "需求生成失败。"))
            out["ok"] = False
            out["jobId"] = job.job_id
            out["projectId"] = job.project_id
            out["status"] = "failed"
            return out
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001
            logger.warning("requirement_job_get 执行失败：%s", type(exc).__name__)
            return _error_result("requirement_job_get_failed", "查询需求生成任务失败，请稍后重试。")

    async def _view(payload: RequirementViewInput) -> dict[str, Any]:
        try:
            _tenant_id, project_id, _project_name = await _resolve_project(payload_project_id(payload))
            req_id = clean_text(payload.id, max_len=80)
            req_code = clean_text(payload.code, max_len=40)
            if req_id or req_code:
                detail = await invoke_action(
                    deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "requirements/get",
                    {"id": req_id or None, "code": req_code or None},
                    project_id=project_id,
                    action_label="需求详情查询",
                )
                requirement = _summarize_requirement(detail.get("requirement"), detail=True)
                if not requirement.get("id") and not requirement.get("code"):
                    raise DomainActionError("requirement_not_found", "未找到对应的需求条目。")
                return {"ok": True, "projectId": project_id, "requirement": requirement}
            listed = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "requirements/list",
                {
                    "keyword": clean_text(payload.keyword, max_len=120) or None,
                    "moduleId": clean_text(payload.moduleId, max_len=80) or None,
                    "priority": clean_text(payload.priority, max_len=8) or None,
                    "reviewStatus": clean_text(payload.reviewStatus, max_len=20) or None,
                    "projectVersionId": clean_text(payload.projectVersionId, max_len=80) or None,
                    "page": payload.page,
                    "pageSize": min(payload.pageSize, _MAX_LIST_ITEMS),
                },
                project_id=project_id,
                action_label="需求列表查询",
            )
            items = [
                _summarize_requirement(item)
                for item in (listed.get("items") if isinstance(listed.get("items"), list) else [])
            ][:_MAX_LIST_ITEMS]
            total = listed.get("total")
            return {
                "ok": True,
                "projectId": project_id,
                "total": int(total) if isinstance(total, int) else len(items),
                "returned": len(items),
                "items": items,
                "hint": (
                    "用条目里的 id 调用本工具（传 id）查看单条详情，或用 wharttest__requirement_edit 修改。"
                    if items
                    else "没有匹配的需求：换个关键词，或先确认该项目已导入 / 生成过需求。"
                ),
            }
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_view 执行失败：%s", type(exc).__name__)
            return _error_result("requirement_view_failed", "需求查询失败，请稍后重试。")

    async def _edit(payload: RequirementEditInput) -> dict[str, Any]:
        try:
            _tenant_id, project_id, _project_name = await _resolve_project(payload_project_id(payload))
            # t-1119：changeTag 必填（schema required + 缺字段在模型校验层拦截）；这里只校验值域——
            # new / modified / deleted 写徽标，空串 = 显式清除（传到插件 store 同名键）。
            raw_change_tag = str(payload.changeTag or "").strip().lower()
            if raw_change_tag and raw_change_tag not in ("new", "modified", "deleted"):
                raise DomainActionError(
                    "invalid_input",
                    f"无效的变更标记 changeTag（允许 new / modified / deleted，空串=清除）：{raw_change_tag}",
                )
            changes: dict[str, Any] = {"changeTag": raw_change_tag}
            if payload.title is not None:
                changes["title"] = clean_text(payload.title, max_len=200)
            if payload.description is not None:
                changes["description"] = clean_text(payload.description, max_len=20000)
            if payload.acceptanceCriteria is not None:
                if isinstance(payload.acceptanceCriteria, str):
                    changes["acceptanceCriteria"] = [
                        line.strip()
                        for line in payload.acceptanceCriteria.splitlines()
                        if line.strip()
                    ]
                else:
                    changes["acceptanceCriteria"] = clean_lines(
                        payload.acceptanceCriteria, max_items=50, max_len=2000
                    )
            if payload.priority is not None:
                changes["priority"] = clean_text(payload.priority, max_len=8)
            if payload.reviewStatus is not None:
                changes["reviewStatus"] = clean_text(payload.reviewStatus, max_len=20)
            if payload.owner is not None:
                changes["owner"] = clean_text(payload.owner, max_len=60)
            if payload.tags is not None:
                if isinstance(payload.tags, str):
                    changes["tags"] = [
                        t.strip()[:32] for t in payload.tags.replace("，", ",").split(",") if t.strip()
                    ][:12]
                else:
                    changes["tags"] = clean_lines(payload.tags, max_items=12, max_len=32)
            if payload.documentId is not None:
                changes["documentId"] = clean_text(payload.documentId, max_len=80)
            if payload.moduleId is not None:
                changes["moduleId"] = clean_text(payload.moduleId, max_len=80)
            if payload.projectVersionId is not None:
                changes["projectVersionId"] = clean_text(payload.projectVersionId, max_len=80)
                changes["projectVersionName"] = clean_text(payload.projectVersionName, max_len=120)
            if not changes:
                raise DomainActionError(
                    "nothing_to_update", "没有给出任何要更新的字段：请至少提供 title / description 等一个字段。"
                )
            updated = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "requirements/update",
                {"id": payload.id.strip(), **changes},
                project_id=project_id,
                action_label="需求更新",
            )
            requirement = _summarize_requirement(updated.get("requirement"), detail=True)
            return {
                "ok": True,
                "projectId": project_id,
                "updatedFields": sorted(changes.keys()),
                "requirement": requirement,
                "message": f"已更新需求（{', '.join(sorted(changes.keys()))}）。",
            }
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_edit 执行失败：%s", type(exc).__name__)
            return _error_result("requirement_edit_failed", "需求更新失败，请稍后重试。")

    async def _notify_test_cases_deleted(delete_ids: list[str], *, project_id: str) -> int | None:
        """需求删除后通知测试用例插件给关联用例打「需求已删除」标，返回被打标的关联用例数。

        弱依赖（与页面删除同口径）：测试用例插件未安装 / 停用 / 项目未授权 / 不可达时返回 None。
        删除此时已经落库，通知失败只如实上报、绝不转成删除失败——否则调用方重试只会得到「未找到」。
        """
        try:
            notified = await invoke_action(
                deps,
                TEST_CASES_PLUGIN_ID,
                "cases/notify-requirement-change",
                {"deleted": delete_ids},
                project_id=project_id,
                action_label="关联用例变更通知",
            )
        except DomainActionError:
            return None
        marked = 0
        for change in notified.get("changes") if isinstance(notified.get("changes"), list) else []:
            if isinstance(change, dict) and isinstance(change.get("cases"), int):
                marked += change["cases"]
        return marked

    async def _delete(payload: RequirementDeleteInput) -> dict[str, Any]:
        try:
            _tenant_id, project_id, _project_name = await _resolve_project(payload_project_id(payload))
            seen: set[str] = set()
            ids: list[str] = []
            for raw_id in payload.requirementIds:
                text = clean_text(raw_id, max_len=80)
                if text and text not in seen:
                    seen.add(text)
                    ids.append(text)
            if not ids:
                raise DomainActionError("invalid_input", "requirementIds 不能全是空白 ID。")
            # 删除不可恢复，先核对再删：批量删除动作只回 affected、对不存在的 ID 静默跳过，
            # 不先读就没法如实报告「删了什么、哪些没删」。coords 一次批量读回 code / title。
            coords = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "requirements/coords",
                {"requirementIds": ids},
                project_id=project_id,
                action_label="需求删除前核对",
            )
            by_id = {
                clean_text(item.get("id"), max_len=80): item
                for item in (coords.get("items") if isinstance(coords.get("items"), list) else [])
                if isinstance(item, dict)
            }
            # 只删调用方点名的 ID（保持请求顺序）：worker 多回的条目一律不碰。
            targets = [(req_id, by_id[req_id]) for req_id in ids if req_id in by_id]
            missing = [req_id for req_id in ids if req_id not in by_id]
            if not targets:
                raise DomainActionError(
                    "requirement_not_found",
                    "未找到对应的需求条目（已删除，或不属于当前项目）："
                    + "、".join(ids[:10])
                    + (" 等" if len(ids) > 10 else "")
                    + "。",
                )
            delete_ids = [req_id for req_id, _ in targets]
            deleted = [
                {
                    "id": req_id,
                    "code": clean_text(item.get("code"), max_len=40),
                    "title": clean_text(item.get("title"), max_len=160),
                }
                for req_id, item in targets
            ]
            batch = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "requirements/batch",
                {"ids": delete_ids, "batchAction": "delete"},
                project_id=project_id,
                action_label="需求删除",
            )
            affected = batch.get("affected") if isinstance(batch.get("affected"), int) else len(delete_ids)
            # 核对与删除是两次 RPC：期间被其它操作（页面删除等）抢先删掉的条目如实说明——
            # 批量删除只回计数，认不出是哪几条。
            removed_before = max(0, len(delete_ids) - affected)
            marked = await _notify_test_cases_deleted(delete_ids, project_id=project_id)
            codes = [item["code"] for item in deleted if item["code"]]
            codes_label = "、".join(codes[:10]) + (" 等" if len(codes) > 10 else "")
            codes_part = f"（{codes_label}）" if codes_label else ""
            message = f"已永久删除 {affected} 条需求{codes_part}及其评审记录与变更历史，不可恢复。"
            if marked is None:
                message += "测试用例插件未启用或未授权，关联用例未打删除标记。"
            elif marked:
                message += f"关联的 {marked} 条测试用例已打上「需求已删除」标记。"
            if missing:
                message += f"另有 {len(missing)} 个 ID 未找到（已删除或不属于当前项目），未处理。"
            if removed_before:
                message += f"核对到的 {len(delete_ids)} 条里有 {removed_before} 条在删除前已被移除。"
            result: dict[str, Any] = {
                "ok": True,
                "projectId": project_id,
                "deleted": deleted,
                "deletedCount": affected,
                "linkedCasesMarked": marked,
                "message": message,
            }
            if missing:
                result["missing"] = missing
            if removed_before:
                result["warnings"] = [
                    f"deleted 按删除前的核对结果列出，其中 {removed_before} 条在删除前已被移除"
                    "（批量删除只回计数，确认不了是哪几条）。"
                ]
            return result
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_delete 执行失败：%s", type(exc).__name__)
            return _error_result("requirement_delete_failed", "需求删除失败，请稍后重试。")

    async def _review_view(payload: RequirementReviewViewInput) -> dict[str, Any]:
        try:
            _tenant_id, project_id, _project_name = await _resolve_project(payload_project_id(payload))
            doc_id = _require_document(payload)
            result = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "documents/review/get",
                {"documentId": doc_id},
                project_id=project_id,
                action_label="评审报告查询",
            )
            review = result.get("review")
            document = result.get("document")
            doc_data = document if isinstance(document, dict) else {}
            if not isinstance(review, dict) or not review:
                return {
                    "ok": True,
                    "hasReview": False,
                    "projectId": project_id,
                    "documentId": doc_id,
                    "documentName": clean_text(doc_data.get("name"), max_len=140),
                    "message": "该需求文档暂无评审报告：可调用 wharttest__requirement_review_generate 生成一份。",
                }
            checklist_raw = review.get("checklist") if isinstance(review.get("checklist"), list) else []
            checklist = [
                {
                    "item": clean_text(c.get("item") or c.get("title") or c.get("checkItem"), max_len=200)
                    if isinstance(c, dict)
                    else clean_text(c, max_len=200),
                    "status": clean_text(c.get("status"), max_len=20) if isinstance(c, dict) else "",
                    "note": clean_text(c.get("note"), max_len=300) if isinstance(c, dict) else "",
                }
                for c in checklist_raw[:20]
            ]
            issues_raw = result.get("issues") if isinstance(result.get("issues"), list) else []
            issues = [
                {
                    "code": clean_text(i.get("code"), max_len=40) if isinstance(i, dict) else "",
                    "title": clean_text(i.get("title"), max_len=200) if isinstance(i, dict) else "",
                    "severity": clean_text(i.get("severity"), max_len=16) if isinstance(i, dict) else "",
                    "state": clean_text(i.get("state"), max_len=16) if isinstance(i, dict) else "",
                }
                for i in issues_raw[:_MAX_REVIEW_ISSUES]
            ]
            conclusion = _excerpt(review.get("aiConclusion"), 600)
            summary = _excerpt(review.get("aiSummary"), 800)
            score = review.get("score")
            return {
                "ok": True,
                "hasReview": True,
                "projectId": project_id,
                "documentId": doc_id,
                "documentName": clean_text(doc_data.get("name"), max_len=140),
                "reviewId": clean_text(review.get("id"), max_len=80),
                "docVersionLabel": clean_text(review.get("docVersionLabel"), max_len=40),
                "status": clean_text(review.get("status"), max_len=20),
                "score": int(score) if isinstance(score, int) else None,
                "modelName": clean_text(review.get("modelName"), max_len=80),
                "conclusion": conclusion,
                "summary": summary,
                "checklist": checklist,
                "checklistTotal": len(checklist_raw),
                "issues": issues,
                "issuesTotal": len(issues_raw),
                "truncated": bool(conclusion.get("truncated") or summary.get("truncated")),
            }
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_review_view 执行失败：%s", type(exc).__name__)
            return _error_result("requirement_review_view_failed", "评审报告查询失败，请稍后重试。")

    async def _review_generate(payload: RequirementReviewGenerateInput) -> dict[str, Any]:
        # t-1135 转交占位回写：页面转交评审时在 page-runs 通道登记 kind=review_job 的占位
        # （runKey = review:docId:排序维度串，progress 带 docId / dimensionIds / handoffPending），
        # 页面只认占位行的终态（done / failed / cancelled）收敛「0/7 排队中」。本工具是评审的
        # 实际执行方：首触原子认领占位（adoptHandoff，与拆解工具同款语义），逐维度调用按
        # dimDone.<维度id> / dimFailed.<维度id> 键合并进度（浅合并键互不冲掉，支持对话侧并发），
        # 全部维度收齐后由最后一次成功调用回写终态 done + 结果引用（评审报告 id / 分数 / 条数）；
        # 任一调用失败立即回写终态 failed + 可读错误（宁可早收敛，不让页面等不存在的后续维度）。
        # 全程尽力而为：占位通道失败不拦评审本身；归属校验照旧（行按发起人隔离，写不进别人的行）。
        review_handoff: dict[str, Any] = {"runKey": "", "scope": []}
        single_dim_id = clean_text(payload.dimensionId, max_len=80)
        prepared_dim_ids: list[str] = []

        async def _review_lock_write(progress: dict[str, Any], status: str = "running") -> dict[str, Any] | None:
            if not review_handoff["runKey"]:
                return None
            try:
                result = await invoke_action(
                    deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "ai/page-run-save",
                    {
                        "kind": "review_job",
                        "runKey": review_handoff["runKey"],
                        "progress": progress,
                        "status": status,
                    },
                    project_id=project_id,
                    action_label="评审转交占位回写",
                )
                return result if isinstance(result, dict) else None
            except DomainActionError:
                return None
            except Exception:  # noqa: BLE001 - 占位通道失败不拦评审（尽力而为）
                return None

        async def _review_lock_scan_claim() -> None:
            try:
                runs = await invoke_action(
                    deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "ai/page-runs",
                    {"kind": "review_job"},
                    project_id=project_id,
                    action_label="评审转交占位查询",
                )
            except Exception:  # noqa: BLE001 - 占位通道不可用不拦评审（页面发起侧已有一道防护）
                return
            if not isinstance(runs, dict):
                return
            now_ms = _page_run_updated_at_ms({"updatedAt": runs.get("serverNow")})
            rows = runs.get("runs") if isinstance(runs.get("runs"), list) else []
            candidates: list[dict[str, Any]] = []
            for row in rows:
                if not isinstance(row, dict) or str(row.get("kind") or "") != "review_job":
                    continue
                progress = row.get("progress")
                if not isinstance(progress, dict) or str(progress.get("docId") or "") != doc_id:
                    continue
                if not _page_run_is_live(row, now_ms):
                    continue
                candidates.append(row)
            if not candidates:
                return
            pending = [
                row
                for row in candidates
                if isinstance(row.get("progress"), dict) and row["progress"].get("handoffPending")
            ]
            target = pending[-1] if pending else candidates[-1]
            run_key = str(target.get("runKey") or "").strip()
            if not run_key:
                return
            target_progress = target.get("progress")
            scope_raw = target_progress.get("dimensionIds") if isinstance(target_progress, dict) else None
            scope = [str(x).strip() for x in scope_raw if str(x).strip()] if isinstance(scope_raw, list) else []
            review_handoff["runKey"] = run_key
            review_handoff["scope"] = scope
            if not pending:
                # 存活占位已被同轮其它维度调用认领：只联接（按维度键合并进度），不重复 acquire
                return
            try:
                await invoke_action(
                    deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "ai/page-run-save",
                    {
                        "kind": "review_job",
                        "runKey": run_key,
                        "progress": {"docId": doc_id},
                        "acquire": True,
                        "adoptHandoff": True,
                    },
                    project_id=project_id,
                    action_label="评审转交占位认领",
                )
            except Exception:  # noqa: BLE001 - 认领失败不拦评审：并发同轮调用按维度键继续合并
                pass

        async def _review_lock_finish_success(
            review: dict[str, Any],
            issue_count: int,
            dedupe_done: bool,
            merged_count: int,
            covered_dims: list[str],
        ) -> None:
            progress: dict[str, Any] = {"docId": doc_id}
            for dim_id in covered_dims:
                progress[f"dimDone.{dim_id}"] = True
            view = await _review_lock_write(progress)
            if not isinstance(view, dict):
                return
            run = view.get("run")
            state = run.get("progress") if isinstance(run, dict) else None
            if not isinstance(state, dict):
                return
            scope = [str(d) for d in review_handoff["scope"] if str(d).strip()]
            if scope:
                keys = set(state.keys())
                unsettled = [
                    dim for dim in scope if f"dimDone.{dim}" not in keys and f"dimFailed.{dim}" not in keys
                ]
                if unsettled:
                    # 还有维度在跑（对话侧并发）：终态由最后一个收齐的维度调用回写
                    return
            score = review.get("score")
            finished_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            result_summary: dict[str, Any] = {
                "reviewId": clean_text(review.get("id"), max_len=80),
                "score": int(score) if isinstance(score, int) else None,
                "issueCount": int(issue_count),
                "deduped": bool(dedupe_done),
                "mergedIssueCount": int(merged_count) if dedupe_done and merged_count else 0,
                "finishedAt": finished_at,
            }
            await _review_lock_write(
                {"docId": doc_id, "result": result_summary, "finishedAt": finished_at},
                status="done",
            )

        async def _review_lock_finish_failure(message: str, failed_dim: str | None) -> None:
            progress: dict[str, Any] = {"docId": doc_id, "error": message}
            if failed_dim:
                progress[f"dimFailed.{failed_dim}"] = message
            await _review_lock_write(progress, status="failed")

        try:
            tenant_id, project_id, _project_name = await _resolve_project(payload_project_id(payload))
            doc_id = _require_document(payload)
            await _review_lock_scan_claim()
            prepared = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "ai/prepare-doc-review",
                {
                    "documentId": doc_id,
                    "dimensionId": clean_text(payload.dimensionId, max_len=80) or None,
                    "language": payload.language,
                },
                project_id=project_id,
                action_label="评审提示词准备",
            )
            prepared_dim_ids = [
                clean_text(d.get("id"), max_len=80)
                for d in (prepared.get("dimensions") or [])
                if isinstance(d, dict) and clean_text(d.get("id"), max_len=80)
            ]
            covered_dims = [single_dim_id] if single_dim_id else prepared_dim_ids
            await report_tool_progress("正在生成评审报告…")
            text, model_name = await run_one_shot(
                deps,
                tenant_id=tenant_id,
                project_id=project_id,
                system_prompt=str(prepared.get("systemPrompt") or ""),
                prompt=str(prepared.get("prompt") or ""),
            )
            # 单维度评审按页面「重跑维度」同口径走增量合并落库（dimensionResults + mergeExisting）：
            # apply 侧把本维度结果合并进既有评审、只替换同维度旧项。否则连跑多个维度时
            # apply 走整份替换路径 INSERT 新评审行，把之前维度合并好的评审整个顶掉。
            # 全维度评审（无 dimensionId）保持整份替换语义不变。
            apply_payload: dict[str, Any] = {
                "documentId": doc_id,
                "language": payload.language,
                "model": model_name,
            }
            if single_dim_id:
                dim_name = next(
                    (
                        clean_text(d.get("name"), max_len=80)
                        for d in (prepared.get("dimensions") or [])
                        if isinstance(d, dict)
                        and clean_text(d.get("id"), max_len=80) == single_dim_id
                        and clean_text(d.get("name"), max_len=80)
                    ),
                    "",
                ) or single_dim_id
                apply_payload["mergeExisting"] = True
                apply_payload["dimensionResults"] = [
                    {
                        "dimensionId": single_dim_id,
                        "dimensionName": dim_name,
                        "rawText": text,
                    }
                ]
            else:
                apply_payload["rawText"] = text
            saved = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "documents/review/apply-ai",
                apply_payload,
                project_id=project_id,
                action_label="评审报告落库",
            )
            review = saved.get("review") if isinstance(saved.get("review"), dict) else {}
            issues_raw = saved.get("issues") if isinstance(saved.get("issues"), list) else []
            score = review.get("score")

            # 末位去重与页面同口径：apply 之后单独一次模型调用合并重复问题（编号已入库才能校验）。
            # 去重失败不回滚已落库报告：按未去重清单返回，可稍后在页面单独重跑。
            deduped_view: list[dict[str, Any]] = []
            merged_count = 0
            dedupe_done = False
            if len(issues_raw) >= 2:
                try:
                    await report_tool_progress("正在合并重复评审问题…")
                    dedupe_prep = await invoke_action(
                        deps,
                        REQUIREMENTS_PLUGIN_ID,
                        "ai/prepare-doc-dedupe",
                        {"documentId": doc_id, "language": payload.language},
                        project_id=project_id,
                        action_label="去重提示词准备",
                    )
                    dedupe_text, dedupe_model = await run_one_shot(
                        deps,
                        tenant_id=tenant_id,
                        project_id=project_id,
                        system_prompt=str(dedupe_prep.get("systemPrompt") or ""),
                        prompt=str(dedupe_prep.get("prompt") or ""),
                    )
                    dedupe_saved = await invoke_action(
                        deps,
                        REQUIREMENTS_PLUGIN_ID,
                        "ai/parse-doc-dedupe",
                        {
                            "documentId": doc_id,
                            "rawText": dedupe_text,
                            "model": dedupe_model,
                            "language": payload.language,
                        },
                        project_id=project_id,
                        action_label="评审问题去重落库",
                    )
                    view = dedupe_saved.get("issuesView")
                    if isinstance(view, list) and view:
                        deduped_view = view
                    merged_count = int(dedupe_saved.get("mergedCount") or 0)
                    dedupe_done = True
                except Exception as exc:  # noqa: BLE001 - 去重是末位增强步骤，失败降级为未去重清单
                    logger.warning("requirement_review_generate 去重失败：%s", type(exc).__name__)

            # 占位进度回写（t-1135）：本维度完成后合并 dimDone 键；占位行上全部维度收齐时
            # 由这次调用回写终态 done + 结果引用（评审报告 id / 分数 / 条数摘要）。
            await _review_lock_finish_success(review, len(issues_raw), dedupe_done, merged_count, covered_dims)

            shown_issues = deduped_view if dedupe_done else issues_raw
            message = (
                "评审报告已生成并保存：可在需求管理文档详情的「评审」页签查看完整报告与问题清单。"
            )
            if dedupe_done and merged_count > 0:
                message += f" 已按根因合并 {merged_count} 条重复问题，报告默认展示去重后清单。"
            return {
                "ok": True,
                "projectId": project_id,
                "documentId": doc_id,
                "documentName": clean_text(prepared.get("documentName"), max_len=140),
                "reviewId": clean_text(review.get("id"), max_len=80),
                "score": int(score) if isinstance(score, int) else None,
                "conclusion": _excerpt(review.get("aiConclusion"), 600),
                "issueCount": len(shown_issues),
                "dedupedIssueCount": len(shown_issues) if dedupe_done else None,
                "mergedIssueCount": merged_count if dedupe_done else None,
                "issues": [
                    {
                        "code": clean_text(i.get("code"), max_len=40) if isinstance(i, dict) else "",
                        "title": clean_text(i.get("title"), max_len=200) if isinstance(i, dict) else "",
                        "severity": clean_text(i.get("severity"), max_len=16) if isinstance(i, dict) else "",
                    }
                    for i in shown_issues[:_MAX_REVIEW_ISSUES]
                ],
                "message": message,
            }
        except DomainActionError as exc:
            # 占位终态 failed + 可读错误（t-1135）：页面不再等一个不会到来的完成信号
            await _review_lock_finish_failure(exc.message, single_dim_id or None)
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_review_generate 执行失败：%s", type(exc).__name__)
            await _review_lock_finish_failure("文档评审失败，请稍后重试。", single_dim_id or None)
            return _error_result("requirement_review_generate_failed", "文档评审失败，请稍后重试。")

    async def _code_compare(payload: RequirementCodeCompareInput) -> dict[str, Any]:
        handoff = _HandoffRun(deps, kind="compare_align", action_label="需码对照转交占位")
        try:
            tenant_id, project_id, _project_name = await _resolve_project(payload_project_id(payload))
            mode = payload.mode
            doc_id = clean_text(payload.documentId, max_len=80)
            target_pv_id = clean_text(payload.targetProjectVersionId, max_len=80)
            base_pv_id = clean_text(payload.baseProjectVersionId, max_len=80)
            doc_to_id = clean_text(payload.toVersionId, max_len=80)
            extra_warnings: list[str] = []
            base_name = ""
            target_name = ""
            # 廉价入参校验先于占位接管：无效输入不认领、不回写任何占位行。
            if mode == "incremental" and not doc_id:
                raise DomainActionError(
                    "invalid_input",
                    "incremental 模式需要 documentId（按文档两个修订版对照）；只比代码变更请改用 "
                    "mode=code_only，或用 mode=full 做项目基线以来的累计变更对照。",
                )
            if mode == "code_only" and doc_id:
                raise DomainActionError(
                    "invalid_input",
                    "code_only 模式只比代码变更：请不要传 documentId（文档对照请用 incremental / full）。",
                )
            if mode != "incremental" and not target_pv_id:
                raise DomainActionError(
                    "invalid_input",
                    "full / code_only 模式必须提供 targetProjectVersionId（目标项目版本）。",
                )
            if mode == "code_only" and not base_pv_id:
                raise DomainActionError(
                    "invalid_input",
                    "code_only 模式必须提供 baseProjectVersionId（起始项目版本）。",
                )
            # 同值版本对只在 full / code_only 拒绝（它们参与对照范围必须不同）；incremental
            # 的版本对只是页面回读定位——页面在单版本项目里源/目标选择器默认同值、转交指令
            # 照实携带（compare/align/save 落库键与页面 getAlignQuery 同形状，同值可全等命中），
            # 此前无条件拒绝导致这类项目页面发起的增量对照必失败。
            if mode != "incremental" and base_pv_id and base_pv_id == target_pv_id:
                raise DomainActionError("invalid_input", "起始项目版本与目标项目版本不能相同。")
            # 占位行接管（保活同源）：键与页面 getAlignKey 逐字符一致——转交后行存活由本工具
            # 续租，停止 / 失败回写终态，页面据此收敛；同范围已有存活占位即拒绝（页面发起侧
            # 同款 busy 文案）。
            busy = await handoff.claim(
                run_key=_compare_align_run_key(
                    mode=mode,
                    document_id=doc_id,
                    from_version_id=clean_text(payload.fromVersionId, max_len=80),
                    to_version_id=doc_to_id,
                    base_pv_id=base_pv_id,
                    target_pv_id=target_pv_id,
                ),
                project_id=project_id,
            )
            if busy:
                raise DomainActionError("compare_align_in_progress", _HANDOFF_BUSY_MESSAGE)
            async def _fetch_code_and_prepare(
                eff_base_pv_id: str,
                eff_target_pv_id: str,
                *,
                for_mode: str,
            ) -> tuple[dict[str, Any], str, str, str]:
                versions = await _call_readonly_dep(
                    deps.list_project_versions,
                    tenant_id,
                    project_id,
                    unavailable_code="versions_unavailable",
                    unavailable_message="项目版本清单当前不可用：服务端未注入版本依赖。",
                    failure_code="versions_fetch_failed",
                    failure_message="项目版本清单读取失败，请稍后重试。",
                    label="项目版本清单读取",
                )
                name_by_id = _version_name_map(versions)
                resolved_base = eff_base_pv_id
                if for_mode == "full":
                    # 全量基线推导与页面 getFullBaselinePvId 同口径：排除目标的最早非归档版本（且早于目标）。
                    resolved_base = resolved_base or _pick_full_baseline(versions, eff_target_pv_id)
                    if not resolved_base:
                        raise DomainActionError(
                            "full_baseline_missing",
                            "全量对照需要项目基线：该项目没有其它可用（未归档）版本可作基线。",
                        )
                if resolved_base == eff_target_pv_id:
                    raise DomainActionError("invalid_input", "起始项目版本与目标项目版本不能相同。")
                b_name = name_by_id.get(resolved_base, "")
                t_name = name_by_id.get(eff_target_pv_id, "")
                changeset = await _call_readonly_dep(
                    deps.fetch_project_changeset,
                    tenant_id,
                    project_id,
                    eff_target_pv_id,
                    resolved_base,
                    unavailable_code="changeset_unavailable",
                    unavailable_message="版本变更集取数能力当前不可用：服务端未注入取数依赖。",
                    failure_code="changeset_fetch_failed",
                    failure_message="版本变更集取数失败，请稍后重试。",
                    label="版本变更集取数",
                )
                if not isinstance(changeset, dict) or str(changeset.get("status") or "") != "ready":
                    raise DomainActionError(
                        "changeset_not_ready",
                        _changeset_not_ready_message(changeset if isinstance(changeset, dict) else {}),
                    )
                commits, files = _changeset_lists(changeset)
                change_doc_text = ""
                try:
                    change_doc = await _call_readonly_dep(
                        deps.fetch_project_change_doc,
                        tenant_id,
                        project_id,
                        eff_target_pv_id,
                        resolved_base,
                        payload.language,
                        unavailable_code="change_doc_unavailable",
                        unavailable_message="差异说明读取能力当前不可用。",
                        failure_code="change_doc_fetch_failed",
                        failure_message="差异说明读取失败，已忽略。",
                        label="版本差异说明读取",
                    )
                    if isinstance(change_doc, dict) and str(change_doc.get("status") or "") == "ready":
                        doc_view = change_doc.get("doc")
                        if isinstance(doc_view, dict):
                            change_doc_text = clean_text(doc_view.get("content"), max_len=_MAX_CONTENT_CHARS)
                except DomainActionError as exc:
                    # 页面同口径：差异说明是增强输入，取不到就空串继续（只在结果里注明）。
                    extra_warnings.append(f"差异说明读取失败，本次对照未包含变更说明（{exc.message}）")
                # 空变更集对 full / code_only 是「无可对照的代码」（保持既有拦截）；对带文档修订对
                # 的 incremental 是合法结论（该范围代码零改动），文档侧照常出报告。
                if for_mode != "incremental" and not commits and not files and not change_doc_text:
                    raise DomainActionError(
                        "empty_code_changes",
                        "该版本范围没有可用的代码变更（提交与文件清单均为空）：请先在版本控制页完成锚点同步后重试。",
                    )
                prep = await invoke_action(
                    deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "ai/prepare-req-code-compare",
                    {
                        "mode": "full" if for_mode == "full" else "incremental",
                        "documentId": doc_id or None,
                        # incremental 走本分支时带文档修订对（prepare 据此出文档差异）；full /
                        # code_only 维持不传（full 的修订对由 save 侧取文档目标修订，code_only 无文档）。
                        "fromVersionId": (
                            clean_text(payload.fromVersionId, max_len=80) or None
                            if for_mode == "incremental"
                            else None
                        ),
                        "toVersionId": doc_to_id or None,
                        "baseProjectVersionName": "" if for_mode == "full" else (b_name or "-"),
                        "baselineProjectVersionName": b_name if for_mode == "full" else "",
                        "targetProjectVersionId": eff_target_pv_id,
                        "targetProjectVersionName": t_name or "-",
                        "codeChangeset": {"commits": commits, "files": files},
                        "codeChangeDoc": change_doc_text,
                        "language": payload.language,
                    },
                    project_id=project_id,
                    action_label="需码对照提示词准备",
                )
                return prep, resolved_base, b_name, t_name

            fetched_code_pair = False
            # 增量对照的代码证据口径（2026-12-24 用户裁决「代码也要获取对比，不然这里的代码版本
            # 没有意义」）：带有效版本对（源≠目标）时增量与 full / code_only 同路取变更集与差异
            # 说明；对话直发未传版本对但文档修订版绑定了不同项目版本、且服务端已注入取数依赖时，
            # 同样按派生版本对拉取代码变更集做联合核对，避免无代码报告污染「版本对」缓存键。
            if mode == "incremental" and not (base_pv_id and target_pv_id and base_pv_id != target_pv_id):
                # 先按文档修订对 prepare；若未传版本对但修订版派生出不同项目版本且具备取数能力，
                # 自动升级为联合对照（取代码变更集重新 prepare）。
                prepared = await invoke_action(
                    deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "ai/prepare-req-code-compare",
                    {
                        "documentId": doc_id or None,
                        "fromVersionId": clean_text(payload.fromVersionId, max_len=80) or None,
                        "toVersionId": doc_to_id or None,
                        "mode": "incremental",
                        "language": payload.language,
                    },
                    project_id=project_id,
                    action_label="需码对照提示词准备",
                )
                derived_base = clean_text(prepared.get("baseProjectVersionId"), max_len=80)
                derived_target = clean_text(prepared.get("targetProjectVersionId"), max_len=80)
                if (
                    not base_pv_id
                    and not target_pv_id
                    and derived_base
                    and derived_target
                    and derived_base != derived_target
                    and deps.list_project_versions is not None
                    and deps.fetch_project_changeset is not None
                ):
                    prepared, base_pv_id, base_name, target_name = await _fetch_code_and_prepare(
                        derived_base, derived_target, for_mode="incremental"
                    )
                    target_pv_id = derived_target
                    fetched_code_pair = True
            else:
                prepared, base_pv_id, base_name, target_name = await _fetch_code_and_prepare(
                    base_pv_id, target_pv_id, for_mode=mode
                )
                fetched_code_pair = True
            text, model_name = await run_one_shot(
                deps,
                tenant_id=tenant_id,
                project_id=project_id,
                system_prompt=str(prepared.get("systemPrompt") or ""),
                prompt=str(prepared.get("prompt") or ""),
            )
            full = mode == "full"
            # 保存键与页面 getAlignQuery / getAlignKey 对齐：full 模式 fromVersionId /
            # baseProjectVersionId 留空、toVersionId 取文档目标修订；code_only 走 incremental 键
            # （无文档对）+ 显式版本对，回读与页面同一份报告。
            save_payload: dict[str, Any] = {
                "documentId": clean_text(prepared.get("documentId"), max_len=80) or doc_id,
                # 修订对双保险：优先取 prepare 回显，缺失时回退工具入参——prepare 响应缺 id
                # 会让 save 判定无文档修订对（missing_compare_target），入参兜底保住落库键。
                "fromVersionId": (
                    ""
                    if full
                    else clean_text(prepared.get("fromVersionId"), max_len=80)
                    or clean_text(payload.fromVersionId, max_len=80)
                ),
                "toVersionId": (
                    (doc_to_id or clean_text(prepared.get("toVersionId"), max_len=80))
                    if full
                    else clean_text(prepared.get("toVersionId"), max_len=80) or doc_to_id
                ),
                "mode": "full" if full else "incremental",
                "rawText": text,
                "language": payload.language,
                "model": model_name,
            }
            if mode != "incremental":
                save_payload.update(
                    {
                        "baseProjectVersionId": "" if full else base_pv_id,
                        "targetProjectVersionId": target_pv_id,
                        "baseProjectVersionName": base_name,
                        "targetProjectVersionName": target_name,
                        "changesetTruncated": prepared.get("changesetTruncated") is True,
                        "docTruncated": prepared.get("docTruncated") is True,
                    }
                )
            else:
                # incremental 落项目版本对口径：
                # - 实际拉取了代码变更集（fetched_code_pair）时，落入有效版本对及其版本名；
                # - 未拉取代码变更集时，仅保留单版本项目同值版本对（base == target），绝不把
                #   未含代码的纯文档报告落进有效不同版本对的缓存键（避免污染联合对照回读）。
                if fetched_code_pair and base_pv_id and target_pv_id:
                    save_payload["baseProjectVersionId"] = base_pv_id
                    save_payload["targetProjectVersionId"] = target_pv_id
                    save_payload["baseProjectVersionName"] = base_name
                    save_payload["targetProjectVersionName"] = target_name
                elif base_pv_id and target_pv_id and base_pv_id == target_pv_id:
                    save_payload["baseProjectVersionId"] = base_pv_id
                    save_payload["targetProjectVersionId"] = target_pv_id
                # 增量带有效版本对时会取代码变更集：prepare 的截断标记随保存透传进报告横幅
                # （与 full / code_only 同口径；纯文档对照时恒为 False，不产生标记）。
                save_payload["changesetTruncated"] = prepared.get("changesetTruncated") is True
            saved = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "compare/align/save",
                save_payload,
                project_id=project_id,
                action_label="需码对照报告落库",
            )
            report = saved.get("report") if isinstance(saved.get("report"), dict) else {}
            coverage = report.get("coverageRate")

            def _count(key: str) -> int:
                value = report.get(key)
                return len(value) if isinstance(value, list) else 0

            raw_impacted = report.get("impactedRequirements") if isinstance(report.get("impactedRequirements"), list) else []
            impacted_items: list[dict[str, Any]] = []
            impacted_ids: list[str] = []
            impacted_codes: list[str] = []
            for entry in raw_impacted[:30]:
                if not isinstance(entry, dict):
                    continue
                req_id = clean_text(entry.get("reqId") or entry.get("requirementId"), max_len=80)
                req_code = clean_text(entry.get("reqCode"), max_len=64)
                if req_id and req_id not in impacted_ids:
                    impacted_ids.append(req_id)
                if req_code and req_code not in impacted_codes:
                    impacted_codes.append(req_code)
                impacted_items.append(
                    {
                        "reqId": req_id,
                        "reqCode": req_code,
                        "reqTitle": clean_text(entry.get("reqTitle") or entry.get("title"), max_len=200),
                        "risk": clean_text(entry.get("risk"), max_len=16),
                        "impactSummary": clean_text(entry.get("impactSummary"), max_len=300),
                        "testFocus": clean_text(entry.get("testFocus"), max_len=300),
                        "codeEvidence": clean_text(entry.get("codeEvidence"), max_len=300),
                    }
                )
            raw_removed = report.get("removedByCode") if isinstance(report.get("removedByCode"), list) else []
            removed_items = [
                {
                    "reqId": clean_text(entry.get("reqId") or entry.get("requirementId"), max_len=80),
                    "reqCode": clean_text(entry.get("reqCode"), max_len=64),
                    "risk": clean_text(entry.get("risk"), max_len=16),
                    "reason": clean_text(entry.get("reason"), max_len=300),
                }
                for entry in raw_removed[:30]
                if isinstance(entry, dict)
            ]
            raw_added = report.get("addedByCode") if isinstance(report.get("addedByCode"), list) else []
            added_items = [
                {
                    "title": clean_text(entry.get("title") or entry.get("feature"), max_len=200),
                    "summary": clean_text(entry.get("summary") or entry.get("description"), max_len=300),
                    "codeEvidence": clean_text(entry.get("codeEvidence"), max_len=300),
                }
                for entry in raw_added[:30]
                if isinstance(entry, dict)
            ]
            raw_missing = report.get("missingInCode") if isinstance(report.get("missingInCode"), list) else []
            missing_items = [
                {
                    "reqCode": clean_text(entry.get("reqCode"), max_len=64),
                    "severity": clean_text(entry.get("severity"), max_len=16),
                    "reason": clean_text(entry.get("reason"), max_len=300),
                }
                for entry in raw_missing[:30]
                if isinstance(entry, dict)
            ]

            warnings = [
                clean_text(report.get(key), max_len=200)
                for key in ("baselineTruncated", "changesetTruncated", "docTruncated")
                if report.get(key)
            ]
            warnings.extend(extra_warnings)
            result: dict[str, Any] = {
                "ok": True,
                "projectId": project_id,
                "mode": mode,
                "documentId": clean_text(_dict(saved.get("comparison")).get("documentId"), max_len=80) or doc_id,
                "summary": _excerpt(report.get("summary"), 800),
                "coverageRate": int(coverage) if isinstance(coverage, int) else coverage,
                "impactedCount": _count("impactedRequirements"),
                "addedCount": _count("addedByCode"),
                "removedCount": _count("removedByCode"),
                "matchedCount": _count("matched"),
                "impactedRequirementIds": impacted_ids,
                "impactedReqCodes": impacted_codes,
                "impactedRequirements": impacted_items,
                "removedByCode": removed_items,
                "addedByCode": added_items,
                "missingInCode": missing_items,
                "warnings": warnings,
                "message": (
                    "需码对照报告已生成并保存：已返回受影响需求编号（impactedReqCodes / impactedRequirementIds）与明细，"
                    "可直接传给 wharttest__traceability_matrix 定位受影响的功能、接口与 UI 用例。"
                ),
            }
            if mode != "incremental":
                result["baseProjectVersionId"] = "" if full else base_pv_id
                result["targetProjectVersionId"] = target_pv_id
            await handoff.settle("done")
            return result
        except asyncio.CancelledError:
            # 回合被停止 / 超时取消：占位行回写 cancelled——页面立即撤 Loading、可重新发起
            # （WHTEST-2399 / 2396）。取消必须继续向上传播。
            await handoff.settle("cancelled", error=_HANDOFF_CANCELLED_MESSAGE)
            raise
        except DomainActionError as exc:
            # 占位行回写 failed + 可读错误（t-1135 同款口径）：页面收敛成失败态 + 重试入口。
            await handoff.settle("failed", error=str(exc.message or ""))
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_code_compare 执行失败：%s", type(exc).__name__)
            await handoff.settle("failed", error="需码对照失败，请稍后重试。")
            return _error_result("requirement_code_compare_failed", "需码对照失败，请稍后重试。")
    async def _diff_analysis(payload: RequirementDiffAnalysisInput) -> dict[str, Any]:
        handoff = _HandoffRun(deps, kind="doc_diff", action_label="差异分析转交占位")
        try:
            tenant_id, project_id, _project_name = await _resolve_project(payload_project_id(payload))
            doc_id = _require_document(payload)
            # 占位行接管（保活同源）：发起页只负责落占位，存活租期改由本工具认领后续租；
            # 同范围已有存活占位（另一页面 / 对话在跑）即拒绝，行终态后不再 busy 可重发起。
            busy = await handoff.claim(
                run_key=_doc_diff_run_key(
                    doc_id,
                    clean_text(payload.fromVersionId, max_len=80),
                    clean_text(payload.toVersionId, max_len=80),
                ),
                project_id=project_id,
            )
            if busy:
                raise DomainActionError("diff_analysis_in_progress", _HANDOFF_BUSY_MESSAGE)
            prepared = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "ai/prepare-doc-diff-analysis",
                {
                    "documentId": doc_id,
                    "fromVersionId": clean_text(payload.fromVersionId, max_len=80) or None,
                    "toVersionId": clean_text(payload.toVersionId, max_len=80) or None,
                    "language": payload.language,
                },
                project_id=project_id,
                action_label="差异分析提示词准备",
            )
            text, model_name = await run_one_shot(
                deps,
                tenant_id=tenant_id,
                project_id=project_id,
                system_prompt=str(prepared.get("systemPrompt") or ""),
                prompt=str(prepared.get("prompt") or ""),
            )
            saved = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "compare/doc-diff/save",
                {
                    "documentId": doc_id,
                    "fromVersionId": clean_text(prepared.get("fromVersionId"), max_len=80),
                    "toVersionId": clean_text(prepared.get("toVersionId"), max_len=80),
                    "text": text,
                    "language": payload.language,
                    "model": model_name,
                },
                project_id=project_id,
                action_label="差异分析落库",
            )
            analysis = saved.get("analysis") if isinstance(saved.get("analysis"), dict) else {}
            excerpt = _excerpt(analysis.get("analysisText") or analysis.get("text") or text, 1200)
            await handoff.settle("done")
            return {
                "ok": True,
                "projectId": project_id,
                "documentId": doc_id,
                "documentName": clean_text(prepared.get("documentName"), max_len=140),
                "fromVersionLabel": clean_text(prepared.get("fromVersionLabel"), max_len=40),
                "toVersionLabel": clean_text(prepared.get("toVersionLabel"), max_len=40),
                "analysis": excerpt,
                "message": (
                    "差异分析已生成并保存：可在需求管理文档详情的「变更」页签回看（同一文档 × 修订对保留最新一份）。"
                ),
            }
        except asyncio.CancelledError:
            # 回合被停止 / 超时取消：占位行回写 cancelled——页面立即撤 Loading、可重新发起，
            # 不再有「中断后一直转圈」（WHTEST-2399）。取消必须继续向上传播。
            await handoff.settle("cancelled", error=_HANDOFF_CANCELLED_MESSAGE)
            raise
        except DomainActionError as exc:
            # 占位行回写 failed + 可读错误（t-1135 同款口径）：页面收敛成失败态 + 重试入口。
            await handoff.settle("failed", error=str(exc.message or ""))
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_diff_analysis 执行失败：%s", type(exc).__name__)
            await handoff.settle("failed", error="文档差异分析失败，请稍后重试。")
            return _error_result("requirement_diff_analysis_failed", "文档差异分析失败，请稍后重试。")

    async def _commit_impact(payload: RequirementCommitImpactInput) -> dict[str, Any]:
        handoff = _HandoffRun(deps, kind="commit_impact", action_label="提交影响转交占位")
        try:
            # 服务端未注入单提交取数依赖属于装配缺口：快速失败并给可读说明，
            # 不做「仅凭提交标题」的降级分析（页面桥不支持才有退回口径）。
            if deps.fetch_commit_changes is None:
                raise DomainActionError(
                    "commit_changes_unavailable",
                    "单提交文件改动取数能力当前不可用：服务端未注入取数依赖。",
                )
            tenant_id, project_id, _project_name = await _resolve_project(payload_project_id(payload))
            target_pv_id = clean_text(payload.targetProjectVersionId, max_len=80)
            base_pv_id = clean_text(payload.baseProjectVersionId, max_len=80)
            wanted_repo = clean_text(payload.repoId, max_len=80)
            wanted_sha = clean_text(payload.sha, max_len=64).strip().lower()
            versions = await _call_readonly_dep(
                deps.list_project_versions,
                tenant_id,
                project_id,
                unavailable_code="versions_unavailable",
                unavailable_message="项目版本清单当前不可用：服务端未注入版本依赖。",
                failure_code="versions_fetch_failed",
                failure_message="项目版本清单读取失败，请稍后重试。",
                label="项目版本清单读取",
            )
            name_by_id = _version_name_map(versions)
            if not base_pv_id:
                # 推导基线与页面全量对照同口径：排除目标版本的最早非归档版本。
                base_pv_id = _pick_full_baseline(versions, target_pv_id)
                if not base_pv_id:
                    raise DomainActionError(
                        "full_baseline_missing",
                        "无法推导基线：该项目没有其它可用（未归档）版本，请显式提供 baseProjectVersionId。",
                    )
            if base_pv_id == target_pv_id:
                raise DomainActionError("invalid_input", "起始项目版本与目标项目版本不能相同。")
            base_name = name_by_id.get(base_pv_id, "")
            target_name = name_by_id.get(target_pv_id, "")
            changeset = await _call_readonly_dep(
                deps.fetch_project_changeset,
                tenant_id,
                project_id,
                target_pv_id,
                base_pv_id,
                unavailable_code="changeset_unavailable",
                unavailable_message="版本变更集取数能力当前不可用：服务端未注入取数依赖。",
                failure_code="changeset_fetch_failed",
                failure_message="版本变更集取数失败，请稍后重试。",
                label="版本变更集取数",
            )
            if not isinstance(changeset, dict) or str(changeset.get("status") or "") != "ready":
                raise DomainActionError(
                    "changeset_not_ready",
                    _changeset_not_ready_message(changeset if isinstance(changeset, dict) else {}),
                )
            changeset_truncated = changeset.get("truncated") is True
            commits, files = _changeset_lists(changeset)
            if not commits:
                raise DomainActionError(
                    "no_commits_in_range",
                    "该版本范围没有任何提交：请确认基线与目标版本已完成锚点同步。",
                )
            if wanted_sha:
                selected = [
                    c
                    for c in commits
                    if str(c.get("sha") or "").strip().lower().startswith(wanted_sha)
                    and (not wanted_repo or str(c.get("repoId") or "").strip() == wanted_repo)
                ]
                if not selected:
                    raise DomainActionError(
                        "commit_not_found",
                        f"提交 {wanted_sha[:8]} 不在「{base_name or base_pv_id} → {target_name or target_pv_id}」"
                        "范围的提交清单里：请确认 SHA、仓库与版本范围。",
                    )
            elif wanted_repo:
                selected = [c for c in commits if str(c.get("repoId") or "").strip() == wanted_repo]
                if not selected:
                    raise DomainActionError(
                        "commit_not_found",
                        f"仓库 {wanted_repo} 在该版本范围没有提交：请确认仓库归属与版本范围。",
                    )
            else:
                selected = commits
            total = len(selected)
            skipped_count = 0
            if total > _MAX_COMMIT_IMPACT_COMMITS:
                # 单次调用防护：至多 N 个提交（与页面逐提交循环同口径的进度防护），超出如实截断。
                skipped_count = total - _MAX_COMMIT_IMPACT_COMMITS
                selected = selected[:_MAX_COMMIT_IMPACT_COMMITS]
            # 占位行接管（保活同源）：页面逐提交转交只带一个 sha，选中的提交恰好一个时键与页面
            # runImpact 的 runKey 逐字符一致，认领后由本工具续租 / 回写终态；多提交批量是对话侧
            # 独有编排，页面没有对应占位行，不认领。
            if len(selected) == 1:
                busy = await handoff.claim(
                    run_key=_commit_impact_run_key(selected[0], base_pv_id, target_pv_id),
                    project_id=project_id,
                )
                if busy:
                    raise DomainActionError("commit_impact_in_progress", _HANDOFF_BUSY_MESSAGE)
            results: list[dict[str, Any]] = []
            for commit_idx, commit in enumerate(selected, 1):
                short_sha = str(commit.get("sha") or "")[:_COMMIT_IMPACT_SHORT_SHA] or "?"
                repo_label = str(commit.get("repoName") or commit.get("repoId") or "?")
                # 对话流进度心跳：逐提交分析是多轮长链路，让用户看见进行到第几个提交。
                await report_tool_progress(
                    f"正在分析第 {commit_idx}/{len(selected)} 个提交（{repo_label} · {short_sha}）"
                )
                try:
                    results.append(
                        await _analyze_commit_impact(
                            deps,
                            tenant_id=tenant_id,
                            project_id=project_id,
                            commit=commit,
                            changeset_commits=commits,
                            changeset_files=files,
                            changeset_truncated=changeset_truncated,
                            base_pv_id=base_pv_id,
                            target_pv_id=target_pv_id,
                            base_pv_name=base_name,
                            target_pv_name=target_name,
                            language=payload.language,
                        )
                    )
                except DomainActionError as exc:
                    # 逐提交失败不中断整批：如实记录失败提交与原因，继续下一个。
                    results.append(
                        {
                            "repoName": repo_label,
                            "sha": short_sha,
                            "summary": clean_text(commit.get("summary"), max_len=300),
                            "status": "failed",
                            "code": exc.code,
                            "error": exc.message,
                        }
                    )
                except Exception as exc:  # noqa: BLE001 - 逐提交失败隔离，整批继续
                    logger.warning("requirement_commit_impact 单提交失败：%s", type(exc).__name__)
                    results.append(
                        {
                            "repoName": repo_label,
                            "sha": short_sha,
                            "summary": clean_text(commit.get("summary"), max_len=300),
                            "status": "failed",
                            "code": "commit_impact_failed",
                            "error": "提交影响分析失败，请稍后重试。",
                        }
                    )
            saved_count = sum(1 for r in results if r.get("status") in ("saved", "cached"))
            failed_count = sum(1 for r in results if r.get("status") == "failed")
            result: dict[str, Any] = {
                "ok": True,
                "projectId": project_id,
                "baseProjectVersionId": base_pv_id,
                "targetProjectVersionId": target_pv_id,
                "baseProjectVersionName": base_name,
                "targetProjectVersionName": target_name,
                "totalCommitsInRange": total,
                "analyzedCount": len(selected),
                "savedCount": saved_count,
                "failedCount": failed_count,
                "commits": results,
                "message": (
                    f"提交影响分析完成：{saved_count} 个提交已落库"
                    + (f"，{failed_count} 个失败（明细见 commits）" if failed_count else "")
                    + "。可在需求管理「变更对照 · 代码变更」页签查看完整分析。"
                ),
            }
            if skipped_count:
                result["warnings"] = [
                    f"单次调用最多分析 {_MAX_COMMIT_IMPACT_COMMITS} 个提交（本次范围共 {total} 个），"
                    f"已只分析前 {_MAX_COMMIT_IMPACT_COMMITS} 个，剩余 {skipped_count} 个未分析。"
                    "续跑方式：指定 repoId / sha 逐提交分析，或缩小版本范围（明确 baseProjectVersionId）后重试。",
                ]
            await handoff.settle("done")
            return result
        except asyncio.CancelledError:
            # 回合被停止 / 超时取消：占位行回写 cancelled——页面立即撤 Loading、可重新发起
            # （WHTEST-2399 / 2396）。取消必须继续向上传播。
            await handoff.settle("cancelled", error=_HANDOFF_CANCELLED_MESSAGE)
            raise
        except DomainActionError as exc:
            # 占位行回写 failed + 可读错误（t-1135 同款口径）：页面收敛成失败态 + 重试入口。
            await handoff.settle("failed", error=str(exc.message or ""))
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_commit_impact 执行失败：%s", type(exc).__name__)
            await handoff.settle("failed", error="提交影响分析失败，请稍后重试。")
            return _error_result("requirement_commit_impact_failed", "提交影响分析失败，请稍后重试。")

    async def _doc_dedupe(payload: RequirementDocDedupeInput) -> dict[str, Any]:
        try:
            tenant_id, project_id, _project_name = await _resolve_project(payload_project_id(payload))
            doc_id = _require_document(payload)
            # 已入库问题清单：保守过滤要按编号校验（prepare 只回提示词，不回清单）。
            current = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "documents/review/get",
                {"documentId": doc_id},
                project_id=project_id,
                action_label="评审报告查询",
            )
            issues_raw = current.get("issues") if isinstance(current.get("issues"), list) else []
            known_codes = [
                clean_text(issue.get("code"), max_len=40)
                for issue in issues_raw
                if isinstance(issue, dict) and clean_text(issue.get("code"), max_len=40)
            ]
            document = current.get("document")
            doc_name = clean_text(document.get("name"), max_len=140) if isinstance(document, dict) else ""
            if len(known_codes) < 2:
                return {
                    "ok": True,
                    "projectId": project_id,
                    "documentId": doc_id,
                    "documentName": doc_name,
                    "issueCount": len(known_codes),
                    "mergedCount": 0,
                    "appliedGroups": [],
                    "skippedGroups": [],
                    "message": "该文档的评审问题不足 2 条，无需去重。",
                }
            prepared = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "ai/prepare-doc-dedupe",
                {"documentId": doc_id, "language": payload.language},
                project_id=project_id,
                action_label="去重提示词准备",
            )
            await report_tool_progress("正在分析重复评审问题…")
            dedupe_text, model_name = await run_one_shot(
                deps,
                tenant_id=tenant_id,
                project_id=project_id,
                system_prompt=_append_dedupe_confidence_addendum(
                    str(prepared.get("systemPrompt") or ""), language=payload.language
                ),
                prompt=str(prepared.get("prompt") or ""),
            )
            safe_groups, skipped_groups = _filter_dedupe_groups(dedupe_text, known_codes)
            if not safe_groups:
                # 没有可安全自动合并的分组：不覆盖既有去重结果，只报告（保守阈值）。
                return {
                    "ok": True,
                    "projectId": project_id,
                    "documentId": doc_id,
                    "documentName": clean_text(prepared.get("documentName"), max_len=140) or doc_name,
                    "issueCount": len(known_codes),
                    "mergedCount": 0,
                    "appliedGroups": [],
                    "skippedGroups": skipped_groups[:20],
                    "message": (
                        "模型没有给出可安全自动合并的分组"
                        + (
                            f"（{len(skipped_groups)} 组疑似重复，置信度不足或编号存疑）"
                            if skipped_groups
                            else "（未发现重复问题）"
                        )
                        + "。本次未改动任何已落库数据。"
                    ),
                }
            await report_tool_progress("正在写入去重结果…")
            saved = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "ai/parse-doc-dedupe",
                {
                    "documentId": doc_id,
                    "rawText": json.dumps({"groups": safe_groups}, ensure_ascii=False),
                    "model": model_name,
                    "language": payload.language,
                },
                project_id=project_id,
                action_label="评审问题去重落库",
            )
            view = saved.get("issuesView")
            merged_count = int(saved.get("mergedCount") or 0)
            result: dict[str, Any] = {
                "ok": True,
                "projectId": project_id,
                "documentId": doc_id,
                "documentName": clean_text(prepared.get("documentName"), max_len=140) or doc_name,
                "issueCount": len(known_codes),
                "shownCount": len(view) if isinstance(view, list) else None,
                "mergedCount": merged_count,
                "appliedGroups": safe_groups[:20],
                "skippedGroups": skipped_groups[:20],
                "message": (
                    f"查重完成：已按根因合并 {merged_count} 条重复问题（{len(safe_groups)} 组安全合并）。"
                    + (
                        f"另有 {len(skipped_groups)} 组置信度不足或编号存疑，只报告未自动合并。"
                        if skipped_groups
                        else ""
                    )
                    + "评审页签只展示最终清单，合并溯源保留在导出里。"
                ),
            }
            if isinstance(view, list) and view:
                result["issues"] = [
                    {
                        "code": clean_text(issue.get("code"), max_len=40) if isinstance(issue, dict) else "",
                        "title": clean_text(issue.get("title"), max_len=200) if isinstance(issue, dict) else "",
                        "severity": clean_text(issue.get("severity"), max_len=16) if isinstance(issue, dict) else "",
                    }
                    for issue in view[:_MAX_REVIEW_ISSUES]
                ]
            return result
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_doc_dedupe 执行失败：%s", type(exc).__name__)
            return _error_result("requirement_doc_dedupe_failed", "评审问题查重失败，请稍后重试。")

    async def _code_doc(payload: RequirementCodeDocInput) -> dict[str, Any]:
        handoff = _HandoffRun(deps, kind="code_doc", action_label="差异说明转交占位")
        try:
            tenant_id, project_id, _project_name = await _resolve_project(payload_project_id(payload))
            version_id = clean_text(payload.versionId, max_len=80).strip()
            base_id = clean_text(payload.base, max_len=80).strip()
            if not version_id or not base_id:
                raise DomainActionError(
                    "invalid_input",
                    "需要 versionId（目标项目版本）与 base（起始项目版本）两个参数。",
                )
            if base_id == version_id:
                raise DomainActionError("invalid_input", "起始项目版本与目标项目版本不能相同。")
            # 占位行接管（保活同源）：键与页面 handoffRefresh.codeDocRunKey 逐字符一致（语言进键）；
            # 周段归纳 + 汇总可达数分钟，行存活由本工具续租，停止 / 失败回写终态。
            busy = await handoff.claim(
                run_key=_code_doc_run_key(version_id, base_id, str(payload.language)),
                project_id=project_id,
            )
            if busy:
                raise DomainActionError("code_doc_in_progress", _HANDOFF_BUSY_MESSAGE)
            # 先按 GET 口径读同一服务（不调模型）：已有未过期文档直接复用——缓存可复用就不绕开
            # 重新生成；读取失败 / 未命中（none / stale / empty）落到下面的生成路径，与页面 POST
            # 行为一致（POST 会自取变更集再判，读取阶段的失败不影响生成）。
            existing: Any = None
            try:
                existing = await _call_readonly_dep(
                    deps.fetch_project_change_doc,
                    tenant_id,
                    project_id,
                    version_id,
                    base_id,
                    payload.language,
                    unavailable_code="change_doc_unavailable",
                    unavailable_message="差异说明读取能力当前不可用。",
                    failure_code="change_doc_fetch_failed",
                    failure_message="差异说明读取失败，将按需重新生成。",
                    label="版本差异说明读取",
                )
            except DomainActionError:
                existing = None  # 读取失败不阻断生成：生成路径自取变更集再判
            if (
                isinstance(existing, dict)
                and str(existing.get("status") or "") == "ready"
                and isinstance(existing.get("doc"), dict)
                and str((existing.get("doc") or {}).get("content") or "").strip()
            ):
                cached_doc = existing["doc"]
                cached_content = clean_text(cached_doc.get("content"), max_len=_MAX_CONTENT_CHARS)
                await report_tool_progress("已有未过期的差异说明，直接复用缓存…")
                await handoff.settle("done")
                return {
                    "ok": True,
                    "cached": True,
                    "projectId": project_id,
                    "versionId": version_id,
                    "base": base_id,
                    "language": payload.language,
                    "model": clean_text(cached_doc.get("model"), max_len=120),
                    "generatedAt": clean_text(cached_doc.get("generatedAt"), max_len=40),
                    "doc": _excerpt(cached_content, 1200),
                    "message": (
                        "已有未过期的版本差异说明，直接复用缓存内容（未重新调模型）：完整 Markdown "
                        "可在需求管理「变更对照 · 代码变更 · AI 差异说明」页签查看。"
                    ),
                }
            await report_tool_progress("正在生成版本差异说明（按周段归纳后汇总）…")
            result = await _call_readonly_dep(
                deps.generate_project_change_doc,
                tenant_id,
                project_id,
                version_id,
                base_id,
                payload.language,
                False,
                unavailable_code="change_doc_unavailable",
                unavailable_message="版本差异说明生成能力当前不可用：服务端未注入生成依赖。",
                failure_code="change_doc_generate_failed",
                failure_message="版本差异说明生成失败，请稍后重试。",
                label="版本差异说明生成",
            )
            if not isinstance(result, dict) or str(result.get("status") or "") != "ready":
                status = str(result.get("status") or "") if isinstance(result, dict) else ""
                if status == "empty":
                    raise DomainActionError(
                        "change_doc_empty",
                        "这一对版本没有可说明的变更（提交与文件清单均为空）：请先确认基线与目标版本"
                        "的锚点已完成同步。",
                    )
                raise DomainActionError(
                    "change_doc_unavailable",
                    "版本变更集当前不可读，无法生成差异说明：请先在版本控制页确认锚点同步后重试。",
                )
            doc = result.get("doc") if isinstance(result.get("doc"), dict) else {}
            content = clean_text(doc.get("content"), max_len=_MAX_CONTENT_CHARS)
            if not content:
                raise DomainActionError("change_doc_failed", "差异说明生成没有返回内容，请稍后重试。")
            await handoff.settle("done")
            return {
                "ok": True,
                "cached": False,
                "projectId": project_id,
                "versionId": version_id,
                "base": base_id,
                "language": payload.language,
                "model": clean_text(doc.get("model"), max_len=120),
                "generatedAt": clean_text(doc.get("generatedAt"), max_len=40),
                "doc": _excerpt(content, 1200),
                "message": (
                    "版本差异说明已生成并保存（按周段归纳 + 一次汇总，可复用的周段缓存已复用）："
                    "完整 Markdown 可在需求管理「变更对照 · 代码变更 · AI 差异说明」页签查看。"
                ),
            }
        except asyncio.CancelledError:
            # 回合被停止 / 超时取消：占位行回写 cancelled——页面立即撤 Loading、可重新发起
            # （WHTEST-2399 / 2396）。取消必须继续向上传播。
            await handoff.settle("cancelled", error=_HANDOFF_CANCELLED_MESSAGE)
            raise
        except DomainActionError as exc:
            # 占位行回写 failed + 可读错误（t-1135 同款口径）：页面收敛成失败态 + 重试入口。
            await handoff.settle("failed", error=str(exc.message or ""))
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_code_doc 执行失败：%s", type(exc).__name__)
            await handoff.settle("failed", error="版本差异说明生成失败，请稍后重试。")
            return _error_result("requirement_code_doc_failed", "版本差异说明生成失败，请稍后重试。")

    def _safe_int(value: Any) -> int:
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0

    def _safe_float(value: Any) -> float:
        try:
            return round(float(value), 2)
        except (TypeError, ValueError):
            return 0.0

    def _document_payload(payload: _RequirementDocumentFileInput) -> dict[str, Any]:
        content = payload.content or ""
        file_b64 = str(payload.fileBase64 or "").strip()
        filename = clean_text(payload.filename, max_len=255).strip()
        if content.strip() and not file_b64:
            if not filename:
                filename = "requirement.md"
            return {
                "filename": filename,
                "fileBase64": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            }
        if file_b64:
            if not filename:
                raise DomainActionError(
                    "invalid_filename",
                    "使用 fileBase64 上传时必须提供文件名 filename（含扩展名）。",
                )
            return {"filename": filename, "fileBase64": file_b64}
        raise DomainActionError("empty_file", "缺少需求文档内容：请提供 content 或 fileBase64。")

    def _document_summary(raw: Any) -> dict[str, Any]:
        doc = raw.get("document") if isinstance(raw, dict) else None
        doc = doc if isinstance(doc, dict) else {}
        active = doc.get("activeVersion") if isinstance(doc.get("activeVersion"), dict) else {}
        return {
            "id": clean_text(doc.get("id"), max_len=80),
            "name": clean_text(doc.get("name"), max_len=140),
            "docType": clean_text(doc.get("docType"), max_len=40),
            "projectVersionId": clean_text(doc.get("projectVersionId"), max_len=80),
            "currentVersion": clean_text(doc.get("currentVersion"), max_len=40),
            "activeVersionId": clean_text(active.get("id"), max_len=80),
            "activeVersionLabel": clean_text(active.get("versionLabel"), max_len=40),
        }

    def _document_warnings(raw: Any) -> list[str]:
        items = raw.get("warnings") if isinstance(raw, dict) else ()
        if not isinstance(items, list):
            return []
        out: list[str] = []
        for item in items[:20]:
            text = clean_text(item, max_len=300)
            if text:
                out.append(text)
        return out

    async def _document_import(payload: RequirementDocumentImportInput) -> dict[str, Any]:
        try:
            _tenant_id, project_id, project_name = await _resolve_project(payload_project_id(payload))
            file_payload = _document_payload(payload)
            action_payload: dict[str, Any] = {
                **file_payload,
                "language": payload.language,
                "projectVersionId": clean_text(payload.projectVersionId, max_len=80),
                "changeNote": clean_text(payload.changeNote, max_len=500),
                "autoSplitModules": bool(payload.autoSplitModules),
                "autoSplitRequirements": bool(payload.autoSplitRequirements),
                "docType": clean_text(payload.docType, max_len=40) or "PRD",
                "versionLabel": clean_text(payload.versionLabel, max_len=40) or "V1",
            }
            if payload.name is not None:
                action_payload["name"] = clean_text(payload.name, max_len=140)
            if payload.moduleLevel is not None:
                action_payload["moduleLevel"] = payload.moduleLevel
            raw = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "documents/import",
                action_payload,
                project_id=project_id,
                action_label="需求文档导入",
            )
            document = _document_summary(raw)
            if not document["id"]:
                raise DomainActionError("import_invalid", "需求文档导入结果缺少文档 ID。")
            return {
                "ok": True,
                "projectId": project_id,
                "projectName": project_name,
                "document": document,
                "versionId": clean_text(raw.get("versionId"), max_len=80),
                "createdModules": _safe_int(raw.get("createdModules")),
                "createdRequirements": _safe_int(raw.get("createdRequirements")),
                "warnings": _document_warnings(raw),
                "message": (
                    f"已导入需求文档《{document['name'] or document['id']}》（ID: {document['id']}）。"
                    "需要拆解为需求条目时，调用 wharttest__requirement_generate 并传入 documentId 与该文档的 versionId。"
                ),
            }
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_document_import 执行失败：%s", type(exc).__name__)
            return _error_result(
                "requirement_document_import_failed", "需求文档导入失败，请稍后重试。"
            )

    async def _document_upload_version(
        payload: RequirementDocumentUploadVersionInput,
    ) -> dict[str, Any]:
        try:
            _tenant_id, project_id, project_name = await _resolve_project(payload_project_id(payload))
            document_id = clean_text(payload.documentId, max_len=80)
            if not document_id:
                raise DomainActionError("invalid_input", "缺少目标需求文档 ID（documentId）。")
            file_payload = _document_payload(payload)
            action_payload: dict[str, Any] = {
                **file_payload,
                "documentId": document_id,
                "language": payload.language,
                "projectVersionId": clean_text(payload.projectVersionId, max_len=80) or None,
                "versionLabel": clean_text(payload.versionLabel, max_len=40),
                "changeNote": clean_text(payload.changeNote, max_len=500),
                "autoSplitNewModules": bool(payload.autoSplitNewModules),
                "autoSplitRequirements": bool(payload.autoSplitRequirements),
            }
            if payload.moduleLevel is not None:
                action_payload["moduleLevel"] = payload.moduleLevel
            raw = await invoke_action(
                deps,
                REQUIREMENTS_PLUGIN_ID,
                "documents/upload-version",
                action_payload,
                project_id=project_id,
                action_label="需求文档新修订版上传",
            )
            document = _document_summary(raw)
            if not document["id"]:
                raise DomainActionError(
                    "upload_version_invalid", "需求文档新修订版上传结果缺少文档 ID。"
                )
            return {
                "ok": True,
                "projectId": project_id,
                "projectName": project_name,
                "document": document,
                "versionId": clean_text(raw.get("versionId"), max_len=80),
                "versionLabel": clean_text(raw.get("versionLabel"), max_len=40),
                "changeKind": clean_text(raw.get("changeKind"), max_len=32),
                "changeRatio": _safe_float(raw.get("changeRatio")),
                "addedModules": _safe_int(raw.get("addedModules")),
                "addedRequirements": _safe_int(raw.get("addedRequirements")),
                "deletedModules": _safe_int(raw.get("deletedModules")),
                "refreshedModules": _safe_int(raw.get("refreshedModules")),
                "revivedModules": _safe_int(raw.get("revivedModules")),
                "warnings": _document_warnings(raw),
                "message": (
                    f"已为需求文档《{document['name'] or document['id']}》（ID: {document['id']}）"
                    f"上传新修订版（versionId: {clean_text(raw.get('versionId'), max_len=80)}）。"
                    "需要增量拆解需求时，调用 wharttest__requirement_generate 并传入 documentId。"
                ),
            }
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("requirement_document_upload_version 执行失败：%s", type(exc).__name__)
            return _error_result(
                "requirement_document_upload_version_failed", "需求文档新修订版上传失败，请稍后重试。"
            )

    return [
        define_tool(
            domain="requirement",
            action="generate",
            description=(
                "从需求文档正文或目标描述生成需求条目并直接落库（写操作，需用户审批）。当用户要求"
                "「根据这份 PRD / 这段描述拆解需求」时调用。链路：content 落成《AI 生成需求》文档"
                "（首次 documents/import；重复生成对同一文档 upload-version 新修订版）→ ai/prepare-split"
                " 按模块滚动切批（单次调用至多 12 批，超出时只拆前 12 个模块并在 warnings 里说明剩余模块与续跑方式）"
                "→ 每批独立一次性模型补全（单批失败会报可读错误并说明第几批）→"
                " 逐批解析校验 → modules/apply-ai-split：全新需求创建（徽标「新增」），修改已有需求"
                "（模型输出 changeType=modified + impactedReqCode，按编号解析后原地更新并打「修改」徽标）；"
                "每条需求必须显式输出 changeType（added / modified，增量另可 deleted），"
                "缺省会整体拒绝（invalid_input），不会默默按新增入库；"
                "提示词禁止把变更标记写进标题，入库前还会剥离标题尾部「（…修改）」类后缀。"
                "（有需求且置信度 ≥ 60 的模块候选才落库；疑似删除的旧需求只上报建议、不自动归档）。"
                "返回新增 / 更新数量与清单。远程 MCP 通道改为立即返回任务句柄（accepted + jobId），"
                "用 wharttest__requirement_job_get 轮询进度与结果。"
            ),
            input_model=RequirementGenerateInput,
            handler=_generate,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="requirement",
            action="job_get",
            description=(
                "查询远程 MCP 通道发起的需求生成异步任务（wharttest__requirement_generate）的进度与结果（只读）。"
                "传入 jobId：running 时返回最新进度与耗时；completed / failed 返回最终结果或错误。"
            ),
            input_model=RequirementJobGetInput,
            handler=_job_get,
            approval="never",
            mode="读",
        ),
        define_tool(
            domain="requirement",
            action="view",
            description=(
                "查看当前项目的需求条目（只读）。传 id 或 code 返回单条详情（描述 / 验收标准 / 标签 / 归属）；"
                "否则按 keyword / moduleId / priority / reviewStatus / projectVersionId 搜索分页列表"
                "（每页最多 50 条）。每条结果都带 changeTag 变更徽标：new（新增）/ modified（修改）/"
                " deleted（已删除）/ 空串（无变更）——据此核实拆解入库后的变更标记状态；"
                "并带 documentId / docVersionId / docVersionLabel：该需求点拆自哪个文档修订版"
                "（docVersionId / docVersionLabel 空串表示早期数据未记录）。"
                "项目上下文省略 projectId 时取当前会话所属项目。"
            ),
            input_model=RequirementViewInput,
            handler=_view,
            approval="never",
            mode="读",
        ),
        define_tool(
            domain="requirement",
            action="edit",
            description=(
                "按 id 更新需求条目（写操作，需用户审批）。只透传显式给出的字段：标题 / 描述 / 验收标准 / "
                "优先级 / 评审状态 / 负责人 / 标签 / 所属文档与模块 / 项目版本；插件侧做字段校验，"
                "校验错误会原样返回。changeTag 必填：本次编辑写入的变更标记，取值 new / modified / "
                "deleted，空串 \"\" 表示清除变更标记——补打 / 修正拆解徽标或随内容编辑一并声明。"
                "建议先用 wharttest__requirement_view 确认目标需求（含其 changeTag）再编辑。"
            ),
            input_model=RequirementEditInput,
            handler=_edit,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="requirement",
            action="delete",
            description=(
                "按 ID 永久删除需求条目（写操作，高风险，需用户审批）：一次可删 1–100 条，连同其评审"
                "记录与变更历史一并删除，不可恢复；删除后会通知测试用例插件给关联用例打上「需求已删除」"
                "标记。建议先用 wharttest__requirement_view 确认目标需求再删除；只想下架、以后可能恢复的"
                "请用页面的「归档」。不存在的 ID 不处理并列入 missing，一条都不存在则报错且不删任何数据。"
            ),
            input_model=RequirementDeleteInput,
            handler=_delete,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="requirement",
            action="review_view",
            description=(
                "查看某需求文档已有的 AI 评审报告与结论（只读）：评分 / 结论 / 摘要 / 检查项与问题清单"
                "（按文档维度存取，最近一次为准；过长正文截断并注明 truncated）。"
                "没有报告时返回可读的「暂无评审报告」，可用 wharttest__requirement_review_generate 生成。"
            ),
            input_model=RequirementReviewViewInput,
            handler=_review_view,
            approval="never",
            mode="读",
        ),
        define_tool(
            domain="requirement",
            action="review_generate",
            description=(
                "对需求文档执行 AI 评审并把报告落库（写操作，需用户审批）。链路：ai/prepare-doc-review "
                "按项目启用的评审维度组装提示词 → 一次性模型补全 → documents/review/apply-ai 确定性解析并"
                "保存评审报告（评分 / 结论 / 检查项）与问题清单；逐维度连跑时带 dimensionId 的单维度评审"
                "按维度合并进既有报告（不会顶掉之前维度的结果），不带 dimensionId 则整份替换；"
                "apply 后追加末位去重链"
                "（ai/prepare-doc-dedupe → 一次性模型 → ai/parse-doc-dedupe；去重失败降级为未去重清单，"
                "不回滚已保存报告）。返回结论摘要与问题清单：issueCount 为去重后展示条数，"
                "mergedIssueCount 为按根因合并掉的重复问题数。"
            ),
            input_model=RequirementReviewGenerateInput,
            handler=_review_generate,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="requirement",
            action="code_compare",
            description=(
                "需求与文档修订差异的 AI 对照并把报告落库（写操作，需用户审批）。传 documentId（可带 "
                "fromVersionId / toVersionId 指定修订对，缺省取最新两版）：ai/prepare-req-code-compare "
                "以两个修订版的章节差异与存量需求基线组装提示词 → 一次性模型补全 → compare/align/save "
                "确定性解析并按文档 × 修订对保存报告。返回覆盖率 / 影响 / 新增 / 删除计数与摘要。"
            ),
            input_model=RequirementCodeCompareInput,
            handler=_code_compare,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="requirement",
            action="diff_analysis",
            description=(
                "需求文档两个修订版的 AI 差异分析并把结果落库（写操作，需用户审批）。ai/prepare-doc-diff-analysis "
                "只把两版差异（章节 + 变更行）喂给模型 → 一次性模型补全 → compare/doc-diff/save "
                "按文档 × 修订对保存分析文本（同一文档 × 修订对保留最新一份）。返回分析摘要。"
            ),
            input_model=RequirementDiffAnalysisInput,
            handler=_diff_analysis,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="requirement",
            action="commit_impact",
            description=(
                "逐提交的代码变更差异分析并落库（写操作，需用户审批）。传 targetProjectVersionId"
                "（可带 baseProjectVersionId，省略时推导项目最早的非归档版本作基线；repoId / sha 可指定"
                "单个提交）：取该版本范围的提交清单，对每个提交经服务端取该提交的文件改动（含代码 diff）→"
                " ai/prepare-commit-impact 组装提示词 → 一次性模型补全（大提交按分析计划逐批 + 逐轮汇总）→"
                " code/commit-impact/save 落库。单次至多 10 个提交，逐提交失败不中断整批；返回每个提交的"
                "摘要与落库结果。"
            ),
            input_model=RequirementCommitImpactInput,
            handler=_commit_impact,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="requirement",
            action="doc_dedupe",
            description=(
                "对需求文档已有评审报告的问题清单做 AI 查重合并并落库（写操作，需用户审批）："
                "ai/prepare-doc-dedupe 组装去重提示词 → 一次性模型补全（逐组标注置信度）→ 工具侧保守阈值"
                "过滤（编号存疑或置信度不足的分组只报告不自动合并）→ ai/parse-doc-dedupe 确定性校验并落库。"
                "返回 mergedCount / appliedGroups / skippedGroups 与可读摘要。"
            ),
            input_model=RequirementDocDedupeInput,
            handler=_doc_dedupe,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="requirement",
            action="code_doc",
            description=(
                "生成目标项目版本相对起始版本的代码差异说明并落库（写操作，需用户审批）。参数与页面"
                "「AI 差异说明」一致：versionId（目标项目版本）+ base（起始项目版本）+ language。与"
                "POST /versions/{id}/changeset/doc 同一条领域服务路径：先读同一服务，已有未过期文档"
                "直接复用（cached=true，不重新调模型）；缺 / 过期才按需生成——按周段缓存只补缺的段、"
                "文档一次汇总，返回差异说明摘要与缓存命中与否。"
            ),
            input_model=RequirementCodeDocInput,
            handler=_code_doc,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="requirement",
            action="document_import",
            description=(
                "导入一份新的需求文档并落库（写操作，需用户审批）：正文传 content（工具按 UTF-8 转为文件），"
                "或传 filename + fileBase64 上传 md / txt / pdf / docx 等文件（单个文件不超过 20 MB）；"
                "可选 name / docType / versionLabel / projectVersionId / changeNote 与自动拆模块 / 需求开关。"
                "只导入文档并返回 documentId / versionId 与新增模块 / 需求计数，不调用模型拆解；"
                "需要拆需求时再调用 wharttest__requirement_generate 并传 documentId。"
            ),
            input_model=RequirementDocumentImportInput,
            handler=_document_import,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="requirement",
            action="document_upload_version",
            description=(
                "给已有需求文档上传新修订版并落库（写操作，需用户审批）：documentId 必填，"
                "正文传 content，或传 filename + fileBase64 上传文件；返回新版本 versionId、"
                "变更比例 / 类型与新增 / 删除 / 刷新模块计数。只上传版本，不调用模型拆解；"
                "需要增量拆解需求时再调用 wharttest__requirement_generate 并传 documentId。"
            ),
            input_model=RequirementDocumentUploadVersionInput,
            handler=_document_upload_version,
            approval="always",
            mode="写",
        ),
    ]
