"""通知服务（服务 · 通知管理）：渠道、事件规则、分发投递与个人通知中心。

模块划分：

- ``catalog``：操作事件目录（路由模板 → 事件键，中英文案）。
- ``events``：把一次写操作的观测值归一成 ``OperationEvent``。
- ``channels``：通道类型注册表、配置校验与脱敏、邮件 / Webhook 投递。
- ``store``：渠道 / 规则 / 投递记录的 PostgreSQL 存储与内存模式。
- ``service``：``CoreNotificationService``——配置、规则匹配、去重、后台投递 worker、收件箱与发送日志。
"""

from .catalog import (
    EVENTS,
    ROUTE_BINDINGS,
    catalog_payload,
    events_for_route,
    match_route,
    plugin_ids_with_events,
    route_has_default_audience,
    single_object_route,
)
from .channels import CHANNEL_KINDS, TEST_EVENT, ChannelKind, register_channel_kind
from .events import OperationEvent, build_operation_event, build_operation_events
from .service import INAPP_CHANNEL_ID, CoreNotificationService
from .store import NotificationStore, StoreUnavailable
from .subjects import needs_members_after, subject_capture_route

__all__ = [
    "CHANNEL_KINDS",
    "EVENTS",
    "INAPP_CHANNEL_ID",
    "ChannelKind",
    "CoreNotificationService",
    "NotificationStore",
    "OperationEvent",
    "ROUTE_BINDINGS",
    "StoreUnavailable",
    "TEST_EVENT",
    "build_operation_event",
    "build_operation_events",
    "catalog_payload",
    "events_for_route",
    "match_route",
    "needs_members_after",
    "plugin_ids_with_events",
    "route_has_default_audience",
    "single_object_route",
    "subject_capture_route",
    "register_channel_kind",
]
