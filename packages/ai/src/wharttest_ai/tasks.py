"""AgentScope 原生任务看板工具与防遗忘 / 未完成续跑中间件（CONTRACTS-v1 C9）。

设计边界：
- **复用原生状态机**：直接使用 ``agentscope.tool._task`` 的 ``TaskCreate`` / ``TaskGet`` /
  ``TaskList`` / ``TaskUpdate``（状态 ``pending`` / ``in_progress`` / ``completed``，含
  ``blocks`` / ``blocked_by`` 与 ``metadata``），数据落在 ``agent.state.tasks_context.tasks``。
- **零干扰**：当会话未创建任务（或任务已全部完成 / 显式标记阻塞跳过）时，
  ``TaskGuardMiddleware`` 完全 no-op，不增加额外 Token 或调用。
- **软提醒（``on_reasoning``）**：当存在待办/进行中任务且近期上下文已看不到任务工具调用或
  ``<tasks>`` 提示块（例如长上下文压缩后，或从 PG 恢复的历史会话），向上下文追加持久化
  ``HintBlock`` 提醒模型先 ``TaskList`` 再继续推进。
- **防提前收尾（``on_reply``）+ 无进展熔断**：模型在仍有可执行未完成任务时准备直接结束本轮
  （``ReplyEndEvent(COMPLETED)`` 且未达 ``max_iters``），按 AgentScope 2.0.12 原生协议
  吞掉 ``ReplyEndEvent`` 并追加续跑提示迫使其推进下一项；若连续 ``max_no_progress_nudges`` 次
  任务进度签名无任何变化（例如卡在真实权限/环境报错且未标阻塞），立即放行收尾以防空转烧 Token。
- **阻塞标记**：任务无法继续（缺权限、遇验证码等）时，模型可调用
  ``TaskUpdate(task_id=..., metadata={"blocked": true, "reason": "..."})``，
  该项不再触发续跑拦截，但仍保留在看板与报告中。
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from typing import Any

from agentscope.agent import Agent
from agentscope.event import HintBlockEvent, ReplyEndEvent
from agentscope.message import HintBlock, ToolCallBlock, UserMsg
from agentscope.middleware import MiddlewareBase
from agentscope.state import Task
from agentscope.tool import ToolBase
from agentscope.tool._task import TaskCreate, TaskGet, TaskList, TaskUpdate
from agentscope.types import ReplyFinishedReason

NATIVE_TASK_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "TaskCreate",
        "TaskGet",
        "TaskList",
        "TaskUpdate",
    }
)
TASK_HINT_SOURCE = '{"label": "System", "sublabel": "Task Board"}'
DEFAULT_MAX_NO_PROGRESS_NUDGES = 3
_MAX_PROMPT_TASK_ITEMS = 25


def build_native_task_tools() -> list[ToolBase]:
    """Return fresh instances of AgentScope's native task-board tools."""
    return [TaskCreate(), TaskGet(), TaskList(), TaskUpdate()]


def is_task_settled(task: Task) -> bool:
    """True when a task is completed or explicitly marked blocked/skipped in metadata."""
    if task.state == "completed":
        return True
    meta = task.metadata if isinstance(task.metadata, dict) else {}
    return bool(meta.get("blocked") or meta.get("skipped"))


def serialize_tasks(tasks: list[Task] | None) -> list[dict[str, Any]]:
    """Serialize AgentScope ``Task`` models into JSON-safe dictionaries."""
    out: list[dict[str, Any]] = []
    for task in tasks or []:
        if isinstance(task, Task):
            out.append(task.model_dump(mode="json"))
        elif isinstance(task, dict):
            out.append(dict(task))
    return out


def hydrate_tasks(raw: Any) -> list[Task]:
    """Restore ``Task`` models from persisted JSON dictionaries (invalid items dropped)."""
    if not isinstance(raw, list):
        return []
    restored: list[Task] = []
    for item in raw:
        if isinstance(item, Task):
            restored.append(item.model_copy(deep=True))
            continue
        if not isinstance(item, dict):
            continue
        try:
            restored.append(Task.model_validate(item))
        except Exception:  # noqa: BLE001 - 单条损坏记录不阻断其余任务恢复
            continue
    return restored


def summarize_tasks(tasks: list[Task] | None) -> dict[str, Any]:
    """Summarize task-board counts and actionable (pending / in_progress, unblocked) items."""
    items = list(tasks or [])
    pending = 0
    in_progress = 0
    completed = 0
    blocked = 0
    actionable: list[dict[str, str]] = []
    for task in items:
        meta = task.metadata if isinstance(task.metadata, dict) else {}
        if task.state == "completed":
            completed += 1
        elif meta.get("blocked") or meta.get("skipped"):
            blocked += 1
        elif task.state == "in_progress":
            in_progress += 1
            actionable.append(
                {
                    "id": str(task.id),
                    "state": "in_progress",
                    "subject": str(task.subject or "").strip(),
                }
            )
        else:
            pending += 1
            actionable.append(
                {
                    "id": str(task.id),
                    "state": "pending",
                    "subject": str(task.subject or "").strip(),
                }
            )
    return {
        "total": len(items),
        "pending": pending,
        "inProgress": in_progress,
        "completed": completed,
        "blocked": blocked,
        "actionableCount": len(actionable),
        "actionable": actionable,
    }


def _progress_signature(tasks: list[Task]) -> tuple[Any, ...]:
    items = tuple(
        (
            str(t.id),
            str(t.state),
            bool((t.metadata or {}).get("blocked") or (t.metadata or {}).get("skipped")),
        )
        for t in tasks
    )
    return (len(tasks), items)


def _format_actionable_lines(actionable: list[dict[str, str]]) -> str:
    shown = actionable[:_MAX_PROMPT_TASK_ITEMS]
    lines = [f"- #{item['id']} [{item['state']}] {item['subject']}" for item in shown]
    extra = len(actionable) - len(shown)
    if extra > 0:
        lines.append(f"- …（其余 {extra} 项请调用 `TaskList` 查看）")
    return "\n".join(lines)


def _context_is_aware_of_tasks(agent: Agent) -> bool:
    """True if context already contains a task-tool call or a prior task-board HintBlock."""
    for msg in reversed(agent.state.context):
        if getattr(msg, "role", None) != "assistant":
            continue
        for block in reversed(getattr(msg, "content", None) or []):
            if isinstance(block, HintBlock) and block.source == TASK_HINT_SOURCE:
                return True
            if isinstance(block, ToolCallBlock) and block.name in NATIVE_TASK_TOOL_NAMES:
                return True
    return False


class TaskGuardMiddleware(MiddlewareBase):
    """Soft reminder + bounded continuation guard for AgentScope's native task board."""

    def __init__(
        self,
        *,
        max_no_progress_nudges: int = DEFAULT_MAX_NO_PROGRESS_NUDGES,
        on_tasks_changed: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> None:
        self._max_no_progress_nudges = max(0, int(max_no_progress_nudges))
        self._on_tasks_changed = on_tasks_changed
        self._no_progress_nudges: int = 0
        self._last_progress_sig: tuple[Any, ...] | None = None

    def _emit_snapshot(self, agent: Agent) -> None:
        if self._on_tasks_changed is None:
            return
        try:
            self._on_tasks_changed(serialize_tasks(agent.state.tasks_context.tasks))
        except Exception:  # noqa: BLE001 - 回调失败不打断对话主循环
            pass

    async def on_reasoning(
        self,
        agent: Agent,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., AsyncGenerator[Any, None]],
    ) -> AsyncGenerator[Any, None]:
        _ = input_kwargs
        tasks = list(agent.state.tasks_context.tasks)
        summary = summarize_tasks(tasks)
        if summary["actionableCount"] > 0 and not _context_is_aware_of_tasks(agent):
            text = (
                f"<tasks>当前会话任务看板仍有 {summary['inProgress']} 项进行中、"
                f"{summary['pending']} 项待办（已完成 {summary['completed']}，阻塞/跳过 {summary['blocked']}）：\n"
                f"{_format_actionable_lines(summary['actionable'])}\n"
                "请先调用 `TaskList` 对齐进度并继续逐项执行；确实受阻的任务请用 "
                "`TaskUpdate(task_id=..., metadata={\"blocked\": true, \"reason\": \"...\"})` 标明原因。</tasks>"
            )
            hint_block = HintBlock(source=TASK_HINT_SOURCE, hint=text)
            agent.state.append_context(agent.name, [hint_block])
            if agent.injection_config.emit_hint_event:
                yield HintBlockEvent(
                    reply_id=agent.state.reply_id,
                    block_id=hint_block.id,
                    source=hint_block.source,
                    hint=hint_block.hint,
                )
        async for evt in next_handler():
            yield evt
        self._emit_snapshot(agent)

    async def on_reply(
        self,
        agent: Agent,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., AsyncGenerator[Any, None]],
    ) -> AsyncGenerator[Any, None]:
        _ = input_kwargs
        async for evt in next_handler():
            if (
                isinstance(evt, ReplyEndEvent)
                and evt.finished_reason == ReplyFinishedReason.COMPLETED
            ):
                tasks = list(agent.state.tasks_context.tasks)
                self._emit_snapshot(agent)
                summary = summarize_tasks(tasks)
                can_nudge = (
                    self._max_no_progress_nudges > 0
                    and summary["actionableCount"] > 0
                    and agent.state.cur_iter < agent.react_config.max_iters
                )
                if can_nudge:
                    sig = _progress_signature(tasks)
                    if self._last_progress_sig is not None and sig != self._last_progress_sig:
                        self._no_progress_nudges = 0
                    if self._no_progress_nudges < self._max_no_progress_nudges:
                        self._no_progress_nudges += 1
                        self._last_progress_sig = sig
                        nudge_text = (
                            f"【任务看板未完成提醒 {self._no_progress_nudges}/{self._max_no_progress_nudges}】"
                            f"看板仍有 {summary['actionableCount']} 项未结清任务，请勿提前收尾：\n"
                            f"{_format_actionable_lines(summary['actionable'])}\n"
                            "请立即继续执行下一项（完成后调用 `TaskUpdate` 标为 `completed`；"
                            "若确实受权限/验证码/外部故障阻塞无法继续，请用 "
                            "`TaskUpdate(metadata={\"blocked\": true, \"reason\": \"具体实测原因\"})` 标注后再汇总报告）。"
                        )
                        agent.state.context.append(
                            UserMsg(name="system", content=nudge_text)
                        )
                        # 吞掉本次 ReplyEndEvent：AgentScope 会自动再发起一轮推理-行动循环。
                        continue
            yield evt
        self._emit_snapshot(agent)
