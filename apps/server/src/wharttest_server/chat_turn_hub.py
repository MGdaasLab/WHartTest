"""对话回合的后台续跑与重连（WHTEST-994）。

SSE 响应不再驱动回合：回合的事件源由这里的后台任务持续拉动，HTTP 响应只是一个订阅者。
浏览器刷新 / 断网只摘掉订阅，生成不停；刷新后的页面经 `subscribe(from_seq=…)` 先回放已发生的
事件再跟随实时事件，直到终态——已生成部分不丢、不重、不乱序。

停止是对后台任务的取消：取消在事件源里传到头时这里补发 `stopped` 终态；被运行时吸收时事件源自己以
`done` 收尾（其中的助手消息已按「已停止」落库，见 chat.turns），两种终态对订阅者等价。

进程内实现，与 `ChatEventHub`（/api/v1/chat/events）同一部署假设：控制面单进程运行
（`wharttest server`）。事件日志只在回合进行中保留，结束后留一个短暂的宽限期给迟到的重连，
不落库：回合结束后完整回复已在会话消息里，再续订阅只会收到 idle。
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import uuid4

logger = logging.getLogger("wharttest_server.chat")

# 订阅者多久收不到事件就发一条 SSE 注释行：让断掉的连接在写失败时被及时回收。
KEEPALIVE_SECONDS = 25.0
# 回合结束后事件日志保留多久：给「刷新落在一轮刚结束时」的页面留出重连窗口。
FINISHED_TTL_SECONDS = 30.0
# 停止时等待后台回合收尾（落「已停止」、关运行时会话）的上限；超时也照常返回，收尾在后台完成。
STOP_WAIT_SECONDS = 10.0


class ActiveTurn:
    """一条进行中 / 刚结束的对话回合：事件日志（带 seq）+ 订阅者队列。"""

    def __init__(self, session_id: str) -> None:
        self.turn_id = uuid4().hex
        self.session_id = session_id
        self.created_at = time.time()
        self.events: list[dict[str, Any]] = []
        self.finished = False
        # 终态：done（完整结束）/ stopped（被停止）/ failed（事件源异常）/ ""（一个事件都没有）。
        self.terminal = ""
        self.stop_requested = False
        self.task: asyncio.Task[None] | None = None
        # 事件源：回合任务还没第一次执行就被取消时 `_drive` 没机会关它，由登记表替它收尾。
        self.source: AsyncIterator[dict[str, Any]] | None = None
        self.subscribers: set[asyncio.Queue[dict[str, Any] | None]] = set()

    @property
    def seq(self) -> int:
        return len(self.events)


class ChatTurnHub:
    """按会话登记进行中的回合：后台驱动事件源，支持回放 + 跟随的订阅，以及显式停止。"""

    def __init__(
        self,
        *,
        finished_ttl: float = FINISHED_TTL_SECONDS,
        stop_wait: float = STOP_WAIT_SECONDS,
    ) -> None:
        self._finished_ttl = float(finished_ttl)
        self._stop_wait = float(stop_wait)
        self._by_session: dict[str, list[ActiveTurn]] = {}
        self._retired: list[tuple[float, ActiveTurn]] = []
        # 在跑的收尾钩子：事件循环对任务只持弱引用，这里留强引用直到钩子结束。
        self._finish_hooks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def _purge(self) -> None:
        """回收过了宽限期的已结束回合（每次查询 / 新建回合时顺手做，不另起定时器）。"""
        if not self._retired:
            return
        now = time.time()
        live: list[tuple[float, ActiveTurn]] = []
        for expires_at, turn in self._retired:
            if expires_at > now:
                live.append((expires_at, turn))
                continue
            turns = self._by_session.get(turn.session_id)
            if turns is not None:
                self._by_session[turn.session_id] = [item for item in turns if item is not turn]
                if not self._by_session[turn.session_id]:
                    self._by_session.pop(turn.session_id, None)
        self._retired = live

    def resumable(self, session_id: str) -> ActiveTurn | None:
        """该会话最近一条仍在进行、或刚结束还在宽限期内的回合（可续订阅）；没有则 None。"""
        self._purge()
        turns = self._by_session.get(session_id) or []
        return turns[-1] if turns else None

    def is_running(self, session_id: str) -> bool:
        turn = self.resumable(session_id)
        return turn is not None and not turn.finished

    # ------------------------------------------------------------------
    # 回合生命周期
    # ------------------------------------------------------------------
    async def start(
        self,
        session_id: str,
        source: AsyncIterator[dict[str, Any]],
        *,
        on_finished: Callable[[ActiveTurn], Awaitable[None]] | None = None,
        stopped_payload: Callable[[], dict[str, Any]] | None = None,
    ) -> ActiveTurn:
        """拉取首个事件后把事件源交给后台任务继续驱动。

        首个事件在请求里同步等：准备阶段（鉴权后的模型解析、项目策略等）的错误照旧在进入流式响应
        之前以普通错误响应返回；从首个事件起，回合的生命周期就不再跟随这条请求。
        """
        turn = ActiveTurn(session_id)
        try:
            first = await anext(source, None)
        except BaseException:
            await _aclose(source)
            raise
        if first is not None:
            self._append(turn, first)
        self._purge()
        self._by_session.setdefault(session_id, []).append(turn)
        turn.source = source
        turn.task = asyncio.create_task(
            self._drive(turn, source, on_finished=on_finished, stopped_payload=stopped_payload),
            name=f"chat-turn-{turn.turn_id}",
        )
        # 回合任务以「被取消」收场时 `_drive` 的 finally 可能根本没执行（登记后还没第一次执行就被
        # 取消）：登记表自己把这条回合收成 stopped——订阅者拿到终态、收尾钩子照常执行、会话不再
        # 显示进行中。正常结束与被停止（finally 已把 finished 置真）在这里都是空操作。
        turn.task.add_done_callback(
            lambda task, t=turn: self._settle_cancelled_turn(
                t, on_finished=on_finished, stopped_payload=stopped_payload, task=task
            )
        )
        return turn

    async def _drive(
        self,
        turn: ActiveTurn,
        source: AsyncIterator[dict[str, Any]],
        *,
        on_finished: Callable[[ActiveTurn], Awaitable[None]] | None,
        stopped_payload: Callable[[], dict[str, Any]] | None,
    ) -> None:
        terminal = ""
        try:
            async for event in source:
                if not isinstance(event, dict):
                    continue
                self._append(turn, event)
                if event.get("type") == "done":
                    terminal = "done"
        except asyncio.CancelledError:
            # 显式停止 / 进程关停：取消在事件源内部落「已停止」回复后传到这里。
            terminal = "stopped"
            self._append(turn, {"type": "stopped", **_safe_payload(stopped_payload)})
        except Exception as exc:  # noqa: BLE001 - 后台任务不能无声消失：落成终态并通知订阅者
            # 异常文本可能带上游地址等细节，不下发；原因进日志。
            logger.warning(
                "对话回合后台执行异常（session_id=%s, err=%s）",
                turn.session_id,
                type(exc).__name__,
            )
            terminal = "failed"
            self._append(turn, {"type": "error", "message": "对话流执行异常，请重试"})
        finally:
            turn.terminal = terminal
            turn.finished = True
            self._notify(turn, None)
            self._retired.append((time.time() + self._finished_ttl, turn))
            # 收尾钩子（回合终态落盘等）在旁路任务里跑：等待 turn.task 的人（插件任务 runner、
            # 停止路由）只该等回合终态，不该等落盘——落盘要排运行时全局持久化锁，库慢或队列深
            # 时是分钟级（2026-12-23 QA 实测：对话面板停止后批次 4 分钟以上不落终态、任务行一直
            # 「生成中」）。终态事件在上一行已经通知给订阅者，落盘只是迟到的簿记；钩子任务强引用
            # 由 _finish_hooks 持有。
            if on_finished is not None:
                self._start_finish_hook(turn, on_finished)

    def _settle_cancelled_turn(
        self,
        turn: ActiveTurn,
        *,
        on_finished: Callable[[ActiveTurn], Awaitable[None]] | None,
        stopped_payload: Callable[[], dict[str, Any]] | None,
        task: asyncio.Task[None],
    ) -> None:
        """回合任务以 cancelled 结束而终态还没落定：按「已停止」收口这条回合。"""
        if turn.finished or not task.cancelled():
            return
        turn.terminal = "stopped"
        turn.finished = True
        self._append(turn, {"type": "stopped", **_safe_payload(stopped_payload)})
        self._retired.append((time.time() + self._finished_ttl, turn))
        source = turn.source
        closer = asyncio.ensure_future(_aclose(source)) if source is not None else None
        self._start_finish_hook(turn, on_finished, after=closer)

    def _start_finish_hook(
        self,
        turn: ActiveTurn,
        on_finished: Callable[[ActiveTurn], Awaitable[None]] | None,
        *,
        after: asyncio.Task[None] | None = None,
    ) -> asyncio.Task[None]:
        hook = asyncio.ensure_future(self._run_finish_hook(turn, on_finished, after=after))
        self._finish_hooks.add(hook)
        hook.add_done_callback(self._finish_hooks.discard)
        return hook

    async def _run_finish_hook(
        self,
        turn: ActiveTurn,
        on_finished: Callable[[ActiveTurn], Awaitable[None]] | None,
        *,
        after: asyncio.Task[None] | None,
    ) -> None:
        if after is not None:
            try:
                await asyncio.shield(after)
            except Exception:  # noqa: BLE001 - 关闭事件源失败不影响收尾钩子
                pass
        if on_finished is None:  # pragma: no cover - 调用方保证有钩子才会走到这里
            return
        try:
            await on_finished(turn)
        except Exception as exc:  # noqa: BLE001 - 收尾钩子失败只告警，回合状态已落定
            logger.warning("对话回合收尾钩子失败（session_id=%s, err=%s）", turn.session_id, exc)

    async def stop(self, session_id: str) -> bool:
        """停止该会话所有进行中的回合；返回是否确有回合被停止。没有进行中的回合时是空操作。"""
        self._purge()
        running = [turn for turn in self._by_session.get(session_id, []) if not turn.finished]
        tasks: list[asyncio.Task[None]] = []
        for turn in running:
            turn.stop_requested = True
            if turn.task is not None and not turn.task.done():
                tasks.append(turn.task)
                turn.task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=self._stop_wait)
        return bool(running)

    # ------------------------------------------------------------------
    # 订阅
    # ------------------------------------------------------------------
    def subscribe(self, turn: ActiveTurn, *, from_seq: int = 0) -> AsyncIterator[dict[str, Any] | None]:
        """回放 seq > from_seq 的已发生事件，再跟随实时事件，直到回合终态后结束。

        None 是心跳占位（由 SSE 层写成注释行），让长时间没有输出的回合也能发现断掉的连接。
        """
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        async def _stream() -> AsyncIterator[dict[str, Any] | None]:
            # 登记与取回放快照之间不 await：两者之间到达的事件不会丢。
            turn.subscribers.add(queue)
            try:
                start = max(0, min(int(from_seq), len(turn.events)))
                for event in turn.events[start:]:
                    yield event
                while True:
                    if queue.empty() and turn.finished:
                        return
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=KEEPALIVE_SECONDS)
                    except TimeoutError:
                        yield None
                        continue
                    if item is None:
                        return
                    yield item
            finally:
                turn.subscribers.discard(queue)

        return _stream()

    async def wait_finished(self, turn: ActiveTurn) -> None:
        """等待一条回合结束（done / stopped / failed / 异常终态）。

        后台任务把事件源的所有异常都落成了终态事件，正常返回不抛业务异常；调用方以
        ``turn.terminal`` 区分结局。回合任务在终态落定后立即完成（收尾钩子已旁路），等待者
        不会被落盘拖住。等待者自己被取消时回合不会自动停——那是「不再观看」，要停回合必须
        显式 ``turn.task.cancel()`` 或 ``stop(session_id)``。
        """
        if turn.task is not None:
            await turn.task

    def _append(self, turn: ActiveTurn, event: dict[str, Any]) -> None:
        event["seq"] = len(turn.events) + 1
        turn.events.append(event)
        self._notify(turn, event)

    @staticmethod
    def _notify(turn: ActiveTurn, item: dict[str, Any] | None) -> None:
        for queue in list(turn.subscribers):
            queue.put_nowait(item)


def _safe_payload(provider: Callable[[], dict[str, Any]] | None) -> dict[str, Any]:
    if provider is None:
        return {}
    try:
        payload = provider()
    except Exception as exc:  # noqa: BLE001 - 终态事件必须发得出去，快照取不到就不带
        logger.warning("对话回合终态快照获取失败（err=%s）", type(exc).__name__)
        return {}
    return payload if isinstance(payload, dict) else {}


async def _aclose(source: AsyncIterator[dict[str, Any]]) -> None:
    closer = getattr(source, "aclose", None)
    if callable(closer):
        try:
            await closer()
        except Exception as exc:  # noqa: BLE001 - 关闭失败的清理路径不能盖住原始错误
            logger.debug("关闭对话事件源失败（err=%s）", type(exc).__name__)


# 每个 runtime 一份 hub（chat 路由与插件 AI 任务 runner 共用同一个登记表，任务回合才能被
# turnInProgress 标记 / 续订阅 / 停止）。Weak keys 让废弃的 runtime 把注册表一并带走，
# 不泄漏给同进程的下一个 runtime（测试会在一个进程里建多个 runtime）。
_HUBS: weakref.WeakKeyDictionary[Any, ChatTurnHub] = weakref.WeakKeyDictionary()


def get_chat_turn_hub(rt: Any) -> ChatTurnHub:
    """Return the per-runtime turn hub, creating it on first use."""
    hub = _HUBS.get(rt)
    if hub is None:
        hub = ChatTurnHub()
        _HUBS[rt] = hub
    return hub
