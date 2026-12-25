"""工具执行期的进度上报通道（对话流 ``tool.progress`` 事件，CONTRACTS-v1 C9）。

职责边界：

- **运行时挂载**：``AgentScopeSession`` 在消费 agent 事件流时为本回合创建唯一
  ``ToolProgressSink`` 并挂进 ContextVar；工具执行期间运行时阻塞在 AgentScope 的
  工具调用里，进度由合并层并发排空后按 ``tool.progress`` 事件 yield 进回合流。
- **业务工具只调薄助手**：``report_tool_progress(text)``——无通道（工具跑在回合之外）、
  队列满、回合已收尾 / 无事件循环时一律静默丢弃，绝不影响工具主流程；工具未获审批放行
  根本不会执行，因此天然不会在审批前上报。
- **文本纪律**：单条 ≤200 字符（超长截断），只允许模块名 / 批次号这类非敏感内容，
  不夹带文档正文或工具输出。
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar

# 单条进度文本上限（冻结契约：超长截断）。
PROGRESS_TEXT_MAX_CHARS = 200
# 进度队列容量：消费端（回合事件合并层）排空不及时最多缓存这么多条，满了丢新保旧不阻塞。
PROGRESS_QUEUE_MAX_ITEMS = 64


class ToolProgressSink:
    """一个回合的工具进度出口：工具侧 push，运行时合并层排空。

    push 永不阻塞、永不抛出（fail-quiet）：队列满 / 已关闭 / 无事件循环时静默丢弃。
    """

    def __init__(self) -> None:
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=PROGRESS_QUEUE_MAX_ITEMS)
        self.closed = False

    def push(self, text: str) -> None:
        if self.closed:
            return
        clean = " ".join(str(text or "").split())
        if not clean:
            return
        if len(clean) > PROGRESS_TEXT_MAX_CHARS:
            clean = clean[:PROGRESS_TEXT_MAX_CHARS]
        try:
            self.queue.put_nowait(clean)
        except asyncio.QueueFull:
            # 消费端没跟上时丢掉这条（保序比保量重要）：绝不阻塞工具、绝不撑爆内存。
            pass
        except RuntimeError:
            # 无运行事件循环（同步上下文误用）：进度是尽力而为的旁路，静默丢弃。
            pass

    def drain_nowait(self) -> list[str]:
        items: list[str] = []
        while True:
            try:
                items.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                return items


# 每回合一个 sink；set/reset 由运行时在其回合消费作用域内成对完成，
# 并发回合各自在自己的任务上下文里持有各自的 sink，互不串线。
TOOL_PROGRESS_SINK: ContextVar[ToolProgressSink | None] = ContextVar(
    "wharttest_tool_progress_sink", default=None
)


async def report_tool_progress(text: str) -> None:
    """工具侧薄助手：上报一条执行进度（无通道时静默忽略）。

    业务工具不直接操作 ContextVar / 队列；text 只写模块名 / 批次号等非敏感内容。
    """
    sink = TOOL_PROGRESS_SINK.get()
    if sink is None:
        return
    sink.push(text)