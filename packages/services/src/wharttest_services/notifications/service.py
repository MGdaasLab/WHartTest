"""CoreNotificationService：通知渠道、事件规则、分发与个人通知中心（服务 · 通知管理）。

职责与边界：

- **渠道**：站内信是内置单例（恒启用、不可删除），邮件（SMTP）与 Webhook 可建多个、各自开关；
  通道类型集中在注册表里，后续插件通道走同一条规则 / 日志链路（``notification.channel@1`` 接缝）。
- **规则**：事件 → 渠道 → 接收人（全体 / 按角色 / 按组织 / 指定成员 / 操作人），可选级别与标题正文模板。
  规则只引用事件目录里的键，目录由 ``catalog.py`` 集中维护。
- **分发**：写请求成功后由 ``ForcedAuditMiddleware`` 交来一次操作观测，命中规则就展开成投递记录。
  站内信直接落收件箱；邮件 / Webhook 先落 ``pending`` 记录，由后台 worker 认领发送、失败按退避重试，
  外部副作用从不出现在请求事务里（PLATFORM-ARCHITECTURE 的 outbox 口径）。
- **去重**：同一条规则对同一对象在窗口内只产生一条投递，重复次数累加在原记录上，防止告警风暴。
- **持久化**：全部走专用 PG 表（见 ``store.py``），本服务不进 pickle 快照，因此可以持有锁与 asyncio 对象。
- **线程模型**：``self._lock`` 只保护内存结构，绝不在持锁期间做 IO；需要读身份服务的通讯录快照时
  一律在事件循环线程上拷贝一份，再到工作线程里只读使用。
- 本服务**不加入** ``DatabasePersistenceManager.SERVICE_NAMES``。
"""

from __future__ import annotations

from .service_common import (
    ANON_WINDOW_LIMIT,
    DEDUPE_LIMIT,
    DEDUPE_MAX_MINUTES,
    DEFAULT_RETENTION_DAYS,
    DEFAULT_TENANT,
    EMITTED_FACTS,
    INAPP_CHANNEL_ID,
    MAX_ATTEMPTS,
    MAX_CHANNELS,
    MAX_RECIPIENTS,
    MAX_RULES,
    PURGE_INTERVAL_SECONDS,
    RECIPIENT_MODES,
    RECIPIENT_OPTION_LIMIT,
    RECOVERY_POLL_SECONDS,
    REPEAT_FLUSH_SECONDS,
    RETENTION_ENV,
    RETRY_DELAYS,
    RULE_SPEC_KEYS,
    STOP_DRAIN_SECONDS,
    WORKER_POLL_SECONDS,
    _resolve_recipients,
    _retention_days,
)
from .service_config import NotificationConfigMixin
from .service_dispatch import NotificationDispatchMixin
from .service_inbox_logs import NotificationInboxLogsMixin
from .service_policy import NotificationPolicyMixin
from .service_prefs import NotificationPreferencesMixin


class CoreNotificationService(
    NotificationConfigMixin,
    NotificationDispatchMixin,
    NotificationInboxLogsMixin,
    NotificationPreferencesMixin,
    NotificationPolicyMixin,
):
    """通知渠道配置、事件规则匹配、Outbox 异步投递与个人通知中心服务。"""


__all__ = [
    "ANON_WINDOW_LIMIT",
    "CoreNotificationService",
    "DEDUPE_LIMIT",
    "DEDUPE_MAX_MINUTES",
    "DEFAULT_RETENTION_DAYS",
    "DEFAULT_TENANT",
    "EMITTED_FACTS",
    "INAPP_CHANNEL_ID",
    "MAX_ATTEMPTS",
    "MAX_CHANNELS",
    "MAX_RECIPIENTS",
    "MAX_RULES",
    "PURGE_INTERVAL_SECONDS",
    "RECIPIENT_MODES",
    "RECIPIENT_OPTION_LIMIT",
    "RECOVERY_POLL_SECONDS",
    "REPEAT_FLUSH_SECONDS",
    "RETENTION_ENV",
    "RETRY_DELAYS",
    "RULE_SPEC_KEYS",
    "STOP_DRAIN_SECONDS",
    "WORKER_POLL_SECONDS",
    "_resolve_recipients",
    "_retention_days",
]
