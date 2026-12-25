"""平台仪表盘的运行态势扩展聚合（执行节点 / 通知投递 / 近 24h 操作日志 / 流程 SOP）。

按租户、当前项目策略与 RBAC 权限严格裁剪（无权字段返回 None），
异步路径下所有 PostgreSQL 同步 IO 均走 *_async / asyncio.to_thread，不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from wharttest_services.item_scope import filter_visible_items, scope_of

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def resolve_date_range_bounds(
    start_date: date | None,
    end_date: date | None,
    tz_offset_minutes: int | None = None,
) -> tuple[datetime, datetime] | None:
    """将查看者本地日历区间 [start_date, end_date] 转换为 UTC 闭区间 [start_dt, end_dt]。"""
    if start_date is None and end_date is None:
        return None
    eff_end = end_date or start_date
    eff_start = start_date or eff_end
    assert eff_start is not None and eff_end is not None
    if eff_start > eff_end:
        eff_start, eff_end = eff_end, eff_start
    tz = (
        timezone(timedelta(minutes=max(-840, min(840, tz_offset_minutes))))
        if tz_offset_minutes is not None
        else UTC
    )
    start_utc = datetime(
        eff_start.year, eff_start.month, eff_start.day, 0, 0, 0, tzinfo=tz
    ).astimezone(UTC)
    end_utc = datetime(
        eff_end.year, eff_end.month, eff_end.day, 23, 59, 59, 999999, tzinfo=tz
    ).astimezone(UTC)
    return start_utc, end_utc


def _summarize_nodes(
    raw_nodes: list[dict[str, Any]],
    *,
    user_id: str | None,
) -> dict[str, int]:
    visible = filter_visible_items(raw_nodes, user_id=user_id)
    total = len(visible)
    online = sum(1 for item in visible if str(item.get("status") or "") == "online")
    read_only = sum(1 for item in visible if bool(item.get("readOnly", False)))
    private_count = sum(1 for item in visible if scope_of(item) == "private")
    public_count = total - private_count
    return {
        "total": total,
        "online": online,
        "offline": max(0, total - online),
        "readOnly": read_only,
        "public": public_count,
        "private": private_count,
        "projectAllowed": total,
    }


def _summarize_sops_payload(payload: dict[str, Any]) -> dict[str, Any]:
    items = [item for item in (payload.get("items") or []) if isinstance(item, dict)]
    steps_total = sum(
        len(item.get("steps") or [])
        for item in items
        if isinstance(item.get("steps"), list)
    )
    default_sop = next((item for item in items if bool(item.get("isDefault"))), None) or (
        items[0] if items else None
    )
    return {
        "total": len(items),
        "stepsTotal": steps_total,
        "defaultSopName": str((default_sop or {}).get("name") or "").strip(),
    }


def _summarize_sops(rt: PlatformRuntime) -> dict[str, Any]:
    try:
        return _summarize_sops_payload(
            rt.core.sops.list_sops(
                tenant_id=rt.core.identity.current_tenant_id,
                user_id=rt.core.identity.current_user_id,
            )
        )
    except Exception:  # noqa: BLE001 - 单域降级不拖垮总览
        return {"total": 0, "stepsTotal": 0, "defaultSopName": ""}


def _resolve_scope(rt: PlatformRuntime) -> dict[str, Any]:
    tenant_id = rt.core.identity.current_tenant_id
    is_admin = "*" in rt.core.identity.permissions_set()
    # 按钮级权限（docs/PERMISSION-ACTIONS.md §4）：节点列表 = node.view ∪ 管理类动作 ∪ node.exec，
    # 与 GET /api/v1/nodes 同口径（管理类动作与 exec 不蕴含 view，逐点列出）；通知读只认 notification.view。
    can_view_nodes = is_admin or any(
        rt.allowed(point) for point in ("node.view", "node.create", "node.edit", "node.delete", "node.exec")
    )
    can_view_notifications = is_admin or rt.allowed("notification.view")
    can_view_oplogs = is_admin or rt.allowed("oplog.read")
    since_24h = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    return {
        "tenant_id": tenant_id,
        "user_id": rt.core.identity.current_user_id,
        "can_view_nodes": can_view_nodes,
        "can_view_notifications": can_view_notifications,
        "can_view_oplogs": can_view_oplogs,
        "since_24h": since_24h,
    }


def collect_operational_overview_sync(
    rt: PlatformRuntime,
    *,
    tz_offset_minutes: int | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> dict[str, Any]:
    """同步聚合入口（供单元测试或同步调用方使用）。"""
    scope = _resolve_scope(rt)
    tenant_id = scope["tenant_id"]
    bounds = resolve_date_range_bounds(start_date, end_date, tz_offset_minutes)
    win_start = bounds[0].isoformat() if bounds else None
    win_end = bounds[1].isoformat() if bounds else None

    nodes_summary: dict[str, int] | None = None
    if scope["can_view_nodes"]:
        try:
            raw_nodes = rt.node_gateway.list_nodes(tenant_id=tenant_id)
        except Exception:  # noqa: BLE001 - 单域降级不拖垮总览
            raw_nodes = []
        nodes_summary = _summarize_nodes(
            raw_nodes,
            user_id=scope["user_id"],
        )

    notifications_summary: dict[str, Any] | None = None
    if scope["can_view_notifications"]:
        try:
            notifications_summary = rt.core.notifications.dashboard_summary(
                tenant_id=tenant_id,
                tz_offset_minutes=tz_offset_minutes,
                start=win_start,
                end=win_end,
            )
        except Exception:  # noqa: BLE001 - 单域降级不拖垮总览
            notifications_summary = {
                "channelsTotal": 0,
                "channelsEnabled": 0,
                "rulesTotal": 0,
                "rulesEnabled": 0,
                "sentToday": 0,
                "pending": 0,
                "failed": 0,
                "degraded": True,
            }

    oplogs_summary: dict[str, Any] | None = None
    if scope["can_view_oplogs"]:
        try:
            raw_op = rt.core.oplogs.summary_since(
                tenant_id=tenant_id,
                start=win_start or scope["since_24h"],
                end=win_end,
            )
            oplogs_summary = {
                "total24h": int(raw_op.get("total") or 0),
                "failed24h": int(raw_op.get("failed") or 0),
                "degraded": bool(raw_op.get("degraded", False)),
            }
        except Exception:  # noqa: BLE001 - 单域降级不拖垮总览
            oplogs_summary = {"total24h": 0, "failed24h": 0, "degraded": True}

    return {
        "nodes": nodes_summary,
        "notifications": notifications_summary,
        "oplogs": oplogs_summary,
        "sops": _summarize_sops(rt),
    }


async def collect_operational_overview_async(
    rt: PlatformRuntime,
    *,
    tz_offset_minutes: int | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> dict[str, Any]:
    """异步聚合入口：并发执行 PG IO（全部走 *_async / asyncio.to_thread）。"""
    scope = _resolve_scope(rt)
    tenant_id = scope["tenant_id"]
    bounds = resolve_date_range_bounds(start_date, end_date, tz_offset_minutes)
    win_start = bounds[0].isoformat() if bounds else None
    win_end = bounds[1].isoformat() if bounds else None

    async def _load_nodes() -> dict[str, int] | None:
        if not scope["can_view_nodes"]:
            return None
        try:
            raw_nodes = await rt.node_gateway.list_nodes_async(tenant_id=tenant_id)
        except Exception:  # noqa: BLE001 - 单域降级不拖垮总览
            raw_nodes = []
        return _summarize_nodes(
            raw_nodes,
            user_id=scope["user_id"],
        )

    async def _load_notifications() -> dict[str, Any] | None:
        if not scope["can_view_notifications"]:
            return None
        try:
            return await rt.core.notifications.dashboard_summary_async(
                tenant_id=tenant_id,
                tz_offset_minutes=tz_offset_minutes,
                start=win_start,
                end=win_end,
            )
        except Exception:  # noqa: BLE001 - 单域降级不拖垮总览
            return {
                "channelsTotal": 0,
                "channelsEnabled": 0,
                "rulesTotal": 0,
                "rulesEnabled": 0,
                "sentToday": 0,
                "pending": 0,
                "failed": 0,
                "degraded": True,
            }

    async def _load_oplogs() -> dict[str, Any] | None:
        if not scope["can_view_oplogs"]:
            return None
        try:
            raw_op = await asyncio.to_thread(
                rt.core.oplogs.summary_since,
                tenant_id=tenant_id,
                start=win_start or scope["since_24h"],
                end=win_end,
            )
            return {
                "total24h": int(raw_op.get("total") or 0),
                "failed24h": int(raw_op.get("failed") or 0),
                "degraded": bool(raw_op.get("degraded", False)),
            }
        except Exception:  # noqa: BLE001 - 单域降级不拖垮总览
            return {"total24h": 0, "failed24h": 0, "degraded": True}

    async def _load_sops() -> dict[str, Any]:
        try:
            payload = await rt.core.sops.list_sops_async(
                tenant_id=rt.core.identity.current_tenant_id,
                user_id=rt.core.identity.current_user_id,
            )
            return _summarize_sops_payload(payload)
        except Exception:  # noqa: BLE001 - 单域降级不拖垮总览
            return {"total": 0, "stepsTotal": 0, "defaultSopName": ""}

    nodes_summary, notifications_summary, oplogs_summary, sops_summary = await asyncio.gather(
        _load_nodes(),
        _load_notifications(),
        _load_oplogs(),
        _load_sops(),
    )
    return {
        "nodes": nodes_summary,
        "notifications": notifications_summary,
        "oplogs": oplogs_summary,
        "sops": sops_summary,
    }
