"""Personal inbox, delivery logs, dashboard summary, CSV export, channel testing, and retention purge."""

from __future__ import annotations

import csv
import io
import json
import threading
from collections.abc import Callable, Iterable
from datetime import timedelta, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import uuid4

from wharttest_contracts import ServiceError

from ..oplogs import (
    _CSV_BOM,
    _csv_cell,
    _format_csv_time,
    encode_detail,
)
from .catalog import CHANNEL_INAPP, event_spec
from .channels import (
    CHANNEL_KINDS,
    TEST_EVENT,
    ChannelValidationError,
    SendResult,
    normalize_config,
    send_email,
    send_webhook,
    test_message,
)
from .links import normalize_legacy_plugin_link
from .service_common import (
    _CSV_STATUS,
    _EMAIL_RE,
    DEFAULT_TENANT,
    INAPP_CHANNEL_ID,
    _backend_unavailable,
    _clean_name,
    _display_status,
    _log_filters,
    _payload_json,
    _single_line,
)
from .store import (
    EXPORT_ROW_LIMIT,
    NotificationStore,
    StoreUnavailable,
    now_iso,
)


def _event_label(key: str, zh: bool) -> str:
    """事件列显示与页面一致的本地化事件名；目录外的事件（如插件停用后）回退到原始键。"""
    if key == TEST_EVENT:
        return "通道测试" if zh else "Channel test"
    spec = event_spec(key)
    if spec is None:
        return key
    return spec.label_zh if zh else spec.label_en


class NotificationInboxLogsMixin:
    """Personal inbox, delivery logs, dashboard summary, manual retry, CSV export, channel test, and purge."""

    if TYPE_CHECKING:
        store: NotificationStore
        _lock: threading.RLock
        _channels: dict[str, dict[str, Any]]
        _rules: dict[str, dict[str, Any]]

        async def _io(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any: ...
        def _require_loaded(self) -> None: ...
        def _schedule(self, delivery_id: str, delay: float) -> None: ...
        def _wake_worker(self) -> None: ...
        def _language(self) -> str: ...
        def _recipient_language(self, tenant_id: str, user_id: str) -> str: ...
        def _make_row(
            self,
            *,
            tenant_id: str,
            user_id: str,
            rule_id: str,
            rule_name: str,
            event: str,
            level: str,
            channel: dict[str, Any],
            target: str,
            status: str,
            content: dict[str, Any],
            now: str,
        ) -> dict[str, Any]: ...

    # ------------------------------------------------------------------
    # 个人通知中心（登录即可，只读写自己的站内信）
    # ------------------------------------------------------------------
    @staticmethod
    def _delivery_view(row: dict[str, Any], channels: dict[str, dict[str, Any]]) -> dict[str, Any]:
        payload = _payload_json(row.get("payload_json"))
        channel = channels.get(str(row.get("channel_id") or ""))
        return {
            "id": str(row.get("id") or ""),
            "channelId": str(row.get("channel_id") or ""),
            "channelKind": str(row.get("channel_kind") or ""),
            "channelName": str(channel["name"]) if channel else "",
            "ruleId": str(row.get("rule_id") or ""),
            "ruleName": str(row.get("rule_name") or ""),
            "event": str(row.get("event") or ""),
            "group": str(payload.get("group") or ""),
            "level": str(row.get("level") or "info"),
            "target": str(row.get("target") or ""),
            "title": str(row.get("title") or ""),
            "body": str(row.get("body") or ""),
            # 升级前落库的项目级插件事件链接缺 /p/<slug> 段：读出来时归一到现行路由，存量通知点了才不再 404。
            "link": normalize_legacy_plugin_link(
                str(row.get("link") or ""),
                plugin_id=str(payload.get("pluginId") or ""),
                project_id=str(payload.get("projectId") or ""),
            ),
            "status": str(row.get("status") or ""),
            "displayStatus": _display_status(row),
            "readAt": str(row.get("read_at") or ""),
            "repeatCount": int(row.get("repeat_count") or 0),
            "attemptCount": int(row.get("attempt_count") or 0),
            "nextAttemptAt": str(row.get("next_attempt_at") or ""),
            "lastError": str(row.get("last_error") or ""),
            "latencyMs": row.get("latency_ms"),
            "createdAt": str(row.get("created_at") or ""),
            "sentAt": str(row.get("sent_at") or ""),
            "payload": payload,
        }

    def _channels_snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return dict(self._channels)

    def inbox(
        self,
        *,
        tenant_id: str,
        user_id: str,
        unread_only: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        page_data = self.store.list_inbox(
            tenant_id=tenant_id,
            user_id=user_id,
            unread_only=unread_only,
            page=page,
            page_size=page_size,
        )
        channels = self._channels_snapshot()
        return {
            **page_data,
            "items": [self._delivery_view(row, channels) for row in page_data["items"]],
        }

    def mark_read(
        self, *, tenant_id: str, user_id: str, delivery_ids: Iterable[str] | None = None
    ) -> dict[str, Any]:
        updated = self.store.mark_read(
            tenant_id=tenant_id, user_id=user_id, delivery_ids=delivery_ids
        )
        return {"ok": True, "updated": updated}

    async def inbox_async(
        self,
        *,
        tenant_id: str,
        user_id: str,
        unread_only: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        return await self._io(
            self.inbox,
            tenant_id=tenant_id,
            user_id=user_id,
            unread_only=unread_only,
            page=page,
            page_size=page_size,
        )

    async def unread_count_async(self, *, tenant_id: str, user_id: str) -> dict[str, Any]:
        return await self._io(self.store.unread_count, tenant_id=tenant_id, user_id=user_id)

    async def mark_read_async(
        self, *, tenant_id: str, user_id: str, delivery_ids: Iterable[str] | None = None
    ) -> dict[str, Any]:
        return await self._io(
            self.mark_read, tenant_id=tenant_id, user_id=user_id, delivery_ids=delivery_ids
        )

    # ------------------------------------------------------------------
    # 发送日志（管理员视角，全部通道）
    # ------------------------------------------------------------------
    def log(
        self,
        *,
        tenant_id: str,
        channel_id: str = "",
        status: str = "",
        event: str = "",
        keyword: str = "",
        start: str = "",
        end: str = "",
        sort_by: str = "createdAt",
        sort_dir: str = "desc",
        page: int = 1,
        page_size: int = 20,
        tz_offset_minutes: int | None = None,
    ) -> dict[str, Any]:
        """发送日志。``tz_offset_minutes`` 是查看者相对 UTC 的分钟偏移：「今日送达」按它算日界。"""
        self._require_loaded()
        filters = _log_filters(
            channel_id=channel_id, status=status, event=event, keyword=keyword, start=start, end=end
        )
        channels = self._channels_snapshot()
        page_data = self.store.list_log(
            tenant_id=tenant_id,
            sort_by=sort_by,
            sort_dir=sort_dir,
            channel_names={str(cid): str(rec.get("name") or "") for cid, rec in channels.items()},
            page=page,
            page_size=page_size,
            **filters,
        )
        summary = self.store.summary(
            tenant_id=tenant_id, tz_offset_minutes=tz_offset_minutes
        )
        return {
            **page_data,
            "items": [self._delivery_view(row, channels) for row in page_data["items"]],
            "summary": summary,
        }

    def dashboard_summary(
        self,
        *,
        tenant_id: str,
        tz_offset_minutes: int | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        """仪表盘轻量聚合：渠道/规则启用概况与投递汇总（不暴露任何渠道凭据）。"""
        try:
            self._require_loaded()
        except ServiceError:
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
        with self._lock:
            channels = [
                record
                for record in self._channels.values()
                if record.get("builtin") or record.get("tenant_id") == tenant_id
            ]
            rules = [
                record for record in self._rules.values() if record.get("tenant_id") == tenant_id
            ]
        delivery = self.store.summary(
            tenant_id=tenant_id,
            tz_offset_minutes=tz_offset_minutes,
            start=start,
            end=end,
        )
        return {
            "channelsTotal": len(channels),
            "channelsEnabled": sum(1 for item in channels if bool(item.get("enabled", True))),
            "rulesTotal": len(rules),
            "rulesEnabled": sum(1 for item in rules if bool(item.get("enabled", True))),
            "sentToday": int(delivery.get("sentToday") or 0),
            "pending": int(delivery.get("pending") or 0),
            "failed": int(delivery.get("failed") or 0),
            "degraded": bool(delivery.get("degraded", False)),
        }

    async def dashboard_summary_async(
        self,
        *,
        tenant_id: str,
        tz_offset_minutes: int | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        return await self._io(
            self.dashboard_summary,
            tenant_id=tenant_id,
            tz_offset_minutes=tz_offset_minutes,
            start=start,
            end=end,
        )

    def retry_delivery(self, *, tenant_id: str, delivery_id: str) -> dict[str, Any]:
        """手动重发一条失败的投递：重新排队并重新开始一轮自动重试（最多 ``MAX_ATTEMPTS`` 次）。

        运维修好对端之后点「重发」，遇到仍然暂时性的故障应当自己恢复，所以重试预算从头算；
        遇到不可重试的错误（配置问题）仍然立即失败。
        """
        self._require_loaded()
        try:
            # 严格读取：数据库暂不可用时要报「暂不可用」（503），不能把查不到误报成「记录不存在」。
            row = self.store.get_delivery(delivery_id, strict=True)
        except StoreUnavailable as exc:
            raise _backend_unavailable() from exc
        if row is None or str(row.get("tenant_id") or "") != tenant_id:
            raise ServiceError("notification_delivery_not_found", "投递记录不存在", http_status=404)
        if str(row.get("status") or "") != "failed":
            raise ServiceError(
                "notification_delivery_not_retryable",
                "只有发送失败的记录可以重发",
                http_status=409,
            )
        try:
            # 重发必须落盘成功才算数：写不进去同样是「暂不可用」，不能落到下面那条「不能重发」上。
            retried = self.store.retry_delivery(delivery_id, now=now_iso())
        except StoreUnavailable as exc:
            raise _backend_unavailable() from exc
        if not retried:
            raise ServiceError(
                "notification_delivery_not_retryable",
                "只有发送失败的记录可以重发",
                http_status=409,
            )
        self._schedule(delivery_id, 0.0)
        self._wake_worker()
        return {"ok": True, "id": delivery_id}

    async def log_async(
        self,
        *,
        tenant_id: str,
        channel_id: str = "",
        status: str = "",
        event: str = "",
        keyword: str = "",
        start: str = "",
        end: str = "",
        sort_by: str = "createdAt",
        sort_dir: str = "desc",
        page: int = 1,
        page_size: int = 20,
        tz_offset_minutes: int | None = None,
    ) -> dict[str, Any]:
        return await self._io(
            self.log,
            tenant_id=tenant_id,
            channel_id=channel_id,
            status=status,
            event=event,
            keyword=keyword,
            start=start,
            end=end,
            sort_by=sort_by,
            sort_dir=sort_dir,
            page=page,
            page_size=page_size,
            tz_offset_minutes=tz_offset_minutes,
        )

    async def retry_delivery_async(self, *, tenant_id: str, delivery_id: str) -> dict[str, Any]:
        return await self._io(self.retry_delivery, tenant_id=tenant_id, delivery_id=delivery_id)

    def export_log_csv(
        self,
        *,
        tenant_id: str,
        language: str = "zh",
        tz_offset_minutes: int | None = None,
        channel_id: str = "",
        status: str = "",
        event: str = "",
        keyword: str = "",
        start: str = "",
        end: str = "",
    ) -> str:
        """按发送日志页当前筛选导出 CSV（导出动作自身由中间件统一留痕）。

        PG 已配置但不可用时直接抛错：宁可明确失败，也不返回一份「只有表头」的文件。
        """
        self._require_loaded()
        filters = _log_filters(
            channel_id=channel_id, status=status, event=event, keyword=keyword, start=start, end=end
        )
        page = self.store.list_log(
            tenant_id=tenant_id, page=1, page_size=EXPORT_ROW_LIMIT, **filters
        )
        if page.get("degraded"):
            raise ServiceError(
                "notification_backend_unavailable",
                "通知数据库暂不可用，导出已中止",
                http_status=503,
            )
        channels = self._channels_snapshot()
        zh = language != "en"
        headers = (
            ["时间", "通道", "事件", "接收方", "状态", "尝试次数", "失败原因"]
            if zh
            else [
                "Time",
                "Channel",
                "Event",
                "Recipient",
                "Status",
                "Attempts",
                "Error",
            ]
        )
        tz = (
            timezone(timedelta(minutes=max(-14 * 60, min(14 * 60, int(tz_offset_minutes)))))
            if tz_offset_minutes is not None
            else None
        )
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(headers)
        for row in page["items"]:
            view = self._delivery_view(row, channels)
            channel = channels.get(view["channelId"])
            status_label = _CSV_STATUS[view["displayStatus"]][0 if zh else 1]
            if channel is not None and channel["builtin"]:
                # 内置站内信的名字是系统文案：跟随导出语言，而不是库里那条中文名。
                kind = CHANNEL_KINDS[channel["kind"]]
                channel_label = kind.label_zh if zh else kind.label_en
            else:
                channel_label = channel["name"] if channel else view["channelId"]
            writer.writerow(
                [
                    _csv_cell(_format_csv_time(view["createdAt"], tz)),
                    _csv_cell(channel_label),
                    _csv_cell(_event_label(view["event"], zh)),
                    _csv_cell(view["target"] or "-"),
                    _csv_cell(status_label),
                    _csv_cell(view["attemptCount"]),
                    _csv_cell(view["lastError"] or "-"),
                ]
            )
        total = int(page.get("total") or 0)
        if total > len(page["items"]):
            note = (
                f"已截断：共 {total} 条，仅导出最新的 {len(page['items'])} 条"
                if zh
                else f"Truncated: {total} rows in total, only the newest {len(page['items'])} exported"
            )
            writer.writerow([note] + ["-"] * (len(headers) - 1))
        return _CSV_BOM + buf.getvalue()

    async def export_log_csv_async(
        self,
        *,
        tenant_id: str,
        language: str,
        tz_offset_minutes: int | None,
        channel_id: str,
        status: str,
        event: str,
        keyword: str,
        start: str,
        end: str,
    ) -> str:
        return await self._io(
            self.export_log_csv,
            tenant_id=tenant_id,
            language=language,
            tz_offset_minutes=tz_offset_minutes,
            channel_id=channel_id,
            status=status,
            event=event,
            keyword=keyword,
            start=start,
            end=end,
        )

    # ------------------------------------------------------------------
    # 通道测试发送
    # ------------------------------------------------------------------
    def _prepare_test(
        self, *, payload: dict[str, Any], tenant_id: str
    ) -> tuple[dict[str, Any], str]:
        """解析测试目标：已保存的通道（``channelId``）或草稿配置（``kind`` + ``config``）。

        返回 (通道记录, 测试收件人邮箱)。

        - ``channelId`` + ``config``：编辑中的通道，草稿覆盖在已保存的配置上再测
          （密钥 / 地址 / 请求头留空沿用已存值），所以「改了主机再点测试」测的是当前表单。
        - 只有 ``kind`` + ``config``：未保存的草稿，没有「已存密钥」可继承，密钥以请求体为准。
        """
        payload = payload if isinstance(payload, dict) else {}
        channel_id = _single_line(payload.get("channelId"), limit=64)
        if channel_id:
            with self._lock:
                current = self._channels.get(channel_id)
                record = dict(current) if current is not None else None
            if record is None or not (record["builtin"] or record["tenant_id"] == tenant_id):
                raise ServiceError("notification_channel_not_found", "通道不存在", http_status=404)
            draft = payload.get("config")
            if not record["builtin"] and isinstance(draft, dict):
                record["config"] = normalize_config(
                    record["kind"], draft, current["config"] if current is not None else None
                )
                record["name"] = _clean_name(payload.get("name"), limit=60) or record["name"]
        else:
            kind = str(payload.get("kind") or "")
            kind_spec = CHANNEL_KINDS.get(kind)
            if kind_spec is None or kind_spec.builtin:
                raise ServiceError(
                    "notification_channel_kind_unknown",
                    f"未知的通道类型：{kind}",
                    http_status=400,
                )
            record = {
                "id": "",
                "tenant_id": tenant_id,
                "kind": kind,
                "name": _clean_name(payload.get("name"), limit=60) or kind_spec.label_zh,
                "enabled": True,
                "builtin": False,
                "config": normalize_config(kind, payload.get("config")),
                "created_at": "",
                "updated_at": "",
            }
        recipient = _single_line(payload.get("recipientEmail"), limit=320)
        if recipient and not _EMAIL_RE.match(recipient):
            raise ChannelValidationError("recipientEmail", "测试收件人邮箱格式不正确")
        if record["kind"] == "email":
            recipient = recipient or next(iter(record["config"].get("recipients") or ()), "")
        elif recipient:
            raise ChannelValidationError("recipientEmail", "只有邮件通道支持指定测试收件人")
        return record, recipient

    async def test_channel_async(
        self,
        *,
        payload: dict[str, Any],
        tenant_id: str,
        user_id: str,
        user_name: str,
        user_email: str,
    ) -> dict[str, Any]:
        """发送一条测试消息并把结果写入发送日志。失败抛 502：测试操作本身执行了，但对端不可达。"""
        # 测试消息与结果文案跟发起人的界面语言走（WHTEST-2580 同口径），读不到回落平台语言。
        language = self._recipient_language(tenant_id, user_id)
        await self._io(self._require_loaded)
        record, recipient = self._prepare_test(payload=payload, tenant_id=tenant_id)
        kind = record["kind"]
        message = test_message(language)
        content = {
            "title": message.title,
            "body": message.body,
            "link": "",
            "level": "info",
            "payload": encode_detail(
                {"event": TEST_EVENT, "group": "system", "groupLabel": "", "facts": {}}
            ),
        }
        if kind == CHANNEL_INAPP:
            target = user_name or user_id
            row = self._make_row(
                tenant_id=tenant_id,
                user_id=user_id,
                rule_id="",
                rule_name="",
                event=TEST_EVENT,
                level="info",
                channel=record,
                target=target,
                status="sent",
                content=content,
                now=now_iso(),
            )
            result = SendResult(
                True,
                0,
                detail="已写入通知中心"
                if language != "en"
                else "Written to the notification center",
            )
        else:
            if kind == "email":
                address = recipient or _single_line(user_email, limit=320)
                if not address:
                    raise ChannelValidationError(
                        "recipientEmail", "没有可用的测试收件人，请填写测试收件人邮箱"
                    )
                target = address
                result = await send_email(
                    record["config"], test_message(language, address), address, language=language
                )
            elif kind == "webhook":
                url = str(record["config"].get("url") or "")
                target = (urlsplit(url).hostname or url)[:120]
                result = await send_webhook(record["config"], message, language=language)
            else:
                raise ServiceError(
                    "notification_channel_kind_unknown",
                    f"通道类型 {kind} 暂不支持测试发送",
                    http_status=400,
                )
            row = self._make_row(
                tenant_id=tenant_id,
                user_id="",
                rule_id="",
                rule_name="",
                event=TEST_EVENT,
                level="info",
                channel=record,
                target=target,
                status="sent" if result.ok else "failed",
                content=content,
                now=now_iso(),
            )
            row.update(
                {
                    "attempt_count": 1,
                    "latency_ms": result.latency_ms,
                    "last_error": "" if result.ok else _single_line(result.error, limit=500),
                }
            )
        await self._io(self.store.insert_deliveries, [row])
        if not result.ok:
            raise ServiceError(
                "notification_channel_test_failed",
                result.error
                or (
                    "测试消息发送失败"
                    if language != "en"
                    else "The test message could not be delivered"
                ),
                data={"latencyMs": result.latency_ms, "detail": result.detail},
                http_status=502,
            )
        return {
            "ok": True,
            "latencyMs": result.latency_ms,
            "detail": result.detail,
            "deliveryId": row["id"],
        }

    async def deliver_plugin_in_app_async(
        self,
        *,
        tenant_id: str,
        user_id: str,
        plugin_id: str,
        title: str,
        body: str,
        level: str = "info",
    ) -> dict[str, Any]:
        """Deliver a rate-limited in-app notification originated by an active plugin."""
        ts = now_iso()
        delivery_id = f"ntf-{uuid4().hex[:12]}"
        raw_level = str(level or "info").strip().lower()
        safe_level = (
            "critical"
            if raw_level in ("error", "critical")
            else ("warning" if raw_level == "warning" else "info")
        )
        row: dict[str, Any] = {
            "id": delivery_id,
            "tenant_id": tenant_id or DEFAULT_TENANT,
            "user_id": user_id,
            "rule_id": f"plugin:{plugin_id}",
            "rule_name": f"插件通知 · {plugin_id}",
            "event": f"plugin.{plugin_id}",
            "level": safe_level,
            "channel_id": INAPP_CHANNEL_ID,
            "channel_kind": CHANNEL_INAPP,
            "target": user_id,
            "title": _single_line(title, limit=120),
            "body": str(body or "")[:1000],
            "link": "",
            "payload_json": json.dumps({"pluginId": plugin_id}, ensure_ascii=False),
            "status": "sent",
            "read_at": "",
            "repeat_count": 1,
            "attempt_count": 1,
            "next_attempt_at": "",
            "last_error": "",
            "latency_ms": 0,
            "created_at": ts,
            "updated_at": ts,
            "sent_at": ts,
        }
        await self._io(self.store.insert_deliveries, [row])
        return {"id": delivery_id, "title": row["title"], "level": safe_level, "createdAt": ts}

    # ------------------------------------------------------------------
    # 留存清理
    # ------------------------------------------------------------------
    def purge_expired(self) -> int:
        """按留存天数清理过期的投递记录（站内信与发送日志同一口径）；失败只告警。"""
        from . import service as _service_mod

        return self.store.purge_expired(_service_mod._retention_days())
