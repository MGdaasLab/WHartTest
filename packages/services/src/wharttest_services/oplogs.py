from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import math
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from wharttest_contracts import OperationLogRecord, ServiceError

from .page_scan import opposite_dir, page_scan_plan
from .pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.oplogs")

# 键名归一化（小写 + 去掉非字母数字，X-Api-Key / api_key / apiKey → xapikey）后命中以下片段，
# 值一律替换为掩码。操作日志会被查询、导出、截图，凭据绝不入库（AGENTS.md §3.7 凭据脱敏红线）。
_SENSITIVE_KEY_MARKS: tuple[str, ...] = (
    "password",
    "passwd",
    "passcode",
    "passphrase",
    "apikey",
    "accesskey",
    "secretkey",
    "privatekey",
    "signingkey",
    "token",
    "secret",
    "credential",
    "authorization",
    "cookie",
    "mfacode",
    "otpcode",
    "totp",
    "recoverycode",
    "bearer",
    "jwt",
)
# 归一化后必须整体相等才掩码：pin / otp 作为片段会误伤 pipeline、pinned、spinner 等普通字段。
_SENSITIVE_KEY_EXACT: frozenset[str] = frozenset({"pin", "otp"})
# 「整个值都是凭据」的容器：自定义请求头按头名逐个猜必然有漏（X-Signature / X-Auth …），
# 而 AGENTS.md §3.7 把 MCP headers 整体列为凭据——所以保留头名、值一律掩码。
_SECRET_CONTAINER_KEYS: frozenset[str] = frozenset(
    {"headers", "authheaders", "extraheaders", "httpheaders", "customheaders", "requestheaders"}
)
# 整体是不透明大块数据、没有排障价值的字段（License 文件内容、语音 Base64 等）：只留掩码。
_OPAQUE_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"licbase64", "licdata", "licensebase64", "audiobase64", "audiodata"}
)
# 按路径追加的敏感键（键名本身有歧义，只有出现在这些路径下才是凭据）。
_PATH_SENSITIVE_KEYS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("/api/v1/auth/mfa/", ("code",)),  # MFA 验证码 / 恢复码
    ("/api/v1/auth/logout", ("session_id",)),  # 会话凭据
)
# 路径专属键只在 detail 的这两个子树里生效：error.code / changes.code 是标识符，不是凭据。
_PATH_SCOPED_SUBTREES: frozenset[str] = frozenset({"request", "query"})
# 路径专属的「Webhook 地址」键：群机器人（Slack / 飞书）把密钥放在地址的路径末段，查询参数脱敏管不到。
# 出现在这些路径下时，长的不透明末段只留末 4 位——与通道接口自己的展示口径是同一条规则
# （``mask_path_token``），操作日志不能比接口多露出任何一段密钥。
_PATH_WEBHOOK_URL_KEYS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("/api/v1/notifications/channels", ("url",)),
)
# URL 查询串里按名字整体匹配即视为凭据的参数。
_URL_SECRET_PARAMS: frozenset[str] = frozenset(
    {"sig", "key", "sv", "se", "sp", "sigt", "sigkey", "xsig", "auth", "sign", "signature", "hmac"}
)
# URL 查询串里名字包含这些片段即视为凭据。必须覆盖通道接口自己的脱敏谓词
# （Webhook 地址展示 / 操作日志留痕是同一条规则：日志不能比接口多露出任何一段密钥）。
_URL_SECRET_MARKS: tuple[str, ...] = (
    "token",
    "key",
    "secret",
    "sig",
    "sign",
    "password",
    "credential",
    "auth",
)


def is_secret_url_param(name: str) -> bool:
    """URL 查询参数名是否应整体掩码（Webhook 地址展示与操作日志留痕共用）。"""
    norm = _normalize_key(name)
    return norm in _URL_SECRET_PARAMS or any(mark in norm for mark in _URL_SECRET_MARKS)

# 对话类路径：请求体是用户对话内容（消息、提示词），没有排障价值却有隐私风险——只记体积。
# 版本 Webhook 的通知入口同样整包不缓存：报文来自外部托管平台、不解析，令牌只在请求头里。
_BODY_OMITTED_PREFIXES: tuple[str, ...] = ("/api/v1/chat/", "/api/v1/hooks/")
# 纯凭据端点：请求体每个字段都是凭据（授权码、带 state 的整条回调 URL、访问令牌、PKCE 挑战/撤销令牌）——只记体积。
_BODY_OMITTED_SUFFIXES: tuple[str, ...] = (
    "/oauth/exchange",
    "/oauth/token",
    "/oauth/decision",
    "/oauth/revoke",
    "/nodes/register",
)
# 按精确路径省略请求体的端点（正则清单）：
# - 项目密钥与项目私有模型的写/探活请求体带着令牌或 API Key / 自定义请求头，整包都不进操作日志；
# - 平台模型池服务商的写 / 探活请求体带着 API Key 与自定义请求头，同样整包省略；
# - 跨插件接口调用（/bridge/call）的 payload 可含任意业务正文，同样整包省略，改由路由 annotate_operation 记脱敏元数据。
_BODY_OMITTED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/api/v1/files(?:/.*)?$"),
    re.compile(r"^/api/v1/plugins/[^/]+/bridge/files(?:/.*)?$"),
    re.compile(r"^/api/v1/projects/[^/]+/secrets(/[^/]+)?$"),
    re.compile(r"^/api/v1/ai/providers(/.*)?$"),
    re.compile(r"^/api/v1/projects/[^/]+/models(/.*)?$"),
    re.compile(r"^/api/v1/plugins/[^/]+/bridge/call$"),
    re.compile(r"^/api/v1/plugin-studio/drafts/[^/]+/bridge/call$"),
)

# 内存缓冲硬上限：内存模式 / PG 写失败时的有界兜底，保证服务状态不会无限膨胀。
MEMORY_BUFFER_LIMIT = 500

# PG 故障后的退避窗口（秒）：期间不再反复建连，日志先落内存缓冲。
_PG_RETRY_BACKOFF_SECONDS = 30.0
# 操作日志的 PG 连接超时（秒）。PG 挂起时单个请求最多阻塞这么久（在工作线程上，不冻结事件循环）。
_PG_CONNECT_TIMEOUT = 3.0
# 让 PostgreSQL 主动取消过慢的语句：否则客户端要等满 socket 超时、再重试一次，服务端的扫描却还在跑。
_PG_STATEMENT_TIMEOUT_MS = 2000
# 后台维护（建索引、过期清理）走独立的短连接：不占用请求写入的常驻连接与锁，再慢也不拖慢任何请求。
# 建索引在大表上可能要几十秒到几分钟，清理语句再给一个独立的上限防止失控。
_PG_MAINTENANCE_TIMEOUT = 600.0
_PG_MAINTENANCE_STATEMENT_TIMEOUT_MS = 60_000
# 缓冲回补的单批行数：一条多行 INSERT 代替 N 次往返。
_DRAIN_BATCH_SIZE = 100

# 连续多少行被 PostgreSQL 按"数据级"错误拒绝后，按系统性故障处理（退避、保留缓冲而不是逐行丢弃）。
_MAX_CONSECUTIVE_ROW_FAILURES = 5

# 留存清理：默认保留 180 天（WHARTTEST_OPLOG_RETENTION_DAYS，0 表示永久保留）；
# 每至多执行一次，分批删除，避免一条 DELETE 卡住整张表。
DEFAULT_RETENTION_DAYS = 180
_PURGE_INTERVAL = 6 * 3600.0
_PURGE_BATCH_SIZE = 5000
_PURGE_MAX_BATCHES = 50

# 未认证事件的合并窗口：同一来源 IP 对同一动作的匿名事件（登录失败、被拒的匿名写请求…）
# 每分钟只保留前 _FLOOD_KEEP 条明细，其余合并成一条带次数的记录——未认证流量不能无限撑大审计表。
_FLOOD_WINDOW_SECONDS = 60.0
_FLOOD_KEEP = 30
_FLOOD_KEY_LIMIT = 10_000

# 字段长度上限：actor/ip/detail 等可由未认证请求影响，必须截断防止无界增长。
_MAX_ACTOR = 200
_MAX_NAME = 100
_MAX_ACTION = 300
_MAX_PATH = 300
_MAX_IP = 64
_MAX_MODULE = 40
_MAX_DETAIL = 4000
_MAX_CAPTURE_DEPTH = 12
_MAX_QUERY_PARAMS = 64

# detail 超预算时逐级收紧的裁剪档位：(单个字符串上限, 列表条数上限, 嵌套层数上限, 单个对象的键数上限)。
# 键数上限保证"宽而扁"的请求体（上百个键）只会被裁剪，而不是让整条 detail 坍缩掉。
_PRUNE_STEPS: tuple[tuple[int, int, int, int], ...] = (
    (600, 40, 6, 60),
    (200, 15, 4, 30),
    (60, 6, 3, 15),
    (20, 3, 2, 8),
    (10, 2, 1, 4),
)
# detail 根对象里定位故障真正需要的小字段：按键数裁剪时排在请求体字段之前保留。
_PRUNE_KEY_PRIORITY: dict[str, int] = {"auth": 0, "error": 1, "changes": 2, "params": 3, "query": 4}

# 路由前缀 -> 语言无关模块 key（前端按同一份清单做筛选与展示映射）。
_MODULE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("/api/v1/auth", "auth"),
    ("/api/v1/users", "identity"),
    ("/api/v1/roles", "identity"),
    ("/api/v1/organizations", "identity"),
    ("/api/v1/api-keys", "identity"),
    ("/api/v1/sso", "identity"),
    ("/api/v1/projects", "projects"),
    ("/api/v1/hooks", "projects"),  # 版本 Webhook 的通知入口：归属项目配置
    ("/api/v1/ai", "ai"),
    ("/api/v1/mcp", "ai"),
    ("/mcp", "ai"),
    ("/api/v1/chat", "chat"),
    ("/api/v1/plugins", "plugins"),
    ("/api/v1/market", "plugins"),
    ("/api/v1/licenses", "plugins"),
    ("/api/v1/approvals", "approvals"),
    ("/api/v1/audit", "audit"),
    ("/api/v1/system", "system"),
    ("/api/v1/security", "security"),
    ("/api/v1/notifications", "notifications"),
    ("/api/v1/nodes", "nodes"),
    ("/api/v1/ui", "composition"),
    ("/api/ui", "composition"),
)

# 导出 CSV 的行数上限：防止大表导出拖垮控制面。
EXPORT_ROW_LIMIT = 10_000
# 列表接口每页上限；页面固定按 20 条翻页，超过它的列表读取属于批量带出，需要留痕。
MAX_PAGE_SIZE = 200
MAX_PAGE = 100_000

# 列表排序白名单：前端列 key / API 字段 → PostgreSQL 表达式；白名单外的 sort_by / sort_dir
# 一律回落默认排序（时间倒序），排序表达式绝不直接拼接用户输入。
_OPLOG_SORT_COLUMNS: dict[str, str] = {
    "ts": "created_at",
    "actor": "LOWER(COALESCE(NULLIF(actor_name, ''), actor, ''))",
    "module": "LOWER(module)",
    "action": "LOWER(action)",
    "status": "LOWER(status)",
    "ip": "LOWER(ip)",
}
_OPLOG_DEFAULT_SORT = "ts"
_OPLOG_DEFAULT_SORT_DIR = "desc"

# 无筛选总数的估算门槛：pg_class.reltuples 的估算值达到它才替代精确 COUNT（口径同
# persistence._EXACT_COUNT_MAX_ROWS）。小表的精确计数毫秒级，照旧保持精确；
# 大表的 COUNT(*) 是全表扫描，会撞 2 秒语句超时（测试环境 2026-12-21 实测）。
_EXACT_COUNT_MAX_ROWS = 200_000

# CSV 公式注入防护：以这些字符开头的单元格会被 Excel/WPS 当公式执行，导出前加 ' 前缀。
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# 导出 CSV 表头（按调用方语言输出，前端导出时下发 lang=zh|en）。
_CSV_HEADERS: dict[str, list[str]] = {
    "zh": ["ID", "时间", "操作人", "操作人名称", "模块", "动作", "路径", "结果", "状态码", "IP", "UserAgent", "TraceID", "详情"],
    "en": ["ID", "Time", "Actor", "Actor name", "Module", "Action", "Path", "Result", "Status code", "IP", "UserAgent", "TraceID", "Detail"],
}
_CSV_TRUNCATION_NOTE: dict[str, str] = {
    "zh": "已截断：共 {total} 条，仅导出最新的 {exported} 条",
    "en": "Truncated: {total} rows in total, only the newest {exported} exported",
}

# Excel/WPS 在 zh-CN Windows 上按本地代码页解码 CSV，必须带 UTF-8 BOM 才不乱码。
_CSV_BOM = "﻿"

_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
# NUL 无法入库（PostgreSQL 文本拒绝 0x00），其余 C0 控制字符会污染日志与导出。
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# 不可见、且对标识符没有词义作用的字符：双向控制符（可做视觉伪造）、LRM/RLM、零宽空格、词连接符、BOM。
# 保留 ZWNJ / ZWJ（U+200C / U+200D）：它们在波斯文、天城文与 emoji 序列里有正当用途。
_INVISIBLE_RE = re.compile("[​‎‏؜‪-‮⁠⁦-⁩﻿]")
# Unicode 行分隔符：在 JSON 里合法，但会被部分日志 / CSV 查看器当成换行——一律归一为空格。
_LINE_SEP_RE = re.compile("[\u0085  ]")
_SINGLE_LINE_BREAK_RE = re.compile(r"[\r\n\t]+")
# 按值形态识别的凭据（键名无害但值本身是密钥时的兜底）：Bearer 令牌、JWT、PEM 私钥块。
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{16,}=*", re.IGNORECASE)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b")
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|SECRET)-----[\s\S]*?(?:-----END [A-Z0-9 ]*(?:PRIVATE KEY|SECRET)-----|\Z)"
)
_KEY_NOISE_RE = re.compile(r"[^a-z0-9]")
_URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s\"'<>]+")

_SELECT_COLUMNS = (
    "id, tenant_id, actor, actor_name, module, action, path, "
    "status, status_code, ip, user_agent, trace_id, detail_json, created_at"
)
_INSERT_COLUMNS = (
    "id, tenant_id, actor, actor_name, module, action, path, "
    "status, status_code, ip, user_agent, trace_id, detail_json, created_at"
)
_SEARCH_INDEX_NAME = "idx_core_operation_logs_search_trgm"


def _like_escape(value: str) -> str:
    """转义 ILIKE 通配符（%/_/\\），保证 PG 的 LIKE 语义与内存路径的子串匹配一致。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _csv_cell(value: Any) -> str:
    """CSV 单元格：空值归 '-'，公式前缀加 ' 防注入；引号/逗号/换行由 csv.writer 负责转义。"""
    text = "" if value is None else str(value)
    if not text:
        return "-"
    # 单字符 '-' 是空值占位符，不是公式；只有长度 > 1 的 =/+/-/@ 开头才加防护前缀。
    if len(text) > 1 and text.startswith(_CSV_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def derive_module(path: str) -> str:
    """把请求路径归到语言无关的模块 key；未命中前缀时归为 platform。"""
    for prefix, module in _MODULE_PREFIXES:
        if path == prefix or path.startswith(prefix + "/") or path.startswith(prefix + "-"):
            return module
    return "platform"


def _normalize_key(key: Any) -> str:
    try:
        return _KEY_NOISE_RE.sub("", str(key).lower())
    except Exception:  # noqa: BLE001 - 键不可字符串化时按普通键处理
        return ""


def _scrub_str(text: str, *, single_line: bool = False) -> str:
    """清洗字符串。

    孤立代理字符 / NUL / 控制字符替换为 U+FFFD（否则无法入库或无法编码成 JSON 响应）；
    不可见格式字符直接删除；Unicode 行分隔符归一为空格。``single_line`` 时 CR/LF/TAB 也归一：
    单行字段里的换行会被用来伪造日志行。
    """
    if _SURROGATE_RE.search(text):
        text = _SURROGATE_RE.sub("�", text)
    if _CONTROL_RE.search(text):
        text = _CONTROL_RE.sub("�", text)
    if _INVISIBLE_RE.search(text):
        text = _INVISIBLE_RE.sub("", text)
    if _LINE_SEP_RE.search(text):
        text = _LINE_SEP_RE.sub(" ", text)
    if single_line and _SINGLE_LINE_BREAK_RE.search(text):
        text = _SINGLE_LINE_BREAK_RE.sub(" ", text)
    return text


def _scrub_secret_shapes(text: str) -> str:
    """擦除字符串里"值本身是凭据"的形态：Bearer 令牌、JWT、PEM 私钥块。"""
    if "Bearer" in text or "bearer" in text:
        text = _BEARER_RE.sub("Bearer ***", text)
    if "eyJ" in text:
        text = _JWT_RE.sub("***", text)
    if "-----BEGIN" in text:
        text = _PEM_RE.sub("***", text)
    return text


def _clean_value(text: str) -> str:
    return _scrub_url_secrets(_scrub_secret_shapes(_scrub_str(text)))


def _text_field(value: Any, limit: int) -> str:
    """单行自由文本字段：None → ''，非 str → str，清洗后按长度截断；绝不抛错。"""
    try:
        text = "" if value is None else (value if isinstance(value, str) else str(value))
    except Exception:  # noqa: BLE001 - 自定义对象的 __str__ 可能抛错
        text = "<unprintable>"
    return _clean_value(_scrub_str(text, single_line=True))[:limit]


def _scrub_url_secrets(text: str) -> str:
    """擦除字符串里 URL 形态的凭据：userinfo（user:pass@）与敏感查询参数（?token=…、?sig=…）。"""
    if "://" not in text:
        return text

    def _fix(match: re.Match[str]) -> str:
        url = match.group(0)
        try:
            parts = urlsplit(url)
            pairs = []
            for name, val in parse_qsl(parts.query, keep_blank_values=True):
                secret = is_secret_url_param(name)
                pairs.append((name, "***" if secret else val))
            netloc = parts.netloc.rsplit("@", 1)[-1]
            return urlunsplit((parts.scheme, netloc, parts.path, urlencode(pairs), parts.fragment))
        except ValueError:
            return "***"

    return _URL_RE.sub(_fix, text)


def mask_path_token(url: str) -> str:
    """http(s) 地址的路径末段是长串不透明令牌时只留末 4 位。

    Slack / 飞书等群机器人把 Webhook 密钥放在路径末段（``…/hook/<uuid>``、``…/services/T…/B…/<token>``）。
    展示（通道接口）与留痕（操作日志）共用这一条规则，两处露出的信息永远一样多。
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "***"
    if parts.scheme.lower() not in ("http", "https"):
        return url
    head, _, tail = parts.path.rpartition("/")
    if len(tail) < 16:
        return url
    return urlunsplit(
        (parts.scheme, parts.netloc, f"{head}/…****{tail[-4:]}", parts.query, parts.fragment)
    )


def _is_sensitive_key(norm: str, path_keys: frozenset[str]) -> bool:
    if norm in path_keys:
        return True
    if any(mark in norm for mark in _SENSITIVE_KEY_MARKS) or norm in _SENSITIVE_KEY_EXACT:
        # 以 id 结尾的键（apiKeyId / traceId / userId…）是标识符而非凭据，保留以便定位是哪个密钥/账号。
        return not norm.endswith("id")
    return False


def _path_sensitive_keys(path: str) -> frozenset[str]:
    keys: set[str] = set()
    for prefix, names in _PATH_SENSITIVE_KEYS:
        if path.startswith(prefix):
            keys.update(_normalize_key(name) for name in names)
    return frozenset(keys)


def _webhook_url_keys(path: str) -> frozenset[str]:
    """该路径下要按「Webhook 地址」处理的键（归一化后）：值里的长路径令牌要掩码。"""
    keys: set[str] = set()
    for prefix, names in _PATH_WEBHOOK_URL_KEYS:
        if path.startswith(prefix):
            keys.update(_normalize_key(name) for name in names)
    return frozenset(keys)


def _mask_container(value: Any) -> Any:
    """凭据容器（如自定义请求头）：保留条目名，值一律掩码。"""
    if isinstance(value, dict):
        return {
            _scrub_str(str(name), single_line=True): ("***" if item not in (None, "") else item)
            for name, item in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return ["***" for _ in value]
    return "***"


def _redact_detail(
    value: Any,
    *,
    path_keys: frozenset[str] = frozenset(),
    url_keys: frozenset[str] = frozenset(),
    _depth: int = 0,
) -> Any:
    """递归掩蔽 detail 中的凭据并清洗字符串；输出只含可 JSON 序列化的基础类型。

    - 键名先归一化再匹配，X-Api-Key / api_key / apiKey / apiKeyId 同等对待；
    - headers 这类"整个值都是凭据"的容器整体掩码；
    - {"name": "X-Api-Key", "value": …} 这种"名字在旁边"的结构按名字判断 value；
    - 路径专属键只在 request / query 子树生效；其中标为 Webhook 地址的键还要掩码路径里的长令牌；
    - 过深的嵌套直接截断为 "…"，不让一条畸形请求把递归栈打穿。
    """
    if _depth > _MAX_CAPTURE_DEPTH:
        return "…"
    if isinstance(value, dict):
        named_secret = any(
            _normalize_key(tag) in ("name", "key", "header", "headername", "field")
            and _is_sensitive_key(_normalize_key(item), path_keys)
            for tag, item in value.items()
            if isinstance(item, str)
        )
        out: dict[str, Any] = {}
        for key, item in value.items():
            key_text = _scrub_str(str(key), single_line=True)
            norm = _normalize_key(key)
            scoped = _depth > 0 or key_text in _PATH_SCOPED_SUBTREES
            sub_keys = path_keys if scoped else frozenset()
            sub_urls = url_keys if scoped else frozenset()
            if norm in _SECRET_CONTAINER_KEYS or norm in _OPAQUE_PAYLOAD_KEYS:
                out[key_text] = _mask_container(item)
            elif _is_sensitive_key(norm, sub_keys) or (named_secret and norm == "value"):
                out[key_text] = "***"
            elif isinstance(item, (dict, list, tuple, set)):
                out[key_text] = _redact_detail(
                    item, path_keys=sub_keys, url_keys=sub_urls, _depth=_depth + 1
                )
            elif isinstance(item, str):
                cleaned = _clean_value(item)
                out[key_text] = mask_path_token(cleaned) if norm in sub_urls else cleaned
            else:
                out[key_text] = item
        return out
    if isinstance(value, (list, tuple, set)):
        return [_redact_detail(item, path_keys=path_keys, url_keys=url_keys, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        return _clean_value(value)
    return value


def _prune(
    value: Any,
    str_cap: int,
    list_cap: int,
    depth_cap: int,
    dict_cap: int,
    state: dict[str, bool],
    depth: int = 0,
) -> Any:
    """按档位裁剪 detail：长字符串、长列表、深层嵌套、宽对象分别收紧，并保证输出可 JSON 序列化。"""
    if depth > depth_cap:
        state["truncated"] = True
        return "…"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        items: Iterable[tuple[Any, Any]] = value.items()
        if depth == 0:
            # 根对象按键的优先级排序：裁剪时先保住定位故障真正需要的小字段（auth / error /
            # changes / params / query），体积最大的请求体排在最后轮到。
            items = sorted(
                items,
                key=lambda kv: _PRUNE_KEY_PRIORITY.get(_normalize_key(kv[0]), len(_PRUNE_KEY_PRIORITY)),
            )
        for raw_key, item in items:
            if len(out) >= dict_cap:
                state["truncated"] = True
                out["_truncated"] = True
                break
            out[_scrub_str(str(raw_key), single_line=True)] = _prune(
                item, str_cap, list_cap, depth_cap, dict_cap, state, depth + 1
            )
        return out
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        if len(items) > list_cap:
            state["truncated"] = True
            items = items[:list_cap]
        return [_prune(item, str_cap, list_cap, depth_cap, dict_cap, state, depth + 1) for item in items]
    if isinstance(value, str):
        if len(value) > str_cap:
            state["truncated"] = True
            return value[:str_cap] + "…"
        return value
    if value is None or isinstance(value, (int, bool)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)  # NaN / Infinity 不是合法 JSON
    try:
        return _clean_value(str(value))[:str_cap]
    except Exception:  # noqa: BLE001
        return "<unprintable>"


def _render_detail(candidate: Any) -> str | None:
    """把候选 detail 逐档裁剪到预算内；都放不下时返回 None。"""
    for str_cap, list_cap, depth_cap, dict_cap in _PRUNE_STEPS:
        state: dict[str, bool] = {"truncated": False}
        pruned = _prune(candidate, str_cap, list_cap, depth_cap, dict_cap, state)
        if state["truncated"] and isinstance(pruned, dict):
            pruned = {"_truncated": True, **pruned}
        text = json.dumps(pruned, ensure_ascii=False, default=str)
        if len(text) <= _MAX_DETAIL:
            return text
    return None


def encode_detail(detail: Any, *, path: str = "") -> str:
    """把 detail 变成可入库的 JSON 文本：脱敏 → 清洗 → 按预算裁剪；始终是合法 JSON，空内容存 ''。"""
    if detail is None:
        return ""
    try:
        redacted = _redact_detail(
            detail, path_keys=_path_sensitive_keys(path), url_keys=_webhook_url_keys(path)
        )
        if redacted in ({}, [], ""):
            return ""
        text = _render_detail(redacted)
        if text is not None:
            return text
        # 实在放不下：丢掉体积最大的请求体（它本来就只是辅助信息），
        # 保住 params / query / auth / changes / error 这些定位故障真正需要的小字段。
        if isinstance(redacted, dict) and "request" in redacted:
            text = _render_detail({**redacted, "request": {"_omitted": True}})
            if text is not None:
                return text
        return '{"_truncated": true}'
    except Exception:  # noqa: BLE001 - 详情只是辅助信息，编码失败宁可留空也不能打断业务
        logger.warning("操作日志 detail 编码失败，已留空（%s）", type(detail).__name__)
        return ""


def _body_omitted(path: str) -> bool:
    if any(path == prefix or path.startswith(prefix) for prefix in _BODY_OMITTED_PREFIXES):
        return True
    if any(path.endswith(suffix) for suffix in _BODY_OMITTED_SUFFIXES):
        return True
    return any(pattern.match(path) is not None for pattern in _BODY_OMITTED_PATTERNS)


def is_body_omitted_path(path: str) -> bool:
    """请求体整体不进操作日志的路径：控制面中间件据此只累计体积、不再缓存请求体
    （``body_detail`` 用的是同一份判定，两处不会走偏）。"""
    return _body_omitted(path)


def _exceeds_capture_depth(value: Any, limit: int) -> bool:
    """迭代探测容器嵌套深度：超过 limit 立即返回 True。

    用显式栈而非递归——超深请求体（如上万层嵌套数组）本身就可能打穿递归栈，
    探测它不能再依赖递归；命中上限即短路，正常浅请求体只走常数层。
    """
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > limit:
            return True
        if isinstance(node, dict):
            stack.extend((item, depth + 1) for item in node.values())
        elif isinstance(node, (list, tuple, set)):
            stack.extend((item, depth + 1) for item in node)
    return False


def body_detail(path: str, body: Any, size: int) -> Any:
    """请求体进入 detail 前的收口：对话类路径与纯凭据端点只记体积，其余原样交给脱敏。

    嵌套深度超过捕获上限的畸形请求体同样只记体积：它没有排障价值，超深结构喂给
    脱敏/序列化只会触发递归防护截断，不如在入口直接省略（与超大请求体同一口径）。
    """
    if _body_omitted(path) or _exceeds_capture_depth(body, _MAX_CAPTURE_DEPTH):
        return {"_omitted": True, "bytes": size}
    return body


def query_params(query_string: str | bytes) -> dict[str, Any]:
    """ASGI query_string（bytes）或已解码的查询串 → dict；同名参数聚合为列表。

    必须在这里把 bytes 解成 str：``parse_qsl`` 对 bytes 输入返回 bytes 键值对，
    后果是 detail.query 变成 ``{"b'k'": "b'v'"}``、按名字取值永远取不到、脱敏规则全部落空。
    """
    try:
        if isinstance(query_string, bytes):
            query_string = query_string.decode("utf-8", "replace")
        pairs = parse_qsl(query_string or "", keep_blank_values=True, max_num_fields=_MAX_QUERY_PARAMS)
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, Any] = {}
    for name, value in pairs:
        if name in out:
            existing = out[name]
            out[name] = existing + [value] if isinstance(existing, list) else [existing, value]
        else:
            out[name] = value
    return out


def annotate_operation(scope: dict[str, Any], **changes: Any) -> None:
    """路由 / 服务层补充"改了什么"，例如 ``annotate_operation(request.scope, role={"from": "viewer", "to": "admin"})``。

    中间件拿不到变更前的状态，前后对比只能由持有前后状态的代码提供；这里写入请求级
    state（与中间件共享同一个 scope），响应后由中间件并入 ``detail.changes``。
    """
    try:
        state = scope.setdefault("state", {})
        if not isinstance(state, dict):
            return
        existing = state.get("oplog_changes")
        if isinstance(existing, dict):
            existing.update(changes)
        else:
            state["oplog_changes"] = dict(changes)
    except Exception:  # noqa: BLE001 - 标注失败不影响业务请求
        logger.warning("操作日志变更标注失败，已忽略")


def _normalize_ts(value: str | None) -> str | None:
    """把查询时间边界归一成与入库同形的 UTC ISO（``...+00:00``）。

    入库用 ``datetime.now(UTC).isoformat()``（后缀 ``+00:00``），前端传 ``toISOString()``
    （后缀 ``Z``）或其他时区偏移时，直接按字符串比较会错位；这里统一换算成 UTC。
    无法解析时原样返回（尽力而为，不因一个坏参数让整个查询失败）。
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def _status_code(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _short(exc: BaseException) -> str:
    return _scrub_str(f"{type(exc).__name__}: {exc}", single_line=True)[:300]


def _resolve_retention_days(value: int | None) -> int:
    """留存天数：显式参数优先，其次环境变量，默认 180 天；0 表示永久保留，其余非法值回退默认。

    负数不是"更短的保留期"而是配置错误：不能悄悄折成 0（那等于永久保留）。
    """
    if value is not None:
        return int(value) if value >= 0 else DEFAULT_RETENTION_DAYS
    raw = os.environ.get("WHARTTEST_OPLOG_RETENTION_DAYS", "").strip()
    if not raw:
        return DEFAULT_RETENTION_DAYS
    try:
        days = int(raw)
    except ValueError:
        logger.warning("WHARTTEST_OPLOG_RETENTION_DAYS=%r 不是整数，按默认 %s 天保留", raw, DEFAULT_RETENTION_DAYS)
        return DEFAULT_RETENTION_DAYS
    if days < 0:
        logger.warning("WHARTTEST_OPLOG_RETENTION_DAYS=%r 是负数，按默认 %s 天保留", raw, DEFAULT_RETENTION_DAYS)
        return DEFAULT_RETENTION_DAYS
    return days


def _format_csv_time(ts: str, tz: timezone | None) -> str:
    """CSV 时间列：给了时区偏移就换算成本地时间（带偏移量，无歧义）；否则保持入库的 UTC ISO 原文。"""
    if tz is None:
        return ts
    try:
        parsed = datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        return ts
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %z")


def _insert_sql(rows: int) -> str:
    # ON CONFLICT DO NOTHING：缓冲补写是"至少一次"语义，连接在服务端已提交但
    # 客户端没读到回执时会重试同一条记录；靠主键去重保证审计行不重复。
    values = ",".join("(" + ",".join(["?"] * 14) + ")" for _ in range(rows))
    return f"INSERT INTO core_operation_logs ({_INSERT_COLUMNS}) VALUES {values} ON CONFLICT (id) DO NOTHING"


def _row_params(row: dict[str, Any]) -> list[Any]:
    return [
        row["id"],
        row["tenantId"],
        row["actor"],
        row["actorName"],
        row["module"],
        row["action"],
        row["path"],
        row["status"],
        row["statusCode"],
        row["ip"],
        row["userAgent"],
        row["traceId"],
        row["detail"],
        row["ts"],
    ]


class _RowRejected(Exception):
    """这一行被 PostgreSQL 按数据级错误拒绝（不是连接问题）。"""


class _SystemicRowFailures(RuntimeError):
    """连续多行被按数据级错误拒绝：按系统性故障处理（退避并保留缓冲），而不是逐行丢弃。"""


@dataclass
class _FloodWindow:
    """同一 (来源 IP, 动作, 状态码) 的匿名事件在一个窗口内的合并状态。"""

    started: float
    count: int = 1
    suppressed: int = 0
    template: dict[str, Any] = field(default_factory=dict)


_SUPPRESSED_ROW: dict[str, Any] = {"id": "", "suppressed": True}


class CoreOperationLogService:
    """L1 操作日志服务（安全 · oplog.read）：记录全系统的用户操作。

    设计要点（方便任何地方直接使用）：
    - ``record(...)`` 是唯一写入入口，路由 / 服务 / 中间件都可直呼。它**绝不抛错**：
      任何异常都在内部降级，detail 先脱敏、清洗、按预算裁剪成合法 JSON 再入库。
    - PG 可用时逐条直插 ``core_operation_logs`` 表，**提交成功后才返回**（日志与业务响应
      同生共死）。连接常驻复用；缓冲回补走多行 INSERT。
    - **事件循环上不要直接调 ``record()`` / ``query()``**：它们是同步 IO。异步路由与中间件
      用 ``await record_async(...)``，查询用 ``asyncio.to_thread(svc.query, ...)``——落库仍然
      先于响应返回，但等待发生在工作线程上，不会冻结事件循环（含 SSE 对话流）。
    - 故障分类：连接类故障进入退避窗口，期间日志落入有界内存缓冲、恢复后补写；
      单行数据问题只丢弃那一行并告警，不连累其他日志。**读与写的退避互相独立**：
      一次慢查询被取消、一个非法的筛选条件，都不能让全系统的审计写入退回内存。
    - 模式看配置而不是看健康状态：只要绑定了 PG，哪怕启动时连不上，也按"PG 已配置但不可用"
      处理（``degraded=True``、恢复后自动补写），绝不静默变成内存模式。
    - 未认证事件（匿名写请求、登录失败…）按来源 IP 做窗口合并，未认证流量不能无限撑大审计表。
    - 本服务**不加入** ``DatabasePersistenceManager.SERVICE_NAMES``，日志行永不进入
      L1 pickle 快照，避免每次写请求后的 persist_state 写放大。
    - 内存模式（WHARTTEST_MEMORY_ONLY=1）使用有界缓冲（默认 500 条），重启即丢，
      与平台内存模式语义一致。
    - ``query(...)`` 支持操作人 / 模块 / 动作 / 状态 / 关键词 / 时间范围过滤与分页，
      PG 与内存两条路径语义一致；``export_csv`` 导出动作自身也会留痕。
    """

    def __init__(self, *, buffer_limit: int = MEMORY_BUFFER_LIMIT, retention_days: int | None = None) -> None:
        self._dsn: str | None = None
        self._buffer: list[dict[str, Any]] = []
        self._buffer_limit = max(1, int(buffer_limit))
        # 读写分开退避：读请求的故障（慢查询被取消、筛选条件非法）不能冻结全系统的审计写入。
        self._write_retry_after: float = 0.0
        self._read_retry_after: float = 0.0
        self._row_failures: int = 0
        self._dropped_while_buffered: int = 0
        self._overflow_warned_at: float = 0.0
        self._degraded_since: float | None = None
        self._retention_days = _resolve_retention_days(retention_days)
        # 显式给了留存天数（参数或环境变量）就以它为准，不被运行时设置覆盖。
        self._retention_explicit = (
            retention_days is not None or bool(os.environ.get("WHARTTEST_OPLOG_RETENTION_DAYS", "").strip())
        )
        self._retention_provider: Callable[[], int | None] | None = None
        self._next_maintenance_at: float = 0.0
        self._search_index_ready: bool = False
        self._flood: OrderedDict[tuple[str, str, int | None], _FloodWindow] = OrderedDict()
        self._flood_sweep_at: float = 0.0
        # 锁保护的是 PG 连接与缓冲：record() 可能来自事件循环线程，也可能来自 to_thread 的工作线程。
        self._lock = threading.Lock()
        self._maintenance_lock = threading.Lock()
        self._conn: PostgresWireConnection | None = None
        self._conn_dsn: str | None = None

    # ------------------------------------------------------------------
    # 装配
    # ------------------------------------------------------------------
    @property
    def needs_io(self) -> bool:
        """已绑定 PG：写入会做同步 IO，事件循环上必须经 record_async() / to_thread。"""
        return bool(self._dsn)

    def bind_persistence(self, manager: Any) -> None:
        """从 DatabasePersistenceManager 解析直写 DSN；显式内存模式保持 None。

        只看"是否配置了 PG"（``dsn``），不看"此刻是否连得上"（``enabled``）：
        启动期 PG 不可达时持久化管理器是 enabled=False，但操作日志必须按降级处理，
        而不是悄悄变成内存模式。
        """
        dsn = getattr(manager, "dsn", None)
        if getattr(manager, "memory_only", False):
            dsn = None
        dsn = dsn if isinstance(dsn, str) and dsn else None
        with self._lock:
            if dsn != self._dsn:
                self._close_connection()
                self._write_retry_after = self._read_retry_after = 0.0
                self._degraded_since = None
                self._next_maintenance_at = 0.0
                self._search_index_ready = False
            self._dsn = dsn

    def bind_retention_provider(self, provider: Callable[[], int | None] | None) -> None:
        """接入运行时可改的留存配置（设置 → 存储）；返回 None 或非正数时回落环境变量 / 默认值。"""
        self._retention_provider = provider

    def _current_retention_days(self) -> int:
        """留存天数：显式配置（构造参数 / 环境变量）优先；否则取运行时设置（设置 → 存储）；都没有用默认值。"""
        if self._retention_explicit:
            return self._retention_days
        provider = self._retention_provider
        if provider is not None:
            try:
                value = provider()
            except Exception:  # noqa: BLE001 - 配置读取失败不影响清理
                value = None
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
        return self._retention_days

    def close(self) -> None:
        """运行时停止时调用：把被合并的匿名事件与缓冲行补写进表，然后释放常驻连接。绝不抛错。"""
        with self._lock:
            try:
                for summary in self._close_expired_windows_locked(time.monotonic(), everything=True):
                    self._buffer.append(summary)
                if self._dsn and self._buffer:
                    self._write_retry_after = 0.0  # 退避窗口内也试最后一次
                    self._run(self._drain_buffer)
            except Exception as exc:  # noqa: BLE001 - 停机时补写失败只能放弃，不能影响停机
                logger.warning("操作日志停机补写失败，%s 行缓冲行丢失：%s", len(self._buffer), _short(exc))
            finally:
                self._close_connection()

    def reset(self) -> None:
        """清空内存缓冲与故障状态（reset_to_clean_state / 测试用）；PG 表数据不受影响。"""
        with self._lock:
            self._buffer.clear()
            self._write_retry_after = self._read_retry_after = 0.0
            self._row_failures = 0
            self._dropped_while_buffered = 0
            self._degraded_since = None
            self._flood.clear()
            self._flood_sweep_at = 0.0

    def status(self) -> dict[str, Any]:
        """供 /api/health 与 database-status 展示：后端、缓冲行数、是否处于退避、留存天数。"""
        with self._lock:
            buffered = len(self._buffer)
            degraded = bool(self._dsn) and time.monotonic() < max(self._write_retry_after, self._read_retry_after)
        return {
            "backend": "postgresql" if self._dsn else "memory",
            "buffered": buffered,
            "degraded": degraded,
            "retentionDays": self._current_retention_days(),
        }

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def record(
        self,
        *,
        action: str,
        actor: str = "anonymous",
        actor_name: str = "",
        module: str = "platform",
        path: str = "",
        status: str = "success",
        status_code: int | None = None,
        ip: str = "",
        user_agent: str = "",
        trace_id: str | None = None,
        detail: dict[str, Any] | None = None,
        tenant_id: str = "t-1",
        anonymous: bool = False,
    ) -> dict[str, Any]:
        """追加一条操作日志；返回序列化后的记录（camelCase，与查询 API 同形）。

        本方法对调用方承诺"永不抛错、永不打断业务请求"。所有自由文本字段在这里统一清洗
        并截断：actor / ip / detail 都可能由未认证请求携带（登录失败、匿名写请求），
        不处理会形成无界增长或无法入库的脏数据。

        ``anonymous=True`` 标记这条来自未认证请求：同一来源 IP 对同一动作的此类事件在一个
        窗口内超过阈值后合并成一条带次数的记录（返回值的 ``suppressed`` 为 True）。
        """
        try:
            row = self._build_row(
                action=action,
                actor=actor,
                actor_name=actor_name,
                module=module,
                path=path,
                status=status,
                status_code=status_code,
                ip=ip,
                user_agent=user_agent,
                trace_id=trace_id,
                detail=detail,
                tenant_id=tenant_id,
            )
        except Exception as exc:  # noqa: BLE001 - 日志记录失败绝不能打断业务请求
            logger.warning("操作日志记录失败，已降级为最小行（%s）", type(exc).__name__)
            row = {
                "id": f"op-{uuid4().hex}",
                "tenantId": _text_field(tenant_id, 64),
                "actor": _text_field(actor, _MAX_ACTOR),
                "actorName": "",
                "module": _text_field(module, _MAX_MODULE) or "platform",
                "action": _text_field(action, _MAX_ACTION),
                "path": _text_field(path, _MAX_PATH),
                "status": _text_field(status, 20) or "failure",
                "statusCode": None,
                "ip": _text_field(ip, _MAX_IP),
                "userAgent": _text_field(user_agent, 300),
                "traceId": _text_field(trace_id, 120),
                "detail": "",
                "ts": datetime.now(UTC).isoformat(),
            }
        try:
            summaries, admitted = self._admit(row, anonymous=anonymous)
            for summary in summaries:
                self._store(summary)
            if not admitted:
                return dict(_SUPPRESSED_ROW)
            self._store(row)
        except Exception as exc:  # noqa: BLE001 - 兜底：写入路径的任何意外都不能外溢
            logger.warning("操作日志写入失败，已丢弃（%s）", type(exc).__name__)
        return row

    async def record_async(self, **kwargs: Any) -> dict[str, Any]:
        """事件循环上使用的 record()：PG 模式下把落库挪到工作线程；并顺手调度后台维护（索引 / 清理）。"""
        if not self._dsn:
            return self.record(**kwargs)
        row = await asyncio.to_thread(self.record, **kwargs)
        self._schedule_maintenance()
        return row

    def _store(self, row: dict[str, Any]) -> None:
        if not self._write_pg(row):
            self._buffer_row(row)

    def _buffer_row(self, row: dict[str, Any]) -> None:
        with self._lock:
            self._buffer.append(row)
            overflow = len(self._buffer) - self._buffer_limit
            if overflow > 0:
                del self._buffer[:overflow]
                self._dropped_while_buffered += overflow
                now = time.monotonic()
                if now - self._overflow_warned_at >= _PG_RETRY_BACKOFF_SECONDS:
                    self._overflow_warned_at = now
                    logger.warning(
                        "操作日志缓冲已满（上限 %s 行），累计丢弃最早的 %s 行——PostgreSQL 持续不可用",
                        self._buffer_limit,
                        self._dropped_while_buffered,
                    )

    def _admit(self, row: dict[str, Any], *, anonymous: bool) -> tuple[list[dict[str, Any]], bool]:
        """匿名事件限流：返回 (需要先落库的合并记录, 这条是否照常记录)。"""
        summaries: list[dict[str, Any]] = []
        if not anonymous or not row["ip"]:
            with self._lock:
                self._sweep_flood_locked(time.monotonic())
                return [], True
        key = (row["ip"], row["action"], row.get("statusCode"))
        now = time.monotonic()
        with self._lock:
            summaries = self._sweep_flood_locked(now)
            window = self._flood.get(key)
            if window is not None and now - window.started >= _FLOOD_WINDOW_SECONDS:
                self._flood.pop(key, None)
                if window.suppressed:
                    summaries.append(self._summary_row(window))
                window = None
            if window is None:
                if len(self._flood) >= _FLOOD_KEY_LIMIT:
                    self._flood.popitem(last=False)
                self._flood[key] = _FloodWindow(started=now, template=row)
                return summaries, True
            window.count += 1
            window.template = row
            if window.count <= _FLOOD_KEEP:
                return summaries, True
            window.suppressed += 1
            return summaries, False

    def _sweep_flood_locked(self, now: float) -> list[dict[str, Any]]:
        """周期性巡检过期窗口（持有锁）；合并记录由调用方落库。"""
        if now < self._flood_sweep_at:
            return []
        self._flood_sweep_at = now + _FLOOD_WINDOW_SECONDS
        return self._close_expired_windows_locked(now)

    def _close_expired_windows_locked(self, now: float, *, everything: bool = False) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        for key, window in list(self._flood.items()):
            if everything or now - window.started >= _FLOOD_WINDOW_SECONDS:
                del self._flood[key]
                if window.suppressed:
                    summaries.append(self._summary_row(window))
        return summaries

    @staticmethod
    def _summary_row(window: _FloodWindow) -> dict[str, Any]:
        """被合并的匿名事件留痕：一条与原事件同动作 / 同来源的记录，detail 里只放次数与错误码。"""
        row = dict(window.template)
        detail: dict[str, Any] = {"repeated": window.suppressed, "windowSeconds": int(_FLOOD_WINDOW_SECONDS)}
        try:
            parsed = json.loads(row.get("detail") or "{}")
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                detail["error"] = parsed["error"]
        except ValueError:
            pass
        row["id"] = f"op-{uuid4().hex}"
        row["detail"] = encode_detail(detail, path=str(row.get("path") or ""))
        row["ts"] = datetime.now(UTC).isoformat()
        return row

    def _build_row(
        self,
        *,
        action: str,
        actor: str,
        actor_name: str,
        module: str,
        path: str,
        status: str,
        status_code: Any,
        ip: str,
        user_agent: str,
        trace_id: Any,
        detail: Any,
        tenant_id: str,
    ) -> dict[str, Any]:
        clean_path = _text_field(path, _MAX_PATH)
        rec = OperationLogRecord(
            # 128 位随机：审计行靠主键去重（缓冲补写是"至少一次"语义），碰撞概率必须可忽略。
            id=f"op-{uuid4().hex}",
            tenant_id=_text_field(tenant_id, 64),
            actor=_text_field(actor, _MAX_ACTOR),
            actor_name=_text_field(actor_name, _MAX_NAME),
            module=(_text_field(module, _MAX_MODULE) or derive_module(clean_path)),
            action=_text_field(action, _MAX_ACTION),
            path=clean_path,
            status=_text_field(status, 20),
            status_code=_status_code(status_code),
            ip=_text_field(ip, _MAX_IP),
            user_agent=_text_field(user_agent, 300),
            trace_id=_text_field(trace_id, 120),
            detail=encode_detail(detail, path=clean_path),
            ts=datetime.now(UTC).isoformat(),
        )
        return rec.model_dump(by_alias=True)

    # ------------------------------------------------------------------
    # PostgreSQL 连接与故障分类
    # ------------------------------------------------------------------
    def _close_connection(self) -> None:
        conn, self._conn, self._conn_dsn = self._conn, None, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - 关闭旧连接失败无所谓，套接字会随 GC 回收
                pass

    def _connection(self) -> PostgresWireConnection:
        """取常驻连接；没有或 DSN 变了就新建，并让 PostgreSQL 主动取消过慢的语句。

        连接阶段的异常原样抛给调用方分类。
        """
        if self._conn is not None and self._conn_dsn == self._dsn:
            return self._conn
        self._close_connection()
        if not self._dsn:
            raise RuntimeError("操作日志未绑定 PostgreSQL")
        conn = PostgresWireConnection(self._dsn, timeout=_PG_CONNECT_TIMEOUT)
        try:
            conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
        except Exception:
            conn.close()
            raise
        self._conn, self._conn_dsn = conn, self._dsn
        return conn

    @staticmethod
    def _is_infra_error(exc: BaseException) -> bool:
        """连接类故障才进入退避：拒绝、超时、断连、认证/启动失败、协议错乱、服务端主动断开。

        客户端自己造出来的数据问题（编码失败、占位符数量不符、字段缺失）与 PostgreSQL 的数据级
        拒绝都不算——它们只影响那一行 / 那一次查询，不能被当成"数据库挂了"。
        """
        if isinstance(exc, (OSError, EOFError)):  # TimeoutError / ConnectionError 都是 OSError
            return True
        if isinstance(exc, (ValueError, TypeError, KeyError, AttributeError, IndexError, ArithmeticError)):
            return False
        message = str(exc)
        if not message.startswith("PostgreSQL query error"):
            return True  # 启动 / 认证 / 协议阶段的错误：连接本身不可用
        # 08xxx 连接异常、57P0x 服务端关停/崩溃、53xxx 资源不足：属于实例级故障而非这一行的问题。
        # 57014（语句超时被取消）不在此列：那是这一条查询太慢，不是实例不可用。
        return any(f"| {code}" in message for code in ("08", "57P01", "57P02", "57P03", "53"))

    @staticmethod
    def _is_statement_timeout(exc: BaseException) -> bool:
        return "| 57014 |" in str(exc)

    def _enter_backoff(self, exc: BaseException) -> None:
        """写路径的连接类故障：实例不可用，读写一起退避（持有锁）。"""
        now = time.monotonic()
        self._write_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
        self._read_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
        if self._degraded_since is None:
            self._degraded_since = now
        logger.warning(
            "操作日志写入 PostgreSQL 失败，已降级进内存缓冲（%s 秒内不再重试）：%s",
            int(_PG_RETRY_BACKOFF_SECONDS),
            _short(exc),
        )

    def _enter_read_backoff(self, exc: BaseException) -> None:
        """读路径的连接类故障：只让随后的读取直接按降级返回，写入照常尝试（持有锁）。"""
        self._read_retry_after = time.monotonic() + _PG_RETRY_BACKOFF_SECONDS
        if self._degraded_since is None:
            self._degraded_since = time.monotonic()
        logger.warning(
            "操作日志查询 PostgreSQL 失败，%s 秒内的读取按降级返回（不影响写入）：%s",
            int(_PG_RETRY_BACKOFF_SECONDS),
            _short(exc),
        )

    def _note_healthy(self) -> None:
        """一次成功的 PG 操作之后调用：清除退避，并在故障结束时留一条恢复日志（持有锁）。"""
        since = self._degraded_since
        if since is None and not (self._write_retry_after or self._read_retry_after):
            return
        dropped = self._dropped_while_buffered
        self._write_retry_after = self._read_retry_after = 0.0
        self._degraded_since = None
        self._dropped_while_buffered = 0
        if since is not None:
            logger.info(
                "操作日志后端已恢复（故障持续约 %s 秒，缓冲溢出丢弃 %s 行）",
                int(time.monotonic() - since),
                dropped,
            )

    def _run(self, op: Callable[[Any], Any]) -> Any:
        """在常驻连接上执行 op。

        连接阶段失败直接抛出（调用方按故障处理）；执行阶段遇到连接类故障换一条新连接重试一次
        （只有幂等操作会走到这里：INSERT … ON CONFLICT、DELETE、SELECT）。
        超时不重试：超时本身已经等满一个周期，再试只会把这次调用的耗时翻倍。
        """
        for attempt in (1, 2):
            conn = self._connection()
            try:
                return op(conn)
            except Exception as exc:
                self._close_connection()
                if attempt == 2 or isinstance(exc, TimeoutError) or not self._is_infra_error(exc):
                    raise
        return None

    def _note_rejected(self, row: dict[str, Any], exc: BaseException) -> set[str]:
        """一行被 PostgreSQL 按数据级错误拒绝：只丢弃这一行并告警；连续多行则升级为系统性故障。"""
        self._row_failures += 1
        logger.warning("操作日志行被 PostgreSQL 拒绝，已丢弃（id=%s）：%s", row.get("id"), _short(exc))
        if self._row_failures >= _MAX_CONSECUTIVE_ROW_FAILURES:
            raise _SystemicRowFailures(f"连续 {self._row_failures} 行被拒绝：{_short(exc)}")
        return {row["id"]}

    def _insert_rows(self, conn: Any, rows: list[dict[str, Any]]) -> set[str]:
        """多行插入，返回被 PostgreSQL 按数据级错误拒绝的行 id。

        一条多行语句失败时退回逐行插入，把问题隔离到具体那一行；连接类失败原样抛出。
        """
        try:
            conn.execute(_insert_sql(len(rows)), [param for row in rows for param in _row_params(row)])
        except Exception as exc:
            if self._is_infra_error(exc):
                raise
            if len(rows) == 1:
                return self._note_rejected(rows[0], exc)
        else:
            self._row_failures = 0
            return set()
        rejected: set[str] = set()
        for item in rows:
            try:
                conn.execute(_insert_sql(1), _row_params(item))
            except Exception as exc:
                if self._is_infra_error(exc):
                    raise
                rejected |= self._note_rejected(item, exc)
            else:
                self._row_failures = 0
        return rejected

    def _drain_buffer(self, conn: Any) -> None:
        """把故障期间积压的缓冲行分批补写进表；连接类/系统性故障直接抛出，剩余行留在缓冲等下次。"""
        while self._buffer:
            batch = self._buffer[:_DRAIN_BATCH_SIZE]
            rejected = self._insert_rows(conn, batch)
            for buffered in batch:
                if buffered["id"] in rejected:
                    logger.warning("操作日志缓冲行被拒绝，已丢弃（id=%s）", buffered.get("id"))
                self._buffer.pop(0)

    def _persist(self, conn: Any, row: dict[str, Any]) -> None:
        """一次落库调用：先把缓冲里的行补写完，再写当前行。"""
        self._drain_buffer(conn)
        if self._insert_rows(conn, [row]):
            raise _RowRejected

    def _write_pg(self, row: dict[str, Any]) -> bool:
        """落库；返回 True 表示已处理（已提交或已按单行失败丢弃），False 表示应进内存缓冲。"""
        if not self._dsn or time.monotonic() < self._write_retry_after:
            return False
        with self._lock:
            try:
                self._run(lambda conn: self._persist(conn, row))
            except _RowRejected:
                return True
            except Exception as exc:
                if self._is_infra_error(exc) or isinstance(exc, _SystemicRowFailures):
                    self._enter_backoff(exc)
                    return False
                logger.warning("操作日志单行写入失败，已丢弃该行（id=%s）：%s", row.get("id"), _short(exc))
                return True
            self._note_healthy()
            return True

    def _flush_buffer(self) -> None:
        """查询前的缓冲回补：PG 恢复后把积压行补进表，避免降级期间的日志一直查不到。

        失败只让"读"进入退避，不碰写路径的退避状态。
        """
        if not self._dsn or not self._buffer or time.monotonic() < self._read_retry_after:
            return
        with self._lock:
            try:
                self._run(self._drain_buffer)
            except Exception as exc:
                if self._is_infra_error(exc) or isinstance(exc, _SystemicRowFailures):
                    self._enter_read_backoff(exc)
                else:
                    logger.warning("操作日志缓冲回补失败（不影响写入）：%s", _short(exc))
            else:
                self._note_healthy()

    # ------------------------------------------------------------------
    # 后台维护：关键词索引、过期清理
    # ------------------------------------------------------------------
    def _schedule_maintenance(self) -> None:
        """后台维护至多每 _PURGE_INTERVAL 调度一次，丢给线程池，不占用任何一个请求。"""
        if not self._dsn or time.monotonic() < self._next_maintenance_at:
            return
        self._next_maintenance_at = time.monotonic() + _PURGE_INTERVAL
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.run_in_executor(None, self._run_maintenance)

    def _run_maintenance(self) -> None:
        try:
            if not self._search_index_ready:
                self._search_index_ready = self.ensure_search_index()
            self.purge_expired()
        except Exception as exc:  # noqa: BLE001 - 维护失败只告警，写入路径不受影响
            logger.warning("操作日志后台维护失败（不影响写入）：%s", _short(exc))

    def _maintenance_connection(self) -> PostgresWireConnection:
        """后台维护专用的短连接：不占用请求写入用的常驻连接与锁——维护再慢也不拖慢任何请求。"""
        if not self._dsn:
            raise RuntimeError("操作日志未绑定 PostgreSQL")
        return PostgresWireConnection(self._dsn, timeout=_PG_MAINTENANCE_TIMEOUT)

    def ensure_search_index(self) -> bool:
        """关键词搜索的 trigram GIN 索引（尽力而为）。

        没有它，keyword 对 5 列的 ILIKE '%x%' 只能全表扫描，表到百万行级就会超时。
        pg_trgm 是受信扩展，库属主即可创建；没有权限或被中断时只告警，不影响任何读写。
        并发建索引不阻塞写入，但中断后会留下 invalid 索引——先清掉再重建。
        """
        with self._maintenance_lock:
            try:
                with self._maintenance_connection() as conn:
                    state = conn.execute(
                        "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE c.relname = ? AND n.nspname = current_schema()",
                        (_SEARCH_INDEX_NAME,),
                    )
                    valid = str(state[0].get("indisvalid")).lower() in ("t", "true", "1") if state else None
                    if valid is True:
                        return True
                    if valid is False:
                        conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_SEARCH_INDEX_NAME}")
                    conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
                    conn.execute(
                        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_SEARCH_INDEX_NAME} "
                        "ON core_operation_logs USING GIN (actor gin_trgm_ops, actor_name gin_trgm_ops, "
                        "action gin_trgm_ops, path gin_trgm_ops, ip gin_trgm_ops)"
                    )
                logger.info("操作日志关键词索引已就绪（pg_trgm GIN）")
                return True
            except Exception as exc:  # noqa: BLE001 - 维护失败只告警，读写不受影响
                logger.warning("操作日志关键词索引未创建（大表上的关键词搜索可能超时）：%s", _short(exc))
                return False

    def purge_expired(self) -> int:
        """按留存天数清理过期日志，返回删除的行数；分批执行、单批失败只告警，不影响写入。"""
        days = self._current_retention_days()
        if not self._dsn or days <= 0:
            return 0
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        deleted = 0
        with self._maintenance_lock:
            if time.monotonic() < self._write_retry_after:
                return 0  # 实例不可用期间不清理，免得白等一次连接超时
            try:
                with self._maintenance_connection() as conn:
                    conn.execute(f"SET statement_timeout = {_PG_MAINTENANCE_STATEMENT_TIMEOUT_MS}")
                    for _ in range(_PURGE_MAX_BATCHES):
                        rows = conn.execute(
                            "WITH gone AS (DELETE FROM core_operation_logs WHERE ctid IN "
                            "(SELECT ctid FROM core_operation_logs WHERE created_at < ? LIMIT ?) RETURNING 1) "
                            "SELECT COUNT(*) AS cnt FROM gone",
                            (cutoff, _PURGE_BATCH_SIZE),
                        )
                        batch = int(rows[0]["cnt"]) if rows else 0
                        deleted += batch
                        if batch < _PURGE_BATCH_SIZE:
                            break
                    if deleted:
                        # 删除后刷新统计信息：估算行数与查询计划都依赖它。
                        conn.execute("ANALYZE core_operation_logs")
            except Exception as exc:  # noqa: BLE001
                if self._is_infra_error(exc):
                    with self._lock:
                        self._enter_backoff(exc)
                logger.warning("操作日志过期清理失败（不影响写入）：%s", _short(exc))
        return deleted

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def query(
        self,
        *,
        tenant_id: str | None = None,
        actor: str | None = None,
        module: str | None = None,
        status: str | None = None,
        action: str | None = None,
        keyword: str | None = None,
        start: str | None = None,
        end: str | None = None,
        sort_by: str = _OPLOG_DEFAULT_SORT,
        sort_dir: str = _OPLOG_DEFAULT_SORT_DIR,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        """分页查询操作日志；返回 {items, total, page, pageSize, degraded[, degradedReason]}（时间倒序）。

        ``total`` 是精确数，唯一例外：PG 模式下无筛选的默认视图在大表上返回规划器估算值
        （精确 COUNT 是全表扫描，会撞语句超时），它只驱动分页展示。深翻页从跳过行数更少的
        一端扫描（``page_scan_plan``），估算偏高时最后一页钳到最老端、返回真实的最早记录。

        ``degraded=True`` 表示结果不是来自 PostgreSQL，绝不把"查不到"静默伪装成"没有日志"：
        - ``postgresql_unavailable``：连接类故障或退避窗口内，结果来自内存缓冲（通常为空）；
        - ``query_timeout`` / ``query_failed``：这一次查询被 PostgreSQL 取消或拒绝，结果为空。
          它只影响这一次读取，不会让写入退回内存。

        同步 IO：事件循环上请用 ``asyncio.to_thread(svc.query, ...)``。
        """
        page = max(1, min(_to_int(page, 1), MAX_PAGE))
        page_size = max(1, min(_to_int(page_size, 20), EXPORT_ROW_LIMIT))
        sort_key = sort_by if sort_by in _OPLOG_SORT_COLUMNS else _OPLOG_DEFAULT_SORT
        if sort_key != sort_by:
            direction = _OPLOG_DEFAULT_SORT_DIR
        else:
            raw_dir = str(sort_dir or "").strip().lower()
            direction = raw_dir if raw_dir in ("asc", "desc") else _OPLOG_DEFAULT_SORT_DIR
        filters = {
            "tenant_id": _filter_text(tenant_id, 64),
            "actor": _filter_text(actor, _MAX_ACTOR),
            "module": _filter_text(module, _MAX_MODULE),
            "status": _filter_text(status, 20),
            "action": _filter_text(action, _MAX_ACTION),
            "keyword": _filter_text(keyword, 200),
            "start": _normalize_ts(_filter_text(start, 64)),
            "end": _normalize_ts(_filter_text(end, 64)),
        }
        if not self._dsn:
            payload = self._query_memory(
                **filters,
                sort_key=sort_key,
                sort_dir=direction,
                page=page,
                page_size=page_size,
            )
            payload["degraded"] = False
            return payload
        # 查询前先尝试把故障期间积压的缓冲行补进 PG（读路径也是恢复时机）。
        self._flush_buffer()
        result, reason = self._query_pg(
            **filters,
            sort_key=sort_key,
            sort_dir=direction,
            page=page,
            page_size=page_size,
        )
        if result is not None:
            result["degraded"] = False
            return result
        payload = (
            self._query_memory(
                **filters,
                sort_key=sort_key,
                sort_dir=direction,
                page=page,
                page_size=page_size,
            )
            if reason == "postgresql_unavailable"
            else {"items": [], "total": 0, "page": page, "pageSize": page_size}
        )
        payload["degraded"] = True
        payload["degradedReason"] = reason or "postgresql_unavailable"
        return payload

    @staticmethod
    def _where(
        *,
        tenant_id: str | None,
        actor: str | None,
        module: str | None,
        status: str | None,
        action: str | None,
        keyword: str | None,
        start: str | None,
        end: str | None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if tenant_id:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if actor:
            clauses.append("actor = ?")
            params.append(actor)
        if module:
            clauses.append("module = ?")
            params.append(module)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if action:
            clauses.append("action ILIKE ? ESCAPE '\\'")
            params.append(f"%{_like_escape(action)}%")
        if keyword:
            kw = f"%{_like_escape(keyword.strip())}%"
            clauses.append(
                "(actor ILIKE ? ESCAPE '\\' OR actor_name ILIKE ? ESCAPE '\\' OR action ILIKE ? ESCAPE '\\' "
                "OR path ILIKE ? ESCAPE '\\' OR ip ILIKE ? ESCAPE '\\')"
            )
            params.extend([kw, kw, kw, kw, kw])
        if start:
            clauses.append("created_at >= ?")
            params.append(start)
        if end:
            clauses.append("created_at <= ?")
            params.append(end)
        return (f" WHERE {' AND '.join(clauses)}" if clauses else ""), params

    def _query_pg(
        self,
        *,
        tenant_id: str | None,
        actor: str | None,
        module: str | None,
        status: str | None,
        action: str | None,
        keyword: str | None,
        start: str | None,
        end: str | None,
        sort_key: str,
        sort_dir: str,
        page: int,
        page_size: int,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """PG 查询；失败时返回 (None, 原因)。只有连接类故障让"读"进入退避，其它错误只影响这一次。"""
        if time.monotonic() < self._read_retry_after:
            # 退避窗口内不再发起连接：直接按"降级"处理，避免每次翻页都卡连接超时。
            return None, "postgresql_unavailable"
        where, params = self._where(
            tenant_id=tenant_id,
            actor=actor,
            module=module,
            status=status,
            action=action,
            keyword=keyword,
            start=start,
            end=end,
        )
        # 只有"无筛选（至多带租户）"的默认视图才允许用估算总数：有筛选的总数必须精确。
        unfiltered = not (actor or module or status or action or keyword or start or end)
        out: dict[str, Any] = {"rows": [], "total": 0}
        direction_sql = "ASC" if sort_dir == "asc" else "DESC"
        # 页内排序（forward）与它的严格反序（backward，供最老端扫描用）：两个方向互为逆序，
        # 从最老端取回 [offset, offset+limit) 再反转，才与最新端同一页的窗口逐行一致。
        if sort_key == "ts":
            forward_order = f"created_at {direction_sql}, id DESC"
            backward_order = f"created_at {opposite_dir(direction_sql)}, id ASC"
        else:
            forward_order = (
                f"{_OPLOG_SORT_COLUMNS[sort_key]} {direction_sql}, created_at DESC, id DESC"
            )
            backward_order = (
                f"{_OPLOG_SORT_COLUMNS[sort_key]} {opposite_dir(direction_sql)}, "
                "created_at ASC, id ASC"
            )

        def _read(conn: Any) -> None:
            # 总数先取：既进响应，也决定这一页从哪一端扫描（page_scan_plan）。
            # 无筛选时大表用规划器估算值（读 pg_class 目录，O(1) 不扫表；估算还没统计过
            # 或低于门槛则精确 COUNT），有筛选时结果集有限直接精确 COUNT。估算覆盖整表
            # （含其它租户），单租户部署（现网口径）与精确值一致；它只驱动分页 UI。
            estimate = self._pg_estimate_total(conn) if unfiltered else -1
            out["total"] = (
                estimate
                if estimate >= _EXACT_COUNT_MAX_ROWS
                else self._pg_exact_count(conn, where, params)
            )
            # 页数据沿排序索引做有界 LIMIT 扫描。绝不在页查询里并入 COUNT(*) OVER()：
            # 窗口总数要求 PostgreSQL 先物化全部命中行，表到几十万行就会撞 2 秒语句超时
            # 被 PG 取消、整页读取降级（测试环境 2026-12-21 实测，每天多次）。深翻页按
            # page_scan_plan 从跳过行数更少的一端扫描——OFFSET 深翻页要逐行跳过 ≈ 全表
            # 行数，最后一页在大表上必然超时降级（WHTEST-2581）。
            # 整行交给 PostgreSQL 序列化成 JSON 再取回：pg_driver 会把"纯数字文本"转 int、
            # 把 \x 开头的文本当 bytea 解码，逐列读取会悄悄改写 007 / \x4142 这类值。
            from_oldest, limit, offset = page_scan_plan(int(out["total"]), page, page_size)
            out["rows"] = conn.execute(
                f"""
                    SELECT row_to_json(x) AS payload FROM (
                        SELECT {_SELECT_COLUMNS}
                        FROM core_operation_logs{where}
                        ORDER BY {backward_order if from_oldest else forward_order}
                        LIMIT ? OFFSET ?
                    ) x
                """,
                tuple([*params, limit, offset]),
            )
            if from_oldest:
                # 最老端扫描取回的是正序窗口，反转成与最新端一致的页内倒序。
                out["rows"] = list(reversed(out["rows"]))

        with self._lock:
            try:
                self._run(_read)
            except Exception as exc:
                if self._is_infra_error(exc):
                    self._enter_read_backoff(exc)
                    return None, "postgresql_unavailable"
                logger.warning("操作日志查询失败（不影响写入）：%s", _short(exc))
                return None, ("query_timeout" if self._is_statement_timeout(exc) else "query_failed")
            self._note_healthy()
        rows = out.get("rows") or []
        return {"items": [self._payload_to_item(json.loads(row["payload"])) for row in rows], "total": int(out.get("total") or 0), "page": page, "pageSize": page_size}, None

    @staticmethod
    def _pg_estimate_total(conn: Any) -> int:
        """规划器对 core_operation_logs 的行数估算（来自最近一次 ANALYZE）：-1 表示还没统计过。"""
        rows = conn.execute(
            "SELECT reltuples::bigint AS estimate FROM pg_class "
            "WHERE relname = 'core_operation_logs' AND relkind = 'r'"
        )
        return int(rows[0]["estimate"]) if rows else -1

    @staticmethod
    def _pg_exact_count(conn: Any, where: str, params: list[Any]) -> int:
        rows = conn.execute(f"SELECT COUNT(*) AS cnt FROM core_operation_logs{where}", tuple(params))
        return int(rows[0]["cnt"]) if rows else 0

    def _query_memory(
        self,
        *,
        tenant_id: str | None,
        actor: str | None,
        module: str | None,
        status: str | None,
        action: str | None,
        keyword: str | None,
        start: str | None,
        end: str | None,
        sort_key: str,
        sort_dir: str,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        with self._lock:
            items = list(self._buffer)
        if tenant_id:
            items = [row for row in items if row["tenantId"] == tenant_id]
        if actor:
            items = [row for row in items if row["actor"] == actor]
        if module:
            items = [row for row in items if row["module"] == module]
        if status:
            items = [row for row in items if row["status"] == status]
        if action:
            needle = action.lower()
            items = [row for row in items if needle in row["action"].lower()]
        if keyword:
            kw = keyword.strip().lower()
            items = [
                row
                for row in items
                if any(kw in str(row.get(field, "")).lower() for field in ("actor", "actorName", "action", "path", "ip"))
            ]
        if start:
            items = [row for row in items if row["ts"] >= start]
        if end:
            items = [row for row in items if row["ts"] <= end]

        total = len(items)
        ordered = list(reversed(items))  # 追加序即时间序，倒序输出
        if not (sort_key == "ts" and sort_dir == "desc"):
            memory_keys: dict[str, Callable[[dict[str, Any]], str]] = {
                "ts": lambda row: str(row.get("ts") or ""),
                "actor": lambda row: str(
                    row.get("actorName") or row.get("actor") or ""
                ).casefold(),
                "module": lambda row: str(row.get("module") or "").casefold(),
                "action": lambda row: str(row.get("action") or "").casefold(),
                "status": lambda row: str(row.get("status") or "").casefold(),
                "ip": lambda row: str(row.get("ip") or "").casefold(),
            }
            ordered.sort(key=memory_keys[sort_key], reverse=sort_dir == "desc")
        offset = (page - 1) * page_size
        return {
            "items": ordered[offset : offset + page_size],
            "total": total,
            "page": page,
            "pageSize": page_size,
        }

    def summary_since(
        self,
        *,
        tenant_id: str,
        start: str,
        end: str | None = None,
    ) -> dict[str, Any]:
        """仪表盘轻量聚合：统计指定时间窗内某租户的操作日志总数与失败数（不拉明细行）。"""
        since = _normalize_ts(_filter_text(start, 64))
        until = _normalize_ts(_filter_text(end, 64)) if end else None

        def _from_memory() -> dict[str, Any]:
            with self._lock:
                rows = list(self._buffer)
            mine = [
                row
                for row in rows
                if row.get("tenantId") == tenant_id
                and (not since or str(row.get("ts") or "") >= since)
                and (not until or str(row.get("ts") or "") <= until)
            ]
            failed = sum(1 for row in mine if row.get("status") == "failure")
            return {"total": len(mine), "failed": failed}

        if not self._dsn:
            return {**_from_memory(), "degraded": False}

        self._flush_buffer()
        if time.monotonic() < self._read_retry_after:
            return {**_from_memory(), "degraded": True}

        where, params = self._where(
            tenant_id=tenant_id,
            actor=None,
            module=None,
            status=None,
            action=None,
            keyword=None,
            start=since,
            end=until,
        )
        out: dict[str, Any] = {"rows": []}

        def _read(conn: Any) -> None:
            out["rows"] = conn.execute(
                f"SELECT COUNT(*) AS total, "
                f"COUNT(*) FILTER (WHERE status = 'failure') AS failed "
                f"FROM core_operation_logs{where}",
                tuple(params),
            )

        degraded = False
        with self._lock:
            try:
                self._run(_read)
            except Exception as exc:  # noqa: BLE001 - 仪表盘聚合降级不拖垮总览接口
                if self._is_infra_error(exc):
                    self._enter_read_backoff(exc)
                else:
                    logger.warning("操作日志聚合查询失败（已降级）：%s", _short(exc))
                degraded = True
            else:
                self._note_healthy()

        # self._lock 为非重入锁，须在锁外读取内存缓冲兜底，防止 PG 故障分支重入自死锁。
        if degraded:
            return {**_from_memory(), "degraded": True}

        row = (out.get("rows") or [{}])[0]
        return {
            "total": int(row.get("total") or 0),
            "failed": int(row.get("failed") or 0),
            "degraded": False,
        }

    @staticmethod
    def _payload_to_item(row: dict[str, Any]) -> dict[str, Any]:
        def text(name: str) -> str:
            return "" if row.get(name) is None else str(row.get(name))

        return {
            "id": text("id"),
            "tenantId": text("tenant_id"),
            "actor": text("actor"),
            "actorName": text("actor_name"),
            "module": text("module"),
            "action": text("action"),
            "path": text("path"),
            "status": text("status"),
            "statusCode": _status_code(row.get("status_code")),
            "ip": text("ip"),
            "userAgent": text("user_agent"),
            "traceId": text("trace_id"),
            "detail": text("detail_json"),
            "ts": text("created_at"),
        }

    # ------------------------------------------------------------------
    # 导出
    # ------------------------------------------------------------------
    def export_csv(
        self,
        *,
        tenant_id: str = "t-1",
        actor: str = "anonymous",
        actor_name: str = "",
        language: str = "zh",
        filters: dict[str, Any] | None = None,
        record_self: bool = True,
        tz_offset_minutes: int | None = None,
    ) -> str:
        """按页面当前筛选导出操作日志；导出动作自身也会留痕（对齐审计导出口径）。

        - ``filters`` 与列表页同形（module / status / keyword / start / end / actor），
          导出结果就是用户眼前看到的那份数据，而不是"整租户最新一万条"。
        - PG 已配置但不可用时直接抛 ``oplog_backend_unavailable``：宁可明确失败，
          也不返回一个"只有表头"的 CSV 让审计误判系统没有操作记录。
          查询被取消 / 拒绝时抛 ``oplog_query_failed``，同样不导出半份文件。
        - 超过 ``EXPORT_ROW_LIMIT`` 时只导出最新的一批，并在文件末尾写明总数，
          不静默截断。
        - ``tz_offset_minutes``（相对 UTC 的分钟偏移）给了就把时间列换算成查看者的本地时间；
          不给保持入库的 UTC ISO 原文（API 调用方）。
        """
        self_id = ""
        if record_self:
            # 调用方（如中间件）已经为这次导出留痕时传 record_self=False，避免双记。
            self_id = self.record(
                tenant_id=tenant_id,
                actor=actor,
                actor_name=actor_name,
                module="security",
                action="oplog.exported",
                path="/api/v1/security/oplogs/export",
                status="success",
                status_code=200,
            )["id"]
        payload = self.query(
            tenant_id=tenant_id,
            page=1,
            page_size=EXPORT_ROW_LIMIT,
            **{k: v for k, v in (filters or {}).items() if v},
        )
        if payload.get("degraded"):
            unavailable = payload.get("degradedReason", "postgresql_unavailable") == "postgresql_unavailable"
            raise ServiceError(
                "oplog_backend_unavailable" if unavailable else "oplog_query_failed",
                "操作日志数据库暂不可用，导出已中止（避免生成不完整的安全审计文件）"
                if unavailable
                else "操作日志查询超时或被拒绝，导出已中止；请缩小时间范围或关键词后重试",
                http_status=503,
            )
        rows = [row for row in payload["items"] if row["id"] != self_id]
        # 自身留痕的那一行只有真的出现在结果里才不计入"可见总数"（它可能不命中筛选条件）。
        if self_id and any(row["id"] == self_id for row in payload["items"]):
            payload_total = payload["total"] - 1
        else:
            payload_total = payload["total"]
        tz: timezone | None = None
        if tz_offset_minutes is not None:
            tz = timezone(timedelta(minutes=max(-14 * 60, min(14 * 60, int(tz_offset_minutes)))))
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(_CSV_HEADERS.get(language, _CSV_HEADERS["zh"]))
        for row in rows:
            writer.writerow(
                [
                    _csv_cell(row["id"]),
                    _csv_cell(_format_csv_time(row["ts"], tz)),
                    _csv_cell(row["actor"]),
                    _csv_cell(row["actorName"]),
                    _csv_cell(row["module"]),
                    _csv_cell(row["action"]),
                    _csv_cell(row["path"]),
                    _csv_cell(row["status"]),
                    _csv_cell("-" if row["statusCode"] is None else row["statusCode"]),
                    _csv_cell(row["ip"]),
                    _csv_cell(row["userAgent"]),
                    _csv_cell(row["traceId"]),
                    _csv_cell(row["detail"]),
                ]
            )
        if payload_total > len(rows):
            note = _CSV_TRUNCATION_NOTE.get(language, _CSV_TRUNCATION_NOTE["zh"]).format(
                total=payload_total, exported=len(rows)
            )
            writer.writerow([note] + ["-"] * (len(_CSV_HEADERS["zh"]) - 1))
        return _CSV_BOM + buf.getvalue()


def _to_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _filter_text(value: Any, limit: int) -> str | None:
    """筛选条件进入 SQL 之前先清洗（NUL、控制字符、不可见字符）并限长；空值表示不限。"""
    text = _text_field(value, limit)
    return text or None
