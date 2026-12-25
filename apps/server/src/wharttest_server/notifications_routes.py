"""Dedicated FastAPI router for notification channels, rules, deliveries, and inbox (`/api/v1/notifications/*`)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Query, Response
from wharttest_contracts import ServiceError
from wharttest_services.notifications import StoreUnavailable
from wharttest_services.notifications.catalog import plugin_ids_with_events
from wharttest_services.notifications.service_common import MAX_EVENT_FILTER_CHARS
from wharttest_services.oplogs import MAX_PAGE, MAX_PAGE_SIZE

from .route_models import ToggleBody

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_notifications_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    """Create routes for notification management and user inbox."""
    router = APIRouter()

    def _require_notification_read() -> None:
        # 读接口按 notification.view 放行（WHTEST-728：编辑点是 view 的超集，旧 notification.manage
        # 持有者加载时已换算出 view 与 edit）；写、测试发送、导出与重发按按钮只认 notification.edit。
        require_permission("notification.view")

    async def _notification_call(fn: Callable[[], Any]) -> Any:
        """通知接口的统一出口：PG 不可用转成明确的 503，其余 ServiceError 原样抛出。"""
        try:
            return await fn()
        except StoreUnavailable as exc:
            raise ServiceError(
                "notification_backend_unavailable",
                "通知数据库暂不可用，请稍后重试",
                http_status=503,
            ) from exc

    def _notification_enabled(body: dict[str, Any]) -> bool | None:
        enabled = body.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            raise ServiceError(
                "notification_invalid_request",
                "enabled 需要是布尔值",
                data={"field": "enabled"},
                http_status=400,
            )
        return enabled

    @router.get("/api/v1/notifications/meta")
    async def notification_meta() -> dict[str, Any]:
        """规则编辑器所需的静态信息：通道类型、接收人方式、级别、事件目录（中英双语一次下发）。"""
        _require_notification_read()
        return rt.core.notifications.meta()

    @router.get("/api/v1/notifications/recipients")
    async def notification_recipients(
        kind: str = Query(default="users", max_length=20),
        keyword: str = Query(default="", max_length=60),
    ) -> dict[str, Any]:
        """接收人候选（成员 / 角色 / 组织）：只读通讯录，不需要用户管理权限。

        只读调用方（仅 notification.view）只拿 id→name 映射——规则列表渲染够用即可；
        成员邮箱与状态属于通讯录敏感信息，仅管理态保留（供编辑器搜索与展示，WHTEST-731）。
        """
        _require_notification_read()
        return rt.core.notifications.recipient_options(
            tenant_id=rt.core.identity.current_tenant_id,
            kind=kind,
            keyword=keyword,
            include_contact=rt.allowed("notification.edit"),
        )

    @router.get("/api/v1/notifications/channels")
    async def list_notification_channels() -> dict[str, Any]:
        _require_notification_read()
        tenant_id = rt.core.identity.current_tenant_id
        return await _notification_call(
            lambda: rt.core.notifications.list_channels_async(tenant_id=tenant_id)
        )

    @router.post("/api/v1/notifications/channels")
    async def create_notification_channel(body: dict[str, Any]) -> dict[str, Any]:
        """新建邮件 / Webhook 通道。``enabled`` 缺省为启用；显式传 false 则建好先保持停用。"""
        require_permission("notification.edit")
        tenant_id = rt.core.identity.current_tenant_id
        enabled = _notification_enabled(body)
        return await _notification_call(
            lambda: rt.core.notifications.create_channel_async(
                tenant_id=tenant_id,
                kind=str(body.get("kind") or ""),
                name=str(body.get("name") or ""),
                config=body.get("config"),
                enabled=True if enabled is None else enabled,
            )
        )

    @router.post("/api/v1/notifications/channels/test")
    async def test_notification_channel(body: dict[str, Any]) -> dict[str, Any]:
        """测试发送：对已保存的通道（channelId）或草稿配置（kind + config）真实发一条消息并写入发送日志。

        对端不可达时返回 502（notification_channel_test_failed）：测试操作本身执行了，结果是失败。
        """
        require_permission("notification.edit")
        identity = rt.core.identity
        return await _notification_call(
            lambda: rt.core.notifications.test_channel_async(
                payload=body,
                tenant_id=identity.current_tenant_id,
                user_id=identity.current_user_id,
                user_name=identity.current_display_name,
                user_email=identity.current_email,
            )
        )

    @router.put("/api/v1/notifications/channels/{channel_id}")
    async def update_notification_channel(channel_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """更新通道：密钥字段留空表示保留原值；enabled 缺省时保持原开关状态。"""
        require_permission("notification.edit")
        tenant_id = rt.core.identity.current_tenant_id
        enabled = _notification_enabled(body)
        return await _notification_call(
            lambda: rt.core.notifications.update_channel_async(
                channel_id=channel_id,
                tenant_id=tenant_id,
                name=body.get("name"),
                config=body.get("config"),
                enabled=enabled,
            )
        )

    @router.post("/api/v1/notifications/channels/{channel_id}/toggle")
    async def toggle_notification_channel(channel_id: str, body: ToggleBody) -> dict[str, Any]:
        require_permission("notification.edit")
        tenant_id = rt.core.identity.current_tenant_id
        return await _notification_call(
            lambda: rt.core.notifications.update_channel_async(
                channel_id=channel_id, tenant_id=tenant_id, enabled=body.enabled
            )
        )

    @router.delete("/api/v1/notifications/channels/{channel_id}")
    async def delete_notification_channel(channel_id: str) -> dict[str, Any]:
        require_permission("notification.edit")
        tenant_id = rt.core.identity.current_tenant_id
        return await _notification_call(
            lambda: rt.core.notifications.delete_channel_async(
                channel_id=channel_id, tenant_id=tenant_id
            )
        )

    @router.get("/api/v1/notifications/rules")
    async def list_notification_rules() -> dict[str, Any]:
        _require_notification_read()
        tenant_id = rt.core.identity.current_tenant_id
        return await _notification_call(
            lambda: rt.core.notifications.list_rules_async(tenant_id=tenant_id)
        )

    @router.post("/api/v1/notifications/rules")
    async def create_notification_rule(body: dict[str, Any]) -> dict[str, Any]:
        require_permission("notification.edit")
        tenant_id = rt.core.identity.current_tenant_id
        return await _notification_call(
            lambda: rt.core.notifications.create_rule_async(tenant_id=tenant_id, payload=body)
        )

    @router.put("/api/v1/notifications/rules/{rule_id}")
    async def update_notification_rule(rule_id: str, body: dict[str, Any]) -> dict[str, Any]:
        require_permission("notification.edit")
        tenant_id = rt.core.identity.current_tenant_id
        return await _notification_call(
            lambda: rt.core.notifications.update_rule_async(
                rule_id=rule_id, payload=body, tenant_id=tenant_id
            )
        )

    @router.post("/api/v1/notifications/rules/{rule_id}/toggle")
    async def toggle_notification_rule(rule_id: str, body: ToggleBody) -> dict[str, Any]:
        require_permission("notification.edit")
        tenant_id = rt.core.identity.current_tenant_id
        return await _notification_call(
            lambda: rt.core.notifications.set_rule_enabled_async(
                rule_id=rule_id, tenant_id=tenant_id, enabled=body.enabled
            )
        )

    @router.delete("/api/v1/notifications/rules/{rule_id}")
    async def delete_notification_rule(rule_id: str) -> dict[str, Any]:
        require_permission("notification.edit")
        tenant_id = rt.core.identity.current_tenant_id
        return await _notification_call(
            lambda: rt.core.notifications.delete_rule_async(rule_id=rule_id, tenant_id=tenant_id)
        )

    @router.get("/api/v1/notifications/policy")
    async def notification_policy() -> dict[str, Any]:
        """平台通知策略：内置默认流转的目录与开关（NOTIFICATIONS.md §15）。"""
        _require_notification_read()
        tenant_id = rt.core.identity.current_tenant_id
        return await _notification_call(
            lambda: rt.core.notifications.policy_view_async(tenant_id=tenant_id)
        )

    @router.put("/api/v1/notifications/policy")
    async def update_notification_policy(body: dict[str, Any]) -> dict[str, Any]:
        """只改提交的部分：events 逐键开 / 关该事件的默认流转（校验在服务层）。"""
        require_permission("notification.edit")
        identity = rt.core.identity
        return await _notification_call(
            lambda: rt.core.notifications.set_policy_async(
                tenant_id=identity.current_tenant_id,
                events=body.get("events"),
                actor_id=identity.current_user_id,
            )
        )

    @router.get("/api/v1/notifications/deliveries")
    async def list_notification_deliveries(
        channel: str | None = Query(default=None, max_length=64),
        status: str | None = Query(default=None, max_length=20),
        event: str | None = Query(default=None, max_length=MAX_EVENT_FILTER_CHARS),
        keyword: str | None = Query(default=None, max_length=200),
        start: str | None = Query(default=None, max_length=64),
        end: str | None = Query(default=None, max_length=64),
        sort_by: str = Query(default="createdAt", max_length=32),
        sort_dir: str = Query(default="desc", max_length=8),
        page: int = Query(default=1, ge=1, le=MAX_PAGE),
        page_size: int = Query(default=20, ge=1, le=MAX_PAGE_SIZE),
        tz_offset_minutes: int | None = Query(default=None, ge=-840, le=840),
    ) -> dict[str, Any]:
        """发送日志（管理员视角，全部通道）：按时间倒序分页，status=pending 含发送中的记录。

        ``tz_offset_minutes`` 是查看者相对 UTC 的分钟偏移：摘要里的「今日送达」按它算日界。
        """
        _require_notification_read()
        tenant_id = rt.core.identity.current_tenant_id
        return await _notification_call(
            lambda: rt.core.notifications.log_async(
                tenant_id=tenant_id,
                channel_id=channel or "",
                status=status or "",
                event=event or "",
                keyword=keyword or "",
                start=start or "",
                end=end or "",
                sort_by=sort_by,
                sort_dir=sort_dir,
                page=page,
                page_size=page_size,
                tz_offset_minutes=tz_offset_minutes,
            )
        )

    @router.get("/api/v1/notifications/deliveries/export")
    async def export_notification_deliveries(
        channel: str | None = Query(default=None, max_length=64),
        status: str | None = Query(default=None, max_length=20),
        event: str | None = Query(default=None, max_length=MAX_EVENT_FILTER_CHARS),
        keyword: str | None = Query(default=None, max_length=200),
        start: str | None = Query(default=None, max_length=64),
        end: str | None = Query(default=None, max_length=64),
        lang: str = Query(default="zh", max_length=8),
        tz_offset_minutes: int | None = Query(default=None, ge=-840, le=840),
    ) -> Response:
        """按发送日志页当前筛选导出 CSV。导出是 GET，由中间件统一留痕（带筛选条件）。"""
        require_permission("notification.edit")
        tenant_id = rt.core.identity.current_tenant_id
        csv_text = await _notification_call(
            lambda: rt.core.notifications.export_log_csv_async(
                tenant_id=tenant_id,
                language="en" if lang.lower().startswith("en") else "zh",
                tz_offset_minutes=tz_offset_minutes,
                channel_id=channel or "",
                status=status or "",
                event=event or "",
                keyword=keyword or "",
                start=start or "",
                end=end or "",
            )
        )
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="wharttest-notification-log.csv"'},
        )

    @router.post("/api/v1/notifications/deliveries/{delivery_id}/retry")
    async def retry_notification_delivery(delivery_id: str) -> dict[str, Any]:
        """手动重发一条失败的投递：重新排队，并重新开始一轮自动重试（预算从头算）。"""
        require_permission("notification.edit")
        tenant_id = rt.core.identity.current_tenant_id
        return await _notification_call(
            lambda: rt.core.notifications.retry_delivery_async(
                tenant_id=tenant_id, delivery_id=delivery_id
            )
        )

    @router.get("/api/v1/notifications/me")
    async def list_my_notifications(
        unread: bool = False,
        page: int = Query(default=1, ge=1, le=MAX_PAGE),
        page_size: int = Query(default=20, ge=1, le=50),
    ) -> dict[str, Any]:
        """个人通知中心：登录即可读自己的站内信，不需要通知管理权限（notification.*）。"""
        identity = rt.core.identity
        return await _notification_call(
            lambda: rt.core.notifications.inbox_async(
                tenant_id=identity.current_tenant_id,
                user_id=identity.current_user_id,
                unread_only=unread,
                page=page,
                page_size=page_size,
            )
        )

    @router.get("/api/v1/notifications/me/unread-count")
    async def my_unread_notification_count() -> dict[str, Any]:
        identity = rt.core.identity
        return await _notification_call(
            lambda: rt.core.notifications.unread_count_async(
                tenant_id=identity.current_tenant_id, user_id=identity.current_user_id
            )
        )

    @router.post("/api/v1/notifications/me/read")
    async def mark_my_notifications_read(body: dict[str, Any]) -> dict[str, Any]:
        """把指定的站内信标记为已读（只能改自己的记录）。"""
        identity = rt.core.identity
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids or len(ids) > 200:
            raise ServiceError(
                "notification_invalid_request",
                "ids 需要是 1 到 200 个投递记录 ID",
                http_status=400,
            )
        # 逐项校验，不能把空串 / null 过滤掉：过滤后为空列表在存储层表示「没有限定 = 全部已读」，
        # 一个畸形请求就会把整个收件箱标记为已读。
        if any(not isinstance(item, str) or not item.strip() for item in ids):
            raise ServiceError(
                "notification_invalid_request",
                "ids 的每一项都需要是非空字符串",
                http_status=400,
            )
        delivery_ids = [item.strip() for item in ids]
        return await _notification_call(
            lambda: rt.core.notifications.mark_read_async(
                tenant_id=identity.current_tenant_id,
                user_id=identity.current_user_id,
                delivery_ids=delivery_ids,
            )
        )

    @router.post("/api/v1/notifications/me/read-all")
    async def mark_all_my_notifications_read() -> dict[str, Any]:
        identity = rt.core.identity
        return await _notification_call(
            lambda: rt.core.notifications.mark_read_async(
                tenant_id=identity.current_tenant_id, user_id=identity.current_user_id
            )
        )

    def _visible_projects() -> list[dict[str, str]]:
        """本人可见的进行中项目（在事件循环线程上读身份服务；给项目选择器用）。"""
        items = [
            {"id": str(project.id), "name": str(getattr(project, "name", "") or project.id)}
            for project in rt.core.identity.list_projects(apply_scope=True)
            if getattr(project, "status", "active") == "active"
        ]
        items.sort(key=lambda item: (item["name"], item["id"]))
        return items[:200]

    async def _project_scoped_plugins() -> frozenset[str]:
        """当前租户里「项目级」的插件集合：个人通知设置据此决定插件事件列在平台一栏还是项目一栏。

        与插件事件接入闸同源：先异步读本租户的导航覆盖再判作用域，不在事件循环上做同步 PG 读。
        覆盖读不到时按清单默认放置算——只影响事件列在哪一栏，不影响任何访问权。事件还挂在目录上、
        插件本体已经解析不到的（卸载 / reload 的注销宽限窗口），同样按平台级算：绝不能让一个过期
        插件 id 把整个偏好接口打挂。
        """
        tenant_id = rt.core.identity.current_tenant_id
        try:
            overrides = await rt.plugin_nav_store.list_for_tenant_async(tenant_id)
        except ServiceError:
            overrides = {}
        scoped: set[str] = set()
        for plugin_id in plugin_ids_with_events():
            try:
                if rt.is_project_scoped_plugin(plugin_id, tenant_id=tenant_id, overrides=overrides):
                    scoped.add(plugin_id)
            except ServiceError:
                # resolve_plugin_id 对不在册的插件抛 plugin_not_found：宽限窗口内的过期 id 按平台级算。
                continue
        return frozenset(scoped)

    @router.get("/api/v1/notifications/me/preferences")
    async def my_notification_preferences() -> dict[str, Any]:
        """个人通知设置（登录即可，只读自己的；NOTIFICATIONS.md §12.3）。"""
        identity = rt.core.identity
        project_scoped_plugins = await _project_scoped_plugins()
        return await _notification_call(
            lambda: rt.core.notifications.preference_view_async(
                tenant_id=identity.current_tenant_id,
                user_id=identity.current_user_id,
                user_email=identity.current_email,
                projects=_visible_projects(),
                project_scoped_plugins=project_scoped_plugins,
            )
        )

    @router.put("/api/v1/notifications/me/preferences")
    async def update_my_notification_preferences(body: dict[str, Any]) -> dict[str, Any]:
        """只改提交的部分：channels 整体替换，events 逐键整条替换（null 恢复默认）。"""
        identity = rt.core.identity
        projects = _visible_projects()
        project_scoped_plugins = await _project_scoped_plugins()
        ids = {item["id"] for item in projects}
        view = await _notification_call(
            lambda: rt.core.notifications.update_preferences_async(
                tenant_id=identity.current_tenant_id,
                user_id=identity.current_user_id,
                user_email=identity.current_email,
                payload=body,
                projects_visible=lambda project_id: project_id in ids,
                project_scoped_plugins=project_scoped_plugins,
            )
        )
        # 服务返回的视图里 projects 是空的：路由层用刚算出的同一份列表补回去。
        return {**view, "projects": projects}

    return router
