"""Dedicated FastAPI router for LLM request telemetry logs (`/api/v1/security/llm-logs*`).

独立权限点 `llmlog.read`（与操作日志 `oplog.read` 分离授权）：
- 严格校验 `llmlog.read` 权限（前端只装配不判权，服务端强校验）；
- 全部同步 PG 查询与导出经 `asyncio.to_thread(...)` 在工作线程执行，绝不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Query, Response
from wharttest_services.llm_logs import MAX_PAGE, MAX_PAGE_SIZE

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_llm_logs_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    """Create routes for LLM request logs analytics, paginated listing, and CSV export."""
    router = APIRouter()

    @router.get("/api/v1/security/llm-logs/analytics")
    async def llm_logs_analytics(
        model: str | None = Query(default=None, max_length=160),
        source: str | None = Query(default=None, max_length=48),
        project_id: str | None = Query(default=None, max_length=120),
        reasoning_level: str | None = Query(default=None, max_length=32),
        stream: str | None = Query(default=None, max_length=16),
        status: str | None = Query(default=None, max_length=16),
        endpoint: str | None = Query(default=None, max_length=160),
        keyword: str | None = Query(default=None, max_length=200),
        start: str | None = Query(default=None, max_length=64),
        end: str | None = Query(default=None, max_length=64),
        granularity: str = Query(default="hour", max_length=12),
        tz_offset_minutes: int | None = Query(default=None, ge=-840, le=840),
    ) -> dict[str, Any]:
        require_permission("llmlog.read")
        return await asyncio.to_thread(
            rt.core.llm_logs.analytics,
            tenant_id=rt.core.identity.current_tenant_id,
            model=model,
            source=source,
            project_id=project_id,
            reasoning_level=reasoning_level,
            stream=stream,
            status=status,
            endpoint=endpoint,
            keyword=keyword,
            start=start,
            end=end,
            granularity=granularity,
            tz_offset_minutes=tz_offset_minutes,
        )

    @router.get("/api/v1/security/llm-logs")
    async def list_llm_logs(
        model: str | None = Query(default=None, max_length=160),
        source: str | None = Query(default=None, max_length=48),
        project_id: str | None = Query(default=None, max_length=120),
        reasoning_level: str | None = Query(default=None, max_length=32),
        stream: str | None = Query(default=None, max_length=16),
        status: str | None = Query(default=None, max_length=16),
        endpoint: str | None = Query(default=None, max_length=160),
        keyword: str | None = Query(default=None, max_length=200),
        start: str | None = Query(default=None, max_length=64),
        end: str | None = Query(default=None, max_length=64),
        sort_by: str = Query(default="ts", max_length=24),
        sort_dir: str = Query(default="desc", max_length=8),
        page: int = Query(default=1, ge=1, le=MAX_PAGE),
        page_size: int = Query(default=20, ge=1, le=MAX_PAGE_SIZE),
    ) -> dict[str, Any]:
        require_permission("llmlog.read")
        return await asyncio.to_thread(
            rt.core.llm_logs.query,
            tenant_id=rt.core.identity.current_tenant_id,
            model=model,
            source=source,
            project_id=project_id,
            reasoning_level=reasoning_level,
            stream=stream,
            status=status,
            endpoint=endpoint,
            keyword=keyword,
            start=start,
            end=end,
            sort_by=sort_by,
            sort_dir=sort_dir,
            page=page,
            page_size=page_size,
        )

    @router.get("/api/v1/security/llm-logs/export")
    async def export_llm_logs(
        model: str | None = Query(default=None, max_length=160),
        source: str | None = Query(default=None, max_length=48),
        project_id: str | None = Query(default=None, max_length=120),
        reasoning_level: str | None = Query(default=None, max_length=32),
        stream: str | None = Query(default=None, max_length=16),
        status: str | None = Query(default=None, max_length=16),
        endpoint: str | None = Query(default=None, max_length=160),
        keyword: str | None = Query(default=None, max_length=200),
        start: str | None = Query(default=None, max_length=64),
        end: str | None = Query(default=None, max_length=64),
        lang: str = Query(default="zh", max_length=8),
        tz_offset_minutes: int | None = Query(default=None, ge=-840, le=840),
    ) -> Response:
        require_permission("llmlog.read")
        csv_text = await asyncio.to_thread(
            rt.core.llm_logs.export_csv,
            tenant_id=rt.core.identity.current_tenant_id,
            language="en" if lang.lower().startswith("en") else "zh",
            tz_offset_minutes=tz_offset_minutes,
            filters={
                "model": model,
                "source": source,
                "project_id": project_id,
                "reasoning_level": reasoning_level,
                "stream": stream,
                "status": status,
                "endpoint": endpoint,
                "keyword": keyword,
                "start": start,
                "end": end,
            },
        )
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="wharttest-llm-request-logs.csv"'},
        )

    return router
