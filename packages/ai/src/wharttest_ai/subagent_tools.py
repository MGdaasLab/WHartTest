"""受控动态子智能体工具（``wharttest__subagent_run``）。

让主会话及单智能体对话能够在不切换静态团队模式（不丢失记忆/唤醒与直控工具）的前提下，
按需拉起隔离上下文的 AgentScope 子智能体执行调研、分析、评审或并发子任务：

- **零递归**：子智能体工具箱永不挂载自身，并由 ``ContextVar`` 递归深度守卫 fail-closed 拦阻嵌套调用；
- **零审批绕过 / 零死锁**：子智能体默认只读（``access="readonly"``），且在非交互上下文中运行，
  任何触发 ``ASK`` / ``DENY`` 的写或高危操作一律 fail-closed 拒绝并退回主会话向用户确认；
- **并发与预算受控**：声明 ``is_concurrency_safe=True`` 支持同轮并发派发，
  通过信号量、单轮调用上限、单次超时与输出截断限制资源消耗；
- **全量留痕**：子智能体的每次模型请求均经 ``on_model_call`` 以 ``source="subagent"`` 写入 LLM 日志并累计 token。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from agentscope.agent import Agent, InjectionConfig, ModelConfig, ReActConfig
from agentscope.event import (
    ModelCallEndEvent,
    ModelCallStartEvent,
    ReplyEndEvent,
    RequireUserConfirmEvent,
    TextBlockDeltaEvent,
    TextBlockStartEvent,
    ThinkingBlockDeltaEvent,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolResultEndEvent,
    ToolResultStartEvent,
    ToolResultTextDeltaEvent,
)
from agentscope.message import ToolResultState, UserMsg
from agentscope.model import ChatModelBase
from agentscope.permission import PermissionContext, PermissionMode
from agentscope.state import AgentState
from agentscope.tool import Toolkit
from agentscope.types import ReplyFinishedReason
from pydantic import BaseModel, Field

from .browser_context_pruning import BrowserSnapshotPruningMiddleware
from .node_backend import format_node_system_context
from .project_tool_scope import ChatToolScopes, format_chat_scope_system_hint
from .tool_progress import report_tool_progress
from .toolkit_bridge import (
    ToolMeta,
    build_agent_toolkit,
    non_interactive_tool_context,
)
from .tools import McpToolBus, ToolDefinition, define_tool

logger = logging.getLogger(__name__)

SUBAGENT_TOOL_NAME = "wharttest__subagent_run"
DEFAULT_SUBAGENT_MAX_CONCURRENCY = 8
# 缺省不设单轮总调用次数硬限（0 表示不限，并发仍由 DEFAULT_SUBAGENT_MAX_CONCURRENCY=8 信号量约束）：
# 运维可按需通过 WHARTTEST_SUBAGENT_MAX_CALLS_PER_TURN (>0) 显式启用单轮总次数上限。
DEFAULT_SUBAGENT_MAX_CALLS_PER_TURN = 0
SUBAGENT_MAX_CALLS_ENV = "WHARTTEST_SUBAGENT_MAX_CALLS_PER_TURN"
# 缺省不设总时长硬限（0.0，与主会话 DEFAULT_TURN_TIMEOUT_SECONDS=0.0 口径一致）：
# 由 maxSteps（上限 50）、单次模型/工具超时与用户停止按钮共同兜底；
# 运维可按需通过 WHARTTEST_SUBAGENT_TIMEOUT_SECONDS (>0) 显式启用上限。
DEFAULT_SUBAGENT_TIMEOUT_SECONDS = 0.0
SUBAGENT_TIMEOUT_ENV = "WHARTTEST_SUBAGENT_TIMEOUT_SECONDS"
DEFAULT_SUBAGENT_MAX_OUTPUT_CHARS = 12_000


def subagent_max_calls_per_turn() -> int:
    """子智能体单轮总调用次数上限：缺省 0 表示不限，环境变量 >0 时生效。"""
    raw = str(os.environ.get(SUBAGENT_MAX_CALLS_ENV) or "").strip()
    if not raw:
        return DEFAULT_SUBAGENT_MAX_CALLS_PER_TURN
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_SUBAGENT_MAX_CALLS_PER_TURN
    return parsed if parsed > 0 else 0


def subagent_timeout_seconds() -> float:
    """子智能体单次运行总预算（秒）：缺省 0 表示不限时，环境变量 >0 时生效。"""
    raw = str(os.environ.get(SUBAGENT_TIMEOUT_ENV) or "").strip()
    if not raw:
        return DEFAULT_SUBAGENT_TIMEOUT_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return DEFAULT_SUBAGENT_TIMEOUT_SECONDS
    return parsed if parsed > 0 else 0.0

_SUBAGENT_DEPTH: ContextVar[int] = ContextVar("_wharttest_subagent_depth", default=0)
_SAFE_AGENT_NAME_RE = re.compile(r"[^a-zA-Z0-9_\u4e00-\u9fff-]+")

SUBAGENT_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": SUBAGENT_TOOL_NAME,
        "mode": "读",
        "approval": "never",
        "category": "子智能体",
        "risk": "低风险",
        "scope": "subagent",
        "projectMcpGovernable": False,
        "description": (
            "在隔离上下文中按需派发受控子智能体独立执行调研、分析或评审任务"
            "（支持同轮并发派发，默认只读且不可绕过人工审批或递归嵌套）。"
        ),
    },
)

_ACCESS_LABELS: dict[str, str] = {
    "readonly": "只读工具",
    "none": "纯推理",
    "standard": "受控自动放行工具",
}


class SubagentRunInput(BaseModel):
    """Input schema for dispatching one isolated, non-interactive AgentScope subagent."""

    role: str = Field(
        ...,
        min_length=1,
        max_length=48,
        description="子智能体角色名称（2-12 字），如 '代码调研员'、'需求分析专家'、'质量评审员'。",
    )
    task: str = Field(
        ...,
        min_length=1,
        max_length=8000,
        description=(
            "交给子智能体独立完成的完整任务说明。"
            "子智能体看不到主会话历史，请自包含目标、已知背景、约束条件与期望输出格式。"
        ),
    )
    access: Literal["readonly", "none", "standard"] = Field(
        default="readonly",
        description=(
            "子智能体工具权限档位："
            "'readonly'（默认，推荐）仅挂载当前会话已授权的只读工具/MCP/Skills/记忆读取与只读节点命令，适合调研、排查与核查；"
            "'none' 不挂载工具，纯推理/方案设计/评审，速度最快；"
            "'standard' 允许调用当前审批策略下已明确自动放行（ALLOW）的工具，凡需人工审批或被禁止的写/高危操作一律拒绝并退回主会话确认。"
        ),
    )
    maxSteps: int = Field(
        default=15,
        ge=1,
        le=50,
        description="子智能体最大推理/工具调用步数（1-50，默认 15；复杂多页面探索可设至 30-50）。",
    )


@dataclass
class SubagentTurnBudget:
    """Concurrency and invocation budget shared across one parent session turn."""

    max_concurrency: int = DEFAULT_SUBAGENT_MAX_CONCURRENCY
    max_calls: int = field(default_factory=subagent_max_calls_per_turn)
    timeout_seconds: float = field(default_factory=subagent_timeout_seconds)
    max_output_chars: int = DEFAULT_SUBAGENT_MAX_OUTPUT_CHARS
    _call_count: int = 0
    _semaphore: asyncio.Semaphore | None = field(default=None, repr=False)

    def try_reserve_call(self) -> int | None:
        if self.max_calls > 0 and self._call_count >= self.max_calls:
            return None
        self._call_count += 1
        return self._call_count

    def reset_turn(self) -> None:
        self._call_count = 0

    def get_semaphore(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(max(1, self.max_concurrency))
        return self._semaphore


def _safe_nonneg_int(val: Any) -> int:
    try:
        return max(0, int(val or 0))
    except (TypeError, ValueError):
        return 0


def _sanitize_agent_name(role: str, seq: int) -> str:
    cleaned = _SAFE_AGENT_NAME_RE.sub("_", role.strip()).strip("_")
    if not cleaned:
        return f"subagent_{seq}"
    return f"subagent_{seq}_{cleaned[:24]}"


def _build_subagent_system_prompt(role: str, access: str) -> str:
    access_rule = {
        "none": "你当前未挂载外部工具，请完全基于任务中提供的信息开展严谨推理与结构化分析，严禁编造未观察到的事实或接口数据。",
        "readonly": (
            "你当前处于只读调研模式，只能使用已挂载的只读工具收集事实与证据；"
            "若发现需要修改数据、写入文件或执行高危命令，请不要尝试执行，直接在结论末尾列出建议主会话向用户确认的操作项。"
        ),
        "standard": (
            "你当前运行在非交互受控模式，只能执行已获自动放行的工具；"
            "凡被策略拒绝或提示需人工审批的写/高危操作，请立即停止重试，并在结论中清晰列出待主会话向用户发起确认的操作与参数。"
        ),
    }.get(access, "")
    return (
        f"你是主会话按需派发的专职子智能体，担任「{role}」。\n"
        "工作准则：\n"
        "1. 紧扣委派任务，高效独立完成调研、分析或评审，只基于真实观察到的工具结果与已知上下文作答；\n"
        f"2. {access_rule}\n"
        "3. 输出直接、精炼、结构化（结论先行 + 关键证据/路径/数据 + 风险或待确认项），便于主智能体整合汇报。"
    )


def _truncate_output(text: str, max_chars: int) -> tuple[str, bool]:
    stripped = text.strip()
    if len(stripped) <= max_chars:
        return stripped, False
    return f"{stripped[:max_chars].rstrip()}\n\n…（子智能体输出过长，已截断至前 {max_chars} 字）", True


def build_subagent_tools(
    *,
    native_session_id: str,
    chat_model: ChatModelBase,
    model_cfg: dict[str, Any] | None = None,
    tool_bus: McpToolBus | None = None,
    ai_gateway: Any | None = None,
    allowed_tools: list[str] | None = None,
    project_policy: dict[str, Any] | None = None,
    project_tool_scopes: ChatToolScopes | None = None,
    mcp_http_client_factory: Callable[[dict[str, str] | None, float | None], Any] | None = None,
    current_user_resolver: Callable[[], str] | None = None,
    node_gateway: Any | None = None,
    execution_target: dict[str, Any] | None = None,
    tenant_id: str = "t-1",
    project_id: str = "",
    chat_session_id: str = "",
    actor: str = "",
    request_url: str = "",
    thinking_level: str = "",
    stream_enabled: bool = True,
    disable_skills: bool = False,
    readonly_memory_tools: list[ToolDefinition] | None = None,
    on_model_call: Callable[[dict[str, Any]], None] | None = None,
    on_usage: Callable[[dict[str, int]], None] | None = None,
    budget: SubagentTurnBudget | None = None,
    environments_provider: Callable[[str, str], Any] | None = None,
    environment_view_resolver: Callable[[], bool] | None = None,
    subagent_runs_service: Any | None = None,
) -> list[ToolDefinition]:
    """Build the controlled ``wharttest__subagent_run`` tool bound to the current session scope."""
    turn_budget = budget if budget is not None else SubagentTurnBudget()
    safe_readonly_mem = [t for t in (readonly_memory_tools or ()) if t.mode == "读"]
    cfg_dict = dict(model_cfg) if isinstance(model_cfg, dict) else {}

    def _emit_subagent_model_call(
        *,
        role: str,
        reply_id: str,
        call_state: dict[str, Any] | None,
        status: str,
        finish_reason: str = "",
        error_message: str = "",
        in_tok: int = 0,
        out_tok: int = 0,
        cache_read_tok: int = 0,
        cache_write_tok: int = 0,
    ) -> None:
        if on_model_call is None:
            return
        try:
            now_mono = time.monotonic()
            started = (call_state or {}).get("started_at") or now_mono
            duration_ms = max(1, int(round((now_mono - started) * 1000)))
            ft = (call_state or {}).get("first_token_at")
            ttft_ms = max(0, int(round((ft - started) * 1000))) if isinstance(ft, float) else None
            output_tps = round(out_tok / (duration_ms / 1000.0), 1) if out_tok > 0 and duration_ms > 0 else 0.0
            evt_model = str((call_state or {}).get("model_name") or "").strip()
            cfg_model_id = str(cfg_dict.get("modelId") or "").strip()
            cfg_display = str(cfg_dict.get("name") or cfg_model_id or "").strip()
            if evt_model and cfg_model_id and evt_model.lower() != cfg_model_id.lower():
                model_name = evt_model
                model_id = evt_model
            else:
                model_name = cfg_display or evt_model or "unknown"
                model_id = cfg_model_id or evt_model or model_name
            uncached_in = max(0, in_tok - cache_read_tok)
            on_model_call(
                {
                    "tenantId": tenant_id or "t-1",
                    "ts": datetime.now(UTC).isoformat(),
                    "modelName": model_name,
                    "modelId": model_id,
                    "provider": str(cfg_dict.get("provider") or "").strip(),
                    "reasoningLevel": thinking_level,
                    "endpoint": request_url or str(cfg_dict.get("baseUrl") or ""),
                    "stream": stream_enabled,
                    "source": "subagent",
                    "actor": actor,
                    "projectId": project_id,
                    "sessionId": chat_session_id,
                    "replyId": str(reply_id or "").strip(),
                    "agentName": role,
                    "status": status,
                    "finishReason": str(finish_reason or "").strip(),
                    "errorMessage": str(error_message or "").strip(),
                    "inputTokens": in_tok,
                    "uncachedInputTokens": uncached_in,
                    "outputTokens": out_tok,
                    "cacheReadTokens": cache_read_tok,
                    "cacheWriteTokens": cache_write_tok,
                    "totalTokens": in_tok + out_tok,
                    "ttftMs": ttft_ms,
                    "durationMs": duration_ms,
                    "outputTps": output_tps,
                }
            )
        except Exception as exc:  # noqa: BLE001 - 留痕失败绝不中断子智能体执行
            logger.debug("记录子智能体模型请求失败（已忽略）：%s", type(exc).__name__)

    async def _run_subagent(payload: SubagentRunInput) -> str:
        current_depth = _SUBAGENT_DEPTH.get()
        if current_depth >= 1:
            return "子智能体拒绝执行：禁止递归嵌套调用子智能体，请直接完成当前子任务并汇报主会话。"

        seq = turn_budget.try_reserve_call()
        if seq is None:
            return (
                f"子智能体派发已达本轮上限（最多 {turn_budget.max_calls} 次），"
                "请基于已收集的结果直接汇总，或在下一轮再发起新的子任务。"
            )

        role = payload.role.strip()
        access = payload.access
        started_at = time.monotonic()
        run_id = f"sub-{uuid.uuid4().hex[:12]}"
        access_label = _ACCESS_LABELS.get(access, access)
        tid = tenant_id or "t-1"
        recorder = (
            subagent_runs_service
            if (subagent_runs_service is not None and chat_session_id)
            else None
        )
        if recorder is not None:
            try:
                await recorder.start_run_async(
                    tid,
                    chat_session_id,
                    run_id=run_id,
                    role=role,
                    access=access,
                    task=payload.task,
                    max_steps=payload.maxSteps,
                )
            except Exception:  # noqa: BLE001 - 过程记录失败不影响子智能体执行
                logger.debug("记录子智能体启动失败（已忽略）", exc_info=True)
        await report_tool_progress(f"子智能体「{role}」已启动（{access_label}）")

        run_status = "done"
        final_body_for_record = ""
        error_for_record = ""
        total_in = 0
        total_out = 0
        try:
            async with turn_budget.get_semaphore():
                depth_token = _SUBAGENT_DEPTH.set(current_depth + 1)
                try:
                    with non_interactive_tool_context():
                        sub_system_prompt = _build_subagent_system_prompt(role, access)
                        if access == "none":
                            sub_toolkit = Toolkit()
                            sub_perm = PermissionContext(mode=PermissionMode.DEFAULT)
                        else:
                            sub_tool_meta: dict[str, ToolMeta] = {}
                            is_ro = access == "readonly"
                            built = build_agent_toolkit(
                                tool_bus=tool_bus,
                                ai_gateway=ai_gateway,
                                allowed_tools=allowed_tools,
                                project_policy=project_policy,
                                project_tool_scopes=project_tool_scopes,
                                mcp_http_client_factory=mcp_http_client_factory,
                                shared_tool_meta=sub_tool_meta,
                                current_user_resolver=current_user_resolver,
                                node_gateway=node_gateway,
                                execution_target=execution_target,
                                tenant_id=tenant_id,
                                read_only_execution=is_ro,
                                read_only_only=is_ro,
                                non_interactive=True,
                                disable_skills=disable_skills,
                                extra_tools=safe_readonly_mem or None,
                                environments_provider=environments_provider,
                                environment_view_resolver=environment_view_resolver,
                            )
                            sub_toolkit = built.toolkit
                            sub_perm = built.permission_context
                            scope_hint = format_chat_scope_system_hint(project_tool_scopes)
                            if scope_hint:
                                sub_system_prompt = f"{sub_system_prompt}{scope_hint}"
                            if built.node_info:
                                sub_system_prompt = (
                                    f"{sub_system_prompt}{format_node_system_context(built.node_info)}"
                                )

                        sub_state = AgentState(
                            session_id=f"{native_session_id}:subagent:{seq}",
                            context=[],
                            permission_context=sub_perm,
                        )
                        sub_agent = Agent(
                            name=_sanitize_agent_name(role, seq),
                            system_prompt=sub_system_prompt,
                            model=chat_model,
                            toolkit=sub_toolkit,
                            middlewares=(
                                [BrowserSnapshotPruningMiddleware()]
                                if access != "none"
                                else None
                            ),
                            state=sub_state,
                            model_config=ModelConfig(max_retries=0),
                            react_config=ReActConfig(max_iters=payload.maxSteps, stop_on_reject=False),
                            injection_config=InjectionConfig(inject_runtime_state=False),
                        )

                        text_parts: list[str] = []
                        saw_text_block = False
                        active_text_block_id = ""
                        tool_call_names: dict[str, str] = {}
                        tool_call_arg_chunks: dict[str, list[str]] = {}
                        tool_result_names: dict[str, str] = {}
                        tool_result_chunks: dict[str, list[str]] = {}
                        tools_invoked: list[str] = []
                        denied_tools: list[str] = []
                        active_calls: dict[str, dict[str, Any]] = {}
                        total_cache_read = 0
                        total_cache_write = 0
                        error_note = ""
                        exceeded_iters = False

                        reply_stream = sub_agent.reply_stream(
                            UserMsg(name="main_agent", content=payload.task),
                            yield_final_msg=False,
                        )

                        async def _consume() -> None:
                            nonlocal saw_text_block, active_text_block_id
                            nonlocal total_in, total_out, total_cache_read, total_cache_write
                            nonlocal error_note, exceeded_iters, run_status

                            async for evt in reply_stream:
                                if isinstance(evt, ModelCallStartEvent):
                                    if evt.reply_id:
                                        active_calls[evt.reply_id] = {
                                            "started_at": time.monotonic(),
                                            "first_token_at": None,
                                            "model_name": str(getattr(evt, "model_name", "") or ""),
                                        }
                                elif isinstance(evt, TextBlockStartEvent):
                                    if saw_text_block and active_text_block_id != evt.block_id and "".join(text_parts).strip():
                                        text_parts.append("\n\n")
                                        if recorder is not None:
                                            recorder.append_stream_delta(
                                                tid, chat_session_id, run_id, kind="text", delta="\n\n"
                                            )
                                    saw_text_block = True
                                    active_text_block_id = evt.block_id
                                elif isinstance(evt, TextBlockDeltaEvent):
                                    if evt.delta:
                                        st = active_calls.get(evt.reply_id or "")
                                        if st is not None and st["first_token_at"] is None:
                                            st["first_token_at"] = time.monotonic()
                                        text_parts.append(evt.delta)
                                        if recorder is not None:
                                            recorder.append_stream_delta(
                                                tid, chat_session_id, run_id, kind="text", delta=evt.delta
                                            )
                                elif isinstance(evt, ThinkingBlockDeltaEvent):
                                    if evt.delta:
                                        st = active_calls.get(evt.reply_id or "")
                                        if st is not None and st["first_token_at"] is None:
                                            st["first_token_at"] = time.monotonic()
                                        if recorder is not None:
                                            recorder.append_stream_delta(
                                                tid, chat_session_id, run_id, kind="thinking", delta=evt.delta
                                            )
                                elif isinstance(evt, ToolCallStartEvent):
                                    st = active_calls.get(evt.reply_id or "")
                                    if st is not None and st["first_token_at"] is None:
                                        st["first_token_at"] = time.monotonic()
                                    tool_call_names[evt.tool_call_id] = evt.tool_call_name
                                    tool_call_arg_chunks[evt.tool_call_id] = []
                                elif isinstance(evt, ToolCallDeltaEvent):
                                    if evt.delta:
                                        st = active_calls.get(evt.reply_id or "")
                                        if st is not None and st["first_token_at"] is None:
                                            st["first_token_at"] = time.monotonic()
                                        tool_call_arg_chunks.setdefault(evt.tool_call_id, []).append(evt.delta)
                                elif isinstance(evt, ToolCallEndEvent):
                                    tname = tool_call_names.get(evt.tool_call_id, "")
                                    raw_args = "".join(tool_call_arg_chunks.pop(evt.tool_call_id, []))
                                    parsed_args: dict[str, Any] = {}
                                    if raw_args.strip():
                                        try:
                                            obj = json.loads(raw_args)
                                            if isinstance(obj, dict):
                                                parsed_args = obj
                                        except Exception:  # noqa: BLE001
                                            parsed_args = {}
                                    if tname:
                                        tools_invoked.append(tname)
                                        if recorder is not None:
                                            recorder.record_tool_call(
                                                tid,
                                                chat_session_id,
                                                run_id,
                                                tool_call_id=evt.tool_call_id,
                                                tool_name=tname,
                                                arguments=parsed_args,
                                            )
                                        await report_tool_progress(
                                            f"子智能体「{role}」第 {len(tools_invoked)} 次调用：{tname}"
                                        )
                                elif isinstance(evt, ToolResultStartEvent):
                                    tool_result_names[evt.tool_call_id] = evt.tool_call_name
                                    tool_result_chunks[evt.tool_call_id] = []
                                elif isinstance(evt, ToolResultTextDeltaEvent):
                                    if evt.delta:
                                        tool_result_chunks.setdefault(evt.tool_call_id, []).append(evt.delta)
                                elif isinstance(evt, ToolResultEndEvent):
                                    tname = (
                                        tool_result_names.pop(evt.tool_call_id, "")
                                        or tool_call_names.get(evt.tool_call_id, "")
                                    )
                                    out_text = "".join(tool_result_chunks.pop(evt.tool_call_id, [])).strip()
                                    state_str = str(evt.state).lower()
                                    if state_str == ToolResultState.SUCCESS.value:
                                        t_status = "done"
                                    elif state_str == ToolResultState.DENIED.value:
                                        t_status = "denied"
                                        if tname and tname not in denied_tools:
                                            denied_tools.append(tname)
                                    else:
                                        t_status = "error"
                                    if recorder is not None:
                                        recorder.record_tool_result(
                                            tid,
                                            chat_session_id,
                                            run_id,
                                            tool_call_id=evt.tool_call_id,
                                            tool_name=tname or "tool",
                                            status=t_status,
                                            output=out_text,
                                        )
                                elif isinstance(evt, RequireUserConfirmEvent):
                                    # 防御性兜底：即便上游绕过非交互守卫触发审批，子智能体绝不挂起。
                                    for tc in evt.tool_calls:
                                        if tc.name and tc.name not in denied_tools:
                                            denied_tools.append(tc.name)
                                    error_note = (
                                        "子智能体命中需人工审批的操作并已中止；"
                                        "请由主会话向用户确认后再执行相关写入/高危工具。"
                                    )
                                    if recorder is not None:
                                        recorder.record_note(
                                            tid, chat_session_id, run_id, text=error_note, level="warning"
                                        )
                                    break
                                elif isinstance(evt, ModelCallEndEvent):
                                    in_tok = _safe_nonneg_int(evt.input_tokens)
                                    out_tok = _safe_nonneg_int(evt.output_tokens)
                                    cr_tok = _safe_nonneg_int(getattr(evt, "cache_input_tokens", 0))
                                    cw_tok = _safe_nonneg_int(getattr(evt, "cache_creation_input_tokens", 0))
                                    total_in += in_tok
                                    total_out += out_tok
                                    total_cache_read += cr_tok
                                    total_cache_write += cw_tok
                                    if recorder is not None:
                                        recorder.update_tokens(
                                            tid,
                                            chat_session_id,
                                            run_id,
                                            input_tokens=total_in,
                                            output_tokens=total_out,
                                        )
                                    cstate = active_calls.pop(evt.reply_id or "", None)
                                    fval = getattr(evt, "finished_reason", "")
                                    fstr = str(getattr(fval, "value", fval) or "")
                                    _emit_subagent_model_call(
                                        role=role,
                                        reply_id=evt.reply_id or "",
                                        call_state=cstate,
                                        status="ok",
                                        finish_reason=fstr,
                                        in_tok=in_tok,
                                        out_tok=out_tok,
                                        cache_read_tok=cr_tok,
                                        cache_write_tok=cw_tok,
                                    )
                                elif isinstance(evt, ReplyEndEvent):
                                    if evt.finished_reason == ReplyFinishedReason.ERROR:
                                        cstate = active_calls.pop(evt.reply_id or "", None)
                                        err_text = str(evt.error) if evt.error is not None else "llm_error"
                                        error_note = f"子智能体执行出错：{err_text}"
                                        run_status = "error"
                                        if recorder is not None:
                                            recorder.record_note(
                                                tid, chat_session_id, run_id, text=error_note, level="error"
                                            )
                                        _emit_subagent_model_call(
                                            role=role,
                                            reply_id=evt.reply_id or "",
                                            call_state=cstate,
                                            status="error",
                                            finish_reason="error",
                                            error_message=err_text,
                                        )
                                    elif evt.finished_reason == ReplyFinishedReason.EXCEED_MAX_ITERS:
                                        exceeded_iters = True

                        try:
                            if turn_budget.timeout_seconds and turn_budget.timeout_seconds > 0:
                                await asyncio.wait_for(_consume(), timeout=turn_budget.timeout_seconds)
                            else:
                                await _consume()
                        except TimeoutError:
                            run_status = "timeout"
                            error_note = f"子智能体执行超时（>{turn_budget.timeout_seconds:.0f}s），已返回当前阶段结果。"
                            if recorder is not None:
                                recorder.record_note(
                                    tid, chat_session_id, run_id, text=error_note, level="warning"
                                )
                        except Exception as exc:  # noqa: BLE001 - 子智能体异常转为可读结果，不拖垮主会话
                            run_status = "error"
                            error_note = f"子智能体执行异常：{type(exc).__name__}: {exc}"
                            if recorder is not None:
                                recorder.record_note(
                                    tid, chat_session_id, run_id, text=error_note, level="error"
                                )
                        finally:
                            # 显式收尾（WHTEST-982）：审批 break / 超时取消 / 异常退出时 reply_stream
                            # 异步生成器仍可能挂起，依赖 GC 关闭会产生 async generator 收尾告警噪音。
                            aclose = getattr(reply_stream, "aclose", None)
                            if aclose is not None:
                                try:
                                    await aclose()
                                except Exception:  # noqa: BLE001 - 收尾关闭失败不影响结果收敛
                                    logger.debug("关闭子智能体事件流失败（已忽略）", exc_info=True)

                        total_tokens = total_in + total_out
                        if on_usage is not None and total_tokens > 0:
                            try:
                                on_usage(
                                    {
                                        "inputTokens": total_in,
                                        "outputTokens": total_out,
                                        "cacheReadTokens": total_cache_read,
                                        "cacheWriteTokens": total_cache_write,
                                        "totalTokens": total_tokens,
                                    }
                                )
                            except Exception:  # noqa: BLE001
                                pass

                        elapsed_s = max(0.1, time.monotonic() - started_at)
                        meta_parts = [
                            f"角色：{role}",
                            f"模式：{access_label}",
                            f"耗时：{elapsed_s:.1f}s",
                            f"工具调用：{len(tools_invoked)} 次",
                        ]
                        if total_tokens > 0:
                            meta_parts.append(f"Token：{total_tokens}")
                        header = f"[{' · '.join(meta_parts)}]"

                        body_raw = "".join(text_parts).strip()
                        body, _ = _truncate_output(body_raw, turn_budget.max_output_chars)
                        final_body_for_record = body
                        error_for_record = error_note
                        notes: list[str] = []
                        if denied_tools:
                            denied_msg = (
                                f"未执行（受限/需审批，请主会话按需向用户确认）：{', '.join(denied_tools)}"
                            )
                            notes.append(denied_msg)
                            if recorder is not None:
                                recorder.record_note(
                                    tid, chat_session_id, run_id, text=denied_msg, level="warning"
                                )
                        if exceeded_iters:
                            iter_msg = f"提示：已达步数上限（{payload.maxSteps} 步），结论可能未完全展开。"
                            notes.append(iter_msg)
                            if recorder is not None:
                                recorder.record_note(
                                    tid, chat_session_id, run_id, text=iter_msg, level="info"
                                )
                        if error_note:
                            notes.append(error_note)

                        sections = [header]
                        if body:
                            sections.append(body)
                        elif not notes:
                            sections.append("（子智能体未返回文本结论。）")
                        if notes:
                            sections.append("\n".join(notes))
                        return "\n\n".join(sections)
                finally:
                    _SUBAGENT_DEPTH.reset(depth_token)
        except BaseException as exc:
            run_status = "error"
            if not error_for_record:
                error_for_record = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            if recorder is not None:
                try:
                    await recorder.finish_run_async(
                        tid,
                        chat_session_id,
                        run_id,
                        status=run_status,
                        final_output=final_body_for_record,
                        error_message=error_for_record,
                        input_tokens=total_in,
                        output_tokens=total_out,
                    )
                except Exception:  # noqa: BLE001 - 收尾留痕失败不影响返回
                    logger.debug("记录子智能体结束状态失败（已忽略）", exc_info=True)

    return [
        define_tool(
            domain="subagent",
            action="run",
            description=(
                "在隔离上下文中按需派发受控子智能体独立执行调研、探索、分析、代码/需求核查或质量评审任务，"
                "并返回精炼结论。适合复杂任务的并行拆分（默认同时最多并发 8 个子智能体、单轮总派发次数不限、单个最多 50 步，互不污染主会话上下文）；"
                "简单单步问答请直接回答，不要滥用。子智能体默认只读且不可直接触发人工审批或递归嵌套。"
            ),
            input_model=SubagentRunInput,
            handler=_run_subagent,
            approval="never",
            mode="读",
            is_concurrency_safe=True,
        )
    ]
