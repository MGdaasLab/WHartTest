"""通道实现：类型注册表、配置校验与脱敏、邮件 / Webhook 投递。

- 通道类型集中在 ``CHANNEL_KINDS`` 注册表里：规则、发送日志与页面只认 ``kind``，不关心实现。
  后续企业微信 / 飞书 / 钉钉等插件通道通过 ``register_channel_kind`` 追加（对应设计文档的
  ``notification.channel@1`` 贡献点），不需要改规则模型与日志结构。
- 配置里的密钥（SMTP 密码、Webhook 签名密钥、自定义请求头的值）只在服务端保存；
  ``public_channel`` 输出的视图一律脱敏，编辑时留空表示保留原密钥。
- Webhook 遵循 PLATFORM-ARCHITECTURE 的约定：HMAC-SHA256 签名、只发摘要不发明文大对象、
  不跟随重定向（防止被重定向到内网地址）。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import re
import smtplib
import ssl
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from wharttest_contracts import ServiceError

from ..mcp_client import mask_secret_value
from ..oplogs import _scrub_url_secrets, _text_field, is_secret_url_param, mask_path_token
from .catalog import CHANNEL_INAPP, LEVELS
from .service_common import public_base_url

USER_AGENT = "WHartTest-Notification/3.0"
SIGNATURE_HEADER = "X-WhartTest-Signature"
EVENT_HEADER = "X-WhartTest-Event"
DELIVERY_HEADER = "X-WhartTest-Delivery"
TIMESTAMP_HEADER = "X-WhartTest-Timestamp"
# Webhook 时间戳与签名一起发，接收方可据此拒绝过期重放。
MAX_TIMEOUT_SECONDS = 30.0
DEFAULT_TIMEOUT_SECONDS = 10.0
SMTP_TIMEOUT_SECONDS = 10.0
# 通道测试使用的事件键（写入发送日志，事件列显示为「通道测试」）。
TEST_EVENT = "channel.test"

_EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_TOKEN_RE = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_.]*)\s*\}\}")
_EMAIL_SECURITY: tuple[str, ...] = ("ssl", "starttls", "none")
_CONTENT_TYPES: tuple[str, ...] = (
    "application/json",
    "application/x-www-form-urlencoded; charset=utf-8",
    "text/plain; charset=utf-8",
)
# 由平台自己设置、不允许在自定义请求头里覆盖的字段（否则签名 / 长度 / 目标主机都可被伪造）。
_RESERVED_HEADERS: frozenset[str] = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
        "keep-alive",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        SIGNATURE_HEADER.lower(),
        EVENT_HEADER.lower(),
        DELIVERY_HEADER.lower(),
        TIMESTAMP_HEADER.lower(),
    }
)


class ChannelValidationError(ServiceError):
    """通道配置不合法；``data["field"]`` 指出出错的字段，供前端做双语提示与定位。"""

    def __init__(self, field_name: str, message: str) -> None:
        super().__init__(
            "notification_channel_invalid",
            message,
            data={"field": field_name},
            http_status=400,
        )


@dataclass(frozen=True)
class ChannelKind:
    key: str
    label_zh: str
    label_en: str
    """内置单例（站内信）：恒启用、不可删除、不出现在「新增通道」的类型选择里。"""
    builtin: bool = False


CHANNEL_KINDS: dict[str, ChannelKind] = {
    CHANNEL_INAPP: ChannelKind(CHANNEL_INAPP, "站内信", "In-app", builtin=True),
    "email": ChannelKind("email", "邮件", "Email"),
    "webhook": ChannelKind("webhook", "Webhook", "Webhook"),
}

# 密钥字段：接口响应、日志、错误文案里一律不得出现明文。
SECRET_FIELDS: dict[str, tuple[str, ...]] = {
    "email": ("password",),
    "webhook": ("secret",),
}


def register_channel_kind(kind: ChannelKind) -> None:
    """注册通道类型（``notification.channel@1`` 接缝）：插件通道与内置通道走同一条规则 / 日志链路。"""
    if not kind.key or not re.fullmatch(r"[a-z][a-z0-9_]*", kind.key):
        raise ValueError(f"非法的通道类型键：{kind.key!r}")
    CHANNEL_KINDS[kind.key] = kind


def creatable_kinds() -> list[ChannelKind]:
    """「新增通道」可选的类型：排除内置单例。"""
    return [kind for kind in CHANNEL_KINDS.values() if not kind.builtin]


# ----------------------------------------------------------------------
# 配置校验
# ----------------------------------------------------------------------
# 控制字符：NUL、C0 与 DEL 一律不接受（它们会污染存储、日志或协议报文）。
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _text(value: Any, fallback: Any = "", *, limit: int = 200) -> str:
    """给人看的单行文本（名称、类型等）：去首尾空白、归一换行、按长度截断；非字符串按空处理。"""
    if value is None:
        value = fallback
    if not isinstance(value, str):
        return ""
    return _text_field(value, limit).strip()


def _raw(value: Any, fallback: Any = "", *, limit: int = 2048) -> str:
    """要被原样发往对端的值（密钥、地址、请求头、模板）：只去首尾空白并限长。

    绝不能走操作日志那套「凭据形态擦除」：它会把 ``Bearer xxx``、JWT、``?access_token=`` 改写成 ``***``，
    用在这里等于把通道配置悄悄改坏。这些值本来就不会回显（接口里一律掩码），
    写操作日志时的脱敏由操作日志自己在入口完成。
    """
    if value is None:
        value = fallback
    return value.strip()[:limit] if isinstance(value, str) else ""


def _reject_control(value: str, field_name: str) -> str:
    if _CONTROL_RE.search(value):
        raise ChannelValidationError(field_name, "不能包含换行或控制字符")
    return value


def _secret(incoming: dict[str, Any], key: str, existing: dict[str, Any], *, limit: int) -> str:
    """密钥字段：缺省或留空 = 保留原值；显式 null = 清除。"""
    if key not in incoming:
        return str(existing.get(key) or "")
    value = incoming[key]
    if value is None:
        return ""
    text = value.strip() if isinstance(value, str) else ""
    if len(text) > limit:
        raise ChannelValidationError(key, "密钥长度超出限制")
    _reject_control(text, key)
    return text or str(existing.get(key) or "")


def _email_addresses(value: Any, field_name: str, *, limit: int = 50) -> list[str]:
    if value in (None, ""):
        return []
    items = value if isinstance(value, list) else str(value).split(",")
    out: list[str] = []
    for item in items:
        address = str(item).strip()
        if not address:
            continue
        if not _EMAIL_RE.match(address):
            raise ChannelValidationError(field_name, "邮箱地址格式不正确")
        if address not in out:
            out.append(address)
    if len(out) > limit:
        raise ChannelValidationError(field_name, "收件地址数量超出限制")
    return out


def mask_webhook_url(url: str) -> str:
    """展示用地址：去掉 userinfo、掩码敏感查询参数；路径末段是长串不透明令牌时只留末 4 位。

    企业微信 / 钉钉把密钥放在 ``key`` / ``access_token`` 查询参数里，飞书 / Slack 放在路径末段里，
    两种都要保证截图、日志、接口响应里不出现明文。
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "***"
    # 掩码占位符不再做百分号编码：这是给人看的地址，*** 比编码后的 %2A%2A%2A 清楚得多。
    query = "&".join(
        f"{name}={'***' if _is_secret_param(name) else value}"
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
    )
    # 路径末段的长令牌（Slack / 飞书）与操作日志留痕用同一条掩码规则。
    return mask_path_token(
        urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, query, ""))
    )


def _is_secret_param(name: str) -> bool:
    """单个查询参数名是否按凭据掩码：与操作日志共用同一个谓词，避免两处口径漂移。"""
    return is_secret_url_param(name)


def _normalize_headers(value: Any) -> dict[str, str]:
    if value in (None, ""):
        return {}
    items: list[tuple[str, str]] = []
    if isinstance(value, dict):
        items = [(str(name), item) for name, item in value.items()]
    elif isinstance(value, list):
        for entry in value:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                raise ChannelValidationError("headers", "请求头需要是「名称 / 值」列表")
            items.append((str(entry[0]), entry[1]))
    else:
        raise ChannelValidationError("headers", "请求头格式不正确")
    headers: dict[str, str] = {}
    for name, item in items:
        clean_name = str(name).strip()
        clean_value = _reject_control(_raw(item, limit=1000), "headers")
        if not clean_name:
            continue
        lowered = clean_name.lower()
        if not _HEADER_NAME_RE.fullmatch(clean_name) or lowered in _RESERVED_HEADERS:
            raise ChannelValidationError("headers", "请求头名称不合法或属于平台保留字段")
        if not clean_value.isascii():
            # HTTP 请求头只能是 ASCII：现在不拦，保存后每一次投递都会在编码请求头时失败。
            raise ChannelValidationError("headers", "请求头的值只能包含 ASCII 字符")
        headers[lowered] = clean_value
    if len(headers) > 20:
        raise ChannelValidationError("headers", "自定义请求头数量超出限制")
    return headers


def _normalize_email(incoming: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    host = _reject_control(_raw(incoming.get("host"), existing.get("host"), limit=255), "host")
    if not host:
        raise ChannelValidationError("host", "请填写 SMTP 服务器")
    if any(ch.isspace() for ch in host) or "/" in host:
        raise ChannelValidationError("host", "SMTP 服务器格式不正确")
    raw_port = incoming.get("port", existing.get("port", 465))
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65_535:
        raise ChannelValidationError("port", "端口需要在 1 到 65535 之间")
    security = _text(incoming.get("security"), existing.get("security") or "ssl", limit=20).lower()
    if security not in _EMAIL_SECURITY:
        raise ChannelValidationError("security", "加密方式不正确")
    from_address = _reject_control(
        _raw(incoming.get("fromAddress"), existing.get("fromAddress"), limit=320), "fromAddress"
    )
    if not _EMAIL_RE.match(from_address):
        raise ChannelValidationError("fromAddress", "发件人邮箱格式不正确")
    username = _reject_control(
        _raw(incoming.get("username"), existing.get("username"), limit=255), "username"
    )
    recipients = (
        _email_addresses(incoming.get("recipients"), "recipients")
        if "recipients" in incoming
        else list(existing.get("recipients") or [])
    )
    return {
        "host": host,
        "port": port,
        "security": security,
        "username": username,
        "password": _secret(incoming, "password", existing, limit=1024),
        "fromAddress": from_address,
        "fromName": _text(incoming.get("fromName"), existing.get("fromName"), limit=100),
        "recipients": recipients,
    }


def _normalize_webhook(incoming: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    url = _reject_control(_raw(incoming.get("url"), existing.get("url"), limit=2048), "url")
    if not url:
        raise ChannelValidationError("url", "请填写 Webhook 地址")
    if any(ch.isspace() for ch in url):
        raise ChannelValidationError("url", "Webhook 地址不能包含空白字符")
    try:
        parts = urlsplit(url)
        host_name = parts.hostname
        _ = parts.port
    except ValueError as exc:
        raise ChannelValidationError("url", "Webhook 地址格式不正确") from exc
    if parts.scheme.lower() not in ("http", "https") or not host_name:
        raise ChannelValidationError(
            "url", "Webhook 地址必须以 http:// 或 https:// 开头且包含主机名"
        )
    # 带用户名 / 密码的地址既容易泄露，又会绕过「发到哪个主机」的判断：直接拒绝。
    if parts.username is not None or parts.password is not None:
        raise ChannelValidationError("url", "Webhook 地址不能包含用户名或密码")
    raw_timeout = incoming.get(
        "timeoutSeconds", existing.get("timeoutSeconds", DEFAULT_TIMEOUT_SECONDS)
    )
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        timeout = 0.0
    if not 1.0 <= timeout <= MAX_TIMEOUT_SECONDS:
        raise ChannelValidationError("timeoutSeconds", "超时时间需要在 1 到 30 秒之间")
    content_type = _text(
        incoming.get("contentType"), existing.get("contentType") or _CONTENT_TYPES[0], limit=120
    ).lower()
    if content_type not in _CONTENT_TYPES:
        raise ChannelValidationError("contentType", "请求体类型不受支持")
    template = (
        incoming["payloadTemplate"]
        if "payloadTemplate" in incoming
        else existing.get("payloadTemplate", "")
    )
    template = template.strip() if isinstance(template, str) else ""
    if len(template) > 4000 or "\x00" in template:
        raise ChannelValidationError("payloadTemplate", "自定义请求体过长或含有非法字符")
    if template and content_type == _CONTENT_TYPES[0]:
        # 模板必须是合法 JSON：用样例变量渲染一次校验，坏模板不能等到真实告警时才暴露。
        try:
            json.loads(render_template(template, _sample_variables()))
        except ValueError as exc:
            raise ChannelValidationError(
                "payloadTemplate", "自定义请求体不是合法的 JSON 模板"
            ) from exc

    return {
        "url": url,
        "secret": _secret(incoming, "secret", existing, limit=256),
        # headers 是「整个值都是凭据」的容器（对齐 MCP headers 口径）：请求里出现即整体替换。
        "headers": _normalize_headers(incoming["headers"])
        if "headers" in incoming
        else dict(existing.get("headers") or {}),
        "contentType": content_type,
        "payloadTemplate": template,
        "timeoutSeconds": timeout,
    }


def normalize_config(
    kind: str, incoming: dict[str, Any] | None, existing: dict[str, Any] | None = None
) -> dict[str, Any]:
    """校验并归一化通道配置，返回含明文密钥的内部配置（只存库，绝不直接回给前端）。"""
    incoming = incoming if isinstance(incoming, dict) else {}
    existing = existing if isinstance(existing, dict) else {}
    if kind == CHANNEL_INAPP:
        return {}
    if kind == "email":
        return _normalize_email(incoming, existing)
    if kind == "webhook":
        return _normalize_webhook(incoming, existing)
    raise ServiceError(
        "notification_channel_kind_unknown", f"未知的通道类型：{kind}", http_status=400
    )


def public_config(kind: str, config: dict[str, Any]) -> dict[str, Any]:
    """通道配置的对外视图：密钥一律掩码，自定义请求头只回名称。"""
    if kind == "email":
        password = str(config.get("password") or "")
        return {
            "host": config.get("host", ""),
            "port": config.get("port", 465),
            "security": config.get("security", "ssl"),
            "username": config.get("username", ""),
            "fromAddress": config.get("fromAddress", ""),
            "fromName": config.get("fromName", ""),
            "recipients": list(config.get("recipients") or []),
            "hasPassword": bool(password),
            "passwordMasked": mask_secret_value(password) if password else "",
        }
    if kind == "webhook":
        url = str(config.get("url") or "")
        secret = str(config.get("secret") or "")
        headers = config.get("headers") or {}
        parts = urlsplit(url)
        return {
            "url": mask_webhook_url(url),
            "urlHost": parts.hostname or "",
            "contentType": config.get("contentType", _CONTENT_TYPES[0]),
            "payloadTemplate": config.get("payloadTemplate", ""),
            "timeoutSeconds": config.get("timeoutSeconds", DEFAULT_TIMEOUT_SECONDS),
            "headerNames": sorted(headers),
            "hasHeaders": bool(headers),
            "hasSecret": bool(secret),
            "secretMasked": mask_secret_value(secret) if secret else "",
        }
    return {}


# ----------------------------------------------------------------------
# 消息与模板
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class OutboundMessage:
    """一条待投递的通知（已经按平台语言渲染好的标题 / 正文 + 少量结构化摘要）。"""

    title: str
    body: str
    event: str
    level: str = "info"
    delivery_id: str = ""
    """给人看的时间（邮件页脚，本地时区）。"""
    occurred_at: str = ""
    """机器可读的时间（Webhook 载荷，ISO 8601 UTC）。"""
    occurred_iso: str = ""
    actor_name: str = ""
    target: str = ""
    link: str = ""
    rule_name: str = ""
    trace_id: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SendResult:
    ok: bool
    latency_ms: int
    error: str = ""
    """连接类 / 限流 / 5xx：按退避重试；配置错误、4xx、认证失败不重试。"""
    retryable: bool = False
    detail: str = ""


def render_template(text: str, variables: dict[str, str]) -> str:
    """``{{name}}`` 令牌替换；没有对应变量的令牌原样保留，让写模板的人一眼看出变量名写错了。"""
    return _TOKEN_RE.sub(lambda match: variables.get(match.group(1), match.group(0)), text)


def _json_escape(value: str) -> str:
    """把值转成可以嵌进 JSON 字符串字面量的形式（不加两侧引号）。"""
    return json.dumps(value, ensure_ascii=False)[1:-1]


def _sample_variables() -> dict[str, str]:
    return {
        "title": "标题",
        "message": "正文",
        "event": "event.key",
        "level": "info",
        "actor": "操作人",
        "target": "对象",
        "time": "2026-01-01 00:00",
        "link": "/app/projects",
        "eventId": "ntf-sample",
        "traceId": "",
        "rule": "规则名",
        "data": "{}",
    }


def _link_url(message: OutboundMessage) -> str:
    """能点开的绝对地址：配了对外访问地址、且通知带站内路径时才有（NOTIFICATIONS.md §13）。"""
    link = str(message.link or "")
    base = public_base_url()
    return f"{base}{link}" if link and base else ""


def webhook_payload(config: dict[str, Any], message: OutboundMessage) -> tuple[str, str]:
    """默认请求体是版本化的 JSON 摘要（只发 ID + 摘要，不发明文大对象）；填了模板则按模板渲染。"""
    content_type = str(config.get("contentType") or _CONTENT_TYPES[0])
    escaped = content_type.startswith(_CONTENT_TYPES[0])
    link_url = _link_url(message)
    variables = {
        "title": message.title,
        "message": message.body,
        "event": message.event,
        "level": message.level,
        "actor": message.actor_name,
        "target": message.target,
        "time": message.occurred_at,
        "link": message.link,
        "linkUrl": link_url,
        "eventId": message.delivery_id,
        "traceId": message.trace_id,
        "rule": message.rule_name,
        "data": json.dumps(message.data, ensure_ascii=False),
    }
    template = str(config.get("payloadTemplate") or "")
    if template:
        if escaped:
            variables = {key: _json_escape(value) for key, value in variables.items()}
        return render_template(template, variables), content_type
    payload = {
        "schema": "wharttest.notification@1",
        "eventId": message.delivery_id,
        "event": message.event,
        "level": message.level,
        "title": message.title,
        "message": message.body,
        "occurredAt": message.occurred_iso or message.occurred_at,
        "actor": message.actor_name,
        "target": message.target,
        "rule": message.rule_name,
        "link": message.link,
        "traceId": message.trace_id,
        "data": message.data,
    }
    if link_url:
        # 仅在配了对外访问地址时多这个键：没配置时载荷与从前逐键相同，存量接收方按旧形状解析。
        payload["linkUrl"] = link_url
    return json.dumps(payload, ensure_ascii=False), _CONTENT_TYPES[0]


def sign_webhook_body(secret: str, timestamp: str, body: bytes) -> str:
    """HMAC-SHA256 over ``"{timestamp}.{body}"``；接收方用同一个密钥校验并拒绝过旧的时间戳。"""
    digest = hmac.new(
        secret.encode("utf-8"), f"{timestamp}.".encode("ascii") + body, hashlib.sha256
    )
    return f"sha256={digest.hexdigest()}"


def _url_secrets(url: str) -> tuple[str, ...]:
    """地址里可能被对端原样回显进错误文案的片段：整条地址，以及路径末段的长令牌。

    Slack / 飞书的密钥就在路径末段；对端的 404 页面常把请求路径回显出来（``Cannot POST /…/<token>``），
    此时文本里既没有协议头也没有完整地址，按 URL 形态擦除是擦不到的。
    """
    try:
        tail = urlsplit(url).path.rpartition("/")[2]
    except ValueError:
        return (url,)
    return (url, tail) if len(tail) >= 16 else (url,)


def _clean_error(text: str, *secrets: str) -> str:
    """错误文案进发送记录前先脱敏：擦除完整地址、路径里的长令牌、密钥与请求头的值，以及 URL 里的凭据形态。

    长的片段先替换——否则路径令牌先被换成 ``***``，包含它的整条地址就认不出来了。
    """
    cleaned = _text_field(text, 300)
    for secret in sorted((item for item in secrets if item), key=len, reverse=True):
        if len(secret) >= 4:
            cleaned = cleaned.replace(secret, "***")
    return _scrub_url_secrets(cleaned)


def _response_snippet(response: httpx.Response) -> str:
    return _text_field(response.text, 160).strip()


def _tls_failure(exc: BaseException, language: str) -> str | None:
    """连接失败如果根因是 TLS 证书或握手问题，返回可读原因；否则返回 None。

    这类问题是配置错误（证书不受信任 / 已过期、协议不匹配），重试只会把同一次失败重复四遍。
    httpx 把它们包在 ``ConnectError`` 里，要沿着异常链找到 ``ssl`` 层才认得出来。
    """
    zh = language != "en"
    root: BaseException | None = exc
    for _ in range(8):
        if root is None:
            return None
        if isinstance(root, ssl.SSLCertVerificationError):
            return (
                "TLS 证书校验失败：请检查 Webhook 服务器的证书"
                if zh
                else "TLS certificate verification failed: check the webhook server certificate"
            )
        if isinstance(root, ssl.SSLError):
            return (
                f"TLS 握手失败：{type(root).__name__}"
                if zh
                else f"TLS handshake failed: {type(root).__name__}"
            )
        root = root.__cause__ or root.__context__
    return None


async def send_webhook(
    config: dict[str, Any], message: OutboundMessage, *, language: str = "zh"
) -> SendResult:
    """POST 通知到 Webhook。不跟随重定向：3xx 按失败处理。``language`` 决定失败原因的文案语言。"""
    zh = language != "en"
    url = str(config.get("url") or "")
    secret = str(config.get("secret") or "")
    started = time.perf_counter()

    def _done(
        result_ok: bool, error: str = "", retryable: bool = False, detail: str = ""
    ) -> SendResult:
        return SendResult(
            ok=result_ok,
            latency_ms=max(1, int((time.perf_counter() - started) * 1000)),
            error=_clean_error(
                error, *_url_secrets(url), secret, *map(str, (config.get("headers") or {}).values())
            ),
            retryable=retryable,
            detail=detail,
        )

    try:
        body_text, content_type = webhook_payload(config, message)
    except Exception as exc:  # noqa: BLE001 - 坏模板只影响这一条投递
        label = "请求体渲染失败" if zh else "Failed to render the request body"
        return _done(
            False, f"{label}：{type(exc).__name__}" if zh else f"{label}: {type(exc).__name__}"
        )
    body = body_text.encode("utf-8")
    timestamp = str(int(time.time()))
    headers: dict[str, str] = {
        "Content-Type": content_type,
        "User-Agent": USER_AGENT,
        EVENT_HEADER: message.event,
        DELIVERY_HEADER: message.delivery_id,
        TIMESTAMP_HEADER: timestamp,
    }
    headers.update({str(name): str(value) for name, value in (config.get("headers") or {}).items()})
    if secret:
        headers[SIGNATURE_HEADER] = sign_webhook_body(secret, timestamp, body)
    timeout = float(config.get("timeoutSeconds") or DEFAULT_TIMEOUT_SECONDS)
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout), follow_redirects=False
        ) as client:
            response = await client.request("POST", url, headers=headers, content=body)
    except (
        httpx.InvalidURL,
        httpx.UnsupportedProtocol,
        httpx.LocalProtocolError,
        UnicodeError,
    ) as exc:
        # 请求根本没发出去：地址、协议或请求头的配置问题，重试只会重复同一次失败。
        label = "请求无法发出" if zh else "Request could not be sent"
        return _done(
            False,
            f"{label}：{type(exc).__name__}" if zh else f"{label}: {type(exc).__name__}",
        )
    except Exception as exc:  # noqa: BLE001 - 网络 / TLS / 超时都在这里归类
        tls_reason = _tls_failure(exc, language)
        if tls_reason is not None:
            return _done(False, tls_reason)
        label = "连接失败" if zh else "Connection failed"
        return _done(
            False,
            f"{label}：{type(exc).__name__}" if zh else f"{label}: {type(exc).__name__}",
            retryable=True,
        )
    status = response.status_code
    if 200 <= status < 300:
        return _done(True, detail=f"HTTP {status}")
    # 429 / 408 / 5xx 是对端暂时不可用，值得按退避重试；其余 4xx（含 401 / 404 / 422）是配置问题，
    # 重试只会重复失败。3xx 不跟随：目标地址被重定向到别处不应由平台代发。
    return _done(
        False,
        f"HTTP {status}：{_response_snippet(response)}",
        retryable=status in (408, 429) or status >= 500,
    )


# ----------------------------------------------------------------------
# 邮件
# ----------------------------------------------------------------------
def _plain_body(message: OutboundMessage, language: str = "zh") -> str:
    zh = language != "en"
    separator = "：" if zh else ": "
    lines = [message.body]
    if message.target:
        lines.append(f"{'对象' if zh else 'Target'}{separator}{message.target}")
    for key, value in message.data.items():
        lines.append(f"{key}{separator}{value}")
    url = _link_url(message)
    if url:
        lines.append(f"{'打开页面' if zh else 'Open'}{separator}{url}")
    # 没配对外访问地址时不再追加「页面：<站内路径>」回退行：存量操作事件的邮件与改动前逐字相同（WHTEST-929）。
    return "\n".join(lines)


def _html_body(message: OutboundMessage, language: str = "zh") -> str:
    zh = language != "en"
    separator = "：" if zh else ": "
    items = "".join(
        f'<div style="color:#4e5969;font-size:13px">· {html.escape(str(key))}{separator}{html.escape(str(value))}</div>'
        for key, value in message.data.items()
    )
    level_labels = ("提示", "警告", "严重") if zh else ("Info", "Warning", "Critical")
    level = html.escape(
        dict(zip(LEVELS, level_labels, strict=True)).get(message.level, message.level)
    )
    url = _link_url(message)
    if url:
        link_line = (
            f'<div style="margin-top:12px"><a href="{html.escape(url)}" '
            'style="color:#165dff;text-decoration:none;font-size:13px">'
            f'{"打开页面" if zh else "Open page"}</a></div>'
        )
    else:
        # 没配对外访问地址时不追加任何链接行：邮件与改动前逐字相同（WHTEST-929）。
        link_line = ""
    return (
        "<div style=\"font-family:-apple-system,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;"
        'max-width:560px;padding:20px;border:1px solid #e5e6eb;border-radius:8px;color:#1d2129;font-size:14px;line-height:1.7">'
        f'<div style="font-size:12px;color:#86909c;margin-bottom:6px">WHartTest · {level}</div>'
        f'<div style="font-size:16px;font-weight:600;margin-bottom:8px">{html.escape(message.title)}</div>'
        f'<div style="white-space:pre-wrap">{html.escape(message.body)}</div>'
        f"{items}"
        f"{link_line}"
        f'<div style="font-size:12px;color:#86909c;margin-top:14px">{html.escape(message.occurred_at)}'
        f"{(' · ' + html.escape(message.rule_name)) if message.rule_name else ''}</div>"
        "</div>"
    )


def _smtp_error(exc: BaseException, host: str, language: str) -> tuple[str, bool]:
    """把 SMTP 异常归一成 (可读原因, 是否值得重试)。原因文案跟随平台语言。"""
    zh = language != "en"
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        if zh:
            return f"SMTP {exc.smtp_code} 认证失败：请检查用户名与授权码", False
        return (
            f"SMTP {exc.smtp_code} authentication failed: check the username and app password",
            False,
        )
    if isinstance(exc, (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused)):
        reason = _text_field(exc.smtp_error, 120)
        label = "收件人 / 发件人被拒绝" if zh else "recipient or sender refused"
        return (
            f"SMTP {exc.smtp_code} {label}：{reason}"
            if zh
            else f"SMTP {exc.smtp_code} {label}: {reason}",
            False,
        )
    if isinstance(exc, smtplib.SMTPResponseException):
        return (
            f"SMTP {exc.smtp_code}：{_text_field(exc.smtp_error, 160)}",
            400 <= exc.smtp_code < 500,
        )
    if isinstance(exc, ssl.SSLCertVerificationError):
        label = "TLS 证书校验失败：请检查 SMTP 服务器证书或加密方式"
        return (
            (label, False)
            if zh
            else ("TLS certificate verification failed: check the SMTP server certificate", False)
        )
    if isinstance(exc, ssl.SSLError):
        label = "TLS 握手失败" if zh else "TLS handshake failed"
        return f"{label}：{type(exc).__name__}" if zh else f"{label}: {type(exc).__name__}", False
    if isinstance(exc, TimeoutError):
        return (f"连接 {host} 超时", True) if zh else (f"Timed out connecting to {host}", True)
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return ("SMTP 服务器断开连接", True) if zh else ("SMTP server closed the connection", True)
    if isinstance(exc, OSError):
        label = "无法连接" if zh else "Cannot connect to"
        return (
            f"{label} {host}：{type(exc).__name__}"
            if zh
            else f"{label} {host}: {type(exc).__name__}",
            True,
        )
    return f"{type(exc).__name__}", False


def _send_email_sync(
    config: dict[str, Any], message: OutboundMessage, to_address: str, language: str
) -> SendResult:
    """在工作线程里执行的同步 SMTP 发送。每条投递记录一个收件人，状态互不影响。"""
    zh = language != "en"
    host = str(config.get("host") or "")
    port = int(config.get("port") or 465)
    security = str(config.get("security") or "ssl")
    username = str(config.get("username") or "")
    password = str(config.get("password") or "")
    from_address = str(config.get("fromAddress") or "")
    from_name = str(config.get("fromName") or "")
    started = time.perf_counter()

    def _done(
        result_ok: bool, error: str = "", retryable: bool = False, detail: str = ""
    ) -> SendResult:
        return SendResult(
            ok=result_ok,
            latency_ms=max(1, int((time.perf_counter() - started) * 1000)),
            error=_clean_error(error, password, username),
            retryable=retryable,
            detail=detail,
        )

    mail = EmailMessage()
    # 头部值一律单行化：显示名 / 标题里的换行会被用来注入额外的邮件头。
    mail["Subject"] = _text_field(message.title, 200)
    mail["From"] = formataddr((_text_field(from_name, 100), from_address))
    mail["To"] = to_address
    mail["Date"] = format_datetime(datetime.now(UTC))
    domain = from_address.rsplit("@", 1)[-1] or "wharttest.local"
    mail["Message-ID"] = make_msgid(domain=domain)
    mail["X-WhartTest-Event"] = message.event
    if message.delivery_id:
        mail["X-WhartTest-Delivery"] = message.delivery_id
    mail.set_content(_plain_body(message, language), charset="utf-8")
    mail.add_alternative(_html_body(message, language), subtype="html", charset="utf-8")
    try:
        context = ssl.create_default_context()
        if security == "ssl":
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(
                host, port, timeout=SMTP_TIMEOUT_SECONDS, context=context
            )
        else:
            smtp = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT_SECONDS)
        with smtp:
            smtp.ehlo()
            if security == "starttls":
                smtp.starttls(context=context)
                smtp.ehlo()
            if username:
                smtp.login(username, password)
            code, _response = smtp.mail(from_address)
            if code != 250:
                label = "发件人被拒绝" if zh else "sender refused"
                return _done(
                    False,
                    f"SMTP {code}：{label}" if zh else f"SMTP {code}: {label}",
                    retryable=400 <= code < 500,
                )
            code, _response = smtp.rcpt(to_address)
            if code not in (250, 251):
                label = "收件人被拒绝" if zh else "recipient refused"
                return _done(
                    False,
                    f"SMTP {code}：{label}" if zh else f"SMTP {code}: {label}",
                    retryable=400 <= code < 500,
                )
            code, response = smtp.data(mail.as_bytes())
            if code != 250:
                return _done(
                    False, f"SMTP {code}：{_text_field(response, 160)}", retryable=400 <= code < 500
                )
            return _done(True, detail=f"SMTP {code} {_text_field(response, 80)}")
    except Exception as exc:  # noqa: BLE001 - SMTP 的失败形态很多，统一归一后再决定是否重试
        reason, retryable = _smtp_error(exc, host, language)
        return _done(False, reason, retryable=retryable)


async def send_email(
    config: dict[str, Any], message: OutboundMessage, to_address: str, *, language: str = "zh"
) -> SendResult:
    """SMTP 是同步协议：整个会话挪到工作线程，不占用事件循环。"""
    return await asyncio.to_thread(_send_email_sync, config, message, to_address, language)


def test_message(language: str = "zh", recipient_name: str = "") -> OutboundMessage:
    """通道「测试发送」用的样例消息（事件 ``channel.test``，会写入发送日志）。"""
    zh = language != "en"
    recipient = f"（{recipient_name}）" if recipient_name else ""
    return OutboundMessage(
        title="WHartTest 通知通道测试" if zh else "WHartTest notification channel test",
        body=(
            f"这是一条测试消息{recipient}，收到它说明通道配置可用。"
            if zh
            else f"This is a test message{recipient}. Receiving it means the channel is configured correctly."
        ),
        event=TEST_EVENT,
        level="info",
        delivery_id=f"ntf-{uuid4().hex}",
        occurred_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
        occurred_iso=datetime.now(UTC).isoformat(),
        actor_name="WHartTest",
        data={},
    )
