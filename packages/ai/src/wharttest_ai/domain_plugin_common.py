"""领域插件 AI 工具的公共底座（UI 自动化 / 需求管理域共用）。

职责边界（CONTRACTS-v1 C9）：

- **模型只产文本**：所有一次性模型补全都经服务端注入的 ``OneShotGenerator``
  （``wharttest_contracts.agentscope`` 协议，一次性会话、禁用工具、不落对话记录），
  本模块绝不 import agentscope、不另写模型循环。
- **插件动作走服务端派发**：``invoke_plugin_action`` 由服务端注入（内部直调 T1 RPC worker，
  经 ``check_project_plugin_access_async`` 与动作权限点校验），不走 HTTP 自调用。
- **解析校验与落库是确定性代码**：提示词组装与结果解析都在插件 worker 里（``ai/prepare-*`` /
  ``ai/parse-*`` / 落库动作），本层只按真实动作编排并透传可读错误，绝不静默。
- **项目上下文**：``resolve_project_context`` 由服务端注入——显式 projectId 必须对当前用户可见
  （404 语义不泄露存在性），缺省用当前会话所属项目（平台层会话报明确提示）。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field
from wharttest_contracts import OneShotGenerator, OneShotInput, ServiceError, sanitize_interop_text

logger = logging.getLogger("wharttest.ai.domain_tools")

# 一次性模型输出的防御性兜底预算：仅当服务端没有注入预算解析依赖、或解析失败时使用。
# 正常路径的上限按当前所配大模型的配置派生（plugin_ai_service.resolve_bridge_ai_limits 的
# max_output_chars，经 DomainDeps.resolve_output_char_budget 注入），不再是写死的业务上限。
DEFAULT_ONE_SHOT_OUTPUT_CHARS = 200_000

# 服务端注入的三类依赖（全部在调用时解析，注册期只闭包绑定）：
ProjectContextResolver = Callable[[str | None], "tuple[str, str, str]"]
PluginActionInvoker = Callable[..., Awaitable[Any]]
OneShotFactory = Callable[[str, str], Awaitable[OneShotGenerator]]
# 服务端 AI 任务钩子：与页面同一条 on_plugin_action 契约（任务认领 / 轮询兜底再驱动）。
# async (plugin_id, action, payload, result, tenant_id, user_id, project_id) -> None；同步桩直接可用。
NotifyPluginAction = Callable[..., Any]
# 版本变更集只读取数（GET /versions/{id}/changeset 的服务层同款，不经 HTTP 自调用）：
# async (tenant_id, project_id, version_id, base_version_id | None) -> dict；同步桩直接可用。
FetchProjectChangeset = Callable[..., Any]
# 版本差异说明只读（GET|POST /versions/{id}/changeset/doc 的 GET 侧，不调模型不落盘）：
# async (tenant_id, project_id, version_id, base_version_id, lang) -> dict。
FetchProjectChangeDoc = Callable[..., Any]
# 版本差异说明生成（POST 侧同一条服务层方法：按周段缓存补缺、模型缺省时才调）：
# async (tenant_id, project_id, version_id, base_version_id, lang, regenerate) -> dict。
# 服务端注入方负责权限核验与一次性出口装配；失败按服务层统一错误码上抛，工具层原样透传。
GenerateProjectChangeDoc = Callable[..., Any]
# 按单条提交取文件改动（GET /repos/{id}/commits/{sha}/changes 的服务层同款）；
# 服务端注入方负责按游标取全，工具层拿到完整的文件改动清单：
# async (tenant_id, project_id, repo_id, sha) -> dict。
FetchCommitChanges = Callable[..., Any]
# 项目版本清单（含归档、最新在前；全量对照基线与版本名解析用）：
# async (tenant_id, project_id) -> list[dict]。
ListProjectVersions = Callable[..., Any]
# 一次性模型输出的字符预算（按当前所配模型的 contextWindow / maxOutput 派生，见
# resolve_bridge_ai_limits.max_output_chars）：(tenant_id, project_id) -> int；
# async / 同步实现都可用（与其它注入依赖同一口径）；缺省 None 或解析失败按
# DEFAULT_ONE_SHOT_OUTPUT_CHARS 防御兜底。
ResolveOutputCharBudget = Callable[[str, str], Any]
# 节点解析与权限核验（UI 节点交互探索浏览器用）：
# async (tenant_id, user_id, node_id | None) -> {"node": ...} | {"candidates": [...]}
ResolveExecutionNode = Callable[[str, str, str | None], Any]
# 运行时项目环境解析（返回 {"environment": ..., "outboundTargets": [...] }）：
# async (tenant_id, project_id, environment_id | None) -> dict
ResolveProjectEnvironment = Callable[[str, str, str | None], Any]
# 项目文件只读（UI 节点交互探索的上传步骤 / 可用文件清单）：返回元数据列表或元数据+字节；
# 实现必须按当前项目校验归属，找不到返回 None / 空列表。
ListProjectFiles = Callable[[str, str, int], Any]
ReadProjectFile = Callable[[str, str, str], Any]


class DomainActionError(Exception):
    """领域编排中的一次性失败（worker 返回 ok:False、模型不可用、结果形状不对等）。

    ``code`` / ``message`` 面向模型可读转述；堆栈只进日志，不进工具返回。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class DomainDeps:
    """领域工具模块的服务端注入依赖（调用时解析）。"""

    resolve_project_context: ProjectContextResolver
    invoke_plugin_action: PluginActionInvoker
    one_shot_factory: OneShotFactory
    # 可选：服务端 AI 任务（aiJobs）钩子，只有走 aiJobs 的工具需要；缺省 None 表示不可用。
    notify_plugin_action: NotifyPluginAction | None = None
    # 可选：当前用户解析器（aiJobs 任务发起人）；缺省 None 时工具按 u-admin 兜底。
    current_user_id: Callable[[], str] | None = None
    # 可选：服务端既有 changeset / 提交变更 / 差异说明 / 版本清单只读取数（需求域工具用）；
    # 缺省 None 表示不可用，对应工具回可读错误而不是抛穿。
    fetch_project_changeset: FetchProjectChangeset | None = None
    fetch_project_change_doc: FetchProjectChangeDoc | None = None
    # 可选：版本差异说明生成（POST 侧同一条服务层方法，wharttest__requirement_code_doc 用）；
    # 缺省 None 表示不可用，对应工具回可读错误而不是抛穿。
    generate_project_change_doc: GenerateProjectChangeDoc | None = None
    fetch_commit_changes: FetchCommitChanges | None = None
    list_project_versions: ListProjectVersions | None = None
    # 可选：一次性模型输出的字符预算（服务端按当前所配模型派生）；缺省 None 表示不可用，
    # 按 DEFAULT_ONE_SHOT_OUTPUT_CHARS 兜底（不再是写死的业务上限）。
    resolve_output_char_budget: ResolveOutputCharBudget | None = None
    # 可选：执行节点网关与节点/环境解析回调（供节点交互式 Playwright 浏览器工具使用）。
    node_gateway: Any | None = None
    resolve_execution_node: ResolveExecutionNode | None = None
    resolve_project_environment: ResolveProjectEnvironment | None = None
    # 可选：基座文件服务的项目文件只读回调（供节点探索的上传步骤取文件字节/清单）。
    list_project_files: ListProjectFiles | None = None
    read_project_file: ReadProjectFile | None = None

    async def notify(
        self,
        plugin_id: str,
        action: str,
        payload: dict[str, Any],
        result: Any,
        *,
        tenant_id: str,
        user_id: str,
        project_id: str,
    ) -> None:
        """镜像页面 /api/v1/plugins 路由的 on_plugin_action 钩子：任务认领与轮询兜底再驱动。"""
        notify = self.notify_plugin_action
        if notify is None:
            return
        raw = notify(
            plugin_id,
            action,
            payload,
            result,
            tenant_id=tenant_id,
            user_id=user_id,
            project_id=project_id,
        )
        if inspect.isawaitable(raw):
            await raw


def clean_text(value: Any, *, max_len: int) -> str:
    """不可信文本清洗：控制字符 / Bidi 归一 + 限长（超长截断带省略号）。"""
    raw = str(value or "")
    cleaned = sanitize_interop_text(raw, max_len=max(len(raw), max_len) + 1)
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[:max_len].rstrip() + "…"


def clean_lines(raw: Any, *, max_items: int, max_len: int = 2000) -> list[str]:
    """清洗字符串列表（验收条款 / 建议清单等），丢弃空项并限条数。"""
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw[:max_items]:
        text = clean_text(item, max_len=max_len)
        if text.strip():
            out.append(text)
    return out


def action_payload_ok(result: Any) -> dict[str, Any]:
    """校验插件动作返回：dict 且 ok 非 False 才算成功，否则转成 ``DomainActionError``。"""
    if not isinstance(result, dict):
        raise DomainActionError("plugin_bad_response", "插件动作返回了无法识别的数据格式。")
    if result.get("ok") is False:
        raise DomainActionError(
            str(result.get("code") or "plugin_action_failed"),
            str(result.get("message") or "插件动作执行失败。"),
        )
    return result


def describe_plugin_service_error(exc: ServiceError, action_label: str) -> str:
    """把派发层的 ServiceError 翻成模型可读的失败说明（绝不外泄堆栈）。"""
    code = str(exc.code or "")
    if code == "plugin_not_active":
        return f"插件未启用或未运行，无法执行「{action_label}」：请先在插件市场启用对应插件后再试。"
    if code == "runtime_not_ready":
        return f"平台运行时尚未就绪，无法执行「{action_label}」，请稍后重试。"
    if code == "unauthenticated":
        return "登录状态已失效，请重新登录后再试。"
    message = str(exc.message or "")
    if message:
        return message
    return f"插件动作 {action_label} 执行失败（{code or 'unknown'}）。"


async def invoke_action(
    deps: DomainDeps,
    plugin_id: str,
    action: str,
    payload: dict[str, Any],
    *,
    project_id: str,
    method: str = "POST",
    action_label: str = "",
) -> dict[str, Any]:
    """服务端派发一个插件动作并把两类失败统一转成 ``DomainActionError``。"""
    label = action_label or action
    try:
        raw = deps.invoke_plugin_action(
            plugin_id, action, payload, project_id=project_id, method=method
        )
        # 服务端注入的是 async 派发函数；同步返回值（测试桩）直接可用。
        result = await raw if inspect.isawaitable(raw) else raw
    except ServiceError as exc:
        raise DomainActionError(exc.code, describe_plugin_service_error(exc, label)) from None
    except Exception as exc:  # noqa: BLE001 - 派发层异常统一收敛为可读错误，堆栈只进日志
        logger.warning("插件动作 %s 调用失败：%s", action, type(exc).__name__)
        raise DomainActionError(
            "plugin_unreachable", f"插件动作 {label} 当前不可达，请稍后重试。"
        ) from None
    return action_payload_ok(result)


async def _output_char_budget(deps: DomainDeps, *, tenant_id: str, project_id: str) -> int:
    """一次性输出的截断预算：服务端按当前所配模型派生注入；依赖缺失 / 解析失败按兜底值。"""
    resolver = deps.resolve_output_char_budget
    if resolver is None:
        return DEFAULT_ONE_SHOT_OUTPUT_CHARS
    try:
        raw = resolver(tenant_id, project_id)
        if inspect.isawaitable(raw):
            raw = await raw
        return max(1, int(raw))
    except Exception as exc:  # noqa: BLE001 - 预算解析失败只退兜底值，不阻断模型输出
        logger.warning("解析一次性输出字符预算失败：%s", type(exc).__name__)
        return DEFAULT_ONE_SHOT_OUTPUT_CHARS


async def run_one_shot(
    deps: DomainDeps,
    *,
    tenant_id: str,
    project_id: str,
    system_prompt: str,
    prompt: str,
) -> tuple[str, str]:
    """跑一次一次性模型补全，返回 ``(text, model_name)``；失败统一抛 ``DomainActionError``。

    一次性会话、禁用工具、不落任何对话记录（与版本差异说明同口径，CONTRACTS-v1 C9）。
    """
    try:
        generator = await deps.one_shot_factory(tenant_id, project_id)
    except ServiceError as exc:
        raise DomainActionError(exc.code, str(exc.message or "一次性模型出口当前不可用。")) from None
    except Exception as exc:  # noqa: BLE001 - 出口工厂异常统一收敛，堆栈只进日志
        logger.warning("创建一次性模型出口失败：%s", type(exc).__name__)
        raise DomainActionError("one_shot_unavailable", "一次性模型出口当前不可用，请稍后重试。") from None
    try:
        generator.model_key()
    except ServiceError as exc:
        raise DomainActionError(exc.code, str(exc.message or "未配置可用的对话模型。")) from None
    try:
        output = await generator(OneShotInput(system_prompt=system_prompt, prompt=prompt))
    except ServiceError as exc:
        raise DomainActionError(exc.code, str(exc.message or "一次性模型调用失败。")) from None
    except Exception as exc:  # noqa: BLE001 - 模型执行异常统一收敛，堆栈只进日志
        logger.warning("一次性模型调用异常：%s", type(exc).__name__)
        raise DomainActionError("one_shot_failed", "一次性模型调用失败或没有返回内容，请稍后重试。") from None
    text = str(output.text or "").strip()
    if not text:
        raise DomainActionError("one_shot_empty", "模型没有返回任何内容，请稍后重试。")
    budget = await _output_char_budget(deps, tenant_id=tenant_id, project_id=project_id)
    return text[:budget], str(output.model_name or "")


def error_result(code: str, message: str) -> dict[str, Any]:
    """统一错误返回形状：ok=False + code + message（与既有内置工具同口径）。"""
    return {"ok": False, "code": code, "message": message}


# ---------------------------------------------------------------------------
# 显式 projectId（WHTEST-2425 多项目口径）：领域工具输入基类与提取助手。
#
# 外部 MCP 客户端一次会话要同时管多个项目：所有领域工具输入模型继承
# ``ProjectScopedToolInput``，handler 把 ``payload_project_id(payload)`` 交给服务端注入的
# ``resolve_project_context``——显式 projectId 必须对当前用户可见（404 语义不泄露存在性），
# 省略时维持既有解析链（会话钉住 > 服务端当前项目）。版本默认（``_default_version``）按
# 解析出的目标项目取「最新未归档版本」，跟随显式项目而非当前工作区。
# ---------------------------------------------------------------------------

PROJECT_ID_FIELD_DESCRIPTION = (
    "可选：目标项目 ID。省略时作用于当前工作区（对话所属项目或服务端当前项目）；"
    "操作其它项目时显式传入（wharttest__projects_list 可查），项目须当前账号可见，"
    "否则按不存在拒绝，不泄露存在性。"
)


class ProjectScopedToolInput(BaseModel):
    """带可选 ``projectId`` 的领域工具输入基类：省略 = 当前工作区，显式 = 目标项目。"""

    projectId: str | None = Field(
        default=None,
        max_length=80,
        description=PROJECT_ID_FIELD_DESCRIPTION,
    )


def payload_project_id(payload: Any) -> str | None:
    """从领域工具输入提取可选 ``projectId``（strip 后交服务端核验可见性；空值归一为 None）。"""
    pid = str(getattr(payload, "projectId", None) or "").strip()
    return pid or None


def resolve_project_or_error(
    deps: DomainDeps, requested_project_id: str | None
) -> tuple[str, str, str]:
    """领域工具的项目上下文解析包装：``ServiceError`` 转 ``DomainActionError``（保留 code/message）。

    各 handler 只捕获 ``DomainActionError`` 转结构化 ``ok:False``，其余异常被兜底成
    「请稍后重试」泛化文案——显式 ``projectId`` 传错（不可见 / 不存在 / 会话无项目）时必须
    原样透出可读错误，不能被兜底吞掉。404 语义的服务端文案本身已是静态不泄露存在性。
    """
    try:
        return deps.resolve_project_context(requested_project_id)
    except ServiceError as exc:
        raise DomainActionError(
            str(exc.code or "project_context_failed"),
            str(exc.message or "项目上下文解析失败。"),
        ) from None
