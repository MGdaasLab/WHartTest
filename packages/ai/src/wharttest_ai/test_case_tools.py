"""测试用例域内置工具（``wharttest__test_case_*``，CONTRACTS-v1 C9）。

- ``wharttest__test_case_generate``：把「从需求生成功能用例并落库」封装成平台内置工具：
  **复用 test-cases 插件自己声明的服务端生成执行器（``aiJobs: driver: server``，`PluginAiJobRunner`）**，
  不重复造编排：工具按页面同一条契约创建任务（``ai/job-create {driver: "server"}``），经服务端注入的
  ``notify_plugin_action`` 钩子（与 /api/v1/plugins 路由的 `on_plugin_action` 同一函数）
  让 runner 认领并驱动每个批次，随后轮询 ``ai/job-get``（`summary: true` 紧凑视图）直至落定
  （`applied` 标记 + 结果计数）。批次本身走插件清单声明的执行模式：工具模式（`aiJobs.tools`）
  下模型直接调用插件的写用例工具落库（没有 parse / apply），JSON 模式下 runner 解析后经
  `cases/apply-ai` 分块落库——两种模式对工具都是透明的。
  任务锁 / 心跳 / 重试 / 落库全部在 runner 里，工具不与页面或 runner 抢驱动
  （页面动作不带 driverId，不会改写 runner 租约；工具同样不带 driverId）。
- ``wharttest__test_case_list`` / ``wharttest__test_case_get``（读，approval=never）与
  ``wharttest__test_case_update``（写，approval=always）：包装插件任务外同名的 ``cases/tool-*``
  动作——生成落定后在当前对话里指出问题、让模型直接查看与修改已生成的用例
  （WHTEST-1330）；写侧走插件既有的判重与 ``plugin.data.write`` 权限（actionPermissions，
  按当前用户在派发层强校验），读侧走 ``project.view``。
- ``wharttest__test_case_job_get``（读，approval=never）：生成任务的进度 / 结果查询。阻塞
  等待只在进程内通道（主会话 / 快捷对话 / 子智能体 / 插件任务回合）成立；远程 MCP 通道
  （外部 agent 经 /api/v1/mcp）的单次调用读取超时不可控（常见 30s），``generate`` 在该通道
  创建任务后立即返回句柄（``accepted`` + ``jobs``），由调用方用本工具轮询到终态——终态走与
  阻塞路径同一套收尾（清变更标记 / 丢弃 done 任务行）。

需求快照（id / code / title / 描述 / 模块 / 文档坐标与原文摘录）按页面同一条口径从需求
管理插件的既有动作取（``requirements/get`` + ```requirements/source-text``），不跨插件直写。

写操作（approval=always）；模型由 runner 经桥接会话调用，生成工具自身不调模型、不落对话记录。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

from pydantic import BaseModel, Field

from .domain_plugin_common import (
    DomainActionError,
    DomainDeps,
    ProjectScopedToolInput,
    clean_lines,
    clean_text,
    invoke_action,
    payload_project_id,
    resolve_project_or_error,
)
from .tools import ToolDefinition, define_tool, in_platform_mcp_call_channel

logger = logging.getLogger("wharttest.ai.test_case_tools")

TEST_CASES_PLUGIN_ID = "com.wharttest.test-cases"
REQUIREMENTS_PLUGIN_ID = "com.wharttest.requirements"

TEST_CASE_GENERATE_TOOL_NAME = "wharttest__test_case_generate"
TEST_CASE_LIST_TOOL_NAME = "wharttest__test_case_list"
TEST_CASE_GET_TOOL_NAME = "wharttest__test_case_get"
TEST_CASE_UPDATE_TOOL_NAME = "wharttest__test_case_update"
TEST_CASE_JOB_GET_TOOL_NAME = "wharttest__test_case_job_get"
TEST_CASE_WRITE_TOOL_NAMES: frozenset[str] = frozenset(
    {TEST_CASE_GENERATE_TOOL_NAME, TEST_CASE_UPDATE_TOOL_NAME}
)
TEST_CASE_READ_TOOL_NAMES: frozenset[str] = frozenset(
    {TEST_CASE_LIST_TOOL_NAME, TEST_CASE_GET_TOOL_NAME, TEST_CASE_JOB_GET_TOOL_NAME}
)
TEST_CASE_TOOL_NAMES: frozenset[str] = TEST_CASE_WRITE_TOOL_NAMES | TEST_CASE_READ_TOOL_NAMES

# 工具一次生成最多覆盖的需求条数（runner 按提示词预算切批，任务本身不限条数）。
MAX_REQUIREMENT_IDS = 100
# 轮询参数：真实状态轮询（任务视图），总预算内每 poll_interval 秒查一次。
DEFAULT_POLL_INTERVAL_SECONDS = 3.0
DEFAULT_POLL_BUDGET_SECONDS = 600.0
# 需求原文摘录每条上限：与页面选择器同口径的量级，提示词预算由 runner / 插件裁剪。
_SOURCE_TEXT_CHARS = 1600

TEST_CASE_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": TEST_CASE_GENERATE_TOOL_NAME,
        "label": "测试用例 · 生成用例",
        "mode": "写",
        "approval": "always",
        "category": "测试用例",
        "risk": "中风险",
        "scope": "test_cases",
        "projectMcpGovernable": True,
        "description": (
            "从需求管理插件的需求条目生成功能用例并直接落库到测试用例插件：复用 test-cases "
            "插件的服务端生成执行器（aiJobs driver=server），runner 驱动逐批提示词 / 模型，"
            "由模型经插件工具（或插件的 JSON 解析）把用例写入待评审。写操作，默认需用户审批。"
        ),
    },
    {
        "name": TEST_CASE_JOB_GET_TOOL_NAME,
        "label": "测试用例 · 查看生成任务",
        "mode": "读",
        "approval": "never",
        "category": "测试用例",
        "risk": "低风险",
        "scope": "test_cases",
        "projectMcpGovernable": True,
        "description": (
            "查看一个用例生成任务的进度或结果（与 wharttest__test_case_generate 的异步句柄配套）："
            "按 projectVersionId + jobId 查询，运行中返回进度计数；到终态返回落库用例清单 / 警告，"
            "全部成功的任务收尾后记录会被清理，届时改用 wharttest__test_case_list 核对结果。"
        ),
    },
    {
        "name": TEST_CASE_LIST_TOOL_NAME,
        "label": "测试用例 · 查看用例",
        "mode": "读",
        "approval": "never",
        "category": "测试用例",
        "risk": "低风险",
        "scope": "test_cases",
        "projectMcpGovernable": True,
        "description": (
            "查看当前项目的测试用例：按关键词 / 模块 / 优先级 / 评审状态 / 关联需求分页搜索，"
            "返回编号 / 标题 / 模块 / 优先级 / 评审状态与步骤数（省略项目版本时取最新未归档版本）。"
        ),
    },
    {
        "name": TEST_CASE_GET_TOOL_NAME,
        "label": "测试用例 · 用例详情",
        "mode": "读",
        "approval": "never",
        "category": "测试用例",
        "risk": "低风险",
        "scope": "test_cases",
        "projectMcpGovernable": True,
        "description": (
            "查看一条测试用例的完整详情：caseId 或 caseCode 二选一，返回标题 / 模块 / 优先级 / "
            "前置条件 / 全部步骤 / 备注 / 标签与关联需求。"
        ),
    },
    {
        "name": TEST_CASE_UPDATE_TOOL_NAME,
        "label": "测试用例 · 修改用例",
        "mode": "写",
        "approval": "always",
        "category": "测试用例",
        "risk": "中风险",
        "scope": "test_cases",
        "projectMcpGovernable": True,
        "description": (
            "修改一条既有测试用例（写操作，默认需用户审批）：caseId 或 caseCode 定位，"
            "只改给出的字段（标题 / 模块 / 优先级 / 前置条件 / 步骤 / 备注 / 关联需求合并）；"
            "改成与另一条用例同标题或同步骤时按既有判重规则拒绝写入并返回重复用例。"
        ),
    },
)


def _error_result(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _bounded_text(label: str, value: str, limit: int) -> str:
    """清洗并做长度硬校验：超限按真实字数报可读错误，而不是截断成 limit+1 字符让插件整单拒绝。"""
    raw = str(value or "")
    if len(raw) > limit:
        raise DomainActionError(
            "invalid_input",
            f"{label}超出长度上限 {limit} 字（当前 {len(raw)} 字），请缩短后重试。",
        )
    return clean_text(raw, max_len=limit)


class TestCaseGenerateInput(ProjectScopedToolInput):
    """Input schema for wharttest__test_case_generate."""

    requirementIds: list[str] = Field(
        ...,
        min_length=1,
        max_length=MAX_REQUIREMENT_IDS,
        description=(
            "需求条目 ID 列表（必填，来自 wharttest__requirement_view 的结果，一次最多 100 条）；"
            "每条需求的描述与文档原文摘录会进入对应批次的生成提示词。"
        ),
    )
    projectVersionId: str | None = Field(
        default=None,
        description="可选：用例归属的项目版本 ID。省略时使用目标项目的最新未归档版本。",
    )
    language: Literal["zh", "en"] = Field(default="zh", description="生成用例的文案语言。")


class TestCaseStepInput(BaseModel):
    """One step of a test case: the action is required, the expected result optional."""

    action: str = Field(..., description="这一步要执行的操作。")
    expected: str = Field(default="", description="这一步的预期结果；没有就留空。")


class TestCaseListInput(ProjectScopedToolInput):
    """Input schema for wharttest__test_case_list."""

    keyword: str | None = Field(default=None, description="按编号、标题或模块名搜索。")
    module: str | None = Field(default=None, description="按模块名（完整路径）筛选。")
    priority: str | None = Field(default=None, description="按优先级筛选：P0 / P1 / P2。")
    status: str | None = Field(default=None, description="按评审状态筛选：pending / approved / rejected。")
    requirementId: str | None = Field(default=None, description="只看关联了该需求的用例。")
    projectVersionId: str | None = Field(
        default=None,
        description="可选：项目版本 ID。省略时使用目标项目的最新未归档版本。",
    )
    page: int = Field(default=1, ge=1, description="页码，从 1 开始。")
    pageSize: int = Field(default=20, ge=1, le=50, description="每页条数，1-50。")


class TestCaseGetInput(ProjectScopedToolInput):
    """Input schema for wharttest__test_case_get."""

    caseId: str | None = Field(default=None, description="用例 ID（与 caseCode 二选一）。")
    caseCode: str | None = Field(default=None, description="用例编号（如 TC-0012，与 caseId 二选一）。")


class TestCaseJobGetInput(ProjectScopedToolInput):
    """Input schema for wharttest__test_case_job_get."""

    jobId: str = Field(..., min_length=1, max_length=64, description="生成任务 ID（创建应答里的 jobId）。")
    projectVersionId: str | None = Field(
        default=None,
        description=(
            "生成任务所属的项目版本 ID（创建应答里的 projectVersionId；省略时用项目的最新未归档版本）。"
        ),
    )


class TestCaseUpdateInput(ProjectScopedToolInput):
    """Input schema for wharttest__test_case_update."""

    caseId: str | None = Field(default=None, description="用例 ID（与 caseCode 二选一）。")
    caseCode: str | None = Field(default=None, description="用例编号（如 TC-0012，与 caseId 二选一）。")
    title: str | None = Field(default=None, description="新标题；不传就保持不变。")
    module: str | None = Field(default=None, description="新模块名（完整路径）；不传就保持不变。")
    priority: str | None = Field(default=None, description="新优先级：P0 / P1 / P2；不传就保持不变。")
    preconditions: str | None = Field(default=None, description="新前置条件；不传就保持不变。")
    remark: str | None = Field(default=None, description="新备注；不传就保持不变。")
    steps: list[TestCaseStepInput] | None = Field(
        default=None,
        description=(
            "整套新步骤（每步 action 必填、expected 可空；是整体替换，不是追加，最多 50 步）；"
            "不传就保持现有步骤不变，且不能改成空步骤。"
        ),
    )
    requirementId: str | None = Field(
        default=None,
        description=(
            "要关联的需求 ID：与用例现有需求合并（追加 / 替换同一条），不会清掉其它关联；"
            "不传就不改关联。"
        ),
    )
    requirementCode: str | None = Field(
        default=None,
        description=(
            "要关联的需求编号（如 REQ-2026-0001，与 requirementId 二选一，都传时以 ID 为准）；"
            "工具会先经需求管理插件把编号解析成 ID，解析不到会报可读错误。"
        ),
    )


def _summarize_case_draft(item: Any) -> dict[str, Any]:
    data = _dict(item)
    steps = data.get("steps") if isinstance(data.get("steps"), list) else []
    # Tool-mode records carry the saved case's step count instead of the full step list.
    step_count = len(steps)
    if isinstance(data.get("stepsCount"), int) and not isinstance(data.get("stepsCount"), bool):
        step_count = max(0, int(data["stepsCount"]))
    return {
        "name": clean_text(data.get("name") or data.get("title"), max_len=200),
        "code": clean_text(data.get("code"), max_len=40),
        "module": clean_text(data.get("module") or data.get("moduleName"), max_len=80),
        "priority": clean_text(data.get("priority"), max_len=8),
        "stepCount": step_count,
    }


async def _build_requirement_snapshots(
    deps: DomainDeps,
    *,
    project_id: str,
    requirement_ids: list[str],
) -> list[dict[str, Any]]:
    """按页面同一条口径构建需求快照：requirements/get 逐条取详情 + source-text 批量取原文摘录。"""
    snapshots: list[dict[str, Any]] = []
    missing: list[str] = []
    for req_id in requirement_ids:
        detail = await invoke_action(
            deps,
            REQUIREMENTS_PLUGIN_ID,
            "requirements/get",
            {"id": req_id},
            project_id=project_id,
            action_label="需求详情查询",
        )
        requirement = _dict(detail.get("requirement"))
        if not requirement.get("id"):
            missing.append(req_id)
            continue
        snapshots.append(
            {
                "id": clean_text(requirement.get("id"), max_len=128),
                "code": clean_text(requirement.get("code"), max_len=40),
                "title": clean_text(requirement.get("title"), max_len=200),
                "description": clean_text(requirement.get("description"), max_len=4000),
                "priority": clean_text(requirement.get("priority"), max_len=8),
                "moduleName": clean_text(requirement.get("moduleName"), max_len=80),
                "moduleId": clean_text(requirement.get("moduleId"), max_len=80),
                "documentId": clean_text(requirement.get("documentId"), max_len=80),
                # 快照必须带全坐标名字：下游（UI 自动化按测试用例生成复制目录链）按 documentName /
                # moduleName 取名，缺名字段会退化成裸 id 建目录（线上出现过「doc-xxx」目录）。
                "documentName": clean_text(requirement.get("documentName"), max_len=200),
                "docVersionId": clean_text(requirement.get("docVersionId"), max_len=80),
                # 全部版本模式下允许跨版本勾选：落库版本跟随需求自身所属的项目版本（分组用）。
                "projectVersionId": clean_text(requirement.get("projectVersionId"), max_len=80),
            }
        )
    if missing:
        raise DomainActionError(
            "requirement_not_found",
            "以下需求 ID 不存在或不可见：" + "、".join(missing[:10]) + "。请用 wharttest__requirement_view 确认后重试。",
        )
    source = await invoke_action(
        deps,
        REQUIREMENTS_PLUGIN_ID,
        "requirements/source-text",
        {
            "requirementIds": [s["id"] for s in snapshots],
            "maxCharsPerRequirement": _SOURCE_TEXT_CHARS,
        },
        project_id=project_id,
        action_label="需求原文摘录查询",
    )
    source_by_id = {
        clean_text(item.get("requirementId"), max_len=128): item
        for item in source.get("items") if isinstance(item, dict)
    }
    for snapshot in snapshots:
        extra = _dict(source_by_id.get(snapshot["id"]))
        snapshot["sourceText"] = clean_text(extra.get("sourceText"), max_len=_SOURCE_TEXT_CHARS)
        snapshot["sourceTitle"] = clean_text(extra.get("sourceTitle"), max_len=200)
    return snapshots


async def _acknowledge_generated_requirements(
    deps: DomainDeps,
    *,
    project_id: str,
    version_id: str,
    requirement_ids: list[str],
) -> bool:
    """生成落定后的变更确认（WHTEST-2228）：done 批次的需求视为已处理，清两类标记——

    本插件关联用例快照上的 ``changed`` 标记（与页面一键同步同一动作），以及需求侧的
    ``new`` / ``modified`` 修订标记（树上的「新增 / 修改」徽标）。尽力而为：任一失败只
    记日志，不掩盖已经成功的生成结果。
    """
    acknowledged = True
    try:
        await invoke_action(
            deps,
            TEST_CASES_PLUGIN_ID,
            "cases/ack-requirement-changes",
            {"requirementIds": requirement_ids, "projectVersionId": version_id},
            project_id=project_id,
            action_label="生成用例后确认需求变更",
        )
    except DomainActionError as exc:
        acknowledged = False
        logger.warning("生成后清除用例变更标记失败：%s", exc.code)
    try:
        await invoke_action(
            deps,
            REQUIREMENTS_PLUGIN_ID,
            "requirements/ack-changes",
            {"requirementIds": requirement_ids},
            project_id=project_id,
            action_label="生成用例后清除需求修订标记",
        )
    except DomainActionError as exc:
        acknowledged = False
        logger.warning("生成后清除需求修订标记失败：%s", exc.code)
    return acknowledged


def _terminal_progress(job: dict[str, Any]) -> dict[str, Any] | None:
    """落定视图：status 到终态且结果已落库或明确落库失败；未落定返回 None。"""
    status = str(job.get("status") or "")
    if status == "running":
        return None
    applied = bool(job.get("applied"))
    apply_error = str(job.get("applyError") or "").strip()
    if applied or apply_error:
        return job
    # 终态但 runner 尚未落库：done/partial/cancelled 会被 runner 落库，继续等；interrupted
    # 且已无在途批次时也可能等 runner 收尾，同样交给预算兜底。
    return None


def _async_job_handle_result(project_id: str, created_groups: list[tuple[str, str]]) -> dict[str, Any]:
    """远程 MCP 通道的任务句柄应答：创建成功即返回，不阻塞等待（调用方用 job_get 轮询）。"""
    jobs = [{"projectVersionId": version, "jobId": job_id} for version, job_id in created_groups]
    result: dict[str, Any] = {
        "ok": True,
        "projectId": project_id,
        "accepted": True,
        "jobs": jobs,
    }
    if len(jobs) == 1:
        # 单版本组保持既有顶层形状（jobId / projectVersionId），多版本组只看 jobs 列表。
        result["projectVersionId"] = jobs[0]["projectVersionId"]
        result["jobId"] = jobs[0]["jobId"]
    result["message"] = (
        "生成任务已创建并在后台执行（远程通道不阻塞等待）："
        "用 wharttest__test_case_job_get 传 projectVersionId + jobId 轮询，建议每 15–30 秒一次；"
        "running 时继续等，到 done / partial / cancelled 即终态并返回落库用例清单与警告。"
        "全部成功的任务收尾后记录会被清理，此后用 wharttest__test_case_list 核对落库结果。"
    )
    return result


async def _settle_generation_group(
    deps: DomainDeps,
    *,
    project_id: str,
    group_version: str,
    job_id: str,
    summary: dict[str, Any],
) -> dict[str, Any]:
    """单个版本组的收尾：读全量结果、清 done 批次的变更标记、按需丢弃任务行。"""
    apply_error = str(summary.get("applyError") or "").strip()
    if apply_error:
        return {
            "projectVersionId": group_version,
            "jobId": job_id,
            "error": "apply_failed",
            "message": "生成完成但落库失败：" + apply_error + "（任务 " + job_id + "，可在测试用例插件页面重试保存）。",
        }
    full = await invoke_action(
        deps,
        TEST_CASES_PLUGIN_ID,
        "ai/job-get",
        # WHTEST-1368：结果读取同样按 jobId 精确取本任务，防止读到替换后的新任务。
        {"projectVersionId": group_version, "jobId": job_id},
        project_id=project_id,
        action_label="用例生成结果读取",
    )
    full_job = _dict(full.get("job"))
    if not full_job:
        # 终态轮询与最终读取之间，页面监视（用例页 AI 弹窗开着时会收养这个任务并按
        # 页面成功收尾契约丢弃 done 任务行）可能抢先清了行：按刚轮询到的终态摘要视图
        # 收口，不把已成功的生成误报成 job_lost。摘要视图与全量视图同构（只少 items），
        # appliedCount / status / truncated / warnings 都在。
        full_job = _dict(summary)
    items = [
        _summarize_case_draft(item)
        for item in (full_job.get("items") if isinstance(full_job.get("items"), list) else [])
    ]
    progress = _dict(full_job.get("progress"))
    warnings = clean_lines(full_job.get("warnings"), max_items=10, max_len=400)
    applied_count = int(full_job.get("appliedCount") or 0)
    final_status = str(full_job.get("status") or "")
    result: dict[str, Any] = {
        "projectVersionId": group_version,
        "jobId": job_id,
        "status": final_status,
        "appliedCount": applied_count,
        "requirementCount": progress.get("requirementCount"),
        "failedBatches": progress.get("failedBatches"),
        "truncated": bool(full_job.get("truncated")),
        "cases": items[:100],
        "warnings": warnings,
    }
    # WHTEST-2228：done 批次的需求视为已处理，清关联用例快照与需求侧的变更标记
    #（与页面一键同步收尾同一口径）。失败批次的需求保留标记等下一轮。尽力而为。
    ack_ids = sorted({
        str(rid).strip()
        for batch in (
            full_job.get("batches") if isinstance(full_job.get("batches"), list) else []
        )
        if isinstance(batch, dict) and str(batch.get("status") or "") == "done"
        for rid in (
            batch.get("requirementIds")
            if isinstance(batch.get("requirementIds"), list)
            else []
        )
        if str(rid or "").strip()
    })
    if ack_ids:
        result["acknowledged"] = await _acknowledge_generated_requirements(
            deps,
            project_id=project_id,
            version_id=group_version,
            requirement_ids=ack_ids[:200],
        )
    if final_status == "partial":
        result["message"] = (
            f"部分批次失败：已落库 {applied_count} 条用例（任务 {job_id}），"
            "失败批次可在测试用例插件页面重试。"
        )
    elif final_status == "cancelled":
        result["message"] = f"任务已取消：已保存 {applied_count} 条用例（任务 {job_id}）。"
    else:
        result["message"] = f"已生成并保存 {applied_count} 条功能用例（任务 {job_id}）。"
    # 与页面消费口径一致：全部成功的 done 任务由调用方丢弃；partial / truncated / cancelled 保留。
    if final_status == "done" and applied_count > 0 and not bool(full_job.get("truncated")):
        try:
            await invoke_action(
                deps,
                TEST_CASES_PLUGIN_ID,
                "ai/job-discard",
                {"jobId": job_id, "projectVersionId": group_version},
                project_id=project_id,
                action_label="生成任务记录清理",
            )
            result["discarded"] = True
        except DomainActionError as exc:
            # 记录清理是尽力而为：落库已成功，残留任务行不影响结果。
            logger.warning("丢弃已完成生成任务 %s 失败：%s", job_id, exc.code)
            result["discarded"] = False
    return result


def build_test_case_tools(
    *,
    deps: DomainDeps,
    default_project_version: Any = None,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    poll_budget_seconds: float = DEFAULT_POLL_BUDGET_SECONDS,
) -> list[ToolDefinition]:
    """Build the test-case domain tool bound to server-injected dependencies."""

    async def _default_version(tenant_id: str, project_id: str) -> str:
        if default_project_version is None:
            return ""
        raw = default_project_version(tenant_id, project_id)
        if hasattr(raw, "__await__"):
            raw = await raw
        return str(raw or "").strip()

    async def _generate(payload: TestCaseGenerateInput) -> dict[str, Any]:
        seen: set[str] = set()
        requirement_ids: list[str] = []
        for raw_id in payload.requirementIds:
            text = clean_text(raw_id, max_len=128)
            if text and text not in seen:
                seen.add(text)
                requirement_ids.append(text)
        if not requirement_ids:
            return _error_result("invalid_input", "requirementIds 不能为空。")
        try:
            tenant_id, project_id, _project_name = resolve_project_or_error(deps, payload_project_id(payload))
            user_id = clean_text(deps.current_user_id(), max_len=80) if deps.current_user_id is not None else ""
            version_id = clean_text(payload.projectVersionId, max_len=80) or await _default_version(
                tenant_id, project_id
            )
            snapshots = await _build_requirement_snapshots(
                deps, project_id=project_id, requirement_ids=requirement_ids
            )
            # 全部版本模式下允许跨版本勾选（版本范围挑选口径）：落库版本跟随需求自身所属的
            # 项目版本。任务管线天然单版本（_host.aiJob 按 job 版本钉死工具作用域），所以按
            # 版本把快照分组、每组一个任务；组序按首次出现。无版本的需求回退到指令指定的版本。
            fallback_version = version_id
            groups: dict[str, list[dict[str, Any]]] = {}
            for snapshot in snapshots:
                group_version = str(snapshot.get("projectVersionId") or "").strip() or fallback_version
                if not group_version:
                    raise DomainActionError(
                        "version_required",
                        "需求 " + str(snapshot.get("id") or "") + " 未分配项目版本，且指令未携带 projectVersionId；"
                        "请先在需求管理中分配版本，或显式指定 projectVersionId。",
                    )
                groups.setdefault(group_version, []).append(snapshot)

            # 先把每个版本组的任务都建出来（超时 / 失败时其余组已交服务端继续跑，不丢需求），
            # 再逐组轮询到终态。
            created_groups: list[tuple[str, str]] = []
            for group_version, group_snapshots in groups.items():
                created = await invoke_action(
                    deps,
                    TEST_CASES_PLUGIN_ID,
                    "ai/job-create",
                    {
                        "driver": "server",
                        "requirements": group_snapshots,
                        "projectVersionId": group_version,
                        "language": payload.language,
                    },
                    project_id=project_id,
                    action_label="用例生成任务创建",
                )
                job = _dict(created.get("job"))
                job_id = clean_text(job.get("id"), max_len=64)
                if not job_id:
                    raise DomainActionError("job_create_invalid", "生成任务创建结果缺少任务 ID。")
                # 与页面同一条钩子：runner 认领并驱动批次池（页面 / runner 的任务锁不受影响）。
                await deps.notify(
                    TEST_CASES_PLUGIN_ID,
                    "ai/job-create",
                    {"driver": "server", "projectVersionId": group_version, "language": payload.language},
                    created,
                    tenant_id=tenant_id,
                    user_id=user_id or "u-admin",
                    project_id=project_id,
                )
                created_groups.append((group_version, job_id))

            if in_platform_mcp_call_channel():
                # 远程 MCP 通道：外部客户端的单次读取超时不可控（常见 30s），阻塞轮询必被掐断。
                # 任务已交服务端 runner 驱动，立即返回句柄，由调用方用 job_get 工具轮询到终态。
                return _async_job_handle_result(project_id, created_groups)

            deadline = asyncio.get_running_loop().time() + poll_budget_seconds * len(created_groups)
            settled: dict[str, dict[str, Any]] = {}
            pending = created_groups
            while pending:
                await asyncio.sleep(max(0.05, poll_interval_seconds))
                # 轮询携带创建时记录的 jobId 精确归属本任务（WHTEST-1368）：
                # 避免同用户同版本的另一次生成替换任务行后，轮询读到别人的进度与结果。
                outstanding: list[tuple[str, str]] = []
                for group_version, job_id in pending:
                    polled = await invoke_action(
                        deps,
                        TEST_CASES_PLUGIN_ID,
                        "ai/job-get",
                        {"summary": True, "projectVersionId": group_version, "jobId": job_id},
                        project_id=project_id,
                        action_label="用例生成进度查询",
                    )
                    job_view = _dict(polled.get("job"))
                    if not job_view:
                        raise DomainActionError(
                            "job_lost",
                            "生成任务视图丢失（任务 " + job_id + "），请稍后在测试用例插件页面查看任务状态。",
                        )
                    # 轮询兜底：runner 进程若消亡，下一次轮询会按页面契约重新驱动（幂等）。
                    await deps.notify(
                        TEST_CASES_PLUGIN_ID,
                        "ai/job-get",
                        {"summary": True, "projectVersionId": group_version, "driver": "server"},
                        polled,
                        tenant_id=tenant_id,
                        user_id=user_id or "u-admin",
                        project_id=project_id,
                    )
                    if _terminal_progress(job_view) is not None:
                        settled[job_id] = job_view
                    else:
                        outstanding.append((group_version, job_id))
                pending = outstanding
                if pending and asyncio.get_running_loop().time() >= deadline:
                    running = "、".join(f"版本 {version} 的任务 {job_id}" for version, job_id in pending)
                    return _error_result(
                        "generation_timeout",
                        "用例生成仍在进行中，等待超时："
                        + running
                        + " 已交回服务端执行器继续跑，可稍后在测试用例插件页面查看结果。",
                    )

            group_results = [
                await _settle_generation_group(
                    deps,
                    project_id=project_id,
                    group_version=group_version,
                    job_id=job_id,
                    summary=settled[job_id],
                )
                for group_version, job_id in created_groups
            ]
            applied_total = sum(int(entry.get("appliedCount") or 0) for entry in group_results)
            failed_groups = [entry for entry in group_results if entry.get("error")]
            all_done = all(str(entry.get("status") or "") == "done" for entry in group_results)
            job_ids = "、".join(entry.get("jobId") or "" for entry in group_results)
            result: dict[str, Any] = {
                "ok": True,
                "projectId": project_id,
                "jobId": group_results[0].get("jobId") or "",
                "status": "done" if all_done and not failed_groups else "partial",
                "appliedCount": applied_total,
                "truncated": any(bool(entry.get("truncated")) for entry in group_results),
                "warnings": [
                    warning
                    for entry in group_results
                    for warning in (entry.get("warnings") if isinstance(entry.get("warnings"), list) else [])
                ][:10],
            }
            if len(group_results) == 1:
                # 单版本组保持既有返回形状（页面与模型的既有消费不变）：版本回报该组实际
                # 落库版本（需求自身版本，可能不同于指令携带的回退版本）；落库失败仍是错误结果。
                only = group_results[0]
                if only.get("error"):
                    return _error_result(str(only["error"]), str(only.get("message") or ""))
                only = dict(only)
                only.update({"ok": True, "projectId": project_id})
                return only
            result["projectVersions"] = [version for version, _job in created_groups]
            result["groups"] = group_results
            if failed_groups:
                result["message"] = (
                    f"已生成并保存 {applied_total} 条功能用例；{len(failed_groups)} 个版本落库失败"
                    f"（任务 {job_ids}），可在测试用例插件页面重试保存。"
                )
            elif all_done:
                result["message"] = f"已按 {len(group_results)} 个版本分组生成并保存 {applied_total} 条功能用例（任务 {job_ids}）。"
            else:
                result["message"] = (
                    f"已按 {len(group_results)} 个版本分组生成，落库 {applied_total} 条功能用例（任务 {job_ids}）；"
                    "部分批次失败，可在测试用例插件页面重试。"
                )
            return result
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("test_case_generate 执行失败：%s", type(exc).__name__)
            return _error_result("test_case_generate_failed", "用例生成失败，请稍后重试。")

    async def _list(payload: TestCaseListInput) -> dict[str, Any]:
        try:
            tenant_id, project_id, _project_name = resolve_project_or_error(deps, payload_project_id(payload))
            version_id = clean_text(payload.projectVersionId, max_len=80) or await _default_version(
                tenant_id, project_id
            )
            listed = await invoke_action(
                deps,
                TEST_CASES_PLUGIN_ID,
                "cases/tool-list",
                {
                    "keyword": clean_text(payload.keyword, max_len=120) or None,
                    "module": clean_text(payload.module, max_len=120) or None,
                    "priority": clean_text(payload.priority, max_len=8) or None,
                    "status": clean_text(payload.status, max_len=20) or None,
                    "requirementId": clean_text(payload.requirementId, max_len=128) or None,
                    "projectVersionId": version_id or None,
                    "page": payload.page,
                    "pageSize": payload.pageSize,
                },
                project_id=project_id,
                action_label="用例列表查询",
            )
            items = [
                item
                for item in (listed.get("items") if isinstance(listed.get("items"), list) else [])
                if isinstance(item, dict)
            ]
            total = listed.get("total")
            return {
                "ok": True,
                "projectId": project_id,
                "projectVersionId": version_id or None,
                "total": int(total) if isinstance(total, int) else len(items),
                "returned": len(items),
                "items": items,
                "hint": (
                    "用条目里的 caseId 调用 wharttest__test_case_get 看完整步骤，"
                    "或用 wharttest__test_case_update 修改。"
                    if items
                    else "没有匹配的用例：换个关键词 / 筛选条件，或先用 wharttest__test_case_generate 生成。"
                ),
            }
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("test_case_list 执行失败：%s", type(exc).__name__)
            return _error_result("test_case_list_failed", "用例查询失败，请稍后重试。")

    async def _get(payload: TestCaseGetInput) -> dict[str, Any]:
        try:
            _tenant_id, project_id, _project_name = resolve_project_or_error(deps, payload_project_id(payload))
            case_id = clean_text(payload.caseId, max_len=80)
            case_code = clean_text(payload.caseCode, max_len=40)
            if not case_id and not case_code:
                raise DomainActionError("invalid_input", "请提供 caseId 或 caseCode 之一。")
            detail = await invoke_action(
                deps,
                TEST_CASES_PLUGIN_ID,
                "cases/tool-get",
                {"caseId": case_id or None, "caseCode": case_code or None},
                project_id=project_id,
                action_label="用例详情查询",
            )
            case = _dict(detail.get("case"))
            if not case:
                raise DomainActionError("case_not_found", "用例不存在，请确认 caseId / caseCode。")
            return {
                "ok": True,
                "projectId": project_id,
                "case": case,
                "hint": "要修改这条用例时用 wharttest__test_case_update，只传需要变更的字段。",
            }
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("test_case_get 执行失败：%s", type(exc).__name__)
            return _error_result("test_case_get_failed", "用例查询失败，请稍后重试。")

    async def _job_get(payload: TestCaseJobGetInput) -> dict[str, Any]:
        """查询生成任务：运行中回进度；终态走与阻塞路径同一套收尾（清标记 / 丢弃 done 行）。"""
        try:
            tenant_id, project_id, _project_name = resolve_project_or_error(deps, payload_project_id(payload))
            job_id = clean_text(payload.jobId, max_len=64)
            if not job_id:
                raise DomainActionError("invalid_input", "jobId 不能为空。")
            version_id = clean_text(payload.projectVersionId, max_len=80) or await _default_version(
                tenant_id, project_id
            )
            if not version_id:
                raise DomainActionError(
                    "version_required",
                    "请传 projectVersionId（生成任务按版本分组，创建应答里已带）。",
                )
            polled = await invoke_action(
                deps,
                TEST_CASES_PLUGIN_ID,
                "ai/job-get",
                {"projectVersionId": version_id, "jobId": job_id},
                project_id=project_id,
                action_label="用例生成任务查询",
            )
            job_view = _dict(polled.get("job"))
            if not job_view:
                # 创建应答里的任务查不到：要么已被别的生成顶掉（owner × 版本单行），要么已按
                # 页面契约收尾清理（全部成功）。不臆断，给出可读的下一步。
                return _error_result(
                    "job_not_found",
                    "任务 " + job_id + " 不存在或已被清理（全部成功的任务收尾后会清掉记录）："
                    "可用 wharttest__test_case_list 核对已落库用例，或重新发起生成。",
                )
            if _terminal_progress(job_view) is None:
                progress = _dict(job_view.get("progress"))
                return {
                    "ok": True,
                    "projectId": project_id,
                    "running": True,
                    "projectVersionId": version_id,
                    "jobId": job_id,
                    "status": str(job_view.get("status") or "running"),
                    "appliedCount": int(job_view.get("appliedCount") or 0),
                    "progress": progress,
                    "message": "仍在生成中：请稍后用同一参数再次轮询 wharttest__test_case_job_get。",
                }
            settled = await _settle_generation_group(
                deps,
                project_id=project_id,
                group_version=version_id,
                job_id=job_id,
                summary=job_view,
            )
            if settled.get("error"):
                return _error_result(str(settled["error"]), str(settled.get("message") or ""))
            out = dict(settled)
            out.update({"ok": True, "projectId": project_id})
            return out
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("test_case_job_get 执行失败：%s", type(exc).__name__)
            return _error_result("test_case_job_get_failed", "生成任务查询失败，请稍后重试。")

    async def _update(payload: TestCaseUpdateInput) -> dict[str, Any]:
        try:
            _tenant_id, project_id, _project_name = resolve_project_or_error(deps, payload_project_id(payload))
            case_id = clean_text(payload.caseId, max_len=80)
            case_code = clean_text(payload.caseCode, max_len=40)
            if not case_id and not case_code:
                raise DomainActionError("invalid_input", "请提供 caseId 或 caseCode 之一。")
            changes: dict[str, Any] = {"caseId": case_id or None, "caseCode": case_code or None}
            if payload.title is not None:
                changes["title"] = _bounded_text("标题", payload.title, 200)
            if payload.module is not None:
                changes["module"] = _bounded_text("模块名", payload.module, 100)
            if payload.priority is not None:
                changes["priority"] = clean_text(payload.priority, max_len=8)
            if payload.preconditions is not None:
                changes["preconditions"] = _bounded_text("前置条件", payload.preconditions, 5000)
            if payload.remark is not None:
                changes["remark"] = _bounded_text("备注", payload.remark, 5000)
            if payload.steps is not None:
                # 整体替换的步骤：只清洗每步文本，空步骤与条数上限在这里拦截，内容校验在插件侧执行。
                if len(payload.steps) > 50:
                    raise DomainActionError(
                        "invalid_input",
                        f"steps 最多 50 步（当前 {len(payload.steps)} 步），请拆分或精简。",
                    )
                steps = [
                    {
                        "action": _bounded_text("步骤内容", step.action, 2000),
                        "expected": _bounded_text("步骤内容", step.expected, 2000),
                    }
                    for step in payload.steps
                ]
                if not steps:
                    raise DomainActionError(
                        "invalid_input",
                        "steps 不能是空列表：用例至少要有一个步骤；不改步骤就不要传 steps。",
                    )
                changes["steps"] = steps
            requirement_id = clean_text(payload.requirementId, max_len=128)
            requirement_code = clean_text(payload.requirementCode, max_len=64)
            if requirement_id or requirement_code:
                # 任务外插件没有需求表：先经需求插件解析并校验存在性（防幻觉 ID 直通插件），
                # 再把解析出的快照随请求传给插件——新关联才不会在插件侧存成只有 id 的空引用。
                detail = await invoke_action(
                    deps,
                    REQUIREMENTS_PLUGIN_ID,
                    "requirements/get",
                    {"id": requirement_id or None, "code": None if requirement_id else requirement_code},
                    project_id=project_id,
                    action_label="需求校验",
                )
                requirement = _dict(detail.get("requirement"))
                resolved_id = clean_text(requirement.get("id"), max_len=128)
                if not resolved_id or (requirement_id and resolved_id != requirement_id):
                    raise DomainActionError(
                        "requirement_not_found",
                        f"需求不存在或不可见：{requirement_id or requirement_code}；"
                        "可用 wharttest__requirement_view 确认后重试。",
                    )
                ref: dict[str, Any] = {"id": resolved_id}
                for key in ("code", "title"):
                    value = clean_text(str(requirement.get(key) or ""), max_len=300)
                    if value:
                        ref[key] = value
                changes["requirementId"] = resolved_id
                changes["requirementRef"] = ref
            if len(changes) == 2:
                raise DomainActionError(
                    "nothing_to_update",
                    "没有给出任何要更新的字段：请至少提供 title / steps / priority 等一个字段。",
                )
            updated = await invoke_action(
                deps,
                TEST_CASES_PLUGIN_ID,
                "cases/tool-update",
                changes,
                project_id=project_id,
                action_label="用例修改",
            )
            item = _dict(updated.get("item"))
            existing = _dict(updated.get("case"))
            duplicate = bool(updated.get("duplicate"))
            result: dict[str, Any] = {
                "ok": True,
                "projectId": project_id,
                "updated": bool(updated.get("updated")) and not duplicate,
                "duplicate": duplicate,
            }
            if duplicate and existing:
                # 与生成任务同一判重口径：改成与另一条用例同标题 / 同步骤时不写入。
                result["case"] = existing
                result["message"] = (
                    "这次修改没有写入：改后的内容与已有用例 "
                    f"{existing.get('code')}《{existing.get('title')}》重复（同标题或同步骤）；"
                    "请调整修改内容，不要原样重试。"
                )
            elif item:
                result["item"] = item
                result["message"] = f"已更新用例 {item.get('code')}《{item.get('title')}》。"
            else:
                result["message"] = "修改已提交。"
            return result
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("test_case_update 执行失败：%s", type(exc).__name__)
            return _error_result("test_case_update_failed", "用例修改失败，请稍后重试。")

    return [
        define_tool(
            domain="test_case",
            action="generate",
            description=(
                "从需求生成功能用例并直接落库到测试用例插件（写操作，需用户审批）。当用户要求"
                "「按这些需求生成功能用例」时调用：传 requirementIds（wharttest__requirement_view "
                "结果里的 id），工具复用 test-cases 插件的服务端生成执行器（aiJobs driver=server）"
                "创建并驱动任务，等待逐批生成与落库完成后返回落库用例清单（名称 / 模块 / 优先级）"
                "与警告；部分批次失败时返回已落库数量与失败说明，失败批次可在插件页面重试。"
                "远程 MCP 通道改为立即返回任务句柄（accepted + jobs），用 wharttest__test_case_job_get "
                "轮询到终态。"
            ),
            input_model=TestCaseGenerateInput,
            handler=_generate,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="test_case",
            action="job_get",
            description=(
                "查看一个用例生成任务的进度或结果（读操作，无需审批）：projectVersionId + jobId 定位，"
                "运行中返回进度计数；到 done / partial / cancelled 终态返回落库用例清单与警告，"
                "全部成功的任务收尾后记录会被清理（此时改用 wharttest__test_case_list 核对结果）。"
                "与 wharttest__test_case_generate 在远程通道返回的异步句柄配套使用。"
            ),
            input_model=TestCaseJobGetInput,
            handler=_job_get,
            approval="never",
            mode="读",
        ),
        define_tool(
            domain="test_case",
            action="list",
            description=(
                "查看当前项目的测试用例（读操作，无需审批）：按关键词 / 模块 / 优先级 / 评审状态"
                " / 关联需求分页搜索，返回编号 / 标题 / 模块 / 优先级 / 评审状态与步骤数。修改"
                "用例前先用本工具或 wharttest__test_case_get 找到目标用例。"
            ),
            input_model=TestCaseListInput,
            handler=_list,
            approval="never",
            mode="读",
        ),
        define_tool(
            domain="test_case",
            action="get",
            description=(
                "查看一条测试用例的完整详情（读操作，无需审批）：caseId 或 caseCode 二选一，"
                "返回标题 / 模块 / 优先级 / 前置条件 / 全部步骤 / 备注与关联需求。"
            ),
            input_model=TestCaseGetInput,
            handler=_get,
            approval="never",
            mode="读",
        ),
        define_tool(
            domain="test_case",
            action="update",
            description=(
                "修改一条既有测试用例（写操作，需用户审批）：caseId 或 caseCode 定位，只改给出的"
                "字段（title / module / priority / preconditions / remark / steps / requirementId），"
                "steps 是整套替换、requirementId 是合并关联；改成与另一条用例同标题或同步骤时"
                "拒绝写入并返回重复用例。用户在对话里指出「某条用例有问题，把它改成…」时用本工具。"
            ),
            input_model=TestCaseUpdateInput,
            handler=_update,
            approval="always",
            mode="写",
        ),
    ]

