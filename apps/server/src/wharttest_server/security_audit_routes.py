"""Dedicated FastAPI router for audit logs and security operation logs (`/api/v1/audit*`, `/api/v1/security/oplogs*`)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Query, Response
from wharttest_services.oplogs import MAX_PAGE, MAX_PAGE_SIZE

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_security_audit_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    """Create routes for platform audit events and security operation logs."""
    router = APIRouter()

    @router.get("/api/v1/audit")
    async def list_audit_logs(
        actor: str | None = None,
        action: str | None = None,
        plugin_id: str | None = None,
        decision: str | None = None,
        keyword: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        require_permission("audit.view")
        return rt.core.audit.query_events(
            tenant_id=rt.core.identity.current_tenant_id,
            actor=actor,
            action=action,
            plugin_id=plugin_id,
            decision=decision,
            keyword=keyword,
            page=page,
            page_size=page_size,
        )

    @router.get("/api/v1/audit/export")
    async def export_audit_logs() -> Response:
        require_permission("audit.view")
        csv_text = rt.core.audit.export_csv(
            tenant_id=rt.core.identity.current_tenant_id,
            actor=rt.core.identity.current_user_id,
        )
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="wharttest-audit-logs.csv"'},
        )

    # ------------------------------------------------------------------
    # Security: Operation Logs（安全 · 操作日志，oplog.read）
    # ------------------------------------------------------------------
    @router.get("/api/v1/security/oplogs")
    async def list_operation_logs(
        actor: str | None = Query(default=None, max_length=200),
        module: str | None = Query(default=None, max_length=40),
        status: str | None = Query(default=None, max_length=20),
        action: str | None = Query(default=None, max_length=300),
        keyword: str | None = Query(default=None, max_length=200),
        start: str | None = Query(default=None, max_length=64),
        end: str | None = Query(default=None, max_length=64),
        sort_by: str = Query(default="ts", max_length=24),
        sort_dir: str = Query(default="desc", max_length=8),
        page: int = Query(default=1, ge=1, le=MAX_PAGE),
        page_size: int = Query(default=20, ge=1, le=MAX_PAGE_SIZE),
    ) -> dict[str, Any]:
        """分页查询操作日志。

        参数在入口就限定范围：越界的 page、超长的筛选值直接 422，而不是变成一条让 PostgreSQL
        报错的查询。查询是同步 PG IO，放到工作线程上执行。
        """
        require_permission("oplog.read")
        return await asyncio.to_thread(
            rt.core.oplogs.query,
            tenant_id=rt.core.identity.current_tenant_id,
            actor=actor,
            module=module,
            status=status,
            action=action,
            keyword=keyword,
            start=start,
            end=end,
            sort_by=sort_by,
            sort_dir=sort_dir,
            page=page,
            page_size=page_size,
        )

    @router.get("/api/v1/security/oplogs/export")
    async def export_operation_logs(
        actor: str | None = Query(default=None, max_length=200),
        module: str | None = Query(default=None, max_length=40),
        status: str | None = Query(default=None, max_length=20),
        action: str | None = Query(default=None, max_length=300),
        keyword: str | None = Query(default=None, max_length=200),
        start: str | None = Query(default=None, max_length=64),
        end: str | None = Query(default=None, max_length=64),
        lang: str = Query(default="zh", max_length=8),
        tz_offset_minutes: int | None = Query(default=None, ge=-840, le=840),
    ) -> Response:
        """按页面当前筛选导出（导出结果与用户眼前所见一致）。

        表头跟随界面语言；给了 tz_offset_minutes 就把时间列换算成查看者的本地时间。
        导出是 GET，由中间件统一留痕（带筛选条件），这里不再自我记录，避免一次导出两条日志。
        """
        require_permission("oplog.read")
        csv_text = await asyncio.to_thread(
            rt.core.oplogs.export_csv,
            tenant_id=rt.core.identity.current_tenant_id,
            actor=rt.core.identity.current_user_id,
            actor_name=rt.core.identity.current_display_name,
            language="en" if lang.lower().startswith("en") else "zh",
            record_self=False,
            tz_offset_minutes=tz_offset_minutes,
            filters={
                "actor": actor,
                "module": module,
                "status": status,
                "action": action,
                "keyword": keyword,
                "start": start,
                "end": end,
            },
        )
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="wharttest-operation-logs.csv"'},
        )

    return router
