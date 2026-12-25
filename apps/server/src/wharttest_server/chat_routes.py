"""Dedicated FastAPI router for LLM Chat, Context & Memory Drawer, System Prompts & Quick Chat (`/api/v1/chat/*`)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import ValidationError
from wharttest_ai.node_backend import NODE_EXECUTION_TOOL_NAMES
from wharttest_ai.plugin_builder_tools import PLUGIN_BUILDER_TOOL_NAMES
from wharttest_ai.sop import SOP_WRITE_TOOL_NAMES
from wharttest_contracts import ExecutionTarget, ProjectPolicy, ServiceError
from wharttest_services import annotate_operation
from wharttest_services.chat import resolve_session_origin
from wharttest_services.document_parser import parse_document_bytes
from wharttest_services.item_scope import is_item_visible_to
from wharttest_services.node_gateway import NODE_NOT_FOUND_CODE, node_not_found_message
from wharttest_services.notifications.events import OperationEvent

from .chat_auto_approval import auto_handle_result, wrap_stream_auto_approval
from .chat_handoff_settle import settle_handoff_for_session, settle_handoff_placeholders
from .chat_memory_harness import (
    build_pre_compact_memory_hook,
    schedule_post_turn_memory_consolidation,
)
from .chat_scope import (
    PROJECT_DELETED,
    PROJECT_REVOKED,
    ChatProjectResolution,
    build_chat_project_tool_scopes,
    enforce_pending_plugin_tool_approval,
    pin_chat_turn_project,
    pinned_chat_turn_stream,
    platform_default_context,
    resolve_chat_project,
    resolve_session_project,
)
from .chat_turn_hub import get_chat_turn_hub
from .route_models import ToggleBody

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

logger = logging.getLogger("wharttest_server.chat")

# 会话所属项目已不可用时的两条静态文案（message 会原样进操作日志，不带项目名 / ID）。
SESSION_PROJECT_REVOKED_MESSAGE = "你已无权访问该会话所属的项目，无法继续在此会话中对话；请重新加入项目或新建对话"
SESSION_PROJECT_APPROVAL_MESSAGE = (
    "待审批的工具调用所属的项目上下文已失效（项目已删除或你已无权访问），无法继续执行"
)


def build_chat_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    require_any_permission: Callable[..., None],
    request_trace_id: Callable[[Request], str],
) -> APIRouter:
    """Create routes for AgentScope chat sessions, streaming turns, tool approvals, context, memories, and prompts."""
    router = APIRouter()
    # 「待审批」通知的后台任务：留一个强引用，避免任务在 await 途中被垃圾回收（事件循环只持弱引用）。
    _approval_notify_tasks: set[asyncio.Task[None]] = set()
    # 对话回合的后台续跑与重连（WHTEST-994）：与插件 AI 任务 runner 共用同一份按 runtime 的
    # 登记表（get_chat_turn_hub），后台回合不限于聊天路由发起的——任务回合同样可被
    # turnInProgress 标记、续订阅与停止。回合由它后台驱动，HTTP 响应只是订阅者。
    turn_hub = get_chat_turn_hub(rt)
    _STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

    async def _sse(events: AsyncIterator[dict[str, Any] | None]) -> AsyncIterator[str]:
        """回合事件 → SSE；None 是心跳占位（注释行），让空闲的长连接能及时发现断开的对端。"""
        async for event in events:
            if event is None:
                yield ": keepalive\n\n"
            else:
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    def _stamp_turn_state(session: dict[str, Any]) -> None:
        """出站会话标出是否有回合正在后台生成：刷新后的页面据此决定是否续订阅（WHTEST-994）。

        只盖在出站副本上——回合进行中是进程内的瞬时状态，不进会话存储。
        """
        sid = str(session.get("id") or "")
        if sid and turn_hub.is_running(sid):
            session["turnInProgress"] = True

    def _chat_scope() -> dict[str, Any]:
        return {
            "owner_user_id": rt.core.identity.current_user_id,
            "tenant_id": rt.core.identity.current_tenant_id,
            "is_admin": "*" in rt.core.identity.permissions_set(),
        }

    def _chat_document_loader(scope: dict[str, Any]):
        """Resolve uploaded chat document refs from the base file service (owner-scoped)."""
        tenant_id = str(scope.get("tenant_id") or "t-1").strip() or "t-1"
        user_id = str(scope.get("owner_user_id") or "").strip()
        is_admin = bool(scope.get("is_admin"))

        def _load(file_id: str) -> dict[str, Any]:
            meta = rt.core.files.get_meta(file_id, tenant_id=tenant_id)
            if meta is None:
                raise ServiceError("file_not_found", "文档附件不存在或已被删除。", http_status=404)
            if not is_admin and str(meta.get("ownerUserId") or "") != user_id:
                raise ServiceError("file_not_found", "文档附件不存在或已被删除。", http_status=404)
            loaded = rt.core.files.read_file(file_id, tenant_id=tenant_id)
            if loaded is None:
                raise ServiceError("file_not_found", "文档附件不存在或已被删除。", http_status=404)
            _meta, raw = loaded
            parsed = parse_document_bytes(
                str(meta.get("filename") or "文件"),
                raw,
                str(meta.get("contentType") or ""),
            )
            return {
                "fileId": file_id,
                "name": str(meta.get("filename") or "文件"),
                "kind": parsed.kind,
                "mediaType": parsed.media_type,
                "bytes": int(meta.get("size") or len(raw)),
                "chars": parsed.chars,
                "truncated": parsed.truncated,
                "text": parsed.text,
            }

        return _load


    def _require_in_chat_approval_decision(session_id: str, scope: dict[str, Any]) -> None:
        """对话内审批的裁决门（WHTEST-1270）：审批裁决点持有者或会话主人。

        会话主人裁决的是自己这轮对话里的工具调用：普通角色没有审批中心的治理点
        （approval.decide）也必须能允许 / 拒绝 / 重签自己会话里的待审批，
        否则自己发起的工具调用永远停在「待审批」且没有审批按钮可用。
        别人的会话仍需 approval.decide；resume / reissue / stream 三条路由同一口径，
        服务端强校验，前端按钮显隐只是装配。可见性仍由 get_session(scope) 先行判定。
        """
        if rt.allowed("approval.decide"):
            return
        sess = rt.core.chat.get_session(session_id, **scope)
        owner = str(sess.get("ownerUserId") or "").strip()
        if owner and owner == str(scope.get("owner_user_id") or "").strip():
            return
        raise ServiceError(
            "approval_decide_required",
            "审批裁决需要 approval.decide 权限，或由会话主人本人操作",
            http_status=403,
        )

    def _is_main_session(session: dict[str, Any] | None) -> bool:
        return bool(
            session is not None
            and (session.get("kind") == "main" or session.get("deletable") is False)
        )

    def _decorate_session(session: dict[str, Any]) -> dict[str, Any]:
        """会话出站统一补齐 origin（主会话/用户新建为 user，主动唤醒与插件 AI 会话含存量 sourcePlugin 一律归
        system）、projectName 与 projectContext；只修饰出站副本（各读接口给的都是拷贝）。

        会话指向的项目已不可用（删除 / 被移出成员名单 / 跨租户）时，出站按**此刻有效的上下文**给：
        不带失效的 projectId（已删除的按平台层），另留 projectContext.state="deleted" / "revoked" 说明
        原属项目——前端据此不再拿失效项目去拉私有模型与上下文（WHTEST-1250）。存储里的绑定不动：
        用户重新获得项目可见性后，项目上下文自动回来。
        """
        session["origin"] = resolve_session_origin(session)
        global_default = "写操作需审批"
        try:
            cfg = rt.core.ai_gateway.get_tool_approval_rules()
            if isinstance(cfg, dict) and str(cfg.get("defaultPolicy") or "").strip():
                global_default = str(cfg["defaultPolicy"]).strip()
        except Exception:  # noqa: BLE001 - 读全局默认失败回落写操作需审批
            pass
        if global_default == "只读自动通过":
            global_default = "写操作需审批"
        override = str(session.get("approvalPolicy") or "").strip()
        session["defaultApprovalPolicy"] = global_default
        session["effectiveApprovalPolicy"] = override or global_default
        bound_pid = str(session.get("projectId") or "").strip()
        if not bound_pid:
            session["projectName"] = None
            return session
        resolved = resolve_session_project(rt, bound_pid)
        session["projectName"] = resolved.project_name or None
        if not resolved.lost:
            session["projectContext"] = resolved.payload()
            return session
        session.pop("projectId", None)
        if _is_main_session(session):
            # 主会话归属用户级：上一次的项目上下文失效就当没有，本轮按导航上下文现解析。
            return session
        if resolved.state == PROJECT_DELETED:
            session["layer"] = "platform"
        session["projectContext"] = resolved.payload()
        return session

    def _decorate_payload(payload: Any) -> Any:
        """非流式应答里的会话对象与出站会话同一口径。"""
        if isinstance(payload, dict) and isinstance(payload.get("session"), dict):
            _decorate_session(payload["session"])
        return payload

    def _with_project_context(
        ctx: dict[str, Any], resolution: ChatProjectResolution
    ) -> dict[str, Any]:
        """上下文类接口统一带项目上下文状态：面板据此区分「所属项目已删除 / 已归档」与网络故障。"""
        if resolution.has_context:
            ctx["projectContext"] = resolution.payload()
        return ctx

    def _find_visible_session(session_id: str | None, scope: dict[str, Any]) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        return next(
            (
                s
                for s in rt.core.chat._sessions
                if isinstance(s, dict)
                and s.get("id") == sid
                and rt.core.chat._session_visible(s, **scope)
            ),
            None,
        )

    def _resolve_chat_project(
        session_id: str | None,
        scope: dict[str, Any],
        *,
        requested_project_id: str | None = None,
    ) -> ChatProjectResolution:
        """一次对话请求的项目上下文：以会话自己的项目为准，客户端参数只在会话没有项目时补位。

        - 专题会话绑了项目：只用会话的项目，客户端的 currentProjectId / projectId 改不了绑。项目已被删除时
          这一轮不绑定项目、按平台层口径继续（WHTEST-1250：长任务往往活过自己的项目，不能让一轮对话
          因此 404）；项目还在但当前用户已无权时同样不绑定，能不能继续由 ``_require_project_for_turn``
          与审批路由分别判定（续聊拒绝、审批一律拒绝）。
        - 主会话归属用户级：跟随本次导航上下文，客户端带的项目已失效就当作没带，回落当前有效项目。
        - 会话还没有项目（含首条消息直接新建）：显式项目必须真实可用，否则 404 project_not_found
          （跨租户与不存在同一口径，fail-closed）；没带则用服务端当前有效项目。
        """
        existing = _find_visible_session(session_id, scope)
        req_pid = str(requested_project_id or "").strip()
        if existing is not None and not _is_main_session(existing):
            sess_pid = str(existing.get("projectId") or "").strip()
            if sess_pid:
                bound = resolve_session_project(rt, sess_pid)
                if not bound.lost:
                    return bound
                return replace(bound, policy=_platform_layer_policy())
        resolved = resolve_chat_project(rt, req_pid) if req_pid else None
        if resolved is None and existing is None and req_pid:
            # 正在新建的绑定必须真实可用：沿用身份服务的 404（不泄露存在性）。
            rt.core.identity.get_project(req_pid)
        if resolved is not None:
            return resolved
        active_pid = str(rt.effective_project_id() or "").strip()
        resolved = resolve_chat_project(rt, active_pid)
        return resolved if resolved is not None else platform_default_context()

    def _platform_layer_policy() -> ProjectPolicy:
        """平台层口径的策略 = 服务端当前有效项目的策略（与「没有项目的会话」同一口径）。

        不直接用平台默认策略：那会让只剩限制型项目的用户，借一条项目已失效的会话用上超出其现有项目的模型。
        """
        active_pid = str(rt.effective_project_id() or "").strip()
        resolved = resolve_chat_project(rt, active_pid) if active_pid else None
        return resolved.policy if resolved is not None else ProjectPolicy()

    def _require_project_for_turn(resolution: ChatProjectResolution) -> None:
        """项目还在、只是当前用户已无权：会话不能绕开项目按平台层续聊（那等于放宽项目校验）。"""
        if resolution.state == PROJECT_REVOKED:
            raise ServiceError(
                "session_project_unavailable",
                SESSION_PROJECT_REVOKED_MESSAGE,
                http_status=404,
            )

    def _require_project_for_approval(resolution: ChatProjectResolution) -> None:
        """待审批的工具调用属于创建它的那次项目上下文：上下文已失效就不再放行，更不会改投别的项目执行。"""
        if resolution.lost:
            raise ServiceError(
                "session_project_unavailable",
                SESSION_PROJECT_APPROVAL_MESSAGE,
                http_status=404,
            )

    def _resolve_chat_layer_and_project_name(
        payload: dict[str, Any],
        *,
        session_id: str | None,
        scope: dict[str, Any],
        resolution: ChatProjectResolution,
        project_tool_scopes: dict[str, Any] | None = None,
    ) -> tuple[str, str | None]:
        if resolution.lost:
            # 会话指向的项目已不可用：这一轮按平台层跑，系统提示里不再提那个项目。
            return "platform", None
        existing = _find_visible_session(session_id, scope)
        is_main = _is_main_session(existing)
        existing_layer = str((existing or {}).get("layer") or "").strip().lower()
        raw_layer = str(payload.get("layer") or "").strip().lower()
        if is_main:
            if raw_layer in ("platform", "project"):
                layer = raw_layer
            elif existing_layer in ("platform", "project"):
                layer = existing_layer
            else:
                layer = "platform"
        elif existing is not None and existing_layer in ("platform", "project"):
            layer = existing_layer
        else:
            layer = raw_layer if raw_layer in ("platform", "project") else "platform"
        if isinstance(project_tool_scopes, dict):
            cur_name = str(project_tool_scopes.get("currentProjectName") or "").strip()
            return layer, cur_name or None
        if not resolution.project_id:
            return layer, None
        return layer, resolution.project_name or None

    async def _sync_legacy_memories(tenant_id: str, user_id: str) -> None:
        if rt.core.chat._memories:
            await asyncio.to_thread(
                rt.core.agent_memory.import_legacy_chat_memories,
                rt.core.chat,
                tenant_id=tenant_id,
                user_id=user_id,
            )

    async def _safe_auto_memory_flag(tenant_id: str, user_id: str) -> bool:
        try:
            return await rt.core.agent_memory.get_auto_memory_async(tenant_id, user_id)
        except ServiceError:
            return True

    async def _safe_main_prompt(tenant_id: str, user_id: str) -> dict[str, Any]:
        try:
            return await rt.core.agent_memory.get_main_prompt_async(tenant_id, user_id)
        except ServiceError:
            return rt.core.agent_memory._serialize_main_prompt(None)

    def _is_main_session_id(session_id: str | None, scope: dict[str, Any]) -> bool:
        sess = rt.core.chat._resolve_context_session(session_id or None, **scope)
        return bool(sess and (sess.get("kind") == "main" or sess.get("deletable") is False))

    async def _load_scoped_project_models(
        layer: str, project_id: str
    ) -> list[dict[str, Any]] | None:
        """只在明确处于项目层且绑定项目 ID 时加载该项目私有模型；平台层恒为 None。"""
        if layer != "project" or not project_id:
            return None
        return await rt.core.project_config.list_project_models_runtime(
            rt.core.identity.current_tenant_id, project_id
        )

    async def _validate_chat_node_target(
        body: dict[str, Any] | None,
        *,
        session_id: str | None = None,
        scope: dict[str, Any] | None = None,
    ) -> None:
        payload = body if isinstance(body, dict) else {}
        if "executionTarget" in payload or "execution_target" in payload:
            raw_target = (
                payload["executionTarget"]
                if "executionTarget" in payload
                else payload.get("execution_target")
            )
        elif session_id and scope is not None:
            sess = next(
                (
                    s
                    for s in rt.core.chat._sessions
                    if isinstance(s, dict)
                    and s.get("id") == session_id
                    and rt.core.chat._session_visible(s, **scope)
                ),
                None,
            )
            raw_target = sess.get("executionTarget") if sess is not None else None
        else:
            raw_target = None

        if raw_target is None:
            return
        try:
            target = ExecutionTarget.model_validate(raw_target)
        except ValidationError as exc:
            raise ServiceError(
                "invalid_execution_target",
                "执行目标配置无效：mode='node' 必须显式指定 nodeId。",
                http_status=400,
            ) from exc
        if target.mode != "node":
            return
        # 指定节点运行工具只认 node.exec（执行类点，不蕴含 view；旧 node.manage 持有者已换算出本点）。
        require_permission("node.exec")
        # 节点不再绑定项目：按 tenant + item_scope（public ∪ 本人 private）收口。
        # WHTEST-1054：离线不再是发送的拒绝理由——这里只按存储核实存在性与可见性
        # （find_node_async 顺带预热网关离线档案缓存，供本轮同步装配解析）；
        # 在线状态留给节点 RPC 的 node_offline(503)，不影响正常对话。
        item = await rt.node_gateway.find_node_async(
            target.node_id, tenant_id=rt.core.identity.current_tenant_id
        )
        if item is None or not is_item_visible_to(item, user_id=rt.core.identity.current_user_id):
            raise ServiceError(
                NODE_NOT_FOUND_CODE,
                node_not_found_message(target.node_id),
                http_status=404,
            )

    def _enforce_plugin_builder_mode(
        payload: dict[str, Any],
        *,
        session_id: str | None = None,
        scope: dict[str, Any] | None = None,
    ) -> None:
        """Fail-closed server gate for `pluginBuilderMode`: OFF by default, requires `plugin.edit`."""
        explicit_specified = "pluginBuilderMode" in payload or "plugin_builder_mode" in payload
        raw_flag = (
            payload.get("pluginBuilderMode")
            if "pluginBuilderMode" in payload
            else payload.get("plugin_builder_mode", False)
        )
        if explicit_specified and bool(raw_flag):
            # 对话内的插件工坊模式归 plugin.edit（docs/PERMISSION-ACTIONS.md §4）。
            require_permission("plugin.edit")
            payload["pluginBuilderMode"] = True
            return
        if explicit_specified:
            payload["pluginBuilderMode"] = False
            return
        if session_id and scope is not None:
            existing = next((s for s in rt.core.chat._sessions if s.get("id") == session_id), None)
            if existing is not None and existing.get("pluginBuilderMode"):
                if not rt.allowed("plugin.edit"):
                    # Role lost plugin.edit after session creation -> fail-closed OFF.
                    payload["pluginBuilderMode"] = False
                else:
                    payload["pluginBuilderMode"] = True

    @router.get("/api/v1/chat/main-session")
    async def get_or_create_main_session(
        tzOffsetMinutes: int | None = None,
        summary_only: bool = False,
        summaryOnly: bool = False,
    ) -> dict[str, Any]:
        """获取或创建当前用户的不可删除主会话（每租户×用户唯一）。"""
        require_permission("project.view")
        sess, created = rt.core.chat.ensure_main_session(
            owner_user_id=rt.core.identity.current_user_id,
            tenant_id=rt.core.identity.current_tenant_id,
            project_id=rt.effective_project_id(),
            tz_offset_minutes=tzOffsetMinutes,
        )
        if created:
            try:
                await rt.persist_state_async(only="chat")
            except Exception as exc:  # noqa: BLE001 - 主会话已创建成功，落盘失败只告警（WHTEST-1003）
                logger.warning("主会话创建后 chat 状态落盘失败（%s）", type(exc).__name__)
        if summary_only or summaryOnly:
            raw_msgs = sess.get("messages") if isinstance(sess.get("messages"), list) else []
            slim = {k: v for k, v in sess.items() if k not in ("messages", "turnIndex")}
            slim["messages"] = []
            slim["totalMessages"] = len(raw_msgs)
            slim["hasMore"] = len(raw_msgs) > 0
            slim["messageCount"] = max(int(slim.get("messageCount") or 0), len(raw_msgs))
            slim.setdefault("latestTurnTitle", str(sess.get("latestTurnTitle") or ""))
            _stamp_turn_state(slim)
            return _decorate_session(slim)
        outbound = dict(sess)
        _stamp_turn_state(outbound)
        return _decorate_session(outbound)

    @router.get("/api/v1/chat/sessions")
    async def list_chat_sessions(
        keyword: str = "",
        include_image_data: bool = False,
        includeImageData: bool = False,
        tzOffsetMinutes: int | None = None,
        ensure_main: bool = False,
        ensureMain: bool = False,
        summary_only: bool = False,
        summaryOnly: bool = False,
    ) -> dict[str, Any]:
        require_permission("project.view")
        scope = _chat_scope()
        want_data = bool(include_image_data or includeImageData)
        want_main = bool(ensure_main or ensureMain)
        want_summary = bool(summary_only or summaryOnly)
        created_main = False
        if want_main:
            _, created_main = rt.core.chat.ensure_main_session(
                owner_user_id=scope["owner_user_id"],
                tenant_id=scope["tenant_id"],
                project_id=rt.effective_project_id(),
                tz_offset_minutes=tzOffsetMinutes,
            )
            if created_main:
                try:
                    await rt.persist_state_async(only="chat")
                except Exception as exc:  # noqa: BLE001 - 主会话已创建成功，落盘失败只告警（WHTEST-1003）
                    logger.warning("主会话创建后 chat 状态落盘失败（%s）", type(exc).__name__)
        listing = await rt.core.chat.list_sessions_async(
            keyword=keyword,
            runner=rt.agent_runner,
            include_image_data=want_data,
            tz_offset_minutes=tzOffsetMinutes,
            ensure_main=False,
            summary_only=want_summary,
            **scope,
        )
        for item in listing.get("items") or []:
            if isinstance(item, dict):
                _decorate_session(item)
                _stamp_turn_state(item)
        return listing

    @router.post("/api/v1/chat/sessions")
    async def create_chat_session(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        payload = dict(body)
        _enforce_plugin_builder_mode(payload)
        req_pid = str(payload.get("currentProjectId") or payload.get("projectId") or "").strip()
        if req_pid:
            rt.core.identity.get_project(req_pid)
            active_pid = req_pid
        elif str(payload.get("layer") or "").strip().lower() == "platform":
            # 平台层新建对话不绑定任何项目（WHTEST-1306）：服务端当前项目指针（最近进入的项目）只在
            # 项目层用作新会话归属，显式的平台层创建即使指针还指着最近项目也保持无项目归属。
            active_pid = None
        else:
            active_pid = rt.effective_project_id()
        await _validate_chat_node_target(payload)
        return _decorate_session(
            rt.core.chat.create_session(
                payload,
                owner_user_id=rt.core.identity.current_user_id,
                tenant_id=rt.core.identity.current_tenant_id,
                project_id=active_pid,
            )
        )

    @router.get("/api/v1/chat/sessions/{session_id}")
    async def get_chat_session(
        session_id: str,
        include_image_data: bool = False,
        includeImageData: bool = False,
        tzOffsetMinutes: int | None = None,
        limit: int | None = None,
        before_id: str | None = None,
        beforeId: str | None = None,
        until_id: str | None = None,
        untilId: str | None = None,
    ) -> dict[str, Any]:
        require_permission("project.view")
        scope = _chat_scope()
        want_data = bool(include_image_data or includeImageData)
        cursor = before_id if before_id is not None else beforeId
        target_until = until_id if until_id is not None else untilId
        detail = _decorate_session(
            await rt.core.chat.get_session_async(
                session_id,
                runner=rt.agent_runner,
                include_image_data=want_data,
                tz_offset_minutes=tzOffsetMinutes,
                limit=limit,
                before_id=cursor,
                until_id=target_until,
                **scope,
            )
        )
        _stamp_turn_state(detail)
        return detail

    @router.get("/api/v1/chat/sessions/{session_id}/tasks")
    async def get_chat_session_tasks(session_id: str) -> dict[str, Any]:
        """读取会话级 AgentScope 任务看板（实时内存态优先，回落 PG core_chat_session_tasks）。"""
        from wharttest_ai import hydrate_tasks, summarize_tasks

        require_permission("project.view")
        scope = _chat_scope()
        await rt.core.chat.get_session_async(session_id, limit=0, **scope)
        tenant_id = str(scope.get("tenant_id") or "").strip() or "t-1"

        tasks: list[dict[str, Any]] | None = None
        sessions_map = getattr(rt.agent_runner, "_sessions", None)
        if isinstance(sessions_map, dict):
            for ag_sess in reversed(list(sessions_map.values())):
                try:
                    t_id, s_id = ag_sess._task_storage_key()
                    if t_id == tenant_id and s_id == session_id:
                        live = ag_sess.current_tasks
                        if live:
                            tasks = live
                            break
                except Exception:  # noqa: BLE001 - 单条内存会话探测失败不影响回落读库
                    continue
        if tasks is None:
            tasks = await rt.core.chat_session_tasks.get_tasks_async(tenant_id, session_id)
        summary = summarize_tasks(hydrate_tasks(tasks))
        return {
            "sessionId": session_id,
            "tasks": tasks,
            "summary": {
                "total": summary["total"],
                "pending": summary["pending"],
                "inProgress": summary["inProgress"],
                "completed": summary["completed"],
                "blocked": summary["blocked"],
                "actionableCount": summary["actionableCount"],
            },
        }

    @router.get("/api/v1/chat/sessions/{session_id}/subagents")
    async def list_chat_session_subagents(session_id: str) -> dict[str, Any]:
        """读取会话级子智能体运行列表与状态摘要（活跃进程内存态 + PG core_chat_subagent_runs）。"""
        require_permission("project.view")
        scope = _chat_scope()
        await rt.core.chat.get_session_async(session_id, limit=0, **scope)
        tenant_id = str(scope.get("tenant_id") or "").strip() or "t-1"
        return await rt.core.chat_subagent_runs.list_runs_async(tenant_id, session_id)

    @router.get("/api/v1/chat/sessions/{session_id}/subagents/{run_id}")
    async def get_chat_session_subagent_detail(session_id: str, run_id: str) -> dict[str, Any]:
        """读取单次子智能体执行的完整内部对话轨迹（思考 / 工具调用与出参 / 正文 / 告警）。"""
        require_permission("project.view")
        scope = _chat_scope()
        await rt.core.chat.get_session_async(session_id, limit=0, **scope)
        tenant_id = str(scope.get("tenant_id") or "").strip() or "t-1"
        run = await rt.core.chat_subagent_runs.get_run_async(tenant_id, session_id, run_id)
        if run is None:
            raise ServiceError("subagent_run_not_found", "子智能体执行记录不存在。", http_status=404)
        return {"sessionId": session_id, "run": run}

    @router.get("/api/v1/chat/sessions/{session_id}/images/{image_id}")
    async def get_chat_session_image(session_id: str, image_id: str) -> Response:
        require_permission("project.view")
        scope = _chat_scope()
        media_type, raw_bytes = await rt.core.chat.get_session_image_async(
            session_id,
            image_id,
            **scope,
        )
        return Response(
            content=raw_bytes,
            media_type=media_type,
            headers={
                "Cache-Control": "private, max-age=86400, immutable",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'",
            },
        )

    @router.patch("/api/v1/chat/sessions/{session_id}")
    async def rename_chat_session(session_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """重命名会话；请求体带 `model` 键时同时持久化所选对话模型（WHTEST-707：选中即写，刷新后恢复）。"""
        require_permission("project.view")
        return _decorate_session(rt.core.chat.rename_session(session_id, body, **_chat_scope()))

    @router.delete("/api/v1/chat/sessions/{session_id}")
    async def delete_chat_session(session_id: str) -> dict[str, Any]:
        require_permission("project.view")
        scope = _chat_scope()
        res = await rt.core.chat.delete_session_async(session_id, **scope)
        tenant_id = str(scope.get("tenant_id") or "").strip() or "t-1"
        await rt.core.chat_session_tasks.delete_tasks_async(tenant_id, session_id)
        await rt.core.chat_subagent_runs.delete_session_runs_async(tenant_id, session_id)
        return res

    @router.post("/api/v1/chat/sessions/{session_id}/read")
    async def mark_chat_session_read(session_id: str) -> dict[str, Any]:
        """把当前用户可见的任意会话（含系统执行会话）未读清零；他人 / 不存在一律 404。

        与 ``POST /chat/main-session/read`` 同口径：有变化才落 ``chat`` 快照并广播 ``unread_updated`` 给其它标签页。
        """
        require_permission("project.view")
        scope = _chat_scope()
        res = rt.core.chat.mark_session_read(session_id, **scope)
        if res["changed"]:
            try:
                await rt.persist_state_async(only="chat")
            except Exception as exc:  # noqa: BLE001 - 未读已清零成功，落盘失败只告警（WHTEST-1003）
                logger.warning("会话未读清零后 chat 状态落盘失败（%s）", type(exc).__name__)
            rt.chat_events.publish(
                scope["tenant_id"],
                scope["owner_user_id"],
                "unread_updated",
                {"sessionId": session_id, "unreadCount": 0},
            )
        return _decorate_session(res["session"])

    @router.post("/api/v1/chat/sessions/{session_id}/summarize-title")
    async def summarize_chat_session_title(
        session_id: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        require_permission("project.view")
        scope = _chat_scope()
        resolution = _resolve_chat_project(session_id, scope)
        project_id, project_policy = resolution.project_id, resolution.policy
        sess_layer, _ = _resolve_chat_layer_and_project_name(
            {}, session_id=session_id, scope=scope, resolution=resolution
        )
        project_models = await _load_scoped_project_models(sess_layer, project_id)
        only_if_pending = bool(body and (body.get("onlyIfPending") or body.get("only_if_pending")))
        if not only_if_pending:
            return await rt.core.chat.summarize_session_title(
                session_id,
                runner=rt.agent_runner,
                ai_gateway=rt.core.ai_gateway,
                project_id=project_id,
                project_policy=project_policy,
                project_models=project_models,
                **scope,
            )

        rt.core.chat.get_session(session_id, **scope)
        existing = rt._title_summary_tasks.get(session_id)
        if existing is not None and not existing.done():
            return await asyncio.shield(existing)

        async def _run_pending_summary() -> dict[str, Any]:
            try:
                return await rt.core.chat.summarize_session_title(
                    session_id,
                    runner=rt.agent_runner,
                    ai_gateway=rt.core.ai_gateway,
                    project_id=project_id,
                    project_policy=project_policy,
                    project_models=project_models,
                    only_if_pending=True,
                    **scope,
                )
            finally:
                try:
                    await rt.persist_state_async()
                except Exception as exc:  # noqa: BLE001 - 标题总结后台任务落盘失败不覆盖任务结果
                    logger.warning("标题总结后持久化状态失败：%s", exc)

        task = asyncio.create_task(_run_pending_summary())
        rt._title_summary_tasks[session_id] = task
        task.add_done_callback(
            lambda done_task: rt._title_summary_tasks.pop(session_id, None)
            if rt._title_summary_tasks.get(session_id) is done_task
            else None
        )
        return await asyncio.shield(task)

    @router.post("/api/v1/chat/sessions/{session_id}/messages")
    async def send_chat_message(session_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        scope = _chat_scope()
        payload = dict(body)
        _enforce_plugin_builder_mode(payload, session_id=session_id, scope=scope)
        payload.setdefault("sender", rt.core.identity.current_display_name or "我")
        req_pid = str(payload.get("currentProjectId") or payload.get("projectId") or "").strip() or None
        resolution = _resolve_chat_project(session_id, scope, requested_project_id=req_pid)
        _require_project_for_turn(resolution)
        project_id, project_policy = resolution.project_id, resolution.policy
        project_tool_scopes = build_chat_project_tool_scopes(
            rt,
            payload=payload,
            fallback_project_id=project_id,
            neutral=resolution.lost,
        )
        layer, project_name = _resolve_chat_layer_and_project_name(
            payload,
            session_id=session_id,
            scope=scope,
            resolution=resolution,
            project_tool_scopes=project_tool_scopes,
        )
        await _validate_chat_node_target(
            payload,
            session_id=session_id,
            scope=scope,
        )
        project_models = await _load_scoped_project_models(layer, project_id)
        await _sync_legacy_memories(scope["tenant_id"], scope["owner_user_id"])
        auto_memory = await _safe_auto_memory_flag(scope["tenant_id"], scope["owner_user_id"])
        # 对话内保存流程的工具：拿得到「新建」或「修改」任一按钮才挂载；真正落笔前在审批留痕处按创建 / 修改分别判。
        allow_sop_write = bool(rt.allowed("sop.create") or rt.allowed("sop.edit"))
        use_agentic_memory = getattr(rt.agent_runner, "agent_memory", None) is not None
        fallback_memories: list[dict[str, Any]] | None = None
        if not use_agentic_memory:
            try:
                mem_res = await rt.core.agent_memory.list_memories_async(
                    tenant_id=scope["tenant_id"],
                    user_id=scope["owner_user_id"],
                )
                fallback_memories = list(mem_res.get("items") or [])
            except ServiceError:
                fallback_memories = None
        is_main = _is_main_session_id(session_id, scope)
        main_prompt = (
            await _safe_main_prompt(scope["tenant_id"], scope["owner_user_id"])
            if is_main
            else None
        )
        req_model = str(payload.get("model") or "").strip() or None
        pre_compact_hook = build_pre_compact_memory_hook(
            rt,
            session_id=session_id,
            scope=scope,
            tenant_id=scope["tenant_id"],
            user_id=scope["owner_user_id"],
            project_id=project_id,
            project_policy=project_policy,
            project_models=project_models,
            preferred_model=req_model,
            auto_memory=auto_memory,
            is_main=is_main,
        )
        # 会话钉住项目（t-1011）：本轮解析出的会话项目（专题/新建会话 = 创建时绑定项目；
        # 主会话沿用动态跟随；存量无绑定回落动态解析）钉进本轮任务上下文，
        # 供领域工具在工具调用时优先按会话项目解析，不被用户切换当前项目带动。
        with pin_chat_turn_project(project_id):
            result = await rt.core.chat.send_message(
                session_id,
                payload,
                runner=rt.agent_runner,
                ai_gateway=rt.core.ai_gateway,
                sops=rt.core.sops,
                project_id=project_id,
                project_name=project_name,
                project_policy=project_policy,
                project_models=project_models,
                project_tool_scopes=project_tool_scopes,
                layer=layer,
                auto_memory=auto_memory,
                allow_sop_write=allow_sop_write,
                use_agentic_memory=use_agentic_memory,
                fallback_memories=fallback_memories,
                main_prompt=main_prompt,
                pre_compact_hook=pre_compact_hook,
                document_loader=_chat_document_loader(scope),
                **scope,
            )
            # 工具审批的自动执行同样属于本轮：留在钉定上下文内执行，项目解析不被切换带动。
            result = await auto_handle_result(
                result,
                rt=rt,
                session_id=session_id,
                scope=scope,
                project_id=project_id,
                project_policy=project_policy,
                project_models=project_models,
                project_tool_scopes=project_tool_scopes,
                enforce_allow_permissions=lambda request_id: _enforce_approval_execution_permissions(
                    session_id,
                    request_id,
                    scope=scope,
                    project_policy=project_policy,
                    project_tool_scopes=project_tool_scopes,
                ),
            )
        # 非流式应答里的待审批卡片同样要提醒：不能只有走事件流的页面才收得到。
        for card in _pending_approval_cards(result):
            _notify_approval_requested(
                str(card.get("approvalId") or ""),
                str(card.get("name") or ""),
                session_id=session_id,
                scope=scope,
            )
        schedule_post_turn_memory_consolidation(
            rt,
            session_id=session_id,
            scope=scope,
            tenant_id=scope["tenant_id"],
            user_id=scope["owner_user_id"],
            project_id=project_id,
            project_policy=project_policy,
            project_models=project_models,
            preferred_model=req_model,
            auto_memory=auto_memory,
        )
        return _decorate_payload(result)

    @router.post("/api/v1/chat/sessions/{session_id}/messages/stream")
    async def stream_chat_message(session_id: str, body: dict[str, Any]) -> StreamingResponse:
        require_permission("project.view")
        scope = _chat_scope()
        payload = dict(body)
        req_pid = str(payload.get("currentProjectId") or payload.get("projectId") or "").strip() or None
        resolution = _resolve_chat_project(session_id, scope, requested_project_id=req_pid)
        _require_project_for_turn(resolution)
        project_id, project_policy = resolution.project_id, resolution.policy
        project_tool_scopes = build_chat_project_tool_scopes(
            rt,
            payload=payload,
            fallback_project_id=project_id,
            neutral=resolution.lost,
        )
        layer, project_name = _resolve_chat_layer_and_project_name(
            payload,
            session_id=session_id,
            scope=scope,
            resolution=resolution,
            project_tool_scopes=project_tool_scopes,
        )
        _enforce_plugin_builder_mode(payload, session_id=session_id, scope=scope)
        await _validate_chat_node_target(
            payload,
            session_id=session_id,
            scope=scope,
        )
        # 若请求了已有但无权限的会话 ID，在进入 StreamingResponse 前即返回 404。
        if any(s["id"] == session_id for s in rt.core.chat._sessions):
            rt.core.chat.get_session(session_id, **scope)
        payload.setdefault("sender", rt.core.identity.current_display_name or "我")
        project_models = await _load_scoped_project_models(layer, project_id)
        await _sync_legacy_memories(scope["tenant_id"], scope["owner_user_id"])
        auto_memory = await _safe_auto_memory_flag(scope["tenant_id"], scope["owner_user_id"])
        # 对话内保存流程的工具：拿得到「新建」或「修改」任一按钮才挂载；真正落笔前在审批留痕处按创建 / 修改分别判。
        allow_sop_write = bool(rt.allowed("sop.create") or rt.allowed("sop.edit"))
        use_agentic_memory = getattr(rt.agent_runner, "agent_memory", None) is not None
        fallback_memories: list[dict[str, Any]] | None = None
        if not use_agentic_memory:
            try:
                mem_res = await rt.core.agent_memory.list_memories_async(
                    tenant_id=scope["tenant_id"],
                    user_id=scope["owner_user_id"],
                )
                fallback_memories = list(mem_res.get("items") or [])
            except ServiceError:
                fallback_memories = None

        is_main = _is_main_session_id(session_id, scope)
        main_prompt = (
            await _safe_main_prompt(scope["tenant_id"], scope["owner_user_id"])
            if is_main
            else None
        )
        req_model = str(payload.get("model") or "").strip() or None
        pre_compact_hook = build_pre_compact_memory_hook(
            rt,
            session_id=session_id,
            scope=scope,
            tenant_id=scope["tenant_id"],
            user_id=scope["owner_user_id"],
            project_id=project_id,
            project_policy=project_policy,
            project_models=project_models,
            preferred_model=req_model,
            auto_memory=auto_memory,
            is_main=is_main,
        )
        # 会话钉住项目（t-1011）：流式回合由后台任务驱动（工具调用发生在后台任务的
        # __anext__ 期间），因此事件源逐次取事件时在当前驱动任务里重钉本轮会话项目，
        # 领域工具解析项目时优先读会话绑定项目，不被用户切换当前项目带动。
        raw_stream = rt.core.chat.stream_message(
            session_id,
            payload,
            runner=rt.agent_runner,
            ai_gateway=rt.core.ai_gateway,
            sops=rt.core.sops,
            project_id=project_id,
            project_name=project_name,
            project_policy=project_policy,
            project_models=project_models,
            project_tool_scopes=project_tool_scopes,
            layer=layer,
            auto_memory=auto_memory,
            allow_sop_write=allow_sop_write,
            use_agentic_memory=use_agentic_memory,
            fallback_memories=fallback_memories,
            main_prompt=main_prompt,
            pre_compact_hook=pre_compact_hook,
            document_loader=_chat_document_loader(scope),
            **scope,
        )
        auto_stream = wrap_stream_auto_approval(
            raw_stream,
            rt=rt,
            session_id=session_id,
            scope=scope,
            project_id=project_id,
            project_policy=project_policy,
            project_models=project_models,
            project_tool_scopes=project_tool_scopes,
            enforce_allow_permissions=lambda request_id: _enforce_approval_execution_permissions(
                session_id,
                request_id,
                scope=scope,
                project_policy=project_policy,
                project_tool_scopes=project_tool_scopes,
            ),
        )
        source = pinned_chat_turn_stream(
            _observed(auto_stream, session_id=session_id, scope=scope),
            project_id=project_id,
        )

        async def _turn_finished(_turn: Any) -> None:
            # 回合真正结束时才做回合后收尾（客户端断开不再等于回合结束，WHTEST-994）。
            # 插件转交会话的占位行收口必须先行：它直接决定来源插件页面的「AI 拆解中 / 生成中」
            # 徽标能否回落，而落盘要排运行时全局持久化锁，库慢或队列深时是分钟级（2026-12-23
            # QA 实测：面板停止后需求拆分等 AI 生成状态长时间不收敛）。落盘只是迟到簿记。
            schedule_post_turn_memory_consolidation(
                rt,
                session_id=session_id,
                scope=scope,
                tenant_id=scope["tenant_id"],
                user_id=scope["owner_user_id"],
                project_id=project_id,
                project_policy=project_policy,
                project_models=project_models,
                preferred_model=req_model,
                auto_memory=auto_memory,
            )
            # 插件转交会话：回合一结束就收口它在来源插件里登记的占位行（被停止 / 出错 / 没执行
            # 任务就结束）——「AI 拆解中 / AI 审核中 / 生成中」不再等 150 秒租期。停在工具审批上
            # 的回合不算结束（工具还没执行），由续跑的那一段收口。
            await settle_handoff_for_session(
                rt,
                session_id=session_id,
                scope=scope,
                turn=_turn,
            )
            try:
                await rt.persist_state_async()
            except Exception as exc:  # noqa: BLE001 - SSE 流结束后的兜底落盘不可打断流收尾
                logger.warning("对话流结束后持久化状态失败：%s", exc)

        def _stopped_snapshot() -> dict[str, Any]:
            try:
                return {
                    "session": _decorate_session(rt.core.chat.get_session(session_id, **scope))
                }
            except ServiceError:
                return {}

        # 首个事件仍在请求里等：准备阶段的错误照旧在进入流式响应前返回；从首个事件起，
        # 回合由后台任务驱动——浏览器刷新 / 断连只摘掉这一个订阅者，生成不停（WHTEST-994）。
        # 若用户在等待首个事件期间就点停止/断连（CancelledError 发生在 turn 入表前），
        # on_finished 不会被 turn_hub 调用——这里必须后台补一次 stopped 收口，否则
        # 「对话已暂停」但来源插件的 split_job / casegen_job 会一直卡在「进行中」等租期。
        try:
            turn = await turn_hub.start(
                session_id,
                source,
                on_finished=_turn_finished,
                stopped_payload=_stopped_snapshot,
            )
        except asyncio.CancelledError:
            _schedule_handoff_stop_settle(session_id, scope)
            raise
        return StreamingResponse(
            _sse(turn_hub.subscribe(turn)),
            media_type="text/event-stream",
            headers=_STREAM_HEADERS,
        )

    @router.get("/api/v1/chat/sessions/{session_id}/stream")
    async def resume_chat_turn_stream(
        session_id: str, fromSeq: int = 0, from_seq: int = 0
    ) -> StreamingResponse:
        """续订阅会话当前回合（WHTEST-994）：先回放 seq > fromSeq 的事件，再跟随实时事件直到终态。

        页面刷新 / 连接中断后据此接回同一条流，已生成部分不丢、不重、不乱序；没有进行中（或刚结束）
        的回合时只回一条 idle——完整回复已在会话详情里。可见性与读会话同一口径。
        """
        require_permission("project.view")
        scope = _chat_scope()
        rt.core.chat.get_session(session_id, **scope)
        turn = turn_hub.resumable(session_id)
        if turn is None:

            async def _idle() -> AsyncIterator[dict[str, Any] | None]:
                yield {"type": "idle", "seq": 0}

            return StreamingResponse(
                _sse(_idle()), media_type="text/event-stream", headers=_STREAM_HEADERS
            )
        return StreamingResponse(
            _sse(turn_hub.subscribe(turn, from_seq=max(0, max(fromSeq, from_seq)))),
            media_type="text/event-stream",
            headers=_STREAM_HEADERS,
        )

    @router.post("/api/v1/chat/sessions/{session_id}/stop")
    async def stop_chat_turn(session_id: str) -> dict[str, Any]:
        """停止会话正在后台生成的回合（WHTEST-994）。

        生成不再跟随连接，用户点「停止」必须显式告诉服务端：取消后台回合、把已生成内容落成「已停止」，
        所有订阅者收到 stopped 终态。若当前已无在表回合（例如停在首个事件返回前、停在审批等待期、
        或页面刷新后补停），对转交会话仍立即收口来源插件的占位行。
        """
        require_permission("project.view")
        scope = _chat_scope()
        session = rt.core.chat.get_session(session_id, **scope)
        stopped = await turn_hub.stop(session_id)
        if not stopped and isinstance(session, dict) and session.get("handoff"):
            await settle_handoff_placeholders(rt, session=session, terminal="stopped")
        return {"stopped": stopped}

    def _schedule_handoff_stop_settle(session_id: str, scope: dict[str, Any]) -> None:
        """等待首个事件时请求被取消（turn 尚未入 turn_hub）：后台立即收口转交占位行。"""
        try:
            session = rt.core.chat.get_session(session_id, **scope)
        except Exception:  # noqa: BLE001 - 会话已不存在，无需收口
            return
        if not isinstance(session, dict) or not session.get("handoff"):
            return
        try:
            task = asyncio.get_running_loop().create_task(
                settle_handoff_placeholders(rt, session=session, terminal="stopped")
            )
        except RuntimeError:
            return
        _approval_notify_tasks.add(task)
        task.add_done_callback(_approval_notify_tasks.discard)

    def _annotate_approval(request: Request, decision: str, reason: str) -> None:
        """对话内的工具审批：请求体按"对话内容"被整体省略，审批结论与理由走变更摘要进入 detail.changes。"""
        annotate_operation(request.scope, decision=decision[:20], reason=reason[:300])

    async def _notify_tool_approval(decision: str, *, request: Request) -> None:
        """对话工具审批决定的通知事件（服务 · 通知管理）。

        由两条审批路由在「平台已接受这次决定」时显式触发，不再挂在中间件的请求结束钩子上：
        流式响应要等整轮对话结束请求才算完，客户端中途断开时事件不会触发，而工具早已开始执行。
        通知是旁路能力：任何失败只告警，不影响审批本身。
        """
        try:
            await rt.core.notifications.emit_async(
                key="tool_approval.decided",
                tenant_id=rt.core.identity.current_tenant_id,
                actor_id=rt.core.identity.current_user_id,
                actor_name=rt.core.identity.current_display_name,
                facts={"decision": "rejected" if decision == "deny" else "approved"},
                trace_id=request_trace_id(request),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("工具审批事件通知失败，已忽略（%s）", type(exc).__name__)

    def _pending_approval_cards(payload: Any, *, depth: int = 0) -> list[dict[str, Any]]:
        """非流式应答里的「待审批」工具卡片。只认卡片形态（status / approvalId），不猜别的字段。

        审批决定路由的最终载荷里同一张卡片出现在 assistantMessage 与 session.messages 两层
        （后者深一层），深度上限给到 6；同一 requestId 重复扫到由通知服务的幂等键去重。
        """
        if depth > 6:
            return []
        if isinstance(payload, dict):
            if payload.get("status") == "pending_approval" and payload.get("approvalId"):
                return [payload]
            found: list[dict[str, Any]] = []
            for value in payload.values():
                found.extend(_pending_approval_cards(value, depth=depth + 1))
            return found
        if isinstance(payload, list):
            found = []
            for value in payload:
                found.extend(_pending_approval_cards(value, depth=depth + 1))
            return found
        return []

    def _notify_approval_requested(
        request_id: str,
        tool_name: str,
        *,
        session_id: str,
        scope: dict[str, Any],
    ) -> None:
        """对话工具「待审批」的个人通知（NOTIFICATIONS.md §12.4）。

        发给会话的主人（发起人默认收），链接直达该会话。放到后台任务里做，不拖慢事件流；
        通知是旁路能力，任何失败只告警，不影响审批本身。身份信息在请求上下文里先取好再进任务。
        """
        request_id = request_id.strip()
        if not request_id:
            return
        tenant_id = str(scope.get("tenant_id") or "t-1")
        try:
            session = rt.core.chat.get_session(session_id, **scope)
        except Exception:  # noqa: BLE001 - 会话标题只是锦上添花，取不到就只显示事件名
            session = None
        session_data = session if isinstance(session, dict) else {}
        title = str(session_data.get("title") or "")
        # 收件人按会话的真实主人算（§12.4「发给会话的主人」）：管理员经 is_admin 作用域代操作
        # 成员的会话时，scope 里的请求者是管理员自己，actor_id 跟着请求者走就会把提醒
        # 发进管理员收件箱而主人收不到。个人路由默认收 actor，所以这里 actor_id 取主人
        # （ownerUserId 取不到再回落 scope 的 owner_user_id）；主人是否在册不在校验，
        # 个人路由发不出时会自己跳过。显示名查主人的，查不到留空。
        owner_id = str(session_data.get("ownerUserId") or scope.get("owner_user_id") or "").strip()
        owner_name = (
            str(rt.core.identity.display_name_of("user", owner_id) or "") if owner_id else ""
        )
        tool = tool_name.strip()
        # 项目上下文跟会话走，不跟请求者走：管理员代操作时，请求里解析出的是管理员的当前
        # 项目，主人对它未必可见，个人路由按项目可见性过滤会把主人滤掉。会话自带 projectId
        # 才带项目；平台层会话不带（§12.2：无项目的业务事件只发发起人）。
        project = str(session_data.get("projectId") or "")

        async def _emit() -> None:
            try:
                await rt.core.notifications.submit_event_async(
                    OperationEvent(
                        key="tool_approval.requested",
                        tenant_id=tenant_id,
                        actor_id=owner_id,
                        actor_name=owner_name,
                        target_id=session_id,
                        target_name=title,
                        facts={"tool": tool} if tool else {},
                        project_id=project,
                        link=f"/app/chat?session={quote(session_id, safe='')}",
                        instance_key=f"approval:{request_id}",
                    )
                )
            except Exception as exc:  # noqa: BLE001 - 通知失败不能影响审批
                logger.warning("工具待审批通知失败，已忽略（%s）", type(exc).__name__)

        try:
            task = asyncio.get_running_loop().create_task(_emit())
        except RuntimeError:
            return
        _approval_notify_tasks.add(task)
        task.add_done_callback(_approval_notify_tasks.discard)

    def _observed(
        stream: AsyncIterator[Any], *, session_id: str, scope: dict[str, Any]
    ) -> AsyncIterator[Any]:
        """逐事件旁路：事件流里出现「待审批」就给会话主人发个人通知；done 里的会话按出站口径补齐。

        事件本身原样往下传。
        """

        async def _wrapped() -> AsyncIterator[Any]:
            async for event in stream:
                if isinstance(event, dict) and event.get("type") == "done":
                    _decorate_payload(event)
                if isinstance(event, dict) and event.get("type") == "approval_requested":
                    approval = event.get("approval")
                    if isinstance(approval, dict):
                        _notify_approval_requested(
                            str(approval.get("requestId") or ""),
                            str(approval.get("displayName") or approval.get("tool") or ""),
                            session_id=session_id,
                            scope=scope,
                        )
                yield event

        return _wrapped()

    async def _enforce_approval_execution_permissions(
        session_id: str,
        request_id: str,
        *,
        scope: dict[str, Any],
        project_policy: ProjectPolicy,
        project_tool_scopes: dict[str, Any] | None = None,
    ) -> None:
        """Re-verify plugin.edit (plugin builder), per-project plugin tool policy, node.exec, and live node allowlist."""
        sess = rt.core.chat._find_session(session_id, **scope)
        ag_session = (
            rt.agent_runner.find_session_by_approval(request_id)
            if hasattr(rt.agent_runner, "find_session_by_approval")
            else None
        )
        ag_meta = getattr(getattr(ag_session, "input", None), "metadata", None) or {}
        tool_info = (
            ag_session.get_pending_approval_tool_info(request_id)
            if ag_session is not None and hasattr(ag_session, "get_pending_approval_tool_info")
            else None
        )
        target_card = next(
            (
                tc
                for msg in reversed(sess.get("messages", []))
                if isinstance(msg, dict) and msg.get("role") == "assistant"
                for tc in (msg.get("toolCalls") or [])
                if isinstance(tc, dict) and tc.get("approvalId") == request_id
            ),
            None,
        )
        tool_name = str(
            (tool_info or {}).get("toolName")
            or (target_card or {}).get("tool")
            or ""
        ).strip()
        tool_args = (
            (tool_info or {}).get("arguments")
            if isinstance((tool_info or {}).get("arguments"), dict)
            else ((target_card or {}).get("arguments") if isinstance((target_card or {}).get("arguments"), dict) else None)
        )

        needs_plugin_manage = (
            bool(sess.get("pluginBuilderMode"))
            or bool(ag_meta.get("pluginBuilderMode"))
            or tool_name in PLUGIN_BUILDER_TOOL_NAMES
        )
        if needs_plugin_manage:
            require_permission("plugin.edit")
        if tool_name in SOP_WRITE_TOOL_NAMES:
            # 对话内保存流程按工具参数分创建 / 修改（docs/PERMISSION-ACTIONS.md §4）：带 sopId 是修改。
            sop_id = str((tool_args or {}).get("sopId") or "").strip()
            require_permission("sop.edit" if sop_id else "sop.create")

        if project_tool_scopes is not None and tool_name:
            enforce_pending_plugin_tool_approval(
                rt,
                tool_name=tool_name,
                arguments=tool_args,
                project_tool_scopes=project_tool_scopes,
            )

        raw_target = (
            ag_meta.get("executionTarget")
            if "executionTarget" in ag_meta
            else sess.get("executionTarget")
        )
        if raw_target is not None:
            await _validate_chat_node_target(
                {"executionTarget": raw_target},
                session_id=session_id,
                scope=scope,
            )
        elif tool_name in NODE_EXECUTION_TOOL_NAMES:
            # WHTEST-1049：未显式指定节点时，节点工具绑定在自动选择的在线节点上（无
            # executionTarget 上下文）。以审批留痕里的 serverId（即 nodeId）为唯一目标事实：
            # 在线才放行，并把它钉进本审批会话 metadata 后再续跑，保证被批准的命令落在
            # 同一台宿主机；离线 / 无留痕一律 fail-closed 拒绝，绝不换机执行。
            # 自动选择节点同按 node.exec 判（执行类点；旧 node.manage 持有者已换算出本点）。
            require_permission("node.exec")
            if ag_session is not None:
                pinned_id = str((tool_info or {}).get("serverId") or "").strip()
                live = (
                    rt.node_gateway.get_node(
                        pinned_id, tenant_id=rt.core.identity.current_tenant_id
                    )
                    if pinned_id
                    else None
                )
                if live is None:
                    raise ServiceError(
                        "node_offline",
                        "自动选择的执行节点已离线，无法续跑该审批；请上线节点后重试。",
                        http_status=503,
                    )
                if not is_item_visible_to(
                    {"scope": live.scope, "ownerUserId": live.owner_user_id},
                    user_id=rt.core.identity.current_user_id,
                ):
                    raise ServiceError(
                        NODE_NOT_FOUND_CODE,
                        node_not_found_message(pinned_id),
                        http_status=404,
                    )
                ag_metadata = getattr(getattr(ag_session, "input", None), "metadata", None)
                if isinstance(ag_metadata, dict):
                    ag_metadata["executionTarget"] = {"mode": "node", "nodeId": pinned_id}

    @router.post("/api/v1/chat/sessions/{session_id}/approvals/{request_id}/reissue")
    async def reissue_chat_approval(
        session_id: str, request_id: str, request: Request
    ) -> dict[str, Any]:
        _annotate_approval(request, "reissue", "")
        scope = _chat_scope()
        _require_in_chat_approval_decision(session_id, scope)
        resolution = _resolve_chat_project(session_id, scope)
        _require_project_for_approval(resolution)
        project_id, project_policy = resolution.project_id, resolution.policy
        sess_layer, _ = _resolve_chat_layer_and_project_name(
            {}, session_id=session_id, scope=scope, resolution=resolution
        )
        project_models = await _load_scoped_project_models(sess_layer, project_id)
        project_tool_scopes = build_chat_project_tool_scopes(
            rt,
            fallback_project_id=project_id,
            neutral=resolution.lost,
        )
        await _enforce_approval_execution_permissions(
            session_id,
            request_id,
            scope=scope,
            project_policy=project_policy,
            project_tool_scopes=project_tool_scopes,
        )
        # 会话钉住项目（t-1011）：重签后的审批重放同样按本轮解析出的会话项目钉住。
        with pin_chat_turn_project(project_id):
            result = await rt.core.chat.reissue_approval(
                session_id,
                request_id,
                runner=rt.agent_runner,
                ai_gateway=rt.core.ai_gateway,
                project_id=project_id,
                project_policy=project_policy,
                project_models=project_models,
                project_tool_scopes=project_tool_scopes,
                **scope,
            )
        try:
            await rt.persist_state_async()
        except Exception as exc:  # noqa: BLE001 - 审批已重签成功，落盘失败不得回 503 引发重复重签（WHTEST-1003）
            # 降级不等于静默：重签后的审批状态此刻只在内存、重启即丢。本文件各处「落盘失败只告警」
            # 都汇合到 runtime._persist_snapshot_locked，未落盘告警（ERROR + /api/state 事件）在那里
            # 按范围统一发出（WHTEST-1167），这里只留调用点自己的 warning。
            logger.warning("审批重签后状态落盘失败（%s）", type(exc).__name__)
        return _decorate_payload(result)

    @router.post("/api/v1/chat/sessions/{session_id}/approvals/{request_id}")
    async def resume_chat_approval(
        session_id: str, request_id: str, body: dict[str, Any], request: Request
    ) -> dict[str, Any]:
        raw_decision = str(body.get("decision") or body.get("verdict") or "").strip().lower()
        decision = (
            "allow"
            if raw_decision in ("allow", "approved", "approve")
            else ("deny" if raw_decision in ("deny", "rejected", "reject") else raw_decision)
        )
        reason = str(body.get("reason") or body.get("comment") or "")
        _annotate_approval(request, decision, reason)
        scope = _chat_scope()
        # WHTEST-1270：裁决门（approval.decide 持有者或会话主人）替代裸权限点。
        _require_in_chat_approval_decision(session_id, scope)
        resolution = _resolve_chat_project(session_id, scope)
        _require_project_for_approval(resolution)
        project_id, project_policy = resolution.project_id, resolution.policy
        sess_layer, _ = _resolve_chat_layer_and_project_name(
            {}, session_id=session_id, scope=scope, resolution=resolution
        )
        project_models = await _load_scoped_project_models(sess_layer, project_id)
        project_tool_scopes = build_chat_project_tool_scopes(
            rt,
            fallback_project_id=project_id,
            neutral=resolution.lost,
        )
        if decision == "allow":
            await _enforce_approval_execution_permissions(
                session_id,
                request_id,
                scope=scope,
                project_policy=project_policy,
                project_tool_scopes=project_tool_scopes,
            )
        actor = rt.core.identity.current_display_name or rt.core.identity.current_user_id or "u-admin"
        try:
            # 会话钉住项目（t-1011）：审批续跑会继续执行挂起的工具调用与后续工具链，
            # 同样按本轮解析出的会话项目钉住，领域工具不被用户切换当前项目带动。
            with pin_chat_turn_project(project_id):
                result = await rt.core.chat.resume_approval(
                    session_id,
                    request_id,
                    decision,
                    runner=rt.agent_runner,
                    ai_gateway=rt.core.ai_gateway,
                    actor=actor,
                    reason=reason,
                    project_policy=project_policy,
                    project_models=project_models,
                    project_tool_scopes=project_tool_scopes,
                    on_accepted=lambda: _notify_tool_approval(decision, request=request),
                    **scope,
                )
        except ServiceError as exc:
            if exc.code == "approval_session_expired":
                try:
                    await rt.persist_state_async()
                except Exception as pexc:  # noqa: BLE001 - 落盘失败不得掩盖审批过期错误本身（WHTEST-1003）
                    logger.warning("审批会话过期状态落盘失败（%s）", type(pexc).__name__)
            raise
        result = await auto_handle_result(
            result,
            rt=rt,
            session_id=session_id,
            scope=scope,
            project_id=project_id,
            project_policy=project_policy,
            project_models=project_models,
            project_tool_scopes=project_tool_scopes,
            enforce_allow_permissions=lambda request_id: _enforce_approval_execution_permissions(
                session_id,
                request_id,
                scope=scope,
                project_policy=project_policy,
                project_tool_scopes=project_tool_scopes,
            ),
        )
        # 非流式决定路由把续跑流收齐成最终载荷：续跑中再次冒出的待审批没有独立事件流可观察，
        # 这里按最终载荷扫卡片（与 send_chat_message 同一形状、同一入口），漏扫就是漏报。
        for card in _pending_approval_cards(result):
            _notify_approval_requested(
                str(card.get("approvalId") or ""),
                str(card.get("name") or ""),
                session_id=session_id,
                scope=scope,
            )
        return _decorate_payload(result)

    @router.post("/api/v1/chat/sessions/{session_id}/approvals/{request_id}/stream")
    async def stream_resume_chat_approval(
        session_id: str,
        request_id: str,
        body: dict[str, Any],
        request: Request,
    ) -> StreamingResponse:
        raw_decision = str(body.get("decision") or body.get("verdict") or "").strip().lower()
        decision = (
            "allow"
            if raw_decision in ("allow", "approved", "approve")
            else ("deny" if raw_decision in ("deny", "rejected", "reject") else raw_decision)
        )
        reason = str(body.get("reason") or body.get("comment") or "")
        _annotate_approval(request, decision, reason)
        if decision not in ("allow", "deny"):
            raise ServiceError(
                "invalid_decision", f"Unsupported approval decision: {raw_decision!r}", http_status=400
            )
        scope = _chat_scope()
        _require_in_chat_approval_decision(session_id, scope)
        rt.core.chat.get_session(session_id, **scope)
        resolution = _resolve_chat_project(session_id, scope)
        _require_project_for_approval(resolution)
        project_id, project_policy = resolution.project_id, resolution.policy
        sess_layer, _ = _resolve_chat_layer_and_project_name(
            {}, session_id=session_id, scope=scope, resolution=resolution
        )
        project_models = await _load_scoped_project_models(sess_layer, project_id)
        project_tool_scopes = build_chat_project_tool_scopes(
            rt,
            fallback_project_id=project_id,
            neutral=resolution.lost,
        )
        if decision == "allow":
            await _enforce_approval_execution_permissions(
                session_id,
                request_id,
                scope=scope,
                project_policy=project_policy,
                project_tool_scopes=project_tool_scopes,
            )
        actor = rt.core.identity.current_display_name or rt.core.identity.current_user_id or "u-admin"

        stream_iter = rt.core.chat.resume_approval_stream(
            session_id,
            request_id,
            decision,
            runner=rt.agent_runner,
            ai_gateway=rt.core.ai_gateway,
            actor=actor,
            reason=reason,
            project_policy=project_policy,
            project_models=project_models,
            project_tool_scopes=project_tool_scopes,
            on_accepted=lambda: _notify_tool_approval(decision, request=request),
            **scope,
        )
        stream_iter = wrap_stream_auto_approval(
            stream_iter,
            rt=rt,
            session_id=session_id,
            scope=scope,
            project_id=project_id,
            project_policy=project_policy,
            project_models=project_models,
            project_tool_scopes=project_tool_scopes,
            enforce_allow_permissions=lambda request_id: _enforce_approval_execution_permissions(
                session_id,
                request_id,
                scope=scope,
                project_policy=project_policy,
                project_tool_scopes=project_tool_scopes,
            ),
        )
        # 审批恢复后又冒出新的待审批（续跑的工具链里）同样要提醒。
        stream_iter = _observed(stream_iter, session_id=session_id, scope=scope)
        # 会话钉住项目（t-1011）：流式审批续跑在响应流任务里执行工具链，逐次取事件时
        # 在当前驱动任务里重钉本轮会话项目，领域工具不被用户切换当前项目带动。
        stream_iter = pinned_chat_turn_stream(stream_iter, project_id=project_id)
        async def _approval_turn_finished(_turn: Any) -> None:
            # 审批续跑同样是回合的一段：停止 / 出错 / 未执行即结束时必须先行收口转交占位行，
            # 避免需求拆分 / UI 生成等插件仍卡在「进行中」等租期过期（落盘在后，不阻塞收敛）。
            await settle_handoff_for_session(
                rt,
                session_id=session_id,
                scope=scope,
                turn=_turn,
            )
            try:
                await rt.persist_state_async()
            except Exception as exc:  # noqa: BLE001 - SSE 审批续跑结束后的兜底落盘不可打断流收尾
                logger.warning("审批续跑流结束后持久化状态失败：%s", exc)

        def _approval_stopped_snapshot() -> dict[str, Any]:
            try:
                return {
                    "session": _decorate_session(rt.core.chat.get_session(session_id, **scope))
                }
            except ServiceError:
                return {}

        # 审批续跑接入 turn_hub：用户点「停止」时 POST /stop 能真正取消续跑里的工具任务，
        # 并在 _approval_turn_finished 中立即收口转交占位行，刷新页面也可续订阅（WHTEST-994）。
        try:
            turn = await turn_hub.start(
                session_id,
                stream_iter,
                on_finished=_approval_turn_finished,
                stopped_payload=_approval_stopped_snapshot,
            )
        except asyncio.CancelledError:
            _schedule_handoff_stop_settle(session_id, scope)
            raise
        except ServiceError as exc:
            if exc.code == "approval_session_expired":
                try:
                    await rt.persist_state_async()
                except Exception as pexc:  # noqa: BLE001 - 落盘失败不得掩盖审批过期错误本身（WHTEST-1003）
                    logger.warning("审批会话过期状态落盘失败（%s）", type(pexc).__name__)
            raise

        return StreamingResponse(
            _sse(turn_hub.subscribe(turn)),
            media_type="text/event-stream",
            headers=_STREAM_HEADERS,
        )

    @router.post("/api/v1/chat/sessions/{session_id}/accept-cases")
    async def accept_chat_generated_cases(
        session_id: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        require_permission("case.write")
        count = int((body or {}).get("count", 3))
        return rt.core.chat.accept_generated_cases(session_id, count=count, **_chat_scope())

    async def _attach_session_telemetry(
        payload: dict[str, Any], *, session_id: str, scope: dict[str, Any]
    ) -> dict[str, Any]:
        """挂接当前会话的真实 LLM 调用遥测（缓存命中、输出速度、首字延迟与 Token 构成）。

        安全边界：先按当前调用方范围校验会话可见性，不可见或不存在时不查询 llm_logs，避免跨用户越权读取。
        """
        sid = session_id.strip()
        if not sid:
            payload["telemetry"] = None
            return payload

        try:
            sess = rt.core.chat._find_session_in_memory(
                sid,
                owner_user_id=scope.get("owner_user_id"),
                tenant_id=scope.get("tenant_id"),
                is_admin=bool(scope.get("is_admin")),
            )
        except ServiceError:
            payload["telemetry"] = None
            return payload

        sess_stats = sess.get("stats") if isinstance(sess.get("stats"), dict) else {}

        def _nonneg(val: Any) -> int:
            if isinstance(val, bool):
                return 0
            try:
                n = int(val)
            except (TypeError, ValueError):
                return 0
            return n if n > 0 else 0

        tool_calls = _nonneg(sess_stats.get("toolCalls"))
        telemetry: dict[str, Any] | None = None
        llm_logs = getattr(rt.core, "llm_logs", None)
        if llm_logs is not None and hasattr(llm_logs, "get_session_telemetry_async"):
            try:
                telemetry = await llm_logs.get_session_telemetry_async(
                    tenant_id=scope.get("tenant_id"),
                    session_id=sid,
                )
            except Exception:  # noqa: BLE001 - 遥测读失败绝不阻断上下文窗口接口
                telemetry = None

        if telemetry is not None:
            telemetry["toolCalls"] = tool_calls
            payload["telemetry"] = telemetry
            return payload

        # 兼容历史未关联 session_id 的会话：回落到会话自身持久化的真实 token 统计，不编造速度与延迟。
        in_t = _nonneg(sess_stats.get("inputTokens"))
        out_t = _nonneg(sess_stats.get("outputTokens"))
        cr_t = _nonneg(sess_stats.get("cacheReadTokens"))
        cw_t = _nonneg(sess_stats.get("cacheWriteTokens"))
        tot_t = max(_nonneg(sess_stats.get("tokenTotal")), in_t + out_t)
        if tot_t > 0 or in_t > 0 or out_t > 0 or tool_calls > 0:
            payload["telemetry"] = {
                "requests": 0,
                "okRequests": 0,
                "errorRequests": 0,
                "inputTokens": in_t,
                "uncachedInputTokens": max(0, in_t - cr_t),
                "outputTokens": out_t,
                "cacheReadTokens": cr_t,
                "cacheWriteTokens": cw_t,
                "totalTokens": tot_t,
                "cacheHitRate": round((cr_t / in_t) * 100.0, 1) if in_t > 0 else 0.0,
                "avgDurationMs": None,
                "avgTtftMs": None,
                "avgOutputTps": None,
                "lastCall": None,
                "toolCalls": tool_calls,
            }
        else:
            payload["telemetry"] = None
        return payload

    @router.get("/api/v1/chat/context")
    async def get_chat_context_window(
        session_id: str = "", model: str = "", layer: str = "", project_id: str = ""
    ) -> dict[str, Any]:
        require_permission("project.view")
        scope = _chat_scope()
        resolution = _resolve_chat_project(
            session_id or None, scope, requested_project_id=project_id.strip() or None
        )
        eff_layer, _ = _resolve_chat_layer_and_project_name(
            {"layer": layer} if layer else {},
            session_id=session_id or None,
            scope=scope,
            resolution=resolution,
        )
        project_models = await _load_scoped_project_models(eff_layer, resolution.project_id)
        memory_items: list[dict[str, Any]] | None = None
        if not rt.core.chat._context_groups:
            try:
                await _sync_legacy_memories(scope["tenant_id"], scope["owner_user_id"])
                mem_res = await rt.core.agent_memory.list_memories_async(
                    tenant_id=scope["tenant_id"],
                    user_id=scope["owner_user_id"],
                )
                memory_items = mem_res.get("items") or []
            except ServiceError:
                memory_items = []
        main_prompt = (
            await _safe_main_prompt(scope["tenant_id"], scope["owner_user_id"])
            if _is_main_session_id(session_id or None, scope)
            else None
        )
        ctx = rt.core.chat.get_context_window(
            session_id=session_id or None,
            model=model or None,
            ai_gateway=rt.core.ai_gateway,
            project_policy=resolution.policy,
            project_models=project_models,
            layer=layer or None,
            memory_items=memory_items,
            main_prompt=main_prompt,
            **scope,
        )
        return await _attach_session_telemetry(
            _with_project_context(ctx, resolution), session_id=session_id, scope=scope
        )

    @router.post("/api/v1/chat/context/fragments/{fragment_id}/toggle")
    async def toggle_chat_context_fragment(
        fragment_id: str,
        session_id: str = "",
        model: str = "",
    ) -> dict[str, Any]:
        require_permission("project.view")
        scope = _chat_scope()
        resolution = _resolve_chat_project(session_id or None, scope)
        eff_layer, _ = _resolve_chat_layer_and_project_name(
            {}, session_id=session_id or None, scope=scope, resolution=resolution
        )
        project_models = await _load_scoped_project_models(eff_layer, resolution.project_id)
        main_prompt = (
            await _safe_main_prompt(scope["tenant_id"], scope["owner_user_id"])
            if _is_main_session_id(session_id or None, scope)
            else None
        )
        # 与 GET /api/v1/chat/context 同源取记忆片段：不传的话「记忆召回」组不会被构建，
        # 关闭某段记忆会误报 fragment_not_found 404（WHTEST-986）。
        memory_items: list[dict[str, Any]] | None = None
        if not rt.core.chat._context_groups:
            try:
                await _sync_legacy_memories(scope["tenant_id"], scope["owner_user_id"])
                mem_res = await rt.core.agent_memory.list_memories_async(
                    tenant_id=scope["tenant_id"],
                    user_id=scope["owner_user_id"],
                )
                memory_items = mem_res.get("items") or []
            except ServiceError:
                memory_items = []
        ctx = rt.core.chat.toggle_context_fragment(
            fragment_id,
            session_id=session_id or None,
            model=model or None,
            ai_gateway=rt.core.ai_gateway,
            project_policy=resolution.policy,
            project_models=project_models,
            layer=eff_layer or None,
            memory_items=memory_items,
            main_prompt=main_prompt,
            **scope,
        )
        return await _attach_session_telemetry(
            _with_project_context(ctx, resolution), session_id=session_id, scope=scope
        )

    @router.post("/api/v1/chat/context/compress-history")
    async def compress_chat_history(session_id: str = "", model: str = "") -> dict[str, Any]:
        require_permission("project.view")
        scope = _chat_scope()
        resolution = _resolve_chat_project(session_id or None, scope)
        resolved_pid, project_policy = resolution.project_id, resolution.policy
        eff_layer, _ = _resolve_chat_layer_and_project_name(
            {}, session_id=session_id or None, scope=scope, resolution=resolution
        )
        project_models = await _load_scoped_project_models(eff_layer, resolved_pid)
        one_shot = rt.core.chat.one_shot_generator(
            runner=rt.agent_runner,
            ai_gateway=rt.core.ai_gateway,
            project_policy=project_policy,
            tenant_id=scope["tenant_id"],
            project_id=resolved_pid,
            project_models=project_models,
            preferred_model=model or None,
        )
        memory_items: list[dict[str, Any]] | None = None
        if not rt.core.chat._context_groups:
            try:
                mem_res = await rt.core.agent_memory.list_memories_async(
                    tenant_id=scope["tenant_id"],
                    user_id=scope["owner_user_id"],
                )
                memory_items = mem_res.get("items") or []
            except ServiceError:
                memory_items = []
        is_main_sess = _is_main_session_id(session_id or None, scope)
        main_prompt = (
            await _safe_main_prompt(scope["tenant_id"], scope["owner_user_id"])
            if is_main_sess
            else None
        )
        target_sess = rt.core.chat._resolve_context_session(session_id or None, **scope)
        auto_memory = (
            await _safe_auto_memory_flag(scope["tenant_id"], scope["owner_user_id"])
            if is_main_sess
            else False
        )
        pre_compact_hook = build_pre_compact_memory_hook(
            rt,
            session_id=str((target_sess or {}).get("id") or session_id or ""),
            scope=scope,
            tenant_id=scope["tenant_id"],
            user_id=scope["owner_user_id"],
            project_id=resolved_pid,
            project_policy=project_policy,
            project_models=project_models,
            preferred_model=model or None,
            auto_memory=auto_memory,
            is_main=is_main_sess,
        )
        ctx = await rt.core.chat.compress_history_async(
            session_id=session_id or None,
            model=model or None,
            ai_gateway=rt.core.ai_gateway,
            project_policy=project_policy,
            project_models=project_models,
            one_shot=one_shot,
            memory_items=memory_items,
            main_prompt=main_prompt,
            pre_compact_hook=pre_compact_hook,
            **scope,
        )
        return await _attach_session_telemetry(
            _with_project_context(ctx, resolution), session_id=session_id, scope=scope
        )

    @router.post("/api/v1/chat/context/auto-trim")
    async def set_chat_auto_trim(
        body: ToggleBody, session_id: str = "", model: str = ""
    ) -> dict[str, Any]:
        require_permission("project.view")
        scope = _chat_scope()
        resolution = _resolve_chat_project(session_id or None, scope)
        eff_layer, _ = _resolve_chat_layer_and_project_name(
            {}, session_id=session_id or None, scope=scope, resolution=resolution
        )
        project_models = await _load_scoped_project_models(eff_layer, resolution.project_id)
        main_prompt = (
            await _safe_main_prompt(scope["tenant_id"], scope["owner_user_id"])
            if _is_main_session_id(session_id or None, scope)
            else None
        )
        ctx = rt.core.chat.set_auto_trim(
            body.enabled,
            session_id=session_id or None,
            model=model or None,
            ai_gateway=rt.core.ai_gateway,
            project_policy=resolution.policy,
            project_models=project_models,
            main_prompt=main_prompt,
            **scope,
        )
        return await _attach_session_telemetry(
            _with_project_context(ctx, resolution), session_id=session_id, scope=scope
        )

    # 长期记忆严格按用户隔离（WHTEST-943）：以下接口只读写当前登录用户本人的记忆，
    # 不再接受 project_id / scope=project（旧客户端带上也被忽略，一律落到本人名下）。

    @router.get("/api/v1/chat/memories")
    async def list_chat_memories(type: str = "all", keyword: str = "") -> dict[str, Any]:
        require_permission("project.view")
        chat_scope = _chat_scope()
        await _sync_legacy_memories(chat_scope["tenant_id"], chat_scope["owner_user_id"])
        return await rt.core.agent_memory.list_memories_async(
            tenant_id=chat_scope["tenant_id"],
            user_id=chat_scope["owner_user_id"],
            mem_type=type,
            keyword=keyword,
        )

    @router.get("/api/v1/chat/memories/markdown")
    async def get_chat_memories_markdown() -> dict[str, Any]:
        """预览注入 AgentScope ``AgenticMemoryMiddleware`` 的完整 ``MEMORY.md`` 索引。"""
        require_permission("project.view")
        chat_scope = _chat_scope()
        await _sync_legacy_memories(chat_scope["tenant_id"], chat_scope["owner_user_id"])
        markdown = await rt.core.agent_memory.render_memory_md_async(
            tenant_id=chat_scope["tenant_id"],
            user_id=chat_scope["owner_user_id"],
        )
        listing = await rt.core.agent_memory.list_memories_async(
            tenant_id=chat_scope["tenant_id"],
            user_id=chat_scope["owner_user_id"],
        )
        return {"markdown": markdown, "total": listing["allTotal"]}

    @router.post("/api/v1/chat/memories")
    async def create_chat_memory(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        chat_scope = _chat_scope()
        payload = body if isinstance(body, dict) else {}
        return await rt.core.agent_memory.upsert_memory_async(
            tenant_id=chat_scope["tenant_id"],
            user_id=chat_scope["owner_user_id"],
            content=str(payload.get("content") or payload.get("text") or ""),
            title=str(payload.get("title") or ""),
            description=str(payload.get("description") or ""),
            mem_type=str(payload.get("memType") or payload.get("type") or "user"),
            filename=str(payload.get("filename") or ""),
            source=str(payload.get("source") or "用户手动"),
            pinned=bool(payload.get("pinned", False)),
            expires_at=payload.get("expiresAt"),
        )

    @router.put("/api/v1/chat/memories/{mem_id}")
    async def update_chat_memory(mem_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        chat_scope = _chat_scope()
        payload = body if isinstance(body, dict) else {}
        await _sync_legacy_memories(chat_scope["tenant_id"], chat_scope["owner_user_id"])
        return await rt.core.agent_memory.update_memory_async(
            tenant_id=chat_scope["tenant_id"],
            user_id=chat_scope["owner_user_id"],
            mem_id=mem_id,
            payload=payload,
        )

    @router.post("/api/v1/chat/memories/extract")
    async def extract_chat_memory(session_id: str = "") -> dict[str, Any]:
        require_permission("project.view")
        chat_scope = _chat_scope()
        await _sync_legacy_memories(chat_scope["tenant_id"], chat_scope["owner_user_id"])
        target_sess = rt.core.chat._resolve_context_session(session_id or None, **chat_scope)
        if not session_id and (target_sess is None or not target_sess.get("messages")):
            target_sess = next(
                (
                    s
                    for s in rt.core.chat._sessions
                    if s.get("messages") and rt.core.chat._session_visible(s, **chat_scope)
                ),
                None,
            )
        if target_sess is None or not target_sess.get("messages"):
            raise ServiceError(
                "no_messages_to_extract",
                "当前会话暂无可抽取的对话内容，请先发送消息",
                http_status=400,
            )
        # 抽取所用模型按会话所属项目解析（只影响模型选择，不影响记忆归属：记忆只落在本人名下）。
        resolution = _resolve_chat_project(
            str(target_sess.get("id") or "") or None,
            chat_scope,
        )
        resolved_pid, project_policy = resolution.project_id, resolution.policy
        eff_layer, _ = _resolve_chat_layer_and_project_name(
            {},
            session_id=str(target_sess.get("id") or "") or None,
            scope=chat_scope,
            resolution=resolution,
        )
        project_models = await _load_scoped_project_models(eff_layer, resolved_pid)
        one_shot = rt.core.chat.one_shot_generator(
            runner=rt.agent_runner,
            ai_gateway=rt.core.ai_gateway,
            project_policy=project_policy,
            tenant_id=chat_scope["tenant_id"],
            project_id=resolved_pid,
            project_models=project_models,
        )
        return await rt.core.agent_memory.extract_from_session_async(
            tenant_id=chat_scope["tenant_id"],
            user_id=chat_scope["owner_user_id"],
            session=target_sess,
            one_shot=one_shot,
        )

    @router.post("/api/v1/chat/memories/auto-memory")
    async def set_chat_auto_memory(body: ToggleBody) -> dict[str, Any]:
        require_permission("project.view")
        chat_scope = _chat_scope()
        rt.core.chat.set_auto_memory(body.enabled)
        return await rt.core.agent_memory.set_auto_memory_async(
            chat_scope["tenant_id"], chat_scope["owner_user_id"], body.enabled
        )

    @router.post("/api/v1/chat/memories/{mem_id}/pin")
    async def toggle_pin_chat_memory(mem_id: str) -> dict[str, Any]:
        require_permission("project.view")
        chat_scope = _chat_scope()
        await _sync_legacy_memories(chat_scope["tenant_id"], chat_scope["owner_user_id"])
        return await rt.core.agent_memory.toggle_pin_memory_async(
            tenant_id=chat_scope["tenant_id"],
            user_id=chat_scope["owner_user_id"],
            mem_id=mem_id,
        )

    @router.delete("/api/v1/chat/memories/{mem_id}")
    async def forget_chat_memory(mem_id: str) -> dict[str, Any]:
        require_permission("project.view")
        chat_scope = _chat_scope()
        await _sync_legacy_memories(chat_scope["tenant_id"], chat_scope["owner_user_id"])
        return await rt.core.agent_memory.delete_memory_async(
            tenant_id=chat_scope["tenant_id"],
            user_id=chat_scope["owner_user_id"],
            mem_id=mem_id,
        )

    @router.get("/api/v1/chat/prompts")
    async def list_chat_prompts() -> dict[str, Any]:
        require_permission("project.view")
        scope = _chat_scope()
        res = rt.core.chat.list_prompts()
        res["mainPrompt"] = await _safe_main_prompt(scope["tenant_id"], scope["owner_user_id"])
        return res

    @router.post("/api/v1/chat/prompts/select")
    async def select_active_chat_prompt(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        scope = _chat_scope()
        prompt_id = str(body.get("promptId") or body.get("prompt_id") or "")
        if prompt_id == rt.core.agent_memory.MAIN_PROMPT_ID:
            res = rt.core.chat.list_prompts()
        else:
            res = rt.core.chat.select_active_prompt(prompt_id)
        res["mainPrompt"] = await _safe_main_prompt(scope["tenant_id"], scope["owner_user_id"])
        return res

    @router.post("/api/v1/chat/prompts")
    async def create_chat_prompt(body: dict[str, Any]) -> dict[str, Any]:
        # 提示词模板的增删改按按钮级点判（docs/PERMISSION-ACTIONS.md §4）；主会话专属提示词随 project.view。
        require_permission("chat.prompt.create")
        return rt.core.chat.save_prompt(body)

    @router.post("/api/v1/chat/prompts/p-main-session/reset")
    async def reset_main_chat_prompt() -> dict[str, Any]:
        """将当前用户的主会话专属提示词恢复为系统内置默认模板。"""
        require_permission("project.view")
        scope = _chat_scope()
        return await rt.core.agent_memory.reset_main_prompt_async(
            scope["tenant_id"], scope["owner_user_id"]
        )

    @router.put("/api/v1/chat/prompts/{prompt_id}")
    async def update_chat_prompt(prompt_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if prompt_id == rt.core.agent_memory.MAIN_PROMPT_ID:
            require_permission("project.view")
            scope = _chat_scope()
            return await rt.core.agent_memory.set_main_prompt_async(
                scope["tenant_id"],
                scope["owner_user_id"],
                body if isinstance(body, dict) else {},
            )
        require_permission("chat.prompt.edit")
        return rt.core.chat.save_prompt(body, prompt_id=prompt_id)

    @router.post("/api/v1/chat/prompts/{prompt_id}/duplicate")
    async def duplicate_chat_prompt(prompt_id: str) -> dict[str, Any]:
        require_permission("chat.prompt.create")
        if prompt_id == rt.core.agent_memory.MAIN_PROMPT_ID:
            scope = _chat_scope()
            mp = await _safe_main_prompt(scope["tenant_id"], scope["owner_user_id"])
            return rt.core.chat.save_prompt(
                {
                    "name": f"{mp['name']}（副本）"[:40],
                    "type": "general",
                    "desc": mp["desc"],
                    "content": mp["content"],
                }
            )
        return rt.core.chat.duplicate_prompt(prompt_id)

    @router.delete("/api/v1/chat/prompts/{prompt_id}")
    async def delete_chat_prompt(prompt_id: str) -> dict[str, Any]:
        if prompt_id == rt.core.agent_memory.MAIN_PROMPT_ID:
            require_permission("project.view")
            raise ServiceError(
                "main_prompt_protected",
                "主会话提示词不可删除，可编辑或恢复默认",
                http_status=400,
            )
        require_permission("chat.prompt.delete")
        return rt.core.chat.delete_prompt(prompt_id)

    @router.post("/api/v1/chat/quick")
    async def quick_chat_ask(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        payload = body if isinstance(body, dict) else {}
        req_pid = str(payload.get("currentProjectId") or payload.get("projectId") or "").strip()
        raw_layer = str(payload.get("layer") or "").strip().lower()
        layer = raw_layer if raw_layer in ("platform", "project") else "platform"
        if req_pid:
            rt.core.identity.get_project(req_pid)
            active_pid = req_pid
        else:
            active_pid = rt.effective_project_id()
        project_policy = rt.core.identity.get_project_policy(active_pid)
        project_models = await _load_scoped_project_models(
            layer, req_pid if req_pid else (active_pid if layer == "project" else "")
        )
        project_tool_scopes = build_chat_project_tool_scopes(
            rt,
            payload=payload,
            fallback_project_id=active_pid,
        )
        return await rt.core.chat.quick_ask(
            body,
            runner=rt.agent_runner,
            ai_gateway=rt.core.ai_gateway,
            project_id=active_pid if layer == "project" else "",
            project_policy=project_policy,
            project_models=project_models,
            project_tool_scopes=project_tool_scopes,
        )

    return router
