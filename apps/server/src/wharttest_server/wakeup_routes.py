"""主动唤醒管理路由与主会话实时 SSE 推送端点。

端点一览：
- ``GET  /api/v1/chat/events``                当前用户主会话实时事件流（SSE：proactive_message / unread_updated / wakeup_run_updated）
- ``POST /api/v1/chat/main-session/read``     标记主会话已读（清零未读并广播给该用户其它标签页）
- ``GET  /api/v1/chat/wakeups``               列出当前用户主动唤醒规则、模板与当前主会话未读数
- ``POST /api/v1/chat/wakeups``               创建主动唤醒规则
- ``PUT  /api/v1/chat/wakeups/{wakeup_id}``   更新或启停主动唤醒规则
- ``DELETE /api/v1/chat/wakeups/{wakeup_id}`` 删除主动唤醒规则
- ``POST /api/v1/chat/wakeups/{wakeup_id}/run`` 立即试跑一次（穿透冷却与静默，直接投递系统执行会话）
- ``GET  /api/v1/chat/wakeups/{wakeup_id}/runs`` 查看最近执行记录
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from wharttest_contracts import ServiceError

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_wakeup_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    router = APIRouter()

    def _owner() -> tuple[str, str]:
        return (
            rt.core.identity.current_tenant_id or "t-1",
            rt.core.identity.current_user_id or "u-admin",
        )

    def _validate_target_project(project_id: str) -> str:
        pid = str(project_id or "").strip()
        if not pid:
            return ""
        proj = rt.core.identity.get_project(pid)
        if getattr(proj, "status", "active") == "archived":
            raise ServiceError("project_archived", "目标项目已归档，无法绑定主动唤醒", http_status=400)
        return pid

    @router.get("/api/v1/chat/events")
    async def stream_chat_events() -> StreamingResponse:
        """当前用户的主会话实时 SSE 推送通道（不写任何持久化状态）。"""
        require_permission("project.view")
        tenant_id, user_id = _owner()
        return StreamingResponse(
            rt.chat_events.subscribe(tenant_id, user_id),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.post("/api/v1/chat/main-session/read")
    async def mark_main_session_read() -> dict[str, Any]:
        """将当前用户主会话未读计数清零，并同步广播到该用户的其它打开标签页。"""
        require_permission("project.view")
        tenant_id, user_id = _owner()
        res = rt.core.chat.mark_main_session_read(
            owner_user_id=user_id,
            tenant_id=tenant_id,
        )
        if res.get("changed"):
            await rt.persist_state_async(only="chat")
            rt.chat_events.publish(
                tenant_id,
                user_id,
                "unread_updated",
                {"sessionId": res["sessionId"], "unreadCount": 0},
            )
        return {"sessionId": res["sessionId"], "unreadCount": 0}

    @router.get("/api/v1/chat/wakeups")
    async def list_wakeups(project_id: str = "") -> dict[str, Any]:
        require_permission("project.view")
        tenant_id, user_id = _owner()
        req_pid = str(project_id or "").strip()
        if req_pid:
            rt.core.identity.get_project(req_pid)
        listing = await rt.core.agent_wakeups.list_wakeups_async(
            tenant_id=tenant_id,
            user_id=user_id,
            project_id=req_pid,
        )
        unread = rt.core.chat.get_main_session_unread(
            owner_user_id=user_id,
            tenant_id=tenant_id,
        )
        return {
            **listing,
            "mainSessionId": unread["sessionId"],
            "unreadCount": unread["unreadCount"],
        }

    @router.post("/api/v1/chat/wakeups")
    async def create_wakeup(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id, user_id = _owner()
        payload = body if isinstance(body, dict) else {}
        target_pid = _validate_target_project(
            str(payload.get("projectId") or payload.get("project_id") or "")
        )
        return await rt.core.agent_wakeups.create_wakeup_async(
            tenant_id=tenant_id,
            user_id=user_id,
            name=str(payload.get("name") or ""),
            trigger_type=str(payload.get("triggerType") or payload.get("trigger_type") or ""),
            prompt=str(payload.get("prompt") or ""),
            project_id=target_pid,
            cron_expr=str(payload.get("cronExpr") or payload.get("cron_expr") or ""),
            run_at=str(payload.get("runAt") or payload.get("run_at") or ""),
            delay_minutes=payload.get("delayMinutes", payload.get("delay_minutes")),
            timezone=str(payload.get("timezone") or "Asia/Shanghai"),
            enabled=bool(payload.get("enabled", True)),
            cooldown_seconds=payload.get("cooldownSeconds", payload.get("cooldown_seconds", 300)),
            quiet_start=str(payload.get("quietStart") or payload.get("quiet_start") or ""),
            quiet_end=str(payload.get("quietEnd") or payload.get("quiet_end") or ""),
            execution_mode=str(payload.get("executionMode") or payload.get("execution_mode") or "readonly"),
            allowed_exec_tools=payload.get("allowedExecTools", payload.get("allowed_exec_tools")),
            target_environment_id=str(
                payload.get("targetEnvironmentId") or payload.get("target_environment_id") or ""
            ),
            target_node_id=str(payload.get("targetNodeId") or payload.get("target_node_id") or ""),
        )

    @router.put("/api/v1/chat/wakeups/{wakeup_id}")
    async def update_wakeup(wakeup_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id, user_id = _owner()
        payload = dict(body) if isinstance(body, dict) else {}
        if "projectId" in payload or "project_id" in payload:
            raw_pid = str(payload.get("projectId") or payload.get("project_id") or "")
            payload["projectId"] = _validate_target_project(raw_pid)
        item = await rt.core.agent_wakeups.update_wakeup_async(
            tenant_id=tenant_id,
            user_id=user_id,
            wakeup_id=wakeup_id,
            patch=payload,
        )
        # WHTEST-967：规则改名后立即刷新系统执行会话标题（用户定制过标题的会话保留），
        # 不必等下次运行；有变化才落 chat 快照。
        if rt.core.chat.refresh_system_session_wakeup_name(
            owner_user_id=user_id,
            tenant_id=tenant_id,
            wakeup_id=wakeup_id,
            wakeup_name=str(item.get("name") or ""),
        ):
            await rt.persist_state_async(only="chat")
        return item

    @router.delete("/api/v1/chat/wakeups/{wakeup_id}")
    async def delete_wakeup(wakeup_id: str) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id, user_id = _owner()
        return await rt.core.agent_wakeups.delete_wakeup_async(
            tenant_id=tenant_id,
            user_id=user_id,
            wakeup_id=wakeup_id,
        )

    @router.post("/api/v1/chat/wakeups/{wakeup_id}/run")
    async def run_wakeup_now(wakeup_id: str) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id, user_id = _owner()
        return await rt.proactive_runner.run_wakeup_now_async(
            tenant_id=tenant_id,
            user_id=user_id,
            wakeup_id=wakeup_id,
        )

    @router.get("/api/v1/chat/wakeups/{wakeup_id}/runs")
    async def list_wakeup_runs(wakeup_id: str, limit: int = 20) -> dict[str, Any]:
        require_permission("project.view")
        tenant_id, user_id = _owner()
        bounded = max(1, min(100, int(limit or 20)))
        return await rt.core.agent_wakeups.list_runs_async(
            tenant_id=tenant_id,
            user_id=user_id,
            wakeup_id=wakeup_id,
            limit=bounded,
        )

    return router
