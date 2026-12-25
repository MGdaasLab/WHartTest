"""Tool approval expiration reconciliation, policy re-validation, streaming resume, and replay reissue."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from wharttest_contracts import (
    AgentScopeRunner,
    CreateSessionInput,
    ServiceError,
    TurnInput,
)

from .common import (
    DEFAULT_APPROVAL_TTL_SECONDS,
    HANDOFF_SYSTEM_PROMPT,
    PENDING_APPROVAL_CONTENT,
    model_not_allowed_error,
    refresh_session_time_label,
    resolve_session_origin,
    serialize_project_policy,
    touch_session_updated,
)
from .turn_index import attach_session_turn_index

# Per-(service, session_id) locks kept outside CoreChatService.__dict__ so L1 pickle
# snapshots never encounter non-serializable asyncio primitives (AGENTS.md §3.6).
_SESSION_APPROVAL_LOCKS: WeakKeyDictionary[Any, dict[str, asyncio.Lock]] = WeakKeyDictionary()


def _approval_decision_meta(
    decision: str,
    *,
    source: str,
    reason: str,
    meta: dict[str, Any] | None,
) -> dict[str, Any]:
    """Metadata stamped on the tool card once an approval has been decided (human or AI judge).

    AI decisions carry ``approvalSource`` / ``approvalDecision`` / ``approvalReason`` /
    ``approvalRisk`` / ``approvalModel`` so the chat card can show who decided and why.
    AI interception also replaces the generic denied badge/output with the judge's reason.
    """
    if not source and not isinstance(meta, dict):
        return {}
    extra = meta if isinstance(meta, dict) else {}
    out: dict[str, Any] = {}
    if source:
        out["approvalSource"] = source
    out["approvalDecision"] = "deny" if decision == "deny" else "allow"
    reason_text = str(extra.get("approvalReason") or reason or "").strip()
    if reason_text:
        out["approvalReason"] = reason_text[:500]
    for key in ("approvalRisk", "approvalModel"):
        value = str(extra.get(key) or "").strip()
        if value:
            out[key] = value[:120]
    if source == "ai" and decision == "deny":
        out["badge"] = "AI 已拦截"
        out["output"] = f"AI 自动审批拦截：{out.get('approvalReason') or '高风险操作'}"
    return out


def _get_session_approval_lock(service: Any, session_id: str) -> asyncio.Lock:
    per_service = _SESSION_APPROVAL_LOCKS.get(service)
    if per_service is None:
        per_service = {}
        _SESSION_APPROVAL_LOCKS[service] = per_service
    key = str(session_id or "")
    lock = per_service.get(key)
    if lock is None:
        lock = asyncio.Lock()
        per_service[key] = lock
    return lock


def stamp_session_server_now(
    sess_copy: dict[str, Any],
    *,
    server_now_dt: datetime | None = None,
    tz_offset_minutes: int | None = None,
) -> str:
    """Stamp live `serverNow` on a detached session copy and refresh pending approval cards."""
    now_dt = server_now_dt or datetime.now(UTC)
    now_iso = now_dt.isoformat()
    sess_copy["serverNow"] = now_iso
    sess_copy["origin"] = resolve_session_origin(sess_copy)
    refresh_session_time_label(sess_copy, now_dt=now_dt, tz_offset_minutes=tz_offset_minutes)
    messages = sess_copy.get("messages")
    if not isinstance(messages, list):
        return now_iso
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        cards = msg.get("toolCalls")
        if not isinstance(cards, list):
            continue
        for card in cards:
            if not isinstance(card, dict) or card.get("status") != "pending_approval":
                continue
            card["serverNow"] = now_iso
            exp_text = str(card.get("expiresAt") or "").strip()
            if exp_text:
                try:
                    exp_dt = datetime.fromisoformat(exp_text.replace("Z", "+00:00"))
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=UTC)
                    rem = max(0, int((exp_dt - now_dt).total_seconds()))
                    card["remainingSeconds"] = rem
                except ValueError:
                    pass
    return now_iso


class ChatApprovalsMixin:
    """In-chat tool approval reconciliation, fail-closed policy re-check, streaming resume, and reissue."""

    if TYPE_CHECKING:
        def _find_session(
            self,
            session_id: str,
            *,
            owner_user_id: str | None = None,
            tenant_id: str | None = None,
            is_admin: bool = False,
        ) -> dict[str, Any]: ...
        def _resolve_model_config(
            self,
            requested_model: str,
            explicit_cfg: Any,
            *,
            ai_gateway: Any | None,
            project_policy: Any | None = None,
            project_models: list[dict[str, Any]] | None = None,
        ) -> dict[str, Any] | None: ...
        def _upsert_tool_card(
            self, cards: list[dict[str, Any]], card: dict[str, Any]
        ) -> dict[str, Any]: ...
        def _build_running_delegated_card(self, data: dict[str, Any]) -> dict[str, Any]: ...
        def _build_running_tool_card(self, data: dict[str, Any]) -> dict[str, Any]: ...
        def _build_tool_card_from_result(self, data: dict[str, Any]) -> dict[str, Any]: ...
        def _build_pending_approval_card(self, data: dict[str, Any]) -> dict[str, Any]: ...
        def _append_activity_thinking(
            self, steps: list[dict[str, Any]], delta: str
        ) -> None: ...
        def _append_activity_text(
            self, steps: list[dict[str, Any]], text: str
        ) -> None: ...
        def _record_activity_tool_step(
            self, steps: list[dict[str, Any]], card: dict[str, Any]
        ) -> None: ...
        def _finalize_pending_activity_text(
            self, steps: list[dict[str, Any]], pending_parts: list[str]
        ) -> None: ...
        def _normalized_activity_steps(
            self, steps: list[dict[str, Any]]
        ) -> list[dict[str, Any]]: ...
        def _activity_steps_from_message(
            self, msg: dict[str, Any]
        ) -> list[dict[str, Any]]: ...
        def _accumulate_session_tokens(
            self,
            sess: dict[str, Any],
            total_tokens: Any,
            *,
            input_tokens: int = 0,
            output_tokens: int = 0,
            cache_read_tokens: int = 0,
            cache_write_tokens: int = 0,
        ) -> str: ...
        def _needs_auto_title(self, sess: dict[str, Any]) -> bool: ...
        def _prepare_pending_title_summary(
            self,
            sess: dict[str, Any],
            *,
            user_text: str,
            assistant_text: str,
            runner: AgentScopeRunner | None,
            ai_gateway: Any | None,
            project_policy: Any | None = None,
        ) -> bool: ...

    @staticmethod
    def _is_iso_expired(raw: Any) -> bool:
        text = str(raw or "").strip()
        if not text:
            return False
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return False
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return datetime.now(UTC) >= dt

    @classmethod
    def _reconcile_session_approvals(
        cls,
        sess: dict[str, Any],
        *,
        runner: Any | None = None,
        force_expire_all: bool = False,
        force_expire_id: str | None = None,
    ) -> bool:
        """Mark stale / timed-out / detached pending tool approvals as `expired` in place."""
        messages = sess.get("messages")
        if not isinstance(messages, list):
            return False
        has_active_check = runner is not None and callable(
            getattr(runner, "is_approval_active", None)
        )
        changed = False
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            cards = msg.get("toolCalls")
            if not isinstance(cards, list):
                continue
            msg_changed = False
            has_live_pending = False
            for card in cards:
                if not isinstance(card, dict) or str(card.get("status") or "") not in (
                    "pending_approval",
                    "waiting_approval",
                    "",
                ):
                    continue
                apr_id = str(card.get("approvalId") or "").strip()
                expired = bool(force_expire_all)
                if not expired and force_expire_id and apr_id == force_expire_id:
                    expired = True
                if not expired and cls._is_iso_expired(card.get("expiresAt")):
                    expired = True
                if (
                    not expired
                    and has_active_check
                    and apr_id
                    and not runner.is_approval_active(apr_id)
                ):
                    expired = True
                if expired:
                    card["status"] = "expired"
                    card["badge"] = "已失效"
                    if apr_id:
                        if force_expire_all and callable(getattr(runner, "invalidate_approval", None)):
                            runner.invalidate_approval(apr_id)
                        approvals_svc = getattr(runner, "approvals", None)
                        if approvals_svc is not None and callable(
                            getattr(approvals_svc, "expire_request", None)
                        ):
                            approvals_svc.expire_request(apr_id, reason="对话审批卡片已过期失效")
                    msg_changed = True
                    changed = True
                else:
                    has_live_pending = True
            if msg_changed and not has_live_pending and msg.get("tag") == "待审批":
                msg["tag"] = "已失效"
        return changed

    @staticmethod
    def _validate_resume_policy(
        ag_session: Any,
        target_msg: dict[str, Any],
        request_id: str,
        project_policy: Any | None,
        *,
        sess: dict[str, Any] | None = None,
        ai_gateway: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
        project_tool_scopes: dict[str, Any] | None = None,
    ) -> None:
        """Fail closed if the paused model, node target, or pending tool was revoked before approval."""
        serialized = serialize_project_policy(project_policy)
        has_scopes = isinstance(project_tool_scopes, dict)
        meta = getattr(getattr(ag_session, "input", None), "metadata", None) or {}

        # 1. Re-check model enabled state & allowlist against paused session's modelConfig.id
        model_cfg_meta = meta.get("modelConfig") if isinstance(meta.get("modelConfig"), dict) else {}
        cfg_id = str(model_cfg_meta.get("id") or "").strip()
        cfg_scope = str(model_cfg_meta.get("scope") or "").strip().lower()
        project_enabled_ids = {
            str(m.get("id") or "").strip()
            for m in (project_models or [])
            if isinstance(m, dict) and m.get("enabled", True) and str(m.get("id") or "").strip()
        }
        if cfg_id and (cfg_scope == "project" or cfg_id.startswith("pmdl-")):
            if cfg_id not in project_enabled_ids:
                raise model_not_allowed_error(str(model_cfg_meta.get("name") or cfg_id))
        else:
            if cfg_id and ai_gateway is not None:
                gw_models = getattr(ai_gateway, "_models", None)
                if isinstance(gw_models, dict) and cfg_id in gw_models:
                    live_model = gw_models[cfg_id]
                    if isinstance(live_model, dict) and not live_model.get("enabled", True):
                        label = str(live_model.get("name") or model_cfg_meta.get("name") or cfg_id)
                        raise ServiceError(
                            "model_disabled",
                            f"模型「{label}」已停用，请先启用或切换其他模型",
                            http_status=403,
                        )
            models_pol = serialized.get("models") if isinstance(serialized, dict) else None
            if isinstance(models_pol, dict) and str(models_pol.get("mode") or "") == "custom":
                raw_ids = (
                    models_pol.get("allowedModelIds")
                    if "allowedModelIds" in models_pol
                    else models_pol.get("allowed_model_ids")
                )
                allowed_ids = {str(mid).strip() for mid in (raw_ids or []) if str(mid).strip()}
                if cfg_id and cfg_id not in allowed_ids:
                    raise model_not_allowed_error(
                        str(model_cfg_meta.get("name") or cfg_id)
                    )

        if not isinstance(serialized, dict) and not has_scopes:
            return

        from wharttest_ai import (
            get_platform_tool,
            is_platform_tool_allowed_by_policy,
            is_plugin_tool_allowed_by_policy,
        )
        from wharttest_ai.mcp_bridge import resolve_mcp_server_policy
        from wharttest_ai.project_tool_scope import (
            ACCESSIBLE_PROJECTS_TOOL_NAME,
            authorized_projects_for_plugin_tool,
            is_builtin_platform_tool_allowed_in_scopes,
            is_plugin_owned_tool,
            is_plugin_tool_allowed_without_projects,
            normalize_chat_tool_scopes,
            resolve_mcp_server_policy_in_scopes,
            resolve_plugin_tool_target_project,
        )

        scopes = (
            normalize_chat_tool_scopes(project_tool_scopes) if has_scopes else None
        )

        # 2. Re-check pending tool against live MCP / plugin policies (nodes are governed by item_scope + RBAC, no project allowlist)
        card = next(
            (
                tc
                for tc in (target_msg.get("toolCalls") or [])
                if isinstance(tc, dict) and tc.get("approvalId") == request_id
            ),
            None,
        )
        tool_info = (
            ag_session.get_pending_approval_tool_info(request_id)
            if hasattr(ag_session, "get_pending_approval_tool_info")
            else None
        )
        if tool_info is None:
            if isinstance(card, dict) and card.get("tool"):
                card_tname = str(card.get("tool") or "").strip()
                tool_def = get_platform_tool(card_tname)
                tool_info = {
                    "toolName": card_tname,
                    "source": "",
                    "mode": str(getattr(tool_def, "mode", "读") or "读"),
                    "arguments": (
                        dict(card.get("arguments") or {})
                        if isinstance(card.get("arguments"), dict)
                        else {}
                    ),
                }
        if not tool_info or not tool_info.get("toolName"):
            return

        tname = str(tool_info.get("toolName") or "").strip()
        tsource = str(tool_info.get("source") or "")
        tmode = str(tool_info.get("mode") or "读")
        tool_args = (
            tool_info.get("arguments")
            if isinstance(tool_info.get("arguments"), dict)
            else (card.get("arguments") if isinstance(card, dict) and isinstance(card.get("arguments"), dict) else {})
        )

        # WHTEST-1469：跨项目发现工具按设计不受项目策略治理——`projectMcpGovernable=False`
        # （项目策略页不提供它的开关，`list_builtin_tool_metadata(project_mcp_only=True)` 会排除），
        # 装配时在 build_agent_toolkit 里也无条件挂载（它是「查询各项目分别授权了什么」的引导工具，
        # 被策略挡住就失去了存在意义）。审批放行后的复核若仍按「任一可见项目策略允许」去判，
        # 会出现「先要求人工审批、批准后 403 已被项目策略禁用」的自相矛盾。网关级工具审批
        # （需审批 / 禁止）已在上游把关，这里直接放行；治理内的内置工具照旧 fail-closed。
        if tname == ACCESSIBLE_PROJECTS_TOOL_NAME:
            return

        if scopes is not None:
            if tsource == "external_mcp":
                srv_id = str(tool_info.get("serverId") or "").strip()
                raw_tool = str(tool_info.get("rawToolName") or "").strip()
                allowed_srv, allowed_tools, _ = resolve_mcp_server_policy_in_scopes(srv_id, scopes)
                if not allowed_srv or (allowed_tools is not None and raw_tool not in allowed_tools):
                    raise ServiceError(
                        "tool_not_allowed_in_project",
                        f"工具 {tname!r} 已被当前可访问项目策略禁用",
                        http_status=403,
                    )
                return

            if tname.startswith("mcp__") and not tname.startswith("wharttest__"):
                parts = tname.split("__", 2)
                if len(parts) == 3:
                    allowed_srv, allowed_tools, _ = resolve_mcp_server_policy_in_scopes(
                        parts[1], scopes
                    )
                    if not allowed_srv or (
                        allowed_tools is not None and parts[2] not in allowed_tools
                    ):
                        raise ServiceError(
                            "tool_not_allowed_in_project",
                            f"工具 {tname!r} 已被当前可访问项目策略禁用",
                            http_status=403,
                        )
                    return

            if is_plugin_owned_tool(tname):
                if not scopes.projects:
                    if not is_plugin_tool_allowed_without_projects(tname, tmode, scopes):
                        raise ServiceError(
                            "tool_not_allowed_in_project",
                            f"当前账号没有可授权执行工具 {tname!r} 的有效项目。",
                            http_status=403,
                        )
                    return
                authorized = authorized_projects_for_plugin_tool(tname, tmode, scopes)
                if not authorized:
                    raise ServiceError(
                        "tool_not_allowed_in_project",
                        f"当前账号下没有任何项目授权执行工具 {tname!r}。",
                        http_status=403,
                    )
                raw_pid = tool_args.get("projectId") if isinstance(tool_args, dict) else None
                target_proj, denied = resolve_plugin_tool_target_project(
                    raw_pid,
                    tool_name=tname,
                    tool_mode=tmode,
                    scopes=scopes,
                    authorized=authorized,
                )
                if denied is not None or target_proj is None:
                    raise ServiceError(
                        str((denied or {}).get("code") or "tool_not_allowed_in_project"),
                        str((denied or {}).get("message") or f"目标项目未授权执行工具 {tname!r}。"),
                        http_status=403,
                    )
                return

            if not is_builtin_platform_tool_allowed_in_scopes(tname, scopes):
                raise ServiceError(
                    "tool_not_allowed_in_project",
                    f"工具 {tname!r} 已被当前可访问项目策略禁用",
                    http_status=403,
                )
            return

        if not isinstance(serialized, dict):
            return

        mcp_pol = serialized.get("mcp") if isinstance(serialized.get("mcp"), dict) else None
        plugin_pol = (
            serialized.get("plugins") if isinstance(serialized.get("plugins"), dict) else None
        )

        if tsource == "external_mcp":
            srv_id = str(tool_info.get("serverId") or "").strip()
            raw_tool = str(tool_info.get("rawToolName") or "").strip()
            allowed_srv, allowed_tools = resolve_mcp_server_policy(srv_id, mcp_pol)
            if not allowed_srv or (allowed_tools is not None and raw_tool not in allowed_tools):
                raise ServiceError(
                    "tool_not_allowed_in_project",
                    f"工具 {tname!r} 已被当前项目策略禁用",
                    http_status=403,
                )
            return

        if tname.startswith("mcp__") and not tname.startswith("wharttest__"):
            parts = tname.split("__", 2)
            if len(parts) == 3:
                allowed_srv, allowed_tools = resolve_mcp_server_policy(parts[1], mcp_pol)
                if not allowed_srv or (
                    allowed_tools is not None and parts[2] not in allowed_tools
                ):
                    raise ServiceError(
                        "tool_not_allowed_in_project",
                        f"工具 {tname!r} 已被当前项目策略禁用",
                        http_status=403,
                    )
                return

        if not is_platform_tool_allowed_by_policy(tname, mcp_pol) or not is_plugin_tool_allowed_by_policy(
            tname, tmode, plugin_pol
        ):
            raise ServiceError(
                "tool_not_allowed_in_project",
                f"工具 {tname!r} 已被当前项目策略禁用",
                http_status=403,
            )

    async def resume_approval_stream(
        self,
        session_id: str,
        request_id: str,
        decision: str,
        *,
        runner: AgentScopeRunner | None,
        ai_gateway: Any | None = None,
        actor: str = "u-admin",
        reason: str = "",
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
        project_tool_scopes: dict[str, Any] | None = None,
        approval_source: str = "",
        approval_meta: dict[str, Any] | None = None,
        on_accepted: Callable[[], Awaitable[None]] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """恢复一次待审批的工具调用并流式返回后续事件。"""
        norm = decision.strip().lower()
        if norm not in ("allow", "deny"):
            raise ServiceError(
                "invalid_decision", f"Unsupported approval decision: {decision!r}", http_status=400
            )
        if runner is None:
            raise ServiceError(
                "agent_runner_unavailable", "AgentScope 执行运行时未就绪", http_status=503
            )

        async with _get_session_approval_lock(self, session_id):
            sess = self._find_session(
                session_id,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                is_admin=is_admin,
            )
            ag_session: Any | None = None
            if hasattr(runner, "find_session_by_approval"):
                ag_session = runner.find_session_by_approval(request_id)
            if ag_session is not None:
                ag_meta = getattr(getattr(ag_session, "input", None), "metadata", None) or {}
                ag_chat_sid = str(ag_meta.get("chatSessionId") or "").strip()
                if ag_chat_sid and ag_chat_sid != str(sess.get("id") or ""):
                    raise ServiceError("approval_not_found", "未找到对应的工具审批记录", http_status=404)

            target_msg: dict[str, Any] | None = None
            target_card: dict[str, Any] | None = None
            for m in reversed(sess.get("messages", [])):
                if not isinstance(m, dict) or m.get("role") != "assistant":
                    continue
                for tc in m.get("toolCalls") or []:
                    if isinstance(tc, dict) and tc.get("approvalId") == request_id:
                        target_msg = m
                        target_card = tc
                        break
                if target_card is not None:
                    break

            if target_msg is None or target_card is None:
                if not any(
                    isinstance(m, dict) and m.get("role") == "assistant"
                    for m in sess.get("messages", [])
                ):
                    raise ServiceError(
                        "approval_message_not_found", "未找到对应的审批对话消息", http_status=404
                    )
                if callable(getattr(runner, "invalidate_approval", None)):
                    runner.invalidate_approval(request_id)
                raise ServiceError(
                    "approval_session_expired",
                    "工具审批已超时或已被新审批单替换，请刷新会话后重试。",
                    http_status=409,
                )

            card_status = str(target_card.get("status") or "")
            native_id = str(sess.get("nativeSessionId") or "").strip()
            if ag_session is None and native_id:
                try:
                    cand_sess = await runner.resume_session(native_id)
                    cand_meta = getattr(getattr(cand_sess, "input", None), "metadata", None) or {}
                    cand_chat_sid = str(cand_meta.get("chatSessionId") or "").strip()
                    if not cand_chat_sid or cand_chat_sid == str(sess.get("id") or ""):
                        ag_session = cand_sess
                except KeyError:
                    ag_session = None

            # Always enforce live model/tool/node project policy before terminal status/expiry gates
            # so revoked permissions fail closed with 403 even on legacy card states (WHTEST-587).
            if norm == "allow" and ag_session is not None:
                self._validate_resume_policy(
                    ag_session,
                    target_msg,
                    request_id,
                    project_policy,
                    sess=sess,
                    ai_gateway=ai_gateway,
                    project_models=project_models,
                    project_tool_scopes=project_tool_scopes,
                )

            if card_status not in ("pending_approval", "waiting_approval", "", "expired"):
                raise ServiceError(
                    "approval_already_decided",
                    "该工具审批已处理完成，请勿重复提交。",
                    http_status=409,
                )

            approval_expired = (
                card_status == "expired"
                or ag_session is None
                or (
                    callable(getattr(runner, "is_approval_active", None))
                    and not runner.is_approval_active(request_id)
                )
            )
            if approval_expired:
                self._reconcile_session_approvals(sess, runner=runner, force_expire_id=request_id)
                raise ServiceError(
                    "approval_session_expired",
                    "工具审批已超时或关联会话已失效，请点击「重新发起审批」或重新发起对话。",
                    http_status=409,
                )

            if norm == "allow":
                live_serialized_policy = serialize_project_policy(project_policy)
                ag_input = getattr(ag_session, "input", None)
                if ag_input is not None and isinstance(getattr(ag_input, "metadata", None), dict):
                    if live_serialized_policy is not None:
                        ag_input.metadata["projectPolicy"] = live_serialized_policy
                    if isinstance(project_tool_scopes, dict):
                        ag_input.metadata["projectToolScopes"] = copy.deepcopy(project_tool_scopes)

            if str(target_msg.get("content") or "").strip() == PENDING_APPROVAL_CONTENT:
                target_msg["content"] = ""

            if on_accepted is not None:
                await on_accepted()
            yield {"type": "start", "assistantMessage": copy.deepcopy(target_msg)}

            if hasattr(ag_session, "resume_after_approval"):
                event_iter = ag_session.resume_after_approval(
                    request_id,
                    norm,
                    actor=actor,
                    reason=reason,
                )
            else:
                await ag_session.approve(request_id, norm)  # type: ignore[arg-type]
                event_iter = ag_session.run_turn(TurnInput(prompt=""))

            delta_parts: list[str] = []
            thinking_parts: list[str] = []
            activity_steps = self._activity_steps_from_message(target_msg)
            extra_input_tokens = 0
            extra_output_tokens = 0
            extra_cache_read_tokens = 0
            extra_cache_write_tokens = 0
            extra_tokens = 0
            completed_tools = 0
            has_more_pending = False
            error_msg = ""

            try:
                async for evt in event_iter:
                    if evt.type == "text.delta":
                        c_delta = str(evt.data.get("delta") or evt.data.get("text") or "")
                        if c_delta:
                            delta_parts.append(c_delta)
                            yield {"type": "delta", "content": c_delta, "thinking": ""}
                    elif evt.type == "thinking.delta":
                        t_delta = str(evt.data.get("delta") or evt.data.get("text") or "")
                        if t_delta:
                            thinking_parts.append(t_delta)
                            self._append_activity_thinking(activity_steps, t_delta)
                            yield {"type": "delta", "content": "", "thinking": t_delta}
                    elif evt.type == "tool.call":
                        self._finalize_pending_activity_text(activity_steps, delta_parts)
                        cards = target_msg.setdefault("toolCalls", [])
                        card_out = self._upsert_tool_card(
                            cards, self._build_running_tool_card(evt.data)
                        )
                        self._record_activity_tool_step(activity_steps, card_out)
                        if self._is_delegated_call_event(evt.data):
                            yield {"type": "tool_call", "toolCall": card_out}
                        else:
                            yield {"type": "tool_started", "toolCall": card_out}
                    elif evt.type == "tool.result":
                        self._finalize_pending_activity_text(activity_steps, delta_parts)
                        card = self._build_tool_card_from_result(evt.data)
                        cards = target_msg.setdefault("toolCalls", [])
                        is_delegated = self._is_delegated_call_event(card)
                        matched = (
                            None
                            if is_delegated
                            else next(
                                (
                                    c
                                    for c in cards
                                    if isinstance(c, dict)
                                    and c.get("approvalId") == request_id
                                    and str(c.get("status") or "")
                                    in ("pending_approval", "waiting_approval", "")
                                ),
                                None,
                            )
                        )
                        if matched is not None:
                            matched.update(card)
                            matched["approvalId"] = request_id
                            decision_meta = _approval_decision_meta(
                                norm,
                                source=approval_source,
                                reason=reason,
                                meta=approval_meta,
                            )
                            if decision_meta:
                                matched.update(decision_meta)
                            card_out = dict(matched)
                        else:
                            card_out = self._upsert_tool_card(cards, card)
                        if card_out.get("status") == "done":
                            completed_tools += 1
                        self._record_activity_tool_step(activity_steps, card_out)
                        yield {"type": "tool_call", "toolCall": card_out}
                    elif evt.type == "approval.requested":
                        self._finalize_pending_activity_text(activity_steps, delta_parts)
                        has_more_pending = True
                        card = self._upsert_tool_card(
                            target_msg.setdefault("toolCalls", []),
                            self._build_pending_approval_card(evt.data),
                        )
                        self._record_activity_tool_step(activity_steps, card)
                        apr_payload = dict(evt.data)
                        apr_payload.setdefault("serverNow", card["serverNow"])
                        yield {"type": "tool_call", "toolCall": card}
                        yield {
                            "type": "approval_requested",
                            "approval": apr_payload,
                            "toolCall": card,
                        }
                    elif evt.type == "usage":
                        ag_meta = getattr(getattr(ag_session, "input", None), "metadata", None) or {}
                        ag_model_cfg = ag_meta.get("modelConfig") if isinstance(ag_meta, dict) else None
                        usage_payload = self._build_live_usage_sse_payload(
                            sess,
                            evt.data,
                            model_cfg=ag_model_cfg if isinstance(ag_model_cfg, dict) else None,
                            model=str(sess.get("model") or "") or None,
                            ai_gateway=ai_gateway,
                        )
                        extra_input_tokens += usage_payload["inputTokens"]
                        extra_output_tokens += usage_payload["outputTokens"]
                        extra_cache_read_tokens += usage_payload["cacheReadTokens"]
                        extra_cache_write_tokens += usage_payload["cacheWriteTokens"]
                        extra_tokens += usage_payload["totalTokens"]
                        yield {"type": "usage", "usage": usage_payload}
                    elif evt.type == "error":
                        error_msg = str(evt.data.get("message") or evt.data.get("code") or "执行异常")
            except Exception as exc:  # noqa: BLE001
                error_msg = str(exc)

            normalized_steps = self._normalized_activity_steps(activity_steps)
            if normalized_steps:
                target_msg["activitySteps"] = normalized_steps
            existing_text = str(target_msg.get("content") or "").strip()
            new_text = "".join(delta_parts).strip()
            if error_msg and not new_text:
                new_text = f"恢复执行失败：{error_msg}"
                yield {"type": "delta", "content": new_text, "thinking": ""}
                target_msg["tag"] = "调用异常"
            elif has_more_pending:
                target_msg["tag"] = "待审批"
                if not new_text and not existing_text:
                    new_text = PENDING_APPROVAL_CONTENT
            else:
                if target_msg.get("tag") in ("待审批", "已失效"):
                    target_msg.pop("tag", None)
                cards_list = target_msg.get("toolCalls")
                if isinstance(cards_list, list) and not any(
                    isinstance(c, dict) and c.get("status") == "pending_approval" for c in cards_list
                ):
                    for c in cards_list:
                        if (
                            isinstance(c, dict)
                            and self._is_delegated_call_event(c)
                            and c.get("status") == "running"
                        ):
                            c["status"] = "done" if norm == "allow" else "denied"
                            c["badge"] = "已完成" if norm == "allow" else "已拒绝"

            if existing_text and new_text:
                target_msg["content"] = f"{existing_text}\n\n{new_text}"
            else:
                target_msg["content"] = new_text or existing_text

            new_thinking = "".join(thinking_parts).strip()
            if new_thinking:
                prev_thinking = str(target_msg.get("thinking") or "").strip()
                target_msg["thinking"] = (
                    f"{prev_thinking}\n\n{new_thinking}" if prev_thinking else new_thinking
                )

            extra_tokens = max(extra_tokens, extra_input_tokens + extra_output_tokens)
            prev_tokens = int(target_msg.get("tokens") or 0)
            target_msg["tokens"] = prev_tokens + extra_tokens
            self._accumulate_session_tokens(
                sess,
                extra_tokens,
                input_tokens=extra_input_tokens,
                output_tokens=extra_output_tokens,
                cache_read_tokens=extra_cache_read_tokens,
                cache_write_tokens=extra_cache_write_tokens,
            )
            if not target_msg.get("tokens") and not target_msg.get("tag"):
                target_msg["tag"] = "实时响应"
            if completed_tools:
                sess["stats"]["toolCalls"] = (
                    int(sess["stats"].get("toolCalls", 0) or 0) + completed_tools
                )
            if ai_gateway is not None and not error_msg and hasattr(ai_gateway, "record_module_call"):
                ai_gateway.record_module_call(
                    "llm_chat",
                    input_tokens=extra_input_tokens,
                    output_tokens=extra_output_tokens,
                    cache_read_tokens=extra_cache_read_tokens,
                    cache_write_tokens=extra_cache_write_tokens,
                    total_tokens=extra_tokens,
                    model_name=str(target_msg.get("sender") or target_msg.get("modelId") or "").strip(),
                )
            if target_msg.get("sopMode"):
                used_sop_id = str(getattr(ag_session, "used_sop_id", "") or "").strip()
                used_sop_name = str(getattr(ag_session, "used_sop_name", "") or "").strip()
                if used_sop_id and not target_msg.get("usedSopId"):
                    target_msg["usedSopId"] = used_sop_id
                    if used_sop_name:
                        target_msg["usedSopName"] = used_sop_name
            touch_session_updated(sess)
            resumed_text = str(target_msg.get("content") or "").strip()
            needs_title_summary = False
            if (
                not error_msg
                and not has_more_pending
                and self._needs_auto_title(sess)
                and resumed_text
            ):
                first_user_text = next(
                    (
                        str(m.get("content") or "").strip()
                        for m in sess.get("messages", [])
                        if isinstance(m, dict)
                        and m.get("role") == "user"
                        and str(m.get("content") or "").strip()
                    ),
                    "",
                )
                if first_user_text:
                    needs_title_summary = self._prepare_pending_title_summary(
                        sess,
                        user_text=first_user_text,
                        assistant_text=resumed_text,
                        runner=runner,
                        ai_gateway=ai_gateway,
                        project_policy=project_policy,
                    )

            done_sess_out = copy.deepcopy(sess)
            attach_session_turn_index(done_sess_out, sess.get("messages"))
            stamp_session_server_now(done_sess_out)
            yield {
                "type": "done",
                "assistantMessage": copy.deepcopy(target_msg),
                "session": done_sess_out,
                "needsTitleSummary": needs_title_summary,
            }

    async def reissue_approval(
        self,
        session_id: str,
        request_id: str,
        *,
        runner: AgentScopeRunner | None,
        ai_gateway: Any | None = None,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        project_id: str | None = None,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
        project_tool_scopes: dict[str, Any] | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """在后端内部重新签发失效的工具审批单，无需前端重发消息或重新生成参数。"""
        if runner is None:
            raise ServiceError(
                "agent_runner_unavailable", "AgentScope 执行运行时未就绪", http_status=503
            )

        async with _get_session_approval_lock(self, session_id):
            sess = self._find_session(
                session_id,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                is_admin=is_admin,
            )
            self._reconcile_session_approvals(sess, runner=runner)

            target_msg: dict[str, Any] | None = None
            target_card: dict[str, Any] | None = None
            for msg in reversed(sess.get("messages", [])):
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                for tc in msg.get("toolCalls") or []:
                    if isinstance(tc, dict) and tc.get("approvalId") == request_id:
                        target_msg = msg
                        target_card = tc
                        break
                if target_card is not None:
                    break

            if target_msg is None or target_card is None:
                raise ServiceError("approval_not_found", "未找到对应的工具审批记录", http_status=404)

            card_status = str(target_card.get("status") or "")
            if card_status in ("pending_approval", "waiting_approval", ""):
                raise ServiceError(
                    "approval_still_pending",
                    "当前工具审批仍在有效期内，无需重新发起审批",
                    http_status=409,
                )
            if card_status != "expired":
                raise ServiceError(
                    "approval_not_reissuable",
                    "该工具调用已处理完成，无需重新发起审批",
                    http_status=409,
                )

            tool_name = str(target_card.get("tool") or "").strip()
            if not tool_name:
                raw_name = str(target_card.get("name") or "").strip()
                tool_name = raw_name.split(" · ")[-1].strip() if " · " in raw_name else raw_name
            if not tool_name:
                raise ServiceError(
                    "approval_tool_missing", "缺少原工具名称，无法重新发起审批", http_status=400
                )

            arguments = (
                dict(target_card.get("arguments") or {})
                if isinstance(target_card.get("arguments"), dict)
                else {}
            )
            display_name = str(target_card.get("name") or tool_name).strip() or tool_name

            self._validate_resume_policy(
                None,
                target_msg,
                request_id,
                project_policy,
                sess=sess,
                project_models=project_models,
                project_tool_scopes=project_tool_scopes,
            )

            reissued: dict[str, Any] | None = None
            is_latest_assistant = (
                next(
                    (
                        m
                        for m in reversed(sess.get("messages", []))
                        if isinstance(m, dict) and m.get("role") == "assistant"
                    ),
                    None,
                )
                is target_msg
            )
            if is_latest_assistant and callable(getattr(runner, "reissue_live_approval", None)):
                reissued = runner.reissue_live_approval(request_id)

            if reissued is None:
                if callable(getattr(runner, "invalidate_approval", None)):
                    runner.invalidate_approval(request_id)
                approvals_svc = getattr(runner, "approvals", None)
                if approvals_svc is not None and callable(
                    getattr(approvals_svc, "expire_request", None)
                ):
                    approvals_svc.expire_request(request_id, reason="审批单已重新签发")

                requested_model = str(
                    target_msg.get("modelId") or target_msg.get("sender") or ""
                ).strip()
                model_cfg: dict[str, Any] | None = None
                try:
                    model_cfg = self._resolve_model_config(
                        requested_model,
                        None,
                        ai_gateway=ai_gateway,
                        project_policy=project_policy,
                        project_models=project_models,
                    )
                except ServiceError:
                    model_cfg = None
                if model_cfg is None:
                    try:
                        model_cfg = self._resolve_model_config(
                            "",
                            None,
                            ai_gateway=ai_gateway,
                            project_policy=project_policy,
                            project_models=project_models,
                        )
                    except ServiceError:
                        model_cfg = None

                history: list[dict[str, str]] = []
                for prev in sess.get("messages", []):
                    if prev is target_msg:
                        break
                    if not isinstance(prev, dict):
                        continue
                    prev_content = str(prev.get("content") or "").strip()
                    if prev_content:
                        history.append(
                            {
                                "role": "assistant" if prev.get("role") == "assistant" else "user",
                                "sender": str(prev.get("sender") or prev.get("role") or "user"),
                                "content": prev_content,
                            }
                        )
                history = history[-10:]

                handoff_mode = bool(sess.get("handoff"))
                metadata: dict[str, Any] = {
                    "chatSessionId": sess["id"],
                    "requester": owner_user_id or "u-admin",
                    "history": history,
                    "pluginBuilderMode": (
                        False if handoff_mode else bool(sess.get("pluginBuilderMode", False))
                    ),
                }
                if handoff_mode:
                    # 重放会话与插件转交的系统执行回合同一限制：最小系统提示词 + 任务工具白名单。
                    metadata.update(
                        {
                            "systemPrompt": HANDOFF_SYSTEM_PROMPT,
                            "sopMode": False,
                            "autoMemory": False,
                            "disableSkills": True,
                            "disableMemory": True,
                            "disableSubagent": True,
                            "disableTasks": True,
                            "restrictTools": True,
                        }
                    )
                if model_cfg is not None:
                    metadata["modelConfig"] = model_cfg
                    metadata["senderName"] = str(
                        model_cfg.get("name") or model_cfg.get("modelId") or "助手"
                    )
                serialized_policy = serialize_project_policy(project_policy)
                if serialized_policy is not None:
                    metadata["projectPolicy"] = serialized_policy
                if isinstance(project_tool_scopes, dict):
                    metadata["projectToolScopes"] = copy.deepcopy(project_tool_scopes)
                if isinstance(sess.get("executionTarget"), dict):
                    metadata["executionTarget"] = copy.deepcopy(sess["executionTarget"])
                if str(sess.get("approvalPolicy") or "").strip():
                    metadata["approvalPolicy"] = str(sess["approvalPolicy"]).strip()

                replay_sess = await runner.create_session(
                    CreateSessionInput(
                        tenant_id=tenant_id or str(sess.get("tenantId") or "t-1"),
                        project_id=project_id or str(sess.get("projectId") or "proj-1"),
                        preset_id="default",
                        model_profile=str((model_cfg or {}).get("id") or "default"),
                        mcp_tools=(
                            list(sess.get("handoffTools") or []) if handoff_mode else []
                        ),
                        metadata=metadata,
                    )
                )
                if not callable(getattr(replay_sess, "register_replay_approval", None)):
                    raise ServiceError(
                        "approval_reissue_unsupported",
                        "当前执行运行时不支持内部重新发起审批",
                        http_status=501,
                    )
                reissued = replay_sess.register_replay_approval(
                    tool_name,
                    arguments,
                    display_name=display_name,
                )

            new_req_id = str(reissued["requestId"])
            expires_at = str(reissued["expiresAt"])
            ttl = int(reissued.get("ttlSeconds") or DEFAULT_APPROVAL_TTL_SECONDS)
            now_dt = datetime.now(UTC)
            server_now = str(reissued.get("serverNow") or "").strip() or now_dt.isoformat()

            target_card["approvalId"] = new_req_id
            target_card["status"] = "pending_approval"
            target_card["badge"] = "待审批"
            target_card["tool"] = tool_name
            target_card["arguments"] = arguments
            target_card["output"] = f"等待人工审批（审批单：{new_req_id}）"
            target_card["serverNow"] = server_now
            target_card["expiresAt"] = expires_at
            target_card["ttlSeconds"] = ttl
            target_card["remainingSeconds"] = ttl
            target_msg["tag"] = "待审批"
            if is_latest_assistant and reissued.get("nativeSessionId"):
                sess["nativeSessionId"] = str(reissued["nativeSessionId"])
            touch_session_updated(sess, now_dt=now_dt)

            sess_out = copy.deepcopy(sess)
            attach_session_turn_index(sess_out, sess.get("messages"))
            stamp_session_server_now(sess_out, server_now_dt=now_dt)
            return {
                "approval": {
                    "requestId": new_req_id,
                    "previousRequestId": request_id,
                    "serverNow": server_now,
                    "expiresAt": expires_at,
                    "ttlSeconds": ttl,
                    "remainingSeconds": ttl,
                    "mode": str(reissued.get("mode") or "replay"),
                },
                "assistantMessage": copy.deepcopy(target_msg),
                "session": sess_out,
            }

    async def resume_approval(
        self,
        session_id: str,
        request_id: str,
        decision: str,
        *,
        runner: AgentScopeRunner | None,
        ai_gateway: Any | None = None,
        actor: str = "u-admin",
        reason: str = "",
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        is_admin: bool = False,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
        project_tool_scopes: dict[str, Any] | None = None,
        approval_source: str = "",
        approval_meta: dict[str, Any] | None = None,
        on_accepted: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """非流式版本：把 ``resume_approval_stream`` 收齐，返回最终载荷（``on_accepted`` 原样透传）。"""
        final_payload: dict[str, Any] = {}
        async for evt in self.resume_approval_stream(
            session_id,
            request_id,
            decision,
            runner=runner,
            ai_gateway=ai_gateway,
            actor=actor,
            reason=reason,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            is_admin=is_admin,
            project_policy=project_policy,
            project_models=project_models,
            project_tool_scopes=project_tool_scopes,
            approval_source=approval_source,
            approval_meta=approval_meta,
            on_accepted=on_accepted,
        ):
            if evt.get("type") == "done":
                final_payload = {
                    "assistantMessage": evt["assistantMessage"],
                    "session": evt["session"],
                    "needsTitleSummary": bool(evt.get("needsTitleSummary", False)),
                }
        return final_payload
