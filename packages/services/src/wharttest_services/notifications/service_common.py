"""Shared constants, row serializers, recipient expansion, and deduplication types for notifications."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from wharttest_contracts import ServiceError

from ..oplogs import _filter_text, _normalize_ts
from .catalog import CHANNEL_INAPP
from .events import OperationEvent

logger = logging.getLogger("wharttest.notifications")

INAPP_CHANNEL_ID = CHANNEL_INAPP
DEFAULT_TENANT = "t-1"
# 自动重试退避（秒）：第 1 次失败后 30 秒、第 2 次后 2 分钟、第 3 次后 10 分钟，再失败进入死信。
RETRY_DELAYS: tuple[int, ...] = (30, 120, 600)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
WORKER_POLL_SECONDS = 5.0
RECOVERY_POLL_SECONDS = 60.0
REPEAT_FLUSH_SECONDS = 20.0
PURGE_INTERVAL_SECONDS = 6 * 3600.0
DEFAULT_RETENTION_DAYS = 30
RETENTION_ENV = "WHARTTEST_NOTIFICATION_RETENTION_DAYS"
MAX_CHANNELS = 50
MAX_RULES = 200
MAX_RECIPIENTS = 500
DEDUPE_LIMIT = 10_000
DEDUPE_MAX_MINUTES = 1440
ANON_WINDOW_LIMIT = 2000
STOP_DRAIN_SECONDS = 35.0
EMITTED_FACTS: frozenset[str] = frozenset({"ip", "decision"})
RECIPIENT_OPTION_LIMIT = 5000
RECIPIENT_MODES: tuple[str, ...] = ("all", "roles", "orgs", "users", "actor")
_LEVEL_LABELS: dict[str, tuple[str, str]] = {
    "info": ("提示", "Info"),
    "warning": ("警告", "Warning"),
    "critical": ("严重", "Critical"),
}
_MODE_LABELS: dict[str, tuple[str, str]] = {
    "all": ("全体成员", "All members"),
    "roles": ("按角色", "By role"),
    "orgs": ("按组织", "By organization"),
    "users": ("指定成员", "Selected members"),
    "actor": ("操作人", "The operator"),
}
_NAME_RE = re.compile(r"[\x00-\x1f\x7f]")
_EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
_LOGIN_ID_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+$")

RULE_SPEC_KEYS: tuple[str, ...] = (
    "events",
    "channels",
    "recipients",
    "level",
    "title",
    "body",
    "dedupeMinutes",
)


def _retention_days() -> int:
    raw = os.environ.get(RETENTION_ENV, "").strip()
    if not raw:
        return DEFAULT_RETENTION_DAYS
    try:
        days = int(raw)
    except ValueError:
        logger.warning(
            "%s=%r 不是整数，按默认 %s 天保留", RETENTION_ENV, raw, DEFAULT_RETENTION_DAYS
        )
        return DEFAULT_RETENTION_DAYS
    return days if days >= 0 else DEFAULT_RETENTION_DAYS


def _label(table: dict[str, tuple[str, str]], key: str, language: str) -> str:
    words = table.get(key)
    if words is None:
        return key
    return words[1] if language == "en" else words[0]


def _clean_name(value: Any, *, limit: int) -> str:
    """名称类文本：控制字符归一成空格、压缩连续空白、按长度截断。"""
    text = _NAME_RE.sub(" ", str(value or "")).strip()
    return " ".join(text.split())[:limit]


def _single_line(value: Any, *, limit: int) -> str:
    """单行短文本：先去掉控制字符（NUL 会被 PostgreSQL 拒绝，换行会被用来伪造日志行），
    压缩空白后按长度截断。规则模板、操作人、对象名都会经这里进入投递记录。
    """
    return " ".join(_NAME_RE.sub("", str(value or "")).split())[:limit]


def _dedupe_object(event: OperationEvent) -> str:
    """去重意义上的「对象」。

    - 登录失败这类匿名事件：尝试的账号由攻击者随意填写，按账号去重挡不住换着账号刷的洪泛，
      所以一律按来源 IP 归并（通知里仍然带上首次尝试的账号）；
    - 有操作对象的事件：按操作对象归并——同一窗口内重复作用于同一对象只通知一次，
      而删除三个不同项目必须各通知一次；
    - 修改密码这类没有对象但有明确操作人的事件：按操作人归并（登录成功带登录账号作为对象）；
    - 其余没有操作对象的事件（新建项目、安装插件、对话工具审批决定……）：每次请求都可能作用于
      不同对象，用请求级 trace 作对象标识。绝不能统一落到常量 ``obj:`` 上——那会把不同项目、
      不同审批决定、不同用户折叠成同一条通知，只留下首次那条。
    """
    if event.anonymous:
        return f"ip:{event.facts.get('ip', '')}"
    if event.target_id or event.target_name:
        return f"obj:{event.target_id or event.target_name}"
    if event.key.startswith("auth."):
        return f"actor:{event.actor_id}"
    if event.trace_id:
        return f"trace:{event.trace_id}"
    return f"occurrence:{uuid4().hex}"


def _rule_error(field_name: str, message: str) -> ServiceError:
    return ServiceError(
        "notification_rule_invalid",
        message,
        data={"field": field_name},
        http_status=400,
    )


def _backend_unavailable() -> ServiceError:
    """存储这一次没能完成读写：明确的 503，绝不伪装成「记录不存在」或「不能重发」。"""
    return ServiceError(
        "notification_backend_unavailable",
        "通知数据库暂不可用，请稍后重试",
        http_status=503,
    )


def _login_identifier(value: Any) -> str:
    """匿名事件里允许回显的账号标识：只能是纯 ASCII 的邮箱形态，否则不回显。

    登录接口是公开的，尝试的账号由调用方随意填写——带空格、中文或 ``://`` 的文本（钓鱼话术、链接）
    一旦进入标题正文，就会借平台之手广播给全体成员、甚至用企业邮箱发出去。
    """
    text = _single_line(value, limit=120)
    return text if _LOGIN_ID_RE.match(text) else ""


def _zero() -> dict[str, Any]:
    return {"matched": 0, "delivered": 0, "deduplicated": 0}


def _channel_from_row(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("config_json") or "{}"
    try:
        config = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except ValueError:
        config = {}
    return {
        "id": str(row.get("id") or ""),
        "tenant_id": str(row.get("tenant_id") or DEFAULT_TENANT),
        "kind": str(row.get("kind") or ""),
        "name": str(row.get("name") or ""),
        "enabled": bool(row.get("enabled")),
        "builtin": bool(row.get("builtin")),
        "config": config if isinstance(config, dict) else {},
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
    }


def _channel_row(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record["id"],
        "tenant_id": record["tenant_id"],
        "kind": record["kind"],
        "name": record["name"],
        "enabled": 1 if record["enabled"] else 0,
        "builtin": 1 if record["builtin"] else 0,
        "config_json": json.dumps(record["config"], ensure_ascii=False),
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
    }


def _rule_from_row(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("spec_json") or "{}"
    try:
        spec = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except ValueError:
        spec = {}
    record: dict[str, Any] = {
        "id": str(row.get("id") or ""),
        "tenant_id": str(row.get("tenant_id") or DEFAULT_TENANT),
        "name": str(row.get("name") or ""),
        "enabled": bool(row.get("enabled")),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
    }
    for key in RULE_SPEC_KEYS:
        record[key] = (spec if isinstance(spec, dict) else {}).get(key)
    if not isinstance(record["recipients"], dict):
        record["recipients"] = {"mode": "all", "users": [], "roles": [], "orgs": []}
    return record


def _rule_row(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record["id"],
        "tenant_id": record["tenant_id"],
        "name": record["name"],
        "enabled": 1 if record["enabled"] else 0,
        "spec_json": json.dumps(
            {key: record.get(key) for key in RULE_SPEC_KEYS}, ensure_ascii=False
        ),
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
    }


def _builtin_channel(tenant_id: str, now: str) -> dict[str, Any]:
    return {
        "id": INAPP_CHANNEL_ID,
        "tenant_id": tenant_id,
        "kind": CHANNEL_INAPP,
        "name": "站内信",
        "enabled": True,
        "builtin": True,
        "config": {},
        "created_at": now,
        "updated_at": now,
    }


def _expand_orgs(orgs: dict[str, dict[str, Any]], roots: Iterable[str]) -> set[str]:
    """组织及其全部下级组织：规则选了上级组织时，下级组织的成员也要收到。"""
    by_parent: dict[str, list[str]] = {}
    for org_id, org in orgs.items():
        if org.get("parent"):
            by_parent.setdefault(str(org["parent"]), []).append(org_id)
    result: set[str] = set()
    queue = [org_id for org_id in roots if org_id in orgs]
    while queue:
        org_id = queue.pop()
        if org_id in result:
            continue
        result.add(org_id)
        queue.extend(by_parent.get(org_id, ()))
    return result


def _resolve_recipients(
    spec: dict[str, Any], snapshot: dict[str, Any], *, actor_id: str = ""
) -> list[dict[str, Any]]:
    """按规则的接收人设置，从通讯录快照里解析出在用成员（去重，按显示名排序）。"""
    users = [user for user in snapshot.get("users", ()) if user.get("status") == "active"]
    mode = str(spec.get("mode") or "all")
    if mode == "actor":
        picked = [user for user in users if actor_id and user.get("id") == actor_id]
    elif mode == "users":
        wanted = {str(item) for item in (spec.get("users") or ())}
        picked = [user for user in users if user.get("id") in wanted]
    elif mode == "roles":
        wanted = {str(item) for item in (spec.get("roles") or ())}
        picked = [user for user in users if user.get("role") in wanted]
    elif mode == "orgs":
        wanted = _expand_orgs(
            snapshot.get("orgs", {}), (str(item) for item in (spec.get("orgs") or ()))
        )
        picked = [user for user in users if user.get("orgId") in wanted]
    else:
        picked = users
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for user in sorted(
        picked, key=lambda item: (str(item.get("displayName") or ""), str(item.get("id")))
    ):
        user_id = str(user.get("id") or "")
        if user_id and user_id not in seen:
            seen.add(user_id)
            out.append(user)
    return out


@dataclass
class _Dedupe:
    delivery_id: str
    expires: float
    count: int = 1


_DedupeKey = tuple[str, str, str, str, str, str]


@dataclass
class _AnonWindow:
    """匿名事件（登录失败 / 锁定）按来源 IP 的折叠窗口。"""

    keys: list[_DedupeKey]
    version: int


def _display_status(row: dict[str, Any]) -> str:
    """给页面用的状态：sent / failed / sending / retrying。"""
    status = str(row.get("status") or "")
    if status in ("sent", "failed"):
        return status
    if status == "pending" and int(row.get("attempt_count") or 0) > 0:
        return "retrying"
    return "sending"


_CSV_STATUS: dict[str, tuple[str, str]] = {
    "sent": ("成功", "Sent"),
    "failed": ("失败", "Failed"),
    "sending": ("发送中", "Sending"),
    "retrying": ("重试中", "Retrying"),
}


def _payload_json(raw: Any) -> dict[str, Any]:
    """投递记录里的结构化摘要（事件键 / 对象 / 事实字段），解析失败按空处理。"""
    try:
        payload = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except (ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _log_filters(
    *,
    channel_id: Any,
    status: Any,
    event: Any,
    keyword: Any,
    start: Any,
    end: Any,
) -> dict[str, Any]:
    """发送日志的筛选条件：进入 SQL 之前先清洗并限长；空值表示不限。"""
    normalized_status = str(status or "")
    return {
        "channel_id": _filter_text(channel_id, 64) or "",
        "status": normalized_status if normalized_status in ("sent", "failed", "pending") else "",
        "event": _filter_text(event, MAX_EVENT_FILTER_CHARS) or "",
        "keyword": _filter_text(keyword, 200) or "",
        "start": _normalize_ts(_filter_text(start, 64)),
        "end": _normalize_ts(_filter_text(end, 64)),
    }


PUBLIC_BASE_URL_ENV = "WHARTTEST_PUBLIC_BASE_URL"
# 业务事件的幂等窗口（秒）与窗口条数上限：同一 (租户, 事件键, instance_key) 在窗口内只分发一次。
INSTANCE_WINDOW_SECONDS = 24 * 3600.0
INSTANCE_LIMIT = 20_000
# 一次默认流转最多产生的投递行数（当事人再多也不能撑爆一批写入）。
MAX_PERSONAL_ROWS = 500
# 默认流转产生的投递在 payload 里的 origin 标记（它的 ruleId / ruleName 为空）。
PERSONAL_ORIGIN = "personal"
# 投递日志按事件键筛选的最大长度：插件事件键 = 插件 id + "/" + 事件键，可能超过旧写死的 80（WHTEST-925）。
MAX_EVENT_FILTER_CHARS = 160
_BASE_URL_RE = re.compile(r"^https?://[^\s/]+(?:/[^\s]*)?\Z")


def public_base_url() -> str:
    """对外访问地址（NOTIFICATIONS.md §13）：邮件 / Webhook 里的链接要是能点开的绝对地址。

    只接受 http / https、去掉结尾斜杠；没配置或配置不合法返回空串（此时邮件里只写站内路径）。
    """
    raw = os.environ.get(PUBLIC_BASE_URL_ENV, "").strip()
    if not raw or not _BASE_URL_RE.match(raw):
        return ""
    return raw.rstrip("/")
