"""接口测试域内置工具（``wharttest__api_testing_*``，CONTRACTS-v1 C9）。

- ``wharttest__api_testing_generate``：把「生成接口用例 / 场景用例并落库」封装成平台内置工具
  （WHTEST-2297，与 ``wharttest__test_case_generate`` 同款口径）：**复用 api-testing 插件自己
  声明的服务端生成执行器（``aiJobs: driver: server``，``PluginAiJobRunner``）**，不重复造编排：
  工具按页面同一条契约创建任务（``ai/job-create {driver: "server"}``），经服务端注入的
  ``notify_plugin_action`` 钩子让 runner 认领并驱动每个批次（prepare → 模型回合经插件 aiTools
  直接落库 + 保存后自测闭环 → ``ai/job-batch`` 收口），随后轮询 ``ai/job-get``（``summary: true``
  紧凑视图）直至落定（``applied`` 标记）。任务锁 / 心跳 / 重试 / 落库全部在 runner 里，工具不与
  页面或 runner 抢驱动（页面动作不带 driverId，工具同样不带）。
  - ``apis`` 模式：接口快照由 worker 自己按 id 加载（``_ai_apis_for_version``），工具只传 id；
  - ``cases`` 模式：用例快照按页面同一条口径从 test-cases 插件取（``cases/tool-get``，任务外
    只读动作）——worker 不跨插件读库，页面在手里的快照对话侧拿不到，必须由工具补齐。
  - ``ai/job-get`` 按「owner × 版本」单行取任务、不支持 jobId 过滤：轮询携带创建返回的 job id
    做替换检测，同版本被新的生成任务顶掉时报 ``generation_superseded``，不把别人的进度当自己的。
- ``wharttest__api_testing_job_get``（读，approval=never）：生成任务的进度 / 结果查询。远程
  MCP 通道（外部 agent 经 /api/v1/mcp）的单次调用读取超时不可控（常见 30s），``generate``
  在该通道创建任务后立即返回句柄（``accepted`` + ``jobs``），由调用方用本工具轮询到终态——
  终态收尾与阻塞路径同一套（全成功按页面契约丢弃任务行）。

接口测试插件的 ``aiTools``（``wharttest__plugin_com_wharttest_api_testing__*``）已由
``plugin_ai_tools`` 按 manifest 动态注册进对话（list_apis / run_cases / save_* 等 13 个），
本模块只补「发起生成任务」这一个编排入口——转交对话的页面（WHTEST-2297）指令点名它。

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
    clean_text,
    invoke_action,
    payload_project_id,
    resolve_project_or_error,
)
from .tools import ToolDefinition, define_tool, in_platform_mcp_call_channel

logger = logging.getLogger("wharttest.ai.api_testing_tools")

API_TESTING_PLUGIN_ID = "com.wharttest.api-testing"
TEST_CASES_PLUGIN_ID = "com.wharttest.test-cases"

API_TESTING_GENERATE_TOOL_NAME = "wharttest__api_testing_generate"
API_TESTING_IMPORT_APIS_TOOL_NAME = "wharttest__api_testing_import_apis"
API_TESTING_JOB_GET_TOOL_NAME = "wharttest__api_testing_job_get"
API_TESTING_WRITE_TOOL_NAMES: frozenset[str] = frozenset(
    {API_TESTING_GENERATE_TOOL_NAME, API_TESTING_IMPORT_APIS_TOOL_NAME}
)
API_TESTING_READ_TOOL_NAMES: frozenset[str] = frozenset({API_TESTING_JOB_GET_TOOL_NAME})
API_TESTING_TOOL_NAMES: frozenset[str] = API_TESTING_WRITE_TOOL_NAMES | API_TESTING_READ_TOOL_NAMES

# 插件 worker 内部按 1 个接口 / 1 条用例自动切批并按模型并发度执行，无需过小上限；
# 这里设为 100 / 50 / 300 以覆盖大中型项目全量生成与导入，避免频繁多轮拆批。
MAX_APIS = 100
MAX_CASES = 50
MAX_IMPORT_APIS = 300
# 轮询参数：真实状态轮询（任务视图），总预算内每 poll_interval 秒查一次。
DEFAULT_POLL_INTERVAL_SECONDS = 3.0
DEFAULT_POLL_BUDGET_SECONDS = 600.0
# 用例快照的字段上限与 worker ``_ai_case_input`` 同口径（工具侧预裁，worker 再校验兜底）。
_CASE_STEPS_MAX = 30
_CASE_STEP_TEXT_MAX = 500
_CASE_PRECONDITIONS_MAX = 5000

API_TESTING_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": API_TESTING_GENERATE_TOOL_NAME,
        "label": "接口测试 · 生成用例",
        "mode": "写",
        "approval": "always",
        "category": "接口测试",
        "risk": "中风险",
        "scope": "api_testing",
        "projectMcpGovernable": True,
        "description": (
            "生成接口测试用例并直接落库到接口测试插件：apis 模式按所选接口生成接口用例，"
            "cases 模式按所选测试用例逐条生成场景用例（先查看已有场景，已有则原场景更新、没有则新增）；"
            "复用 api-testing 插件的服务端生成执行器（aiJobs driver=server），runner 驱动逐批模型回合"
            "——先调查已有条目、保存后按项目环境实际执行自测并按失败修正。写操作，默认需用户审批。"
        ),
    },
    {
        "name": API_TESTING_JOB_GET_TOOL_NAME,
        "label": "接口测试 · 查看生成任务",
        "mode": "读",
        "approval": "never",
        "category": "接口测试",
        "risk": "低风险",
        "scope": "api_testing",
        "projectMcpGovernable": True,
        "description": (
            "查看一个接口用例生成任务的进度或结果（与 wharttest__api_testing_generate 的异步句柄"
            "配套）：按 projectVersionId 查询（owner × 版本单行），运行中返回进度计数；到终态返回"
            "计数 / 被拒清单 / 模型说明，全部成功的任务收尾后记录会被清理，届时到接口测试插件页面"
            "核对结果。"
        ),
    },
    {
        "name": API_TESTING_IMPORT_APIS_TOOL_NAME,
        "label": "接口测试 · 导入接口定义",
        "mode": "写",
        "approval": "always",
        "category": "接口测试",
        "risk": "中风险",
        "scope": "api_testing",
        "projectMcpGovernable": True,
        "description": (
            "批量保存 / 导入接口定义到当前项目的接口测试插件（如从浏览器 Playwright 抓包 "
            "capturedApis 或 OpenAPI 整理的接口清单），按 (method, path) 自动去重并返回已入库接口 ID，"
            "供后续 wharttest__api_testing_generate、save_test_item 与 save_scenario 绑定使用。"
            "写操作，默认需用户审批。"
        ),
    },
)


def _error_result(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class ApiTestingGenerateCaseRef(BaseModel):
    """One test-case reference for cases mode: the tool resolves the snapshot itself."""

    caseId: str = Field(..., min_length=1, description="测试用例 ID（来自 wharttest__test_case_list 的结果）。")


class ApiTestingGenerateInput(ProjectScopedToolInput):
    """Input schema for wharttest__api_testing_generate."""

    mode: Literal["apis", "cases"] = Field(
        ...,
        description=(
            "生成模式：apis = 按所选接口生成接口用例；cases = 按所选测试用例逐条生成场景用例"
            "（需要 caseIds，且接口测试插件里需已启用测试用例提供方）。"
        ),
    )
    apiIds: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_APIS,
        description="接口 ID 列表（新建生成时必填，1-100 个；两种模式都要传——cases 模式里它们是场景用例的操作目标；仅传 retryJobId 重试失败批次时可省略）。",
    )
    retryJobId: str | None = Field(
        default=None,
        max_length=64,
        description="可选：重试已有 partial/失败生成任务的失败批次时传入其 jobId（配合 projectVersionId；无需重传 apiIds / caseIds）。",
    )
    caseIds: list[ApiTestingGenerateCaseRef] | None = Field(
        default=None,
        max_length=MAX_CASES,
        description="cases 模式必填：测试用例 ID 列表（1-50 条，每条对应一个场景用例：已有场景的会在原场景上更新，没有的新增）；apis 模式不要传。",
    )
    projectVersionId: str | None = Field(
        default=None,
        description="可选：接口与用例归属的项目版本 ID。省略时使用目标项目的最新未归档版本。",
    )
    language: Literal["zh", "en"] = Field(default="zh", description="生成用例的文案语言。")
    environmentId: str | None = Field(
        default=None,
        description="可选：保存后自测（run_cases）使用的执行环境 ID（wharttest__project_environments 结果里的 id）。"
        "省略时按插件回退口径执行（项目默认环境），环境不可达时模型如实标未验证。",
    )


class ApiTestingJobGetInput(ProjectScopedToolInput):
    """Input schema for wharttest__api_testing_job_get."""

    projectVersionId: str | None = Field(
        default=None,
        description="生成任务所属的项目版本 ID（创建应答里的 projectVersionId；省略时用项目的最新未归档版本）。",
    )
    jobId: str | None = Field(
        default=None,
        max_length=64,
        description=(
            "可选：期望的任务 ID。ai/job-get 按「owner × 版本」单行取任务，读到别的任务 id 时"
            "按 generation_superseded 报告替换，不把别人的任务当这条返回。"
        ),
    )


class ApiTestingImportParamInput(BaseModel):
    """One query / path / header parameter on an imported API definition."""

    name: str = Field(..., min_length=1, max_length=120, description="参数名。")
    location: Literal["query", "path", "header"] = Field(
        default="query",
        alias="in",
        description="参数位置：query / path / header（默认 query）。",
    )
    required: bool = Field(default=False, description="是否必填。")
    example: str = Field(default="", max_length=200, description="示例值（严禁填明文密码或 Token）。")
    description: str = Field(default="", max_length=240, description="参数说明。")

    model_config = {"populate_by_name": True}


class ApiTestingImportItemInput(BaseModel):
    """One API definition to import into the api-testing plugin."""

    name: str = Field(..., min_length=1, max_length=200, description="接口中文/可读名称，如「查询项目列表」。")
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"] = Field(
        ..., description="HTTP 请求方法。"
    )
    path: str = Field(..., min_length=1, max_length=1000, description="接口路径（以 / 开头，如 '/api/v1/projects'）。")
    module: str = Field(default="", max_length=160, description="可选：所属业务模块/目录路径，如「项目管理」。")
    summary: str = Field(default="", max_length=300, description="可选：一句话功能说明。")
    description: str = Field(default="", max_length=1000, description="可选：详细说明或业务规则。")
    contentType: str = Field(
        default="",
        max_length=80,
        description="可选：请求体 Content-Type（如 'application/json'）。",
    )
    bodyExample: str | None = Field(
        default=None,
        max_length=16000,
        description="可选：已脱敏的请求体 JSON 示例字符串。",
    )
    params: list[ApiTestingImportParamInput] = Field(
        default_factory=list,
        max_length=40,
        description="可选：查询/路径/请求头参数列表。",
    )


class ApiTestingImportApisInput(ProjectScopedToolInput):
    """Input schema for wharttest__api_testing_import_apis."""

    items: list[ApiTestingImportItemInput] = Field(
        ...,
        min_length=1,
        max_length=MAX_IMPORT_APIS,
        description="待入库的接口定义列表（1-300 条），可由浏览器抓包 capturedApis / scan_apis 整理得到。",
    )
    projectVersionId: str | None = Field(
        default=None,
        description="可选：目标项目版本 ID；省略时自动落库到当前项目最新未归档版本。",
    )
    sourceName: str = Field(
        default="browser-capture",
        max_length=120,
        description="来源标识（默认 browser-capture）。",
    )
    updateExisting: bool = Field(
        default=False,
        description="遇到同版本相同 (method, path) 接口时是否覆盖更新定义（默认 false 跳过保留原定义）。",
    )


def _dedupe_ids(raw_ids: list[str] | None, *, max_len: int) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw_id in raw_ids or []:
        text = clean_text(raw_id, max_len=128)
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out[:max_len]


async def _build_case_snapshots(
    deps: DomainDeps,
    *,
    project_id: str,
    case_ids: list[str],
) -> list[dict[str, Any]]:
    """按页面同一条口径构建用例快照：cases/tool-get 逐条取详情（任务外只读动作）。

    不再按指令版本硬校验（跨版本勾选由 ``_generate`` 的按版本分组承载）；快照自带
    ``versionId``，空版本由调用方回退到指令版本。
    """
    snapshots: list[dict[str, Any]] = []
    missing: list[str] = []
    for case_id in case_ids:
        detail = await invoke_action(
            deps,
            TEST_CASES_PLUGIN_ID,
            "cases/tool-get",
            {"caseId": case_id, "caseCode": None},
            project_id=project_id,
            action_label="用例详情查询",
        )
        case = _dict(detail.get("case"))
        if not case.get("id"):
            missing.append(case_id)
            continue
        case_version = clean_text(case.get("versionId"), max_len=80)
        title = clean_text(case.get("title"), max_len=200)
        if not title:
            missing.append(case_id)
            continue
        raw_steps = case.get("steps") if isinstance(case.get("steps"), list) else []
        steps = [
            {
                "action": clean_text(step.get("action"), max_len=_CASE_STEP_TEXT_MAX),
                "expected": clean_text(step.get("expected"), max_len=_CASE_STEP_TEXT_MAX),
            }
            for step in (_dict(step) for step in raw_steps[:_CASE_STEPS_MAX])
            if clean_text(step.get("action"), max_len=_CASE_STEP_TEXT_MAX)
            or clean_text(step.get("expected"), max_len=_CASE_STEP_TEXT_MAX)
        ]
        snapshots.append(
            {
                "id": clean_text(case.get("id"), max_len=128),
                "code": clean_text(case.get("code"), max_len=64),
                "title": title,
                "module": clean_text(case.get("module"), max_len=100),
                "priority": clean_text(case.get("priority"), max_len=8),
                "status": clean_text(case.get("status"), max_len=20),
                "preconditions": clean_text(case.get("preconditions"), max_len=_CASE_PRECONDITIONS_MAX),
                "steps": steps,
                "versionId": case_version,
            }
        )
    if missing:
        raise DomainActionError(
            "case_not_found",
            "以下测试用例 ID 不存在、没有标题或不可见：" + "、".join(missing[:10]) + "。"
            "请用 wharttest__test_case_list 确认后重试。",
        )
    return snapshots


async def _resolve_api_versions(
    deps: DomainDeps,
    *,
    project_id: str,
    api_ids: list[str],
) -> dict[str, str]:
    """在全量接口清单上解析每个接口所属的项目版本（跨版本勾选的分组依据）。

    尽力而为：清单读取失败时返回空映射，全部接口回落到指令携带的版本（与旧行为一致）；
    清单里找不到的接口同样回落（任务创建时由插件按版本校验存在性）。
    """
    try:
        listed = await invoke_action(
            deps,
            API_TESTING_PLUGIN_ID,
            "apis/list",
            {"allVersions": True, "all": True},
            project_id=project_id,
            action_label="接口版本解析查询",
        )
    except DomainActionError as exc:
        logger.warning("解析接口版本失败（全部按指令版本处理）：%s", exc.code)
        return {}
    items = listed.get("items") if isinstance(listed.get("items"), list) else []
    by_id: dict[str, str] = {}
    for item in items:
        row = _dict(item)
        row_id = clean_text(row.get("id"), max_len=128)
        row_version = clean_text(row.get("versionId"), max_len=80)
        if row_id and row_version:
            by_id[row_id] = row_version
    return {api_id: by_id[api_id] for api_id in api_ids if api_id in by_id}


def _terminal_progress(job: dict[str, Any]) -> dict[str, Any] | None:
    """落定视图：status 到终态且结果已落库或明确落库失败；未落定返回 None。

    api-testing 与 test-cases 同一收尾语义：runner 在批次收口后落库（cancelled 也会把已保存
    批次落完），``applied`` / ``applyError`` 之外的状态继续等，交给轮询预算兜底。
    """
    status = str(job.get("status") or "")
    if status == "running":
        return None
    applied = bool(job.get("applied"))
    apply_error = str(job.get("applyError") or "").strip()
    if applied or apply_error:
        return job
    return None


def _async_api_job_handle_result(
    project_id: str, mode: str, created_groups: list[tuple[str, str]]
) -> dict[str, Any]:
    """远程 MCP 通道的任务句柄应答：创建成功即返回，不阻塞等待（调用方用 job_get 轮询）。"""
    jobs = [{"projectVersionId": version, "jobId": job_id} for version, job_id in created_groups]
    result: dict[str, Any] = {
        "ok": True,
        "projectId": project_id,
        "mode": mode,
        "accepted": True,
        "jobs": jobs,
    }
    if len(jobs) == 1:
        result["projectVersionId"] = jobs[0]["projectVersionId"]
        result["jobId"] = jobs[0]["jobId"]
    result["message"] = (
        "接口用例生成任务已创建并在后台执行（远程通道不阻塞等待）："
        "用 wharttest__api_testing_job_get 传 projectVersionId（含 jobId 便于核对）轮询，"
        "建议每 15–30 秒一次；running 时继续等，到 done / partial / cancelled 即终态并返回计数、"
        "被拒清单与模型说明。全部成功的任务收尾后记录会被清理，此后到接口测试插件页面核对结果。"
    )
    return result


async def _settle_api_generation_group(
    deps: DomainDeps,
    *,
    project_id: str,
    group_version: str,
    job_id: str,
    mode: str,
    summary: dict[str, Any],
) -> dict[str, Any]:
    """单个版本组的收尾：读全量结果、按需丢弃任务行。"""
    apply_error = str(summary.get("applyError") or "").strip()
    if apply_error:
        return {
            "projectVersionId": group_version,
            "jobId": job_id,
            "error": "apply_failed",
            "message": "生成完成但收尾失败：" + apply_error + "（任务 " + job_id + "，可在接口测试插件页面重试收尾）。",
        }
    full = await invoke_action(
        deps,
        API_TESTING_PLUGIN_ID,
        "ai/job-get",
        {"summary": False, "projectVersionId": group_version},
        project_id=project_id,
        action_label="接口用例生成结果读取",
    )
    full_job = _dict(full.get("job"))
    if not full_job or clean_text(full_job.get("id"), max_len=64) != job_id:
        # 终态轮询与最终读取之间，页面监视（接口测试 AI 弹窗开着时会收养这个任务并按
        # 页面成功收尾契约丢弃全成功的任务行）可能抢先清了行：按刚轮询到的终态摘要视图
        # 收口，不把已成功的生成误报成 job_lost。摘要视图与全量同构（只少 rejected 与
        # 收尾说明），进度计数都在。
        full_job = _dict(summary)
    progress = _dict(full_job.get("progress"))

    def _count(key: str) -> int:
        value = progress.get(key)
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

    rejected_raw = full_job.get("rejected") if isinstance(full_job.get("rejected"), list) else []
    rejected = [
        {
            "name": clean_text(row.get("name"), max_len=200),
            "reason": clean_text(row.get("reason"), max_len=64),
        }
        for row in (_dict(row) for row in rejected_raw[:10])
    ]
    final_status = str(full_job.get("status") or "")
    group_result: dict[str, Any] = {
        "projectVersionId": group_version,
        "jobId": job_id,
        "mode": mode,
        "status": final_status,
        "scenarioCount": _count("scenarioCount"),
        "testItemCount": _count("testItemCount"),
        "reusedCount": _count("reusedCount"),
        "rejectedCount": _count("rejectedCount"),
        "failedBatches": _count("failedBatches"),
        "truncated": bool(full_job.get("truncated")),
        "rejected": rejected,
        "summary": clean_text(full_job.get("summary"), max_len=2000),
    }
    if final_status == "partial":
        group_result["message"] = (
            f"部分批次失败：已落库 {group_result['scenarioCount']} 个场景用例 / "
            f"{group_result['testItemCount']} 个接口用例（任务 {job_id}），"
            f"可再次调用 {API_TESTING_GENERATE_TOOL_NAME}(mode=\"{mode}\", "
            f"retryJobId=\"{job_id}\", projectVersionId=\"{group_version}\") 重试失败批次，"
            "或在接口测试插件页面重试。"
        )
    elif final_status == "cancelled":
        group_result["message"] = (
            f"任务已取消：取消前已保存 {group_result['scenarioCount']} 个场景用例 / "
            f"{group_result['testItemCount']} 个接口用例（任务 {job_id}）。"
        )
    else:
        group_result["message"] = (
            f"已生成并保存 {group_result['scenarioCount']} 个场景用例 / "
            f"{group_result['testItemCount']} 个接口用例（任务 {job_id}）。"
        )
    # 与页面消费口径一致（契约 §8.3-4）：全成功且已收尾的任务由调用方丢弃；
    # partial / truncated / cancelled 保留供页面继续观察或重试。
    if (
        final_status == "done"
        and bool(full_job.get("applied"))
        and not bool(full_job.get("truncated"))
        and group_result["failedBatches"] == 0
    ):
        try:
            await invoke_action(
                deps,
                API_TESTING_PLUGIN_ID,
                "ai/job-discard",
                {"jobId": job_id, "projectVersionId": group_version},
                project_id=project_id,
                action_label="生成任务记录清理",
            )
            group_result["discarded"] = True
        except DomainActionError as exc:
            # 记录清理是尽力而为：落库已成功，残留任务行不影响结果。
            logger.warning("丢弃已完成生成任务 %s 失败：%s", job_id, exc.code)
            group_result["discarded"] = False
    return group_result


def build_api_testing_tools(
    *,
    deps: DomainDeps,
    default_project_version: Any = None,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    poll_budget_seconds: float = DEFAULT_POLL_BUDGET_SECONDS,
) -> list[ToolDefinition]:
    """Build the api-testing domain tool bound to server-injected dependencies."""

    async def _default_version(tenant_id: str, project_id: str) -> str:
        if default_project_version is None:
            return ""
        raw = default_project_version(tenant_id, project_id)
        if hasattr(raw, "__await__"):
            raw = await raw
        return str(raw or "").strip()

    async def _generate(payload: ApiTestingGenerateInput) -> dict[str, Any]:
        retry_job_id = clean_text(payload.retryJobId, max_len=64)
        if not retry_job_id:
            api_ids = _dedupe_ids(payload.apiIds or [], max_len=MAX_APIS)
            if not api_ids:
                return _error_result("invalid_input", "apiIds 不能为空（重试失败批次请传 retryJobId）。")
        else:
            api_ids = []
        case_ids: list[str] = []
        if not retry_job_id:
            if payload.mode == "cases":
                case_ids = _dedupe_ids(
                    [ref.caseId for ref in (payload.caseIds or [])], max_len=MAX_CASES
                )
                if not case_ids:
                    return _error_result(
                        "invalid_input",
                        f"cases 模式必须给出 caseIds（1-{MAX_CASES} 条测试用例，每条生成一个场景用例）。",
                    )
            elif payload.caseIds:
                return _error_result("invalid_input", "apis 模式不接收 caseIds：要按测试用例生成请改 mode 为 cases。")
        try:
            tenant_id, project_id, _project_name = resolve_project_or_error(deps, payload_project_id(payload))
            user_id = clean_text(deps.current_user_id(), max_len=80) if deps.current_user_id is not None else ""
            version_id = clean_text(payload.projectVersionId, max_len=80) or await _default_version(
                tenant_id, project_id
            )
            if not version_id:
                raise DomainActionError(
                    "version_required",
                    "没有可用的项目版本：请传 projectVersionId，或先在页面选定当前版本。",
                )
            create_environment_id = clean_text(payload.environmentId, max_len=128)
            groups: dict[str, dict[str, Any]] = {}
            if not retry_job_id:
                # 全部版本模式下允许跨版本勾选（版本范围挑选口径）：落库版本跟随数据自身所属的
                # 项目版本。任务管线天然单版本（ai/job-get 按 owner × 版本单行取任务），所以按
                # 版本分组、每组一个任务；组序按首次出现。清单里找不到 / 无版本的接口回落指令版本。
                case_snapshots = (
                    await _build_case_snapshots(deps, project_id=project_id, case_ids=case_ids)
                    if payload.mode == "cases"
                    else []
                )
                api_versions = await _resolve_api_versions(deps, project_id=project_id, api_ids=api_ids)
                for api_id in api_ids:
                    group_version = api_versions.get(api_id) or version_id
                    groups.setdefault(group_version, {"apiIds": [], "cases": []})["apiIds"].append(api_id)
                if payload.mode == "cases":
                    for snapshot in case_snapshots:
                        snapshot_version = str(snapshot.get("versionId") or "").strip() or version_id
                        group = groups.get(snapshot_version)
                        if group is None or not group["apiIds"]:
                            label = str(snapshot.get("code") or "") or str(snapshot.get("id") or "")
                            api_side = "、".join(sorted(groups)) or version_id
                            raise DomainActionError(
                                "invalid_input",
                                "测试用例 " + label + "（版本 " + (snapshot_version or "未分配") + "）没有同版本的已选接口"
                                "（已选接口属于版本 " + api_side + "）：cases 模式下场景的操作目标必须与用例同版本，"
                                "请改选同版本的接口。",
                            )
                        group["cases"].append(snapshot)
                    unpaired = [
                        (group_version, group["apiIds"])
                        for group_version, group in groups.items()
                        if group["apiIds"] and not group["cases"]
                    ]
                    if unpaired:
                        labels = "、".join(f"版本 {version} 的 {len(ids)} 个接口" for version, ids in unpaired)
                        raise DomainActionError(
                            "invalid_input",
                            "以下接口没有同版本的已选测试用例，cases 模式不生成场景：" + labels + "。"
                            "请改选同版本的用例，或改用 apis 模式直接按接口生成。",
                        )

            # 先把每个版本组的任务都建出来（超时 / 失败时其余组已交服务端继续跑，不丢条目），
            # 再逐组轮询到终态。
            # 支持直接传入 retryJobId 恢复并重试已有任务的失败批次；否则按版本组新建任务。
            created_groups: list[tuple[str, str]] = []
            if retry_job_id:
                resumed = await invoke_action(
                    deps,
                    API_TESTING_PLUGIN_ID,
                    "ai/job-resume",
                    {
                        "driver": "server",
                        "jobId": retry_job_id,
                        "projectVersionId": version_id,
                        "retryFailed": True,
                    },
                    project_id=project_id,
                    action_label="接口用例生成失败批次重试",
                )
                resumed_job = _dict(resumed.get("job"))
                resumed_id = clean_text(resumed_job.get("id"), max_len=64) or retry_job_id
                await deps.notify(
                    API_TESTING_PLUGIN_ID,
                    "ai/job-resume",
                    {"driver": "server", "jobId": resumed_id, "projectVersionId": version_id},
                    resumed,
                    tenant_id=tenant_id,
                    user_id=user_id or "u-admin",
                    project_id=project_id,
                )
                created_groups.append((version_id, resumed_id))
            else:
                for group_version, group in groups.items():
                    create_payload: dict[str, Any] = {
                        "driver": "server",
                        "mode": payload.mode,
                        "apiIds": group["apiIds"],
                        "projectVersionId": group_version,
                        "language": payload.language,
                    }
                    if create_environment_id:
                        create_payload["environmentId"] = create_environment_id
                    if payload.mode == "cases":
                        create_payload["cases"] = group["cases"]
                    created = await invoke_action(
                        deps,
                        API_TESTING_PLUGIN_ID,
                        "ai/job-create",
                        create_payload,
                        project_id=project_id,
                        action_label="接口用例生成任务创建",
                    )
                    job = _dict(created.get("job"))
                    job_id = clean_text(job.get("id"), max_len=64)
                    if not job_id:
                        raise DomainActionError("job_create_invalid", "生成任务创建结果缺少任务 ID。")
                    # 与页面同一条钩子：runner 认领并驱动批次池（页面 / runner 的任务锁不受影响）。
                    await deps.notify(
                        API_TESTING_PLUGIN_ID,
                        "ai/job-create",
                        {"driver": "server", "projectVersionId": group_version, "mode": payload.mode},
                        created,
                        tenant_id=tenant_id,
                        user_id=user_id or "u-admin",
                        project_id=project_id,
                    )
                    created_groups.append((group_version, job_id))

            if in_platform_mcp_call_channel():
                # 远程 MCP 通道：外部客户端的单次读取超时不可控（常见 30s），阻塞轮询必被掐断。
                # 任务已交服务端 runner 驱动，立即返回句柄，由调用方用 job_get 工具轮询到终态。
                return _async_api_job_handle_result(project_id, payload.mode, created_groups)

            deadline = asyncio.get_running_loop().time() + poll_budget_seconds * len(created_groups)
            settled: dict[str, dict[str, Any]] = {}
            pending = created_groups
            while pending:
                await asyncio.sleep(max(0.05, poll_interval_seconds))
                outstanding: list[tuple[str, str]] = []
                for group_version, job_id in pending:
                    # ai/job-get 按「owner × 版本」单行取任务（不支持 jobId 过滤）：比对返回的 id，
                    # 同版本被新的生成任务顶掉时如实报告，不把别人的进度与结果当自己的。
                    polled = await invoke_action(
                        deps,
                        API_TESTING_PLUGIN_ID,
                        "ai/job-get",
                        {"summary": True, "projectVersionId": group_version},
                        project_id=project_id,
                        action_label="接口用例生成进度查询",
                    )
                    job_view = _dict(polled.get("job"))
                    if not job_view:
                        raise DomainActionError(
                            "job_lost",
                            "生成任务视图丢失（任务 " + job_id + "，版本 " + group_version + "），"
                            "请稍后在接口测试插件页面查看任务状态。",
                        )
                    if clean_text(job_view.get("id"), max_len=64) != job_id:
                        raise DomainActionError(
                            "generation_superseded",
                            "任务 " + job_id + "（版本 " + group_version + "）已被同版本的新生成任务替换"
                            "（同一用户同一版本只保留一条任务行）：请在接口测试插件页面查看最新任务。",
                        )
                    # 轮询兜底：runner 进程若消亡，下一次轮询会按页面契约重新驱动（幂等）。
                    await deps.notify(
                        API_TESTING_PLUGIN_ID,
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
                        "接口用例生成仍在进行中，等待超时："
                        + running
                        + " 已交回服务端执行器继续跑，可稍后在接口测试插件页面查看结果。",
                    )

            group_results = [
                await _settle_api_generation_group(
                    deps,
                    project_id=project_id,
                    group_version=group_version,
                    job_id=job_id,
                    mode=payload.mode,
                    summary=settled[job_id],
                )
                for group_version, job_id in created_groups
            ]
            if len(group_results) == 1:
                # 单版本组保持既有返回形状（页面与模型的既有消费不变）：版本回报该组实际
                # 落库版本（数据自身版本，可能不同于指令携带的回退版本）；落库失败仍是错误结果。
                only = group_results[0]
                if only.get("error"):
                    return _error_result(str(only["error"]), str(only.get("message") or ""))
                only = dict(only)
                only.update({"ok": True, "projectId": project_id})
                return only
            failed_groups = [entry for entry in group_results if entry.get("error")]
            job_ids = "、".join(entry.get("jobId") or "" for entry in group_results)

            def _sum(key: str) -> int:
                return sum(int(entry.get(key) or 0) for entry in group_results)

            merged: dict[str, Any] = {
                "ok": True,
                "projectId": project_id,
                "jobId": group_results[0].get("jobId") or "",
                "mode": payload.mode,
                "status": "done" if all(str(entry.get("status") or "") == "done" for entry in group_results) and not failed_groups else "partial",
                "scenarioCount": _sum("scenarioCount"),
                "testItemCount": _sum("testItemCount"),
                "reusedCount": _sum("reusedCount"),
                "rejectedCount": _sum("rejectedCount"),
                "failedBatches": _sum("failedBatches"),
                "truncated": any(bool(entry.get("truncated")) for entry in group_results),
                "projectVersions": [version for version, _job in created_groups],
                "groups": group_results,
            }
            if failed_groups:
                merged["message"] = (
                    f"已按 {len(group_results)} 个版本分组生成并落库 {_sum('scenarioCount')} 个场景用例 / "
                    f"{_sum('testItemCount')} 个接口用例；{len(failed_groups)} 个版本收尾失败（任务 {job_ids}），"
                    "可在接口测试插件页面重试收尾。"
                )
            else:
                merged["message"] = (
                    f"已按 {len(group_results)} 个版本分组生成并保存 {_sum('scenarioCount')} 个场景用例 / "
                    f"{_sum('testItemCount')} 个接口用例（任务 {job_ids}）。"
                )
            return merged
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - 工具异常不打断对话主循环；细节只进日志
            logger.warning("api_testing_generate 执行失败：%s", type(exc).__name__)
            return _error_result("api_testing_generate_failed", "接口用例生成失败，请稍后重试。")

    async def _job_get(payload: ApiTestingJobGetInput) -> dict[str, Any]:
        """查询生成任务：运行中回进度；终态走与阻塞路径同一套收尾（按需丢弃 done 行）。"""
        try:
            tenant_id, project_id, _project_name = resolve_project_or_error(deps, payload_project_id(payload))
            version_id = clean_text(payload.projectVersionId, max_len=80) or await _default_version(
                tenant_id, project_id
            )
            if not version_id:
                raise DomainActionError(
                    "version_required",
                    "请传 projectVersionId（生成任务按「owner × 版本」单行保留，创建应答里已带）。",
                )
            expected_job_id = clean_text(payload.jobId, max_len=64)
            polled = await invoke_action(
                deps,
                API_TESTING_PLUGIN_ID,
                "ai/job-get",
                {"summary": False, "projectVersionId": version_id},
                project_id=project_id,
                action_label="接口用例生成任务查询",
            )
            job_view = _dict(polled.get("job"))
            if not job_view:
                return _error_result(
                    "job_not_found",
                    "版本 " + version_id + " 没有进行中或保留的生成任务"
                    "（全部成功的任务收尾后会清掉记录）：可到接口测试插件页面核对已落库结果，"
                    "或重新发起生成。",
                )
            row_job_id = clean_text(job_view.get("id"), max_len=64)
            if expected_job_id and row_job_id != expected_job_id:
                return _error_result(
                    "generation_superseded",
                    "任务 " + expected_job_id + "（版本 " + version_id + "）已被同版本的新生成任务"
                    "（" + row_job_id + "）替换（同一用户同一版本只保留一条任务行）：以最新任务为准，"
                    "或重新发起生成。",
                )
            if _terminal_progress(job_view) is None:
                progress = _dict(job_view.get("progress"))
                return {
                    "ok": True,
                    "projectId": project_id,
                    "running": True,
                    "projectVersionId": version_id,
                    "jobId": row_job_id,
                    "status": str(job_view.get("status") or "running"),
                    "progress": progress,
                    "message": "仍在生成中：请稍后用同一参数再次轮询 wharttest__api_testing_job_get。",
                }
            settled = await _settle_api_generation_group(
                deps,
                project_id=project_id,
                group_version=version_id,
                job_id=row_job_id,
                mode=str(job_view.get("mode") or "") or "apis",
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
            logger.warning("api_testing_job_get 执行失败：%s", type(exc).__name__)
            return _error_result("api_testing_job_get_failed", "生成任务查询失败，请稍后重试。")

    async def _import_apis(payload: ApiTestingImportApisInput) -> dict[str, Any]:
        try:
            tenant_id, project_id, _project_name = resolve_project_or_error(deps, payload_project_id(payload))
            version_id = clean_text(payload.projectVersionId, max_len=128) or await _default_version(
                tenant_id, project_id
            )
            if not version_id:
                return _error_result(
                    "missing_version",
                    "当前项目还没有可用版本：请先创建一个项目版本或显式传入 projectVersionId。",
                )

            import_items: list[dict[str, Any]] = []
            for entry in payload.items[:MAX_IMPORT_APIS]:
                clean_path = clean_text(entry.path, max_len=1000)
                if not clean_path.startswith("/"):
                    clean_path = "/" + clean_path
                params_list = [
                    {
                        "name": clean_text(p.name, max_len=120),
                        "in": p.location,
                        "required": bool(p.required),
                        "example": clean_text(p.example, max_len=200),
                        "description": clean_text(p.description, max_len=240),
                    }
                    for p in entry.params
                    if clean_text(p.name, max_len=120)
                ]
                item_dict: dict[str, Any] = {
                    "selected": True,
                    "name": clean_text(entry.name, max_len=200),
                    "method": entry.method.upper(),
                    "path": clean_path,
                    "module": clean_text(entry.module, max_len=160),
                    "summary": clean_text(entry.summary, max_len=300),
                    "description": clean_text(entry.description, max_len=1000),
                    "params": params_list,
                    "source": "manual",
                }
                if entry.contentType:
                    item_dict["contentType"] = clean_text(entry.contentType, max_len=80)
                if entry.bodyExample is not None:
                    item_dict["bodyExample"] = entry.bodyExample[:16000]
                import_items.append(item_dict)

            applied = await invoke_action(
                deps,
                API_TESTING_PLUGIN_ID,
                "apis/apply-import",
                {
                    "projectVersionId": version_id,
                    "sourceName": clean_text(payload.sourceName, max_len=120) or "browser-capture",
                    "updateExisting": bool(payload.updateExisting),
                    "items": import_items,
                },
                project_id=project_id,
                action_label="批量导入接口定义",
            )
            created_rows = [
                {
                    "id": clean_text(row.get("id"), max_len=64),
                    "code": clean_text(row.get("code"), max_len=64),
                    "name": clean_text(row.get("name"), max_len=200),
                    "method": clean_text(row.get("method"), max_len=16),
                    "path": clean_text(row.get("path"), max_len=400),
                    "module": clean_text(row.get("module"), max_len=160),
                }
                for row in (applied.get("items") or [])
                if isinstance(row, dict)
            ]
            created_n = int(applied.get("created") or 0)
            updated_n = int(applied.get("updated") or 0)
            skipped_n = int(applied.get("skipped") or 0)
            return {
                "ok": True,
                "projectId": project_id,
                "projectVersionId": version_id,
                "created": created_n,
                "updated": updated_n,
                "skipped": skipped_n,
                "items": created_rows,
                "message": (
                    f"接口定义导入完成：新增 {created_n} 个、更新 {updated_n} 个、跳过重复 {skipped_n} 个。"
                    "若存在跳过项，可调用 list_apis 获取同版本全部接口 ID。"
                ),
            }
        except DomainActionError as exc:
            return _error_result(exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001
            logger.warning("api_testing_import_apis 执行失败：%s", type(exc).__name__)
            return _error_result("api_testing_import_failed", "批量导入接口定义失败，请稍后重试。")

    return [
        define_tool(
            domain="api_testing",
            action="generate",
            description=(
                "生成接口测试用例并直接落库到接口测试插件（写操作，需用户审批）。apis 模式按所选"
                "接口（apiIds，1-20 个）生成接口用例；cases 模式按所选测试用例（caseIds，1-10 条，"
                "来自 wharttest__test_case_list）逐条生成场景用例，apiIds 同时必传作为场景的操作目标。"
                "工具复用 api-testing 插件的服务端生成执行器（aiJobs driver=server）创建并驱动任务："
                "模型先调查已有条目、生成保存后按指定环境（environmentId）实际执行自测并按失败修正，"
                "等待全部批次完成后返回计数、被拒清单与模型说明；部分批次失败时返回已落库数量，"
                "失败批次可在接口测试插件页面重试。远程 MCP 通道改为立即返回任务句柄"
                "（accepted + jobs），用 wharttest__api_testing_job_get 轮询到终态。"
            ),
            input_model=ApiTestingGenerateInput,
            handler=_generate,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="api_testing",
            action="job_get",
            description=(
                "查看一个接口用例生成任务的进度或结果（读操作，无需审批）：按 projectVersionId 查询"
                "（owner × 版本单行，可传 expected 的 jobId 做替换检测），运行中返回进度计数；"
                "到 done / partial / cancelled 终态返回计数 / 被拒清单 / 模型说明，全部成功的任务"
                "收尾后记录会被清理。与 wharttest__api_testing_generate 在远程通道返回的异步句柄配套。"
            ),
            input_model=ApiTestingJobGetInput,
            handler=_job_get,
            approval="never",
            mode="读",
        ),
        define_tool(
            domain="api_testing",
            action="import_apis",
            description=(
                "批量保存 / 导入接口定义到接口测试插件（写操作，需用户审批）。适合将节点 Playwright "
                "浏览器探索抓包（wharttest__ui_browser_step action='network' 返回的 capturedApis）"
                "或梳理后的接口清单直接落库为接口定义；按 (method, path) 自动去重并返回新入库的接口 ID，"
                "可直接交给 wharttest__api_testing_generate、save_test_item 与 save_scenario 使用。"
            ),
            input_model=ApiTestingImportApisInput,
            handler=_import_apis,
            approval="always",
            mode="写",
        ),
    ]
