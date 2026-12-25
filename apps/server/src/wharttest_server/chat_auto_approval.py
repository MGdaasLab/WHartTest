"""AI auto-approval orchestration for in-chat tool approvals.

Wraps the chat turn event stream (and non-stream results): when the global default policy is
「自动审批」, every pending approval is judged by ``CoreChatService.judge_tool_approval``
(following the current chat model) before the user sees a clickable card:

- allow: re-validate execution permissions & policy, then resume the paused turn as the AI judge;
- deny: resume with a denial so the tool is intercepted and the judge's reason stays on the card;
- ask / judge unavailable / malformed output: fall back to the ordinary human approval card & event.

The wrapper reuses ``CoreChatService.resume_approval_stream`` / ``resume_approval`` so policy
re-validation, audit records, streaming resume and card updates are identical to manual approval;
it only adds the decision step in front and withholds the pending card / event until decided.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from wharttest_contracts import ServiceError
from wharttest_services.chat import PENDING_APPROVAL_CONTENT
from wharttest_services.chat.auto_approval import AUTO_APPROVAL_ACTOR

logger = logging.getLogger("wharttest_server.chat")

AI_REVIEWING_STATUS = "ai_reviewing"
AI_REVIEWING_BADGE = "AI 审批中"
AI_REVIEWING_OUTPUT = "AI 正在评估该工具调用的风险…"


def _auto_settings(
    rt: Any,
    *,
    session_id: str | None = None,
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    session_policy: str | None = None
    if session_id and scope is not None:
        try:
            sess = rt.core.chat.get_session(session_id, **scope)
            if isinstance(sess, dict):
                session_policy = str(sess.get("approvalPolicy") or "").strip() or None
        except Exception:  # noqa: BLE001 - 读会话覆盖策略失败回落全局默认
            session_policy = None
    try:
        settings = rt.core.chat.auto_approval_settings(
            rt.core.ai_gateway, session_policy=session_policy
        )
        return settings if isinstance(settings, dict) else {"enabled": False}
    except Exception:  # noqa: BLE001 - 配置读取失败按未开启处理（fail-closed）
        return {"enabled": False}


def _session_judge_context(
    rt: Any, session_id: str, scope: dict[str, Any]
) -> tuple[str, list[dict[str, str]]]:
    """Collect the user's latest request and recent dialog as untrusted judge context."""
    try:
        sess = rt.core.chat.get_session(session_id, **scope)
    except Exception:  # noqa: BLE001 - 上下文缺失时仍可只按工具调用判定
        return "", []
    messages = sess.get("messages") if isinstance(sess, dict) else None
    if not isinstance(messages, list):
        return "", []
    user_text = ""
    history: list[dict[str, str]] = []
    for msg in messages[-12:]:
        if not isinstance(msg, dict):
            continue
        content = str(msg.get("content") or "").strip()
        if not content:
            continue
        role = "assistant" if msg.get("role") == "assistant" else "user"
        if role == "user":
            user_text = content
        history.append({"role": role, "content": content})
    return user_text, history


async def _judge_approval(
    rt: Any,
    *,
    session_id: str,
    scope: dict[str, Any],
    project_id: str,
    project_policy: Any,
    project_models: list[dict[str, Any]] | None,
    request_id: str,
    approval: dict[str, Any],
    card: dict[str, Any] | None,
) -> dict[str, Any]:
    unavailable = {
        "decision": "ask",
        "risk": "unknown",
        "reason": "AI 自动审批暂不可用，已转人工审批",
        "modelName": "",
    }
    ag_session = None
    finder = getattr(rt.agent_runner, "find_session_by_approval", None)
    if callable(finder):
        try:
            ag_session = finder(request_id)
        except Exception:  # noqa: BLE001
            ag_session = None
    tool_info = None
    getter = getattr(ag_session, "get_pending_approval_tool_info", None)
    if callable(getter):
        try:
            tool_info = getter(request_id)
        except Exception:  # noqa: BLE001
            tool_info = None
    approval_dict = approval if isinstance(approval, dict) else {}
    card_dict = card if isinstance(card, dict) else {}
    tool_name = str(
        (tool_info or {}).get("toolName")
        or approval_dict.get("tool")
        or card_dict.get("tool")
        or ""
    ).strip()
    display_name = str(
        approval_dict.get("displayName") or card_dict.get("name") or tool_name
    ).strip()
    arguments = (tool_info or {}).get("arguments")
    if not isinstance(arguments, dict):
        arguments = approval_dict.get("arguments")
    if not isinstance(arguments, dict):
        arguments = card_dict.get("arguments")
    judge = getattr(rt.core.chat, "judge_tool_approval", None)
    if not callable(judge):
        return unavailable
    user_text, history = _session_judge_context(rt, session_id, scope)
    try:
        verdict = await judge(
            tool_name=tool_name,
            display_name=display_name,
            tool_info=tool_info,
            arguments=arguments if isinstance(arguments, dict) else {},
            user_text=user_text,
            history=history,
            runner=rt.agent_runner,
            ai_gateway=rt.core.ai_gateway,
            project_policy=project_policy,
            project_models=project_models,
            tenant_id=str(scope.get("tenant_id") or "t-1"),
            project_id=str(project_id or ""),
        )
    except Exception as exc:  # noqa: BLE001 - 判定异常一律 fail-closed 转人工
        logger.warning("AI 自动审批判定失败，转人工审批（err=%s）", type(exc).__name__)
        return unavailable
    return verdict if isinstance(verdict, dict) else unavailable


def _reviewing_card(card: dict[str, Any], approval: dict[str, Any]) -> dict[str, Any]:
    out = dict(card) if isinstance(card, dict) else {}
    req_id = str(out.get("approvalId") or approval.get("requestId") or "").strip()
    if req_id:
        out["approvalId"] = req_id
    if approval.get("toolCallId") and not out.get("toolCallId"):
        out["toolCallId"] = str(approval["toolCallId"])
    if not out.get("name"):
        out["name"] = str(approval.get("displayName") or approval.get("tool") or "tool")
    if not out.get("tool") and approval.get("tool"):
        out["tool"] = str(approval["tool"])
    out["status"] = AI_REVIEWING_STATUS
    out["badge"] = AI_REVIEWING_BADGE
    out["output"] = AI_REVIEWING_OUTPUT
    return out


def _pending_card(card: dict[str, Any], req_id: str) -> dict[str, Any]:
    out = dict(card) if isinstance(card, dict) else {}
    out["approvalId"] = req_id
    out["status"] = "pending_approval"
    out["badge"] = "待审批"
    out["output"] = f"等待人工审批（审批单：{req_id}）"
    return out


def _decision_card(
    card: dict[str, Any],
    *,
    decision: str,
    reason: str,
    risk: str,
    model_name: str,
) -> dict[str, Any]:
    out = dict(card) if isinstance(card, dict) else {}
    out["approvalSource"] = "ai"
    out["approvalDecision"] = decision
    if reason:
        out["approvalReason"] = reason
    if risk:
        out["approvalRisk"] = risk
    if model_name:
        out["approvalModel"] = model_name
    if decision == "deny":
        out["status"] = "denied"
        out["badge"] = "AI 已拦截"
        out["output"] = f"AI 自动审批拦截：{reason or '高风险操作'}"
    else:
        out["status"] = "running"
        out["badge"] = "执行中"
        out["output"] = f"AI 自动审批已放行：{reason or '低风险操作'}"
    return out


async def _prepend_stream(
    first: dict[str, Any], rest: AsyncIterator[dict[str, Any]]
) -> AsyncIterator[dict[str, Any]]:
    yield first
    async for event in rest:
        yield event


async def _open_resume_stream(
    rt: Any,
    *,
    session_id: str,
    scope: dict[str, Any],
    project_id: str,
    project_policy: Any,
    project_models: list[dict[str, Any]] | None,
    project_tool_scopes: dict[str, Any] | None,
    request_id: str,
    decision: str,
    reason: str,
    meta: dict[str, Any],
) -> AsyncIterator[dict[str, Any]] | None:
    stream = rt.core.chat.resume_approval_stream(
        session_id,
        request_id,
        decision,
        runner=rt.agent_runner,
        ai_gateway=rt.core.ai_gateway,
        actor=AUTO_APPROVAL_ACTOR,
        reason=reason,
        project_policy=project_policy,
        project_models=project_models,
        project_tool_scopes=project_tool_scopes,
        approval_source="ai",
        approval_meta=meta,
        **scope,
    )
    first = await anext(stream, None)
    if first is None:
        return None
    return _prepend_stream(first, stream)


async def wrap_stream_auto_approval(
    source: AsyncIterator[dict[str, Any]],
    *,
    rt: Any,
    session_id: str,
    scope: dict[str, Any],
    project_id: str,
    project_policy: Any,
    project_models: list[dict[str, Any]] | None,
    project_tool_scopes: dict[str, Any] | None,
    enforce_allow_permissions: Callable[[str], Awaitable[None]],
) -> AsyncIterator[dict[str, Any]]:
    """Wrap one chat turn stream with AI auto-approval (see module docstring)."""
    if not _auto_settings(rt, session_id=session_id, scope=scope).get("enabled"):
        async for event in source:
            yield event
        return

    pending_auto: deque[dict[str, Any]] = deque()
    current: AsyncIterator[dict[str, Any]] | None = source
    is_resumed = False
    done_emitted = False
    fallback_pending = False
    last_done: dict[str, Any] | None = None

    try:
        while current is not None:
            held_cards: dict[str, dict[str, Any]] = {}
            async for event in current:
                if not isinstance(event, dict):
                    continue
                etype = event.get("type")
                if is_resumed and etype == "start":
                    continue
                if etype == "tool_call":
                    card = event.get("toolCall")
                    if (
                        isinstance(card, dict)
                        and card.get("status") == "pending_approval"
                        and card.get("approvalId")
                    ):
                        held_cards[str(card["approvalId"])] = card
                        continue
                    yield event
                    continue
                if etype == "approval_requested":
                    approval = event.get("approval") if isinstance(event.get("approval"), dict) else {}
                    tool_call = event.get("toolCall") if isinstance(event.get("toolCall"), dict) else {}
                    req_id = str(
                        approval.get("requestId") or tool_call.get("approvalId") or ""
                    ).strip()
                    card = held_cards.pop(req_id, None) or tool_call
                    live = _auto_settings(rt, session_id=session_id, scope=scope)
                    if not req_id or not live.get("enabled"):
                        if card:
                            yield {"type": "tool_call", "toolCall": card}
                        yield event
                        continue
                    reviewing = _reviewing_card(card, approval)
                    yield {"type": "tool_call", "toolCall": reviewing}
                    verdict = await _judge_approval(
                        rt,
                        session_id=session_id,
                        scope=scope,
                        project_id=project_id,
                        project_policy=project_policy,
                        project_models=project_models,
                        request_id=req_id,
                        approval=approval,
                        card=card,
                    )
                    decision = str(verdict.get("decision") or "ask").strip().lower()
                    reason = str(verdict.get("reason") or "").strip()
                    risk = str(verdict.get("risk") or "unknown").strip().lower()
                    model_name = str(verdict.get("modelName") or "").strip()
                    if decision in ("allow", "deny"):
                        pending_auto.append(
                            {
                                "requestId": req_id,
                                "decision": decision,
                                "reason": reason,
                                "risk": risk,
                                "modelName": model_name,
                                "card": reviewing,
                            }
                        )
                    else:
                        fallback_pending = True
                        fallback_card = _pending_card(card, req_id)
                        yield {"type": "tool_call", "toolCall": fallback_card}
                        yield {**event, "toolCall": fallback_card}
                    continue
                if etype == "done":
                    last_done = event
                    if pending_auto:
                        continue
                    done_emitted = True
                    yield event
                    continue
                if (
                    etype == "delta"
                    and pending_auto
                    and not fallback_pending
                    and not is_resumed
                    and not event.get("thinking")
                    and str(event.get("content") or "") == PENDING_APPROVAL_CONTENT
                ):
                    # 自动续跑由 resume 流输出真正的正文，占位提示不先闪一下
                    continue
                yield event

            for leftover in held_cards.values():
                yield {"type": "tool_call", "toolCall": leftover}

            current = None
            while pending_auto:
                item = pending_auto.popleft()
                req_id = str(item.get("requestId") or "")
                decision = str(item.get("decision") or "ask")
                reason = str(item.get("reason") or "")
                risk = str(item.get("risk") or "")
                model_name = str(item.get("modelName") or "")
                base_card = item.get("card") if isinstance(item.get("card"), dict) else {}
                if decision == "allow":
                    try:
                        await enforce_allow_permissions(req_id)
                    except ServiceError as exc:
                        logger.warning(
                            "AI 自动审批放行前权限复核未通过（code=%s, request_id=%s）",
                            getattr(exc, "code", ""),
                            req_id,
                        )
                        decision = "deny"
                        reason = (
                            f"平台权限复核未通过：{getattr(exc, 'message', '') or '无权限执行该工具'}"
                        )
                    except Exception as exc:  # noqa: BLE001 - 权限复核异常同样 fail-closed 拦截
                        logger.warning(
                            "AI 自动审批放行前权限复核异常（err=%s, request_id=%s）",
                            type(exc).__name__,
                            req_id,
                        )
                        decision = "deny"
                        reason = "平台权限复核异常，已自动拦截"
                meta = {
                    "approvalReason": reason,
                    "approvalRisk": risk,
                    "approvalModel": model_name,
                }
                next_stream: AsyncIterator[dict[str, Any]] | None = None
                try:
                    next_stream = await _open_resume_stream(
                        rt,
                        session_id=session_id,
                        scope=scope,
                        project_id=project_id,
                        project_policy=project_policy,
                        project_models=project_models,
                        project_tool_scopes=project_tool_scopes,
                        request_id=req_id,
                        decision=decision,
                        reason=reason,
                        meta=meta,
                    )
                except ServiceError as exc:
                    if decision == "allow":
                        logger.warning(
                            "AI 自动审批放行复核未通过，改为拦截（code=%s, request_id=%s）",
                            getattr(exc, "code", ""),
                            req_id,
                        )
                        decision = "deny"
                        reason = (
                            f"平台策略复核未通过：{getattr(exc, 'message', '') or '不允许执行该工具'}"
                        )
                        meta["approvalReason"] = reason
                        try:
                            next_stream = await _open_resume_stream(
                                rt,
                                session_id=session_id,
                                scope=scope,
                                project_id=project_id,
                                project_policy=project_policy,
                                project_models=project_models,
                                project_tool_scopes=project_tool_scopes,
                                request_id=req_id,
                                decision="deny",
                                reason=reason,
                                meta=meta,
                            )
                        except ServiceError as exc2:
                            logger.warning(
                                "AI 自动审批拦截续跑失败（code=%s, request_id=%s）",
                                getattr(exc2, "code", ""),
                                req_id,
                            )
                    else:
                        logger.warning(
                            "AI 自动审批拦截续跑失败（code=%s, request_id=%s）",
                            getattr(exc, "code", ""),
                            req_id,
                        )
                except Exception as exc:  # noqa: BLE001 - 续跑异常不得拖垮整轮
                    logger.warning(
                        "AI 自动审批续跑异常（err=%s, request_id=%s）",
                        type(exc).__name__,
                        req_id,
                    )
                if next_stream is None:
                    yield {
                        "type": "tool_call",
                        "toolCall": {
                            **base_card,
                            "status": "expired",
                            "badge": "已失效",
                            "output": "自动审批续跑失败，审批已失效",
                        },
                    }
                    continue
                yield {
                    "type": "tool_call",
                    "toolCall": _decision_card(
                        base_card,
                        decision=decision,
                        reason=reason,
                        risk=risk,
                        model_name=model_name,
                    ),
                }
                current = next_stream
                is_resumed = True
                break

        if not done_emitted and last_done is not None:
            yield last_done
    finally:
        closer = getattr(current, "aclose", None)
        if callable(closer):
            try:
                await closer()
            except Exception:  # noqa: BLE001 - 关闭事件源失败不得覆盖原始错误
                pass


def _pending_tool_cards(result: Any) -> list[dict[str, Any]]:
    if not isinstance(result, dict):
        return []
    sources: list[Any] = [result.get("assistantMessage")]
    sess = result.get("session")
    if isinstance(sess, dict):
        messages = sess.get("messages")
        if isinstance(messages, list):
            for msg in reversed(messages):
                if isinstance(msg, dict) and msg.get("role") == "assistant":
                    sources.append(msg)
                    break
    cards: list[dict[str, Any]] = []
    seen: set[str] = set()
    for src in sources:
        if not isinstance(src, dict):
            continue
        for card in src.get("toolCalls") or []:
            if not isinstance(card, dict):
                continue
            req_id = str(card.get("approvalId") or "").strip()
            if card.get("status") != "pending_approval" or not req_id or req_id in seen:
                continue
            seen.add(req_id)
            cards.append(card)
    return cards


async def auto_handle_result(
    result: dict[str, Any],
    *,
    rt: Any,
    session_id: str,
    scope: dict[str, Any],
    project_id: str,
    project_policy: Any,
    project_models: list[dict[str, Any]] | None,
    project_tool_scopes: dict[str, Any] | None,
    enforce_allow_permissions: Callable[[str], Awaitable[None]],
) -> dict[str, Any]:
    """Non-stream variant: judge & auto-resume pending approvals inside a completed result payload."""
    if not isinstance(result, dict) or not _auto_settings(
        rt, session_id=session_id, scope=scope
    ).get("enabled"):
        return result
    processed: set[str] = set()
    current = result
    while True:
        live = _auto_settings(rt, session_id=session_id, scope=scope)
        if not live.get("enabled"):
            break
        target = next(
            (
                card
                for card in _pending_tool_cards(current)
                if str(card.get("approvalId") or "") not in processed
            ),
            None,
        )
        if target is None:
            break
        req_id = str(target.get("approvalId") or "").strip()
        processed.add(req_id)
        approval = {
            "requestId": req_id,
            "toolCallId": target.get("toolCallId"),
            "tool": target.get("tool") or "",
            "displayName": target.get("name") or target.get("tool") or "",
            "arguments": (
                target.get("arguments") if isinstance(target.get("arguments"), dict) else {}
            ),
        }
        verdict = await _judge_approval(
            rt,
            session_id=session_id,
            scope=scope,
            project_id=project_id,
            project_policy=project_policy,
            project_models=project_models,
            request_id=req_id,
            approval=approval,
            card=target,
        )
        decision = str(verdict.get("decision") or "ask").strip().lower()
        reason = str(verdict.get("reason") or "").strip()
        risk = str(verdict.get("risk") or "unknown").strip().lower()
        model_name = str(verdict.get("modelName") or "").strip()
        if decision not in ("allow", "deny"):
            continue
        if decision == "allow":
            try:
                await enforce_allow_permissions(req_id)
            except ServiceError as exc:
                logger.warning(
                    "AI 自动审批放行前权限复核未通过（code=%s, request_id=%s）",
                    getattr(exc, "code", ""),
                    req_id,
                )
                decision = "deny"
                reason = f"平台权限复核未通过：{getattr(exc, 'message', '') or '无权限执行该工具'}"
            except Exception as exc:  # noqa: BLE001 - 权限复核异常同样 fail-closed 拦截
                logger.warning(
                    "AI 自动审批放行前权限复核异常（err=%s, request_id=%s）",
                    type(exc).__name__,
                    req_id,
                )
                decision = "deny"
                reason = "平台权限复核异常，已自动拦截"

        try:
            resumed = await _resume_result(
                rt,
                session_id=session_id,
                scope=scope,
                project_policy=project_policy,
                project_models=project_models,
                project_tool_scopes=project_tool_scopes,
                request_id=req_id,
                decision=decision,
                reason=reason,
                risk=risk,
                model_name=model_name,
            )
        except ServiceError as exc:
            if decision == "allow":
                logger.warning(
                    "AI 自动审批放行复核未通过，改为拦截（code=%s, request_id=%s）",
                    getattr(exc, "code", ""),
                    req_id,
                )
                deny_reason = (
                    f"平台策略复核未通过：{getattr(exc, 'message', '') or '不允许执行该工具'}"
                )
                try:
                    resumed = await _resume_result(
                        rt,
                        session_id=session_id,
                        scope=scope,
                        project_policy=project_policy,
                        project_models=project_models,
                        project_tool_scopes=project_tool_scopes,
                        request_id=req_id,
                        decision="deny",
                        reason=deny_reason,
                        risk=risk,
                        model_name=model_name,
                    )
                except ServiceError as exc2:
                    logger.warning(
                        "AI 自动审批拦截续跑失败（code=%s, request_id=%s）",
                        getattr(exc2, "code", ""),
                        req_id,
                    )
                    continue
            else:
                logger.warning(
                    "AI 自动审批拦截续跑失败（code=%s, request_id=%s）",
                    getattr(exc, "code", ""),
                    req_id,
                )
                continue
        except Exception as exc:  # noqa: BLE001 - 续跑异常不得拖垮整轮
            logger.warning(
                "AI 自动审批续跑异常（err=%s, request_id=%s）", type(exc).__name__, req_id
            )
            continue
        if isinstance(resumed, dict) and resumed:
            current = {**current, **resumed}
    return current


async def _resume_result(
    rt: Any,
    *,
    session_id: str,
    scope: dict[str, Any],
    project_policy: Any,
    project_models: list[dict[str, Any]] | None,
    project_tool_scopes: dict[str, Any] | None,
    request_id: str,
    decision: str,
    reason: str,
    risk: str,
    model_name: str,
) -> dict[str, Any]:
    return await rt.core.chat.resume_approval(
        session_id,
        request_id,
        decision,
        runner=rt.agent_runner,
        ai_gateway=rt.core.ai_gateway,
        actor=AUTO_APPROVAL_ACTOR,
        reason=reason,
        project_policy=project_policy,
        project_models=project_models,
        project_tool_scopes=project_tool_scopes,
        approval_source="ai",
        approval_meta={
            "approvalReason": reason,
            "approvalRisk": risk,
            "approvalModel": model_name,
        },
        **scope,
    )
