"""主会话 Harness 自动记忆沉淀编排（高召回每轮沉淀 + 压缩前兜底 + 后台语义去重）。

设计原则：**宁可多记住，绝不漏掉；重复与碎片交给后台自动去重合并**。
- 主会话每轮真实对话完成后即异步派发后台沉淀（仅跳过单轮纯寒暄如“你好/好的/谢谢”），零阻塞主回复；
- 若上一轮后台沉淀尚未完成而用户已连发新消息，自动登记补跑队列，完成后立即接力沉淀新轮次，绝不漏记；
- 写入时先走确定性快速去重，累积到阈值后后台自动触发语义去重合并（`deduplicate_memories_async`），
  合并与新增均经 `ChatEventHub` 推送 `memories_updated` 让前端记忆面板实时同步。
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from wharttest_ai import background_turn

logger = logging.getLogger(__name__)

# 累积到 4 条未沉淀消息（2 轮）时即使全为简短确认也会兜底评估一次。
AUTO_MEMORY_CONSOLIDATE_MIN_MESSAGES = 4

# 后台语义去重触发阈值：当前作用域记忆总数 >= 4 且自上次去重后累计写入 >= 2 条。
AUTO_MEMORY_DEDUP_MIN_TOTAL = 4
AUTO_MEMORY_DEDUP_WRITE_INTERVAL = 2

# 仅跳过毫无信息量的单轮纯寒暄/客套确认，其余任何实质性发言均立即触发后台高召回沉淀。
_PURE_PHATIC_RE = re.compile(
    r"^(?:"
    r"hi|hello|hey|ok|okay|yes|no|yep|nope|thanks|thank you|thx|got it|cool|nice|good|bye|"
    r"你好|您好|嗨|哈喽|早|早安|午安|晚安|好的|好|行|嗯|嗯嗯|收到|谢谢|感谢|多谢|明白了|知道了|了解|继续|再见|拜拜|哈哈|哈哈哈"
    r")[!！。.,，~～?？\s]*$",
    re.IGNORECASE,
)


def is_main_session_dict(sess: dict[str, Any] | None) -> bool:
    return bool(sess and (sess.get("kind") == "main" or sess.get("deletable") is False))


def _get_rt_memory_state(
    rt: Any,
) -> tuple[set[asyncio.Task[Any]], set[str], dict[str, dict[str, Any]]]:
    bg_tasks = getattr(rt, "_memory_bg_tasks", None)
    if not isinstance(bg_tasks, set):
        bg_tasks = set()
        rt._memory_bg_tasks = bg_tasks
    in_flight = getattr(rt, "_memory_consolidating_sessions", None)
    if not isinstance(in_flight, set):
        in_flight = set()
        rt._memory_consolidating_sessions = in_flight
    pending_rerun = getattr(rt, "_memory_pending_rerun", None)
    if not isinstance(pending_rerun, dict):
        pending_rerun = {}
        rt._memory_pending_rerun = pending_rerun
    return bg_tasks, in_flight, pending_rerun


async def await_background_memory_tasks(rt: Any) -> None:
    """等待当前挂起及链式补跑的后台记忆沉淀任务全部落定（供单测与优雅停机使用）。"""
    bg_tasks, _, _ = _get_rt_memory_state(rt)
    for _ in range(16):
        pending = [t for t in list(bg_tasks) if not t.done()]
        if not pending:
            break
        await asyncio.gather(*pending, return_exceptions=True)


def _assistant_already_saved_memory(reply_msg: dict[str, Any]) -> bool:
    tool_calls = reply_msg.get("toolCalls")
    if not isinstance(tool_calls, list):
        return False
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        tool_name = str(tc.get("tool") or tc.get("name") or "").strip()
        if tool_name != "wharttest__memory_upsert":
            continue
        status = str(tc.get("status") or "").strip().lower()
        if status not in ("failed", "error", "denied", "expired"):
            return True
    return False


def should_trigger_post_turn_consolidation(
    messages: list[dict[str, Any]],
    *,
    consolidated_up_to: int,
) -> tuple[bool, bool]:
    """判断主会话本轮结束后是否触发后台高召回沉淀。

    返回 ``(should_run, agent_already_saved)``：
    - 仅在最后一轮是真实完成的用户对话回复（非报错、非停止、非待审批、非主动推送）时触发；
    - 若主模型本轮已主动成功调用 ``wharttest__memory_upsert``，返回 ``(False, True)`` 跳过重复提炼；
    - 否则采取**高召回策略**：除单轮纯寒暄/确认（如“你好/好的/谢谢”）外，每一轮实质性对话立即触发；
      累积达到 4 条未沉淀消息时无条件触发。
    """
    if not messages:
        return False, False
    last_msg = messages[-1]
    if not isinstance(last_msg, dict) or last_msg.get("role") != "assistant":
        return False, False
    if last_msg.get("realLlm") is not True:
        return False, False
    if last_msg.get("proactive") or last_msg.get("status") == "stopped":
        return False, False
    if str(last_msg.get("tag") or "").strip() in ("待审批", "调用异常", "未配置 API Key"):
        return False, False

    if _assistant_already_saved_memory(last_msg):
        return False, True

    safe_cursor = max(0, min(len(messages), int(consolidated_up_to or 0)))
    unconsolidated = [m for m in messages[safe_cursor:] if isinstance(m, dict) and not m.get("proactive")]
    if not unconsolidated:
        return False, False

    latest_user_text = ""
    for msg in reversed(unconsolidated):
        if msg.get("role") == "user":
            latest_user_text = str(msg.get("content") or "").strip()
            if latest_user_text:
                break
    if not latest_user_text:
        return False, False

    if len(unconsolidated) >= AUTO_MEMORY_CONSOLIDATE_MIN_MESSAGES:
        return True, False
    if not _PURE_PHATIC_RE.match(latest_user_text):
        return True, False
    return False, False


async def _maybe_run_background_dedup(
    rt: Any,
    *,
    sess: dict[str, Any] | None,
    session_id: str,
    tenant_id: str,
    user_id: str,
    one_shot: Any,
    newly_saved_count: int,
) -> dict[str, int]:
    """写入新记忆后按累积写入量自动触发后台语义去重，避免高召回策略导致记忆库膨胀。"""
    if newly_saved_count <= 0:
        return {"mergedGroups": 0, "removedCount": 0}
    try:
        writes_since = int((sess or {}).get("memoryWritesSinceDedup") or 0) + newly_saved_count
    except (TypeError, ValueError):
        writes_since = newly_saved_count
    if isinstance(sess, dict):
        sess["memoryWritesSinceDedup"] = writes_since

    if writes_since < AUTO_MEMORY_DEDUP_WRITE_INTERVAL:
        return {"mergedGroups": 0, "removedCount": 0}

    try:
        listing = await rt.core.agent_memory.list_memories_async(
            tenant_id=tenant_id,
            user_id=user_id,
        )
        total_memories = int(listing.get("allTotal") or 0)
    except Exception:  # noqa: BLE001
        total_memories = 0

    if total_memories < AUTO_MEMORY_DEDUP_MIN_TOTAL:
        return {"mergedGroups": 0, "removedCount": 0}

    if isinstance(sess, dict):
        sess["memoryWritesSinceDedup"] = 0

    dedup_res = await rt.core.agent_memory.deduplicate_memories_async(
        tenant_id=tenant_id,
        user_id=user_id,
        one_shot=one_shot,
        min_memories=AUTO_MEMORY_DEDUP_MIN_TOTAL,
    )
    if dedup_res.get("removedCount", 0) > 0 and getattr(rt, "chat_events", None) is not None:
        rt.chat_events.publish(
            tenant_id,
            user_id,
            "memories_updated",
            {
                "sessionId": session_id,
                "count": int(dedup_res.get("mergedGroups") or 0),
                "removedCount": int(dedup_res.get("removedCount") or 0),
                "source": "auto_dedup",
            },
        )
    return dedup_res


def build_pre_compact_memory_hook(
    rt: Any,
    *,
    session_id: str,
    scope: dict[str, Any],
    tenant_id: str,
    user_id: str,
    project_id: str,
    project_policy: Any | None,
    project_models: list[dict[str, Any]] | None,
    preferred_model: str | None,
    auto_memory: bool,
    is_main: bool,
) -> Callable[[list[dict[str, Any]], int], Awaitable[int]] | None:
    """构造主会话滚动压缩前的记忆兜底沉淀钩子（Pre-Compaction Memory Flush）。"""
    if not is_main or not auto_memory:
        return None

    async def _pre_compact_flush(chunk: list[dict[str, Any]], end_index: int) -> int:
        sess = rt.core.chat._resolve_context_session(session_id, **scope)
        try:
            prev_cursor = max(0, int((sess or {}).get("memoryConsolidatedUpTo") or 0))
        except (TypeError, ValueError):
            prev_cursor = 0
        chunk_start = max(0, end_index - len(chunk))
        if prev_cursor >= end_index:
            return 0
        offset = max(0, prev_cursor - chunk_start)
        fresh_slice = chunk[offset:]
        if not fresh_slice:
            if sess is not None:
                sess["memoryConsolidatedUpTo"] = max(prev_cursor, end_index)
            return 0

        eff_model = preferred_model or (
            str((sess or {}).get("model") or "").strip() or None
        )
        one_shot = rt.core.chat.one_shot_generator(
            runner=rt.agent_runner,
            ai_gateway=rt.core.ai_gateway,
            project_policy=project_policy,
            tenant_id=tenant_id,
            project_id=project_id or "",
            project_models=project_models,
            preferred_model=eff_model,
        )
        saved = await rt.core.agent_memory.consolidate_messages_async(
            tenant_id=tenant_id,
            user_id=user_id,
            messages=fresh_slice,
            source="主会话压缩沉淀",
            one_shot=one_shot,
        )
        if sess is not None:
            sess["memoryConsolidatedUpTo"] = max(prev_cursor, end_index)
        if saved and getattr(rt, "chat_events", None) is not None:
            rt.chat_events.publish(
                tenant_id,
                user_id,
                "memories_updated",
                {"sessionId": session_id, "count": len(saved), "source": "pre_compact"},
            )
        if saved:
            await _maybe_run_background_dedup(
                rt,
                sess=sess,
                session_id=session_id,
                tenant_id=tenant_id,
                user_id=user_id,
                one_shot=one_shot,
                newly_saved_count=len(saved),
            )
        return len(saved)

    return _pre_compact_flush


def schedule_post_turn_memory_consolidation(
    rt: Any,
    *,
    session_id: str,
    scope: dict[str, Any],
    tenant_id: str,
    user_id: str,
    project_id: str,
    project_policy: Any | None,
    project_models: list[dict[str, Any]] | None,
    preferred_model: str | None,
    auto_memory: bool,
) -> asyncio.Task[int] | None:
    """主会话每轮真实回答结束后异步派发后台记忆沉淀（高召回 + 连发补跑 + 后台语义去重）。"""
    if not auto_memory:
        return None
    sess = rt.core.chat._resolve_context_session(session_id, **scope)
    if not is_main_session_dict(sess):
        return None
    msgs = sess.get("messages") if isinstance(sess.get("messages"), list) else []
    try:
        consolidated_up_to = max(0, min(len(msgs), int(sess.get("memoryConsolidatedUpTo") or 0)))
    except (TypeError, ValueError):
        consolidated_up_to = 0

    should_run, already_saved = should_trigger_post_turn_consolidation(
        msgs, consolidated_up_to=consolidated_up_to
    )
    if already_saved:
        sess["memoryConsolidatedUpTo"] = len(msgs)
        return None
    if not should_run:
        return None

    bg_tasks, in_flight, pending_rerun = _get_rt_memory_state(rt)
    if session_id in in_flight:
        # 并发连发绝不丢弃：登记补跑参数，待当前后台任务落定后自动接力沉淀新轮次。
        pending_rerun[session_id] = {
            "scope": dict(scope),
            "tenant_id": tenant_id,
            "user_id": user_id,
            "project_id": project_id,
            "project_policy": project_policy,
            "project_models": project_models,
            "preferred_model": preferred_model,
            "auto_memory": auto_memory,
        }
        return None

    slice_msgs = copy.deepcopy(msgs[consolidated_up_to:])
    target_len = len(msgs)
    eff_model = preferred_model or (str(sess.get("model") or "").strip() or None)
    in_flight.add(session_id)

    async def _run_background() -> int:
        try:
            one_shot = rt.core.chat.one_shot_generator(
                runner=rt.agent_runner,
                ai_gateway=rt.core.ai_gateway,
                project_policy=project_policy,
                tenant_id=tenant_id,
                project_id=project_id or "",
                project_models=project_models,
                preferred_model=eff_model,
            )
            saved = await rt.core.agent_memory.consolidate_messages_async(
                tenant_id=tenant_id,
                user_id=user_id,
                messages=slice_msgs,
                source="主会话自动沉淀",
                one_shot=one_shot,
            )
            live_sess = rt.core.chat._resolve_context_session(session_id, **scope)
            if isinstance(live_sess, dict):
                try:
                    cur = int(live_sess.get("memoryConsolidatedUpTo") or 0)
                except (TypeError, ValueError):
                    cur = 0
                live_sess["memoryConsolidatedUpTo"] = max(cur, target_len)
            if saved and getattr(rt, "chat_events", None) is not None:
                rt.chat_events.publish(
                    tenant_id,
                    user_id,
                    "memories_updated",
                    {"sessionId": session_id, "count": len(saved), "source": "post_turn"},
                )
            if saved:
                await _maybe_run_background_dedup(
                    rt,
                    sess=live_sess if isinstance(live_sess, dict) else None,
                    session_id=session_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    one_shot=one_shot,
                    newly_saved_count=len(saved),
                )
            if isinstance(live_sess, dict):
                try:
                    await rt.persist_state_async(only="chat")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("后台记忆游标持久化失败（已忽略）：%s", type(exc).__name__)
            return len(saved)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("主会话后台记忆沉淀任务异常（已忽略）：%s", type(exc).__name__)
            return 0

    # Memory consolidation is started and left to finish: its model turns queue behind the
    # conversations people are waiting on instead of taking a model slot ahead of them.
    with background_turn():
        task = asyncio.create_task(_run_background())
    bg_tasks.add(task)

    def _cleanup(done: asyncio.Task[int]) -> None:
        bg_tasks.discard(done)
        in_flight.discard(session_id)
        if done.cancelled():
            pending_rerun.pop(session_id, None)
            return
        queued = pending_rerun.pop(session_id, None)
        if queued is not None:
            schedule_post_turn_memory_consolidation(rt, session_id=session_id, **queued)

    task.add_done_callback(_cleanup)
    return task
