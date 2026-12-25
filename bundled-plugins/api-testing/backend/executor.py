"""Request rendering, JSONPath-lite, assertion evaluation and the execution engine.

Pure of storage on purpose: the engine receives plain dicts and reports progress through the
store object handed to ``RunEngine`` (type-only import, so ``store`` may import this module for
its normalizers).
"""

from __future__ import annotations

import base64
import json
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, quote, quote_plus, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import dbquery
import scripts
from outbound import (
    OutboundAllowlist,
    OutboundError,
    PreparedRequest,
    is_sensitive_header,
    mask_headers,
    send,
)
from redact import (
    MASK,
    BodyRedactor,
    is_sensitive_name,
    redact_json,
    redact_multipart,
    redact_query,
    redact_query_collecting,
    redact_text,
    redact_text_collecting,
    redact_url,
)

if TYPE_CHECKING:
    from store import ApiTestingStore

PRIORITIES = ("P0", "P1", "P2")
BODY_TYPES = ("none", "json", "form", "raw", "multipart")
OPERATORS: dict[str, frozenset[str]] = {
    "status": frozenset({"eq", "ne", "in", "lt", "lte", "gt", "gte"}),
    "json": frozenset(
        {"eq", "ne", "contains", "notContains", "exists", "notExists", "gt", "lt", "ge", "le", "regex", "type"}
    ),
    "header": frozenset({"eq", "contains", "exists", "notExists", "regex"}),
    "text": frozenset({"eq", "contains", "notContains", "regex"}),
    "time": frozenset({"lt", "lte", "gt", "ge"}),
    # 变量断言：对钩子 / 提取写入的变量求值（数据库前置的结果断言走这里）。
    "variable": frozenset(
        {"eq", "ne", "in", "contains", "notContains", "exists", "notExists", "gt", "lt", "ge", "le", "regex"}
    ),
}
_OPERATOR_ALIASES = {
    "==": "eq",
    "equals": "eq",
    "!=": "ne",
    "notequals": "ne",
    "notequal": "ne",
    "gte": "ge",
    "ge": "gte",
    "lte": "le",
    "le": "lte",
    "not_contains": "notContains",
    "notexists": "notExists",
    "not_exists": "notExists",
    "includes": "contains",
    "matches": "regex",
    "regexp": "regex",
}
_TYPE_NAMES = {
    "str": "string",
    "int": "integer",
    "long": "integer",
    "float": "number",
    "double": "number",
    "bool": "boolean",
    "list": "array",
    "dict": "object",
    "map": "object",
}
_DEFAULT_CONTENT_TYPES = {
    "json": "application/json",
    "form": "application/x-www-form-urlencoded",
    "raw": "text/plain",
}

# Run results are polled and exported in bulk: their previews stay small (one RPC frame is 1 MiB).
REQUEST_BODY_PREVIEW_CHARS = 4096
RESPONSE_PREVIEW_CHARS = 8192
RESPONSE_HEADER_LIMIT = 30
# The debug console shows a single exchange, so it may return a much longer body.
DEBUG_BODY_CHARS = 65536
DISPLAY_VALUE_CHARS = 500
MAX_PAIRS = 200
MAX_PAIR_VALUE_CHARS = 4096
# form-data 字段上限 / 文件名上限；单个上传文件上限低于发送器 5 MB 总请求体限制（留出字段与
# multipart 信封余量，一次请求可带多个文件时合计仍由发送器把关）。
MAX_MULTIPART_PARTS = 100
MAX_FILENAME_CHARS = 200
MAX_UPLOAD_FILE_BYTES = 4 * 1024 * 1024
# One RPC frame is 1 MiB: a stored request is returned in full by tests/get, so it must stay small.
MAX_REQUEST_CHARS = 128 * 1024
# The debug console neither stores nor returns its request in full, so the frame limit does not
# apply. This is only a sanity bound: it sits above what the sender accepts (5 MB, in bytes) on
# purpose, so that an oversized body is always the sender that reports it (request_error).
MAX_DEBUG_REQUEST_CHARS = 16 * 1024 * 1024
MAX_ASSERTIONS = 50
MAX_EXTRACTS = 20
# 前置 / 后置钩子（请求前设置变量 / 等待 / 脚本 / SQL 查询，响应后同样四类）。
# 单条等待与单条脚本各有上限，一次交换的全部钩子（等待与脚本）还共享一个总墙钟预算：
# 执行线程只有一个，钩子叠等待 / 脚本不能把一次执行拖成分钟级（预算耗尽后剩余等待按 0
# 处理、剩余脚本跳过并记一条 hookLogs，不报错）。
# SQL 钩子不参与「预算耗尽静默跳过」：被跳过的前置条件会把一次失败伪装成通过，它要么
# 跑完、要么把条目置为失败，只受自身超时与取消标记约束。
# debug/send 是一次同步 RPC（宿主 60 秒超时）：那里的钩子预算按相位再收一档，
# 前后各 20 秒、合计最多 40 秒，绝不会越过 RPC 超时把 worker 占死。
HOOK_TYPES = ("setVar", "wait", "script", "sql")
MAX_HOOKS = 20
# 后置操作统一列表里的规则类型（Apifox 形态：断言 / 变量提取是后置操作的两个可选项）。
POST_RULE_TYPES = ("assert", "extract")
MAX_POST_OPS = MAX_HOOKS + MAX_ASSERTIONS + MAX_EXTRACTS
MAX_HOOK_WAIT_MS = 60_000
HOOK_BUDGET_MS = 120_000
DEBUG_HOOK_BUDGET_MS = 20_000
# 数据库钩子的列变量条数上限（一列一个变量，取首行值）与绑定参数上限。
MAX_HOOK_COLUMN_VARS = 10
MAX_HOOK_SQL_PARAMS = 20
# 剩余预算不足这个数时脚本钩子直接跳过：子进程启动（Python + quickjs 约 0.2s，负载高时更多）
# 都不够，跑起来也只会被掐成超时失败。
HOOK_SCRIPT_MIN_BUDGET_MS = 1000
HOOK_SCRIPT_SKIPPED_NOTE = "钩子时间预算已耗尽，已跳过剩余脚本"
# 钩子脚本的 console 输出随结果行保存：总数有上限，每条消息在 scripts.py 里另有截断。
MAX_HOOK_LOG_ROWS = 60
# 等待按小段睡眠、逐段看取消标记：批量执行取消时最多再等 200ms 就能落取消行。
HOOK_WAIT_SLICE_SECONDS = 0.2
# Secrets shorter than this are only masked where they are substituted as variables: sweeping a
# 2-character secret out of every response would destroy the preview.
MIN_SWEEP_SECRET_LEN = 4
_ENCODED_MASK = quote(MASK, safe="")
# How the mask itself can come back out of urlencode(): %2A%2A%2A%2A%2A%2A (any hex case).
_ENCODED_MASKS = (_ENCODED_MASK, _ENCODED_MASK.lower(), _ENCODED_MASK.upper())

_VAR_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_METHOD_RE = re.compile(r"^[A-Za-z]{3,10}$")
_HTTP_SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)
_ANY_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_PATH_SAFE = "/:@!$&'()*+,;=~%"

SendFn = Callable[..., dict[str, Any]]


class InvalidInput(Exception):
    """A request body that cannot be turned into a valid test item / API definition."""

    def __init__(self, message: str, code: str = "invalid_input") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ---------- normalizers (shared by the store and the write actions) ----------


def is_valid_variable_name(name: str) -> bool:
    text = str(name or "").strip()
    if not text or len(text) > 64 or text.startswith("."):
        return False
    head, *rest = text
    return (head.isalpha() or head == "_") and all(ch.isalnum() or ch in "_.-" for ch in rest)


def _flag(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(value)


def _text(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _body_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return json.dumps(value, ensure_ascii=False, indent=2)


_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def clean_filename(raw: Any) -> str:
    """Basename-only display filename: no directories, control characters or traversal names."""
    text = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    text = _CONTROL_RE.sub("", text).strip()
    if text in (".", ".."):
        text = ""
    return text[:MAX_FILENAME_CHARS]


def clean_content_type(raw: Any) -> str:
    text = _CONTROL_RE.sub("", str(raw or "")).strip()[:200]
    return text or "application/octet-stream"


def _multipart_loaded_parts(raw: Any) -> list[dict[str, Any]]:
    """Tolerant reader of a stored multipart body (JSON array of part objects, or a legacy object)."""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            loaded = json.loads(text)
        except ValueError:
            return []
    elif isinstance(raw, (list, dict)):
        loaded = raw
    else:
        return []
    if isinstance(loaded, dict):
        loaded = [{"key": key, "type": "text", "value": value} for key, value in loaded.items()]
    if not isinstance(loaded, list):
        return []
    return [item for item in loaded if isinstance(item, dict)]


def normalize_multipart_body(raw: Any) -> str:
    """Canonical form-data body: a JSON array of ``{key, type, value|fileId/filename, enabled}``."""
    if raw is None:
        return "[]"
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return "[]"
        try:
            loaded = json.loads(text)
        except ValueError as exc:
            raise InvalidInput("form-data 请求体不是合法的 JSON 数组。") from exc
    else:
        loaded = raw
    if isinstance(loaded, dict):
        loaded = [{"key": key, "type": "text", "value": value} for key, value in loaded.items()]
    if not isinstance(loaded, list):
        raise InvalidInput("form-data 请求体必须是字段数组。")
    if len(loaded) > MAX_MULTIPART_PARTS:
        raise InvalidInput(f"form-data 最多 {MAX_MULTIPART_PARTS} 个字段。")
    out: list[dict[str, Any]] = []
    for index, item in enumerate(loaded):
        if not isinstance(item, dict):
            raise InvalidInput(f"form-data 第 {index + 1} 个字段必须是对象。")
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        if len(key) > 200:
            raise InvalidInput(f"form-data 第 {index + 1} 个字段名过长（上限 200 字符）。")
        kind = str(item.get("type") or "text").strip().lower()
        if kind not in ("text", "file"):
            raise InvalidInput(f"form-data 第 {index + 1} 个字段类型只能是 text 或 file。")
        enabled = _flag(item.get("enabled"))
        if kind == "text":
            value = item.get("value")
            text_value = "" if value is None else _text(value)
            out.append(
                {
                    "key": key,
                    "type": "text",
                    "value": text_value[:MAX_PAIR_VALUE_CHARS],
                    "enabled": enabled,
                }
            )
        else:
            file_id = str(item.get("fileId") or "").strip()
            if len(file_id) > 128:
                raise InvalidInput(f"form-data 第 {index + 1} 个文件引用不合法。")
            out.append(
                {
                    "key": key,
                    "type": "file",
                    "fileId": file_id,
                    "filename": clean_filename(item.get("filename")),
                    "enabled": enabled,
                }
            )
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class LoadedFile:
    """Bytes and metadata of one uploaded form-data file, loaded at send time."""

    filename: str
    content_type: str
    content: bytes


FileLoader = Callable[[str], LoadedFile | None]


def normalize_pairs(raw: Any, label: str) -> list[dict[str, Any]]:
    """Normalize query / header lists into ``[{key, value, enabled}]``."""
    if raw is None:
        return []
    rows: list[tuple[Any, Any, Any]] = []
    if isinstance(raw, str):
        rows = [(k, v, True) for k, v in parse_qsl(raw.strip().lstrip("?"), keep_blank_values=True)]
    elif isinstance(raw, dict):
        rows = [(k, v, True) for k, v in raw.items()]
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                rows.append((item.get("key", item.get("name")), item.get("value"), _flag(item.get("enabled"))))
            elif isinstance(item, str) and "=" in item:
                key, value = item.split("=", 1)
                rows.append((key, value, True))
    else:
        raise InvalidInput(f"{label}格式不正确。")
    out: list[dict[str, Any]] = []
    for key, value, enabled in rows:
        clean = str(key or "").strip()
        if not clean:
            continue
        out.append(
            {"key": clean[:200], "value": str(value)[:MAX_PAIR_VALUE_CHARS], "enabled": enabled}
        )
    if len(out) > MAX_PAIRS:
        raise InvalidInput(f"{label}最多 {MAX_PAIRS} 项。")
    return out


def normalize_auth(raw: Any) -> dict[str, Any]:
    """Normalize the request's optional auth helper (``none`` / ``bearer`` / ``basic`` / ``apikey``)."""
    if raw is None:
        return {"type": "none"}
    if not isinstance(raw, dict):
        raise InvalidInput("认证 auth 必须是对象。")
    kind = str(raw.get("type") or "none").strip().lower().replace("_", "").replace("-", "")
    if kind in ("", "none", "noauth"):
        return {"type": "none"}
    if kind == "bearer":
        return {"type": "bearer", "token": str(raw.get("token") or "")[:MAX_PAIR_VALUE_CHARS]}
    if kind == "basic":
        return {
            "type": "basic",
            "username": str(raw.get("username") or "")[:200],
            "password": str(raw.get("password") or "")[:MAX_PAIR_VALUE_CHARS],
        }
    if kind == "apikey":
        location = str(raw.get("in") or "header").strip().lower()
        if location not in ("header", "query"):
            location = "header"
        return {
            "type": "apikey",
            "key": (str(raw.get("key") or "").strip() or "X-API-Key")[:200],
            "value": str(raw.get("value") or "")[:MAX_PAIR_VALUE_CHARS],
            "in": location,
        }
    raise InvalidInput(f"认证类型不合法：{kind[:40]}")


def normalize_operator(source: str, operator: Any) -> str:
    allowed = OPERATORS[source]
    op = str(operator or "").strip()
    # 算子按大小写无关解析（WHTEST-2130）：前端下拉与存量数据存的是驼峰算子（notContains /
    # notExists），比较前统一折叠；别名表也按小写键命中。返回值始终是算子表里的规范拼写。
    folded = op.lower()
    for candidate in allowed:
        if candidate.lower() == folded:
            return candidate
    alias = _OPERATOR_ALIASES.get(folded)
    if alias and alias in allowed:
        return alias
    if not op:
        raise InvalidInput(f"断言来源 {source} 的算子不能为空。")
    raise InvalidInput(f"断言来源 {source} 不支持算子 {operator!r}。")


def _size_label(chars: int) -> str:
    return f"{chars // (1024 * 1024)} MB" if chars >= 1024 * 1024 else f"{chars // 1024} KB"


def normalize_request(
    raw: Any,
    prefill: dict[str, Any] | None = None,
    *,
    max_chars: int = MAX_REQUEST_CHARS,
    lenient_hooks: bool = False,
) -> dict[str, Any]:
    """Return the canonical test item request shape (raises ``InvalidInput``).

    ``max_chars`` bounds the whole definition: a stored request is returned in full by tests/get,
    so it has to fit one RPC frame; the debug console does not store its request and may go up to
    what the sender accepts.
    """
    if raw is None and prefill:
        raw = {}
    if not isinstance(raw, dict):
        raise InvalidInput("请求定义 request 必须是对象。")
    # 前置操作只有钩子（setVar / wait / script / sql）：断言与变量提取属于后置操作，
    # 放进 pre 的一律拒绝，绝不静默降级成 setVar。
    for index, hook in enumerate(raw.get("pre") or []):
        if isinstance(hook, dict) and str(hook.get("type") or "").strip() in POST_RULE_TYPES:
            raise InvalidInput(f"前置操作第 {index + 1} 条不支持 {hook.get('type')}：断言与变量提取只能在后置操作里。")
    source: dict[str, Any] = {**(prefill or {}), **{k: v for k, v in raw.items() if v is not None}}
    method = normalize_method(source.get("method"))
    path = str(source.get("path") or "").strip()
    if not path:
        raise InvalidInput("请求路径 path 不能为空。")
    body_type = str(source.get("bodyType") or "").strip().lower()
    # An item that carries no body of its own inherits the linked API's example body.
    body = source.get("body") if "body" in source else source.get("bodyExample")
    if body_type not in BODY_TYPES:
        body_type = "none" if body in (None, "") else "json"
    # bodyType 只决定是否发送请求体：none 时仍保留 body 文本，切回 json / raw 时内容不丢
    # （WHTEST-2120）；build_request / preview_request 在 none 下照旧不发送请求体。
    body_text = normalize_multipart_body(body) if body_type == "multipart" else _body_to_text(body)
    content_type = str(source.get("contentType") or "").strip()[:200] or None
    request = {
        "method": method,
        "path": path[:4096],
        "contentType": content_type,
        "query": normalize_pairs(source.get("query"), "Query 参数"),
        "headers": normalize_pairs(source.get("headers"), "请求头"),
        "pathParams": normalize_pairs(source.get("pathParams"), "路径参数"),
        "auth": normalize_auth(source.get("auth")),
        "bodyType": body_type,
        "body": body_text,
        "pre": normalize_hooks(source.get("pre"), "前置钩子 pre", lenient=lenient_hooks),
        "post": normalize_post_ops(source.get("post"), lenient=lenient_hooks),
    }
    if len(body_text) > max_chars or (
        len(body_text) + len(json.dumps({**request, "body": ""}, ensure_ascii=False)) > max_chars
    ):
        raise InvalidInput(f"请求定义过大（上限 {_size_label(max_chars)}），请精简 Query、请求头或请求体。")
    return request


def normalize_assertions(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InvalidInput("断言 assertions 必须是数组。")
    # 上限只数启用行（WHTEST-1985）：停用行不执行，前端校验也只数启用行——两边口径
    # 一致，停用行堆多不再触发保存硬拒。
    if sum(1 for row in raw if isinstance(row, dict) and row.get("enabled") is not False) > MAX_ASSERTIONS:
        raise InvalidInput(f"断言最多 {MAX_ASSERTIONS} 条（启用行计）。")
    out: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise InvalidInput(f"第 {index + 1} 条断言必须是对象。")
        if item.get("enabled") is False:
            # 停用行不参与执行、不必合法（WHTEST-1930/1945）：宽松限幅照存，
            # AI / 旧客户端读改写回程的停用行不再炸保存。
            out.append(_lenient_disabled_row(item, "assert", with_type=False))
            continue
        src = str(item.get("source") or "").strip().lower()
        if src not in OPERATORS:
            raise InvalidInput(f"第 {index + 1} 条断言的来源不合法：{src or '（空）'}")
        operator = normalize_operator(src, item.get("operator"))
        prop = str(item.get("property") or "").strip()
        if src == "json" and not prop:
            prop = "$"
        if src == "header" and not prop:
            raise InvalidInput(f"第 {index + 1} 条断言缺少请求头名称 property。")
        if src == "variable" and (not prop or not is_valid_variable_name(prop)):
            raise InvalidInput(f"第 {index + 1} 条断言的变量名不合法：{prop[:40]}")
        value = item.get("value")
        value_text = "" if value is None else _text(value)
        if operator == "regex":
            if len(value_text) > _REGEX_MAX_PATTERN:
                raise InvalidInput(f"第 {index + 1} 条断言的正则过长（上限 {_REGEX_MAX_PATTERN} 字符）。")
            if _load_regex_module() is None:
                # Fail closed at save time too (WHTEST-894): without the dependency there
                # is no timeout-protected evaluation to promise the test item author.
                raise InvalidInput(f"第 {index + 1} 条断言的算子 regex 不可用：{_REGEX_MISSING_NOTE}。")
        row: dict[str, Any] = {
            "id": str(item.get("id") or "").strip() or f"as-{uuid4().hex[:10]}",
            "source": src,
            "property": prop[:500],
            "operator": operator,
            "value": value_text[:2000],
        }
        if item.get("enabled") is not None:
            # 停用标记随行走（WHTEST-1945）：派生视图回程的停用规则不被改写成启用。
            row["enabled"] = _flag(item.get("enabled"), default=True)
        out.append(row)
    return out


def normalize_extracts(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InvalidInput("变量提取 extracts 必须是数组。")
    # 上限只数启用行（WHTEST-1985），与前端校验同口径。
    if sum(1 for row in raw if isinstance(row, dict) and row.get("enabled") is not False) > MAX_EXTRACTS:
        raise InvalidInput(f"变量提取最多 {MAX_EXTRACTS} 条（启用行计）。")
    out: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise InvalidInput(f"第 {index + 1} 条变量提取必须是对象。")
        if item.get("enabled") is False:
            # 停用行不参与执行、不必合法（WHTEST-1930/1945）：宽松限幅照存。
            out.append(_lenient_disabled_row(item, "extract", with_type=False))
            continue
        variable = str(item.get("variable") or "").strip()
        if not is_valid_variable_name(variable):
            raise InvalidInput(f"第 {index + 1} 条变量提取的变量名不合法：{variable[:40]}")
        src = str(item.get("source") or "json").strip().lower()
        if src not in OPERATORS:
            raise InvalidInput(f"第 {index + 1} 条变量提取的来源不合法：{src}")
        prop = str(item.get("property") or "").strip()
        if src == "json" and not prop:
            prop = "$"
        if src == "header" and not prop:
            raise InvalidInput(f"第 {index + 1} 条变量提取缺少请求头名称 property。")
        row: dict[str, Any] = {"variable": variable, "source": src, "property": prop[:500]}
        rid = str(item.get("id") or "").strip()
        if rid:
            # 页面行 id 随行走：显式替换按 id 原位认领（WHTEST-1944），读改写回程不换位。
            row["id"] = rid
        if item.get("enabled") is not None:
            # 停用标记随行走（WHTEST-1945）。
            row["enabled"] = _flag(item.get("enabled"), default=True)
        out.append(row)
    return out


def normalize_post_ops(raw: Any, *, lenient: bool = False) -> list[dict[str, Any]]:
    """后置操作统一列表：钩子（``setVar`` / ``wait`` / ``script`` / ``sql``）+ 断言（``assert``）
    + 变量提取（``extract``），每项带自己的 ``type``，执行时按列表顺序跑。

    断言 / 提取复用各自的单条校验；断言保留 ``id``，提取的 ``id`` 只用于页面行 key。
    ``lenient`` 是调试草稿通道：钩子残行照实存（同 normalize_hooks），类型未知或形状残缺的
    断言 / 提取按宽松形状保留骨架（字段限幅），执行 / 正式保存时再走严格校验。
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InvalidInput("后置操作必须是数组。")
    if len(raw) > MAX_POST_OPS:
        raise InvalidInput(f"后置操作最多 {MAX_POST_OPS} 条。")
    out: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            if lenient:
                continue
            raise InvalidInput(f"后置操作第 {index + 1} 条必须是对象。")
        op_type = str(item.get("type") or "").strip()
        enabled = _flag(item.get("enabled"), default=True)
        if not enabled and op_type in POST_RULE_TYPES:
            # 停用的断言 / 提取不参与执行：跳过严格校验，内容按宽松形状保留（WHTEST-1930/1921
            # 半填停用行不阻塞保存；WHTEST-1945/1956 停用规则不再被剥成骨架静默丢弃）。
            out.append(_lenient_disabled_row(item, op_type))
            continue
        if not enabled and op_type in HOOK_TYPES:
            # 停用的钩子同样保内容（宽松落库，绝不抛错），与同列规则行语义一致（WHTEST-1956）。
            try:
                hook = _normalize_one_hook(item, index, "后置操作", lenient=True)
                hook["enabled"] = False
                out.append(hook)
            except InvalidInput:
                # 宽松兜底保内容（WHTEST-1990）：能保留的字段原样照存，不再剥成骨架。
                kept = {k: v for k, v in item.items() if k != "type"}
                out.append({"type": op_type, **kept, "enabled": False} if kept else {"type": op_type, "enabled": False})
            continue
        if not enabled and not lenient:
            # 严格通道里没选类型 / 未知类型的停用残行：骨架原样保留（WHTEST-2030）——
            # 类型不伪造（空 / 未知照存，停用行不参与执行），回程所见即所存。
            out.append({"id": str(item.get("id") or "").strip() or f"op-{uuid4().hex[:10]}", "type": op_type, "enabled": False})
            continue
        if op_type == "assert":
            try:
                rows = normalize_assertions([{k: v for k, v in item.items() if k not in ("type", "enabled")}])
            except InvalidInput:
                if not lenient:
                    raise
                # 宽松兜底保留用户选的来源与算子（WHTEST-1993）：填写中的启用行不被
                # 草稿自动保存静默改写成默认 source / 算子。
                src = str(item.get("source") or "").strip().lower()
                if src not in OPERATORS:
                    src = "status"
                operators = OPERATORS.get(src, [])
                operator = str(item.get("operator") or "").strip()
                if operator not in operators:
                    operator = operators[0] if operators else "eq"
                rows = [
                    {
                        "id": str(item.get("id") or "").strip() or f"as-{uuid4().hex[:10]}",
                        "source": src,
                        "property": str(item.get("property") or "")[:500],
                        "operator": operator,
                        "value": _text(item.get("value"))[:2000],
                    }
                ]
            out.append({"id": rows[0]["id"], "type": "assert", "enabled": enabled, **rows[0]})
        elif op_type == "extract":
            try:
                rows = normalize_extracts([{k: v for k, v in item.items() if k not in ("type", "enabled", "id")}])
            except InvalidInput:
                if not lenient:
                    raise
                # 来源保留用户所选（WHTEST-1993），不合法退 json。
                src = str(item.get("source") or "").strip().lower()
                rows = [
                    {
                        "variable": str(item.get("variable") or "")[:64],
                        "source": src if src in OPERATORS else "json",
                        "property": str(item.get("property") or "")[:500],
                    }
                ]
            out.append(
                {
                    "id": str(item.get("id") or "").strip() or f"ex-{uuid4().hex[:10]}",
                    "type": "extract",
                    "enabled": enabled,
                    **rows[0],
                }
            )
        elif op_type in HOOK_TYPES:
            if lenient:
                # 草稿通道的启用钩子行同样兜底（WHTEST-2031）：名称填到一半（如中文
                # 变量名）只保留内容，草稿自动保存整体失败会连已填的行一起丢。
                try:
                    out.append(_normalize_one_hook(item, index, "后置操作", lenient))
                except InvalidInput:
                    kept = {k: v for k, v in item.items() if k != "type"}
                    out.append({"type": op_type, **kept, "enabled": enabled} if kept else {"type": op_type, "enabled": enabled})
            else:
                out.append(_normalize_one_hook(item, index, "后置操作", lenient))
        elif not op_type and lenient:
            # 草稿残行（类型还没选）：骨架保留，正式保存时再拒。
            out.append({"id": str(item.get("id") or "").strip() or f"hk-{uuid4().hex[:10]}", "type": "setVar", "enabled": enabled})
        else:
            raise InvalidInput(f"后置操作第 {index + 1} 条的类型不合法：{op_type or '（空）'}。")
    enabled_asserts = sum(1 for op in out if op.get("type") == "assert" and op.get("enabled", True))
    if enabled_asserts > MAX_ASSERTIONS:
        # 分类型上限对统一列表生效（WHTEST-2032）：总条数之外，启用断言 / 提取各自
        # 不越过 50 / 20，RPC 调用方不再能绕过 README 宣称的口径。
        raise InvalidInput(f"统一后置操作的启用断言最多 {MAX_ASSERTIONS} 条。")
    enabled_extracts = sum(1 for op in out if op.get("type") == "extract" and op.get("enabled", True))
    if enabled_extracts > MAX_EXTRACTS:
        raise InvalidInput(f"统一后置操作的启用变量提取最多 {MAX_EXTRACTS} 条。")
    return out


def _post_rule_shape(op: dict[str, Any]) -> tuple[str, str, str, str]:
    """没有稳定 id 的规则项的同一性兜底键：形状一致即同一条（改值不改位，WHTEST-1944）。"""
    if op.get("type") == "assert":
        return (
            "assert",
            str(op.get("source") or ""),
            str(op.get("property") or ""),
            str(op.get("operator") or ""),
        )
    return (
        "extract",
        str(op.get("variable") or ""),
        str(op.get("source") or ""),
        str(op.get("property") or ""),
    )


def _replace_post_rules_in_place(
    post: list[Any],
    assertions: list[dict[str, Any]],
    extracts: list[dict[str, Any]],
    explicit_types: frozenset[str] | set[str] | tuple[str, ...] = frozenset(POST_RULE_TYPES),
) -> list[dict[str, Any]]:
    """显式两数组的权威替换（WHTEST-1944）：post 里的规则项按同一性**原位**替换——
    id 相同优先，没有 id 的按语义形状（值不在键里，改值不改位）；两数组新增的项按
    提取 → 断言追加到末尾；post 里没被两数组认领的规则项视为调用方已删除。钩子与
    用户编排的执行顺序一律不动。"""
    incoming = [{"type": "extract", **op} for op in extracts]
    incoming += [{"type": "assert", **op} for op in assertions]
    by_id: dict[str, dict[str, Any]] = {}
    by_shape: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for op in incoming:
        op_id = str(op.get("id") or "").strip()
        if op_id:
            by_id.setdefault(op_id, op)
        by_shape.setdefault(_post_rule_shape(op), op)
    claimed: set[int] = set()
    merged: list[dict[str, Any]] = []
    # 旧形态行（post 只有钩子）：并入顺序与并档期一致——提取 / 断言在前、钩子在后
    # （WHTEST-2037），否则显式更新会把钩子翻到规则前面。
    hooks_tail: list[Any] = []
    had_rules = any(
        isinstance(op, dict) and op.get("type") in explicit_types for op in post
    )
    for op in post:
        if isinstance(op, dict) and op.get("type") in POST_RULE_TYPES:
            if op.get("type") not in explicit_types:
                # 非本次权威类型的规则项原样保留（WHTEST-2018）：只送单一数组的部分更新
                # 不删另一类型的既有规则。
                merged.append(op)
                continue
            op_id = str(op.get("id") or "").strip()
            match = by_id.get(op_id) if op_id else None
            if match is None:
                match = by_shape.get(_post_rule_shape(op))
            if match is not None and id(match) not in claimed:
                claimed.add(id(match))
                merged.append(dict(match))
                continue
            # 没被两数组认领的规则项：调用方的权威列表里已经没有它。
            continue
        if had_rules:
            merged.append(op)
        else:
            hooks_tail.append(op)
    for op in incoming:
        if id(op) in claimed:
            continue
        if op.get("type") not in explicit_types:
            # 非本次权威类型的 incoming 项不再追加（WHTEST-2019）：它们与 post 被保留项
            # 同内容同 id（store 从兼容列兜底读出），追加即重复——保留已由 post 循环完成。
            continue
        if not str(op.get("id") or "").strip():
            # post 行一律带 id（页面行键依赖）：数组里没带 id 的新增项补一个。
            op = {**op, "id": f"{('as' if op.get('type') == 'assert' else 'ex')}-{uuid4().hex[:10]}"}
        merged.append(op)
    if hooks_tail:
        # 旧形态：钩子收在规则之后（与并档期的提取 → 断言 → 钩子顺序一致）
        merged.extend(hooks_tail)
    return merged


def _lenient_disabled_row(
    item: dict[str, Any], op_type: str, *, with_type: bool = True
) -> dict[str, Any]:
    """停用规则行的宽松落库形：合法照存，不合法按宽松限幅兜底，绝不抛错（WHTEST-1930/1945/1956）。

    停用行不参与执行，也不必合法——半填 / 残行原样保留，读取侧派生与读改写回程不再把
    停用规则剥丢。``with_type=False`` 供顶层数组（无 type 字段）复用。
    """
    plain = {k: v for k, v in item.items() if k not in ("type", "enabled")}
    rid = str(item.get("id") or "").strip()
    row: dict[str, Any] | None
    try:
        if op_type == "assert":
            row = normalize_assertions([plain])[0]
        elif op_type == "extract":
            row = normalize_extracts([plain])[0]
        else:
            row = None
    except InvalidInput:
        row = None
    if row is None:
        # 严格归一失败：能保留的字段限幅照存（半填行回程可见），绝不抛错。
        row = {
            k: v
            for k, v in plain.items()
            if k in ("variable", "source", "property", "operator", "value", "id")
        }
    if not str(row.get("id") or "").strip():
        row["id"] = rid or f"{('as' if op_type == 'assert' else 'op')}-{uuid4().hex[:10]}"
    row["enabled"] = False
    return {"type": op_type or "assert", **row} if with_type else row


def merge_unified_post(
    request: dict[str, Any],
    assertions: list[dict[str, Any]],
    extracts: list[dict[str, Any]],
    *,
    explicit: bool = False,
    explicit_types: frozenset[str] | set[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """把顶层的断言 / 提取数组并入 ``request.post``（仅当 post 还没有断言 / 提取项时）。

    统一后置操作列表是唯一执行口径：页面与 AI 都可以只送顶层两数组（旧客户端口径），
    合并顺序为 提取 → 断言 → 钩子，与并档前「提取先于断言、钩子最后」的执行顺序一致；
    post 里已经带着断言 / 提取项（页面新口径）时顶层两数组不再重复并档。

    ``explicit=True``：本次请求**显式**送了顶层两数组（部分更新只改断言 / 提取的调用，
    WHTEST-1918）——此时两数组是权威值：post 里的规则项按同一性**原位**替换（id 相同
    优先，否则语义形状）、新增追加、缺失删除（WHTEST-1944 保序），钩子与用户编排的
    执行顺序一律不动，绝不因 post 已带规则项而静默丢弃调用方的更新；显式送**空**数组
    即删光规则项（WHTEST-2007），钩子保留。
    """
    post = request.get("post")
    if not isinstance(post, list):
        post = []
    if explicit:
        # 显式送**空**数组也是权威值（WHTEST-2007）：调用方删光规则项时能清空 post 里
        # 的既有规则（钩子保留），兼容列派生后不再与 post 分叉。explicit_types 圈定本次
        # 权威的规则类型（WHTEST-2018）：只送单一数组的部分更新不动另一类型的规则项。
        merged = _replace_post_rules_in_place(
            post, assertions, extracts, frozenset(explicit_types or POST_RULE_TYPES)
        )
        if len(merged) > MAX_POST_OPS:
            # 合并 / 替换之后的总量仍要守上限（WHTEST-1966）：逐路校验各自放行、
            # 相加超限的列表不能落库。
            raise InvalidInput(f"后置操作最多 {MAX_POST_OPS} 条。")
        return {**request, "post": merged}
    has_typed = any(isinstance(op, dict) and op.get("type") in POST_RULE_TYPES for op in post)
    if has_typed or not (assertions or extracts):
        return request
    merged = [{"type": "extract", **op} for op in extracts]
    merged += [{"type": "assert", **op} for op in assertions]
    merged += [op for op in post if isinstance(op, dict)]
    if len(merged) > MAX_POST_OPS:
        raise InvalidInput(f"后置操作最多 {MAX_POST_OPS} 条。")
    return {**request, "post": merged}


def post_rule_views(request: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """从统一后置操作列表派生顶层的断言 / 提取视图（兼容旧客户端与执行器展示）。

    返回 ``(assertions, extracts, unified)``：``unified`` 表示 post 里确实带着断言 / 提取项；
    没有时调用方沿用存量两数组（旧行）。停用的项也进派生视图并带 ``enabled`` 标记
    （WHTEST-1945）：AI / 旧客户端读改写顶层数组时不会静默删除停用规则——派生视图是
    完整视图而不是可执行清单，执行侧照旧跳过停用行。
    """
    post = request.get("post")
    if not isinstance(post, list):
        return [], [], False
    assertions: list[dict[str, Any]] = []
    extracts: list[dict[str, Any]] = []
    for op in post:
        if not isinstance(op, dict):
            continue
        op_type = op.get("type")
        if op_type == "assert":
            assertions.append({k: v for k, v in op.items() if k != "type"})
        elif op_type == "extract":
            extracts.append({k: v for k, v in op.items() if k != "type"})
    return assertions, extracts, bool(assertions or extracts)


def normalize_hooks(raw: Any, label: str, *, lenient: bool = False) -> list[dict[str, Any]]:
    """前置 / 后置钩子：``setVar``（设置变量）、``wait``（等待毫秒）、``script``（JS 脚本）与
    ``sql``（对环境数据库执行一条查询、结果写变量），逐条可停用。

    ``setVar`` 的变量按顺序写入：后面的条目可以用 ``{{变量}}`` 引用前面设置的值，
    与断言 / 提取共用同一套变量名规则。``script`` 与主流工具一样用 ``pm`` 对象读写变量、
    读取请求 / 响应并可用 ``pm.sendRequest`` 额外发请求；引擎缺失时在保存时就拒绝（fail closed）。
    ``sql`` 的语句用 ``?`` 占位符 + 参数绑定；数据库配置来自所选环境的数据库密钥引用，
    钩子里不出现主机与凭据。``lenient`` 是调试草稿通道（WHTEST-1716）：跳过 %s/? 占位符
    个数校验——用户输入到一半的语句也要能自动存进草稿，执行路径仍然严格。
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InvalidInput(f"{label}必须是数组。")
    if len(raw) > MAX_HOOKS:
        raise InvalidInput(f"{label}最多 {MAX_HOOKS} 条。")
    out: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            if lenient:
                continue  # 草稿里的残行：跳过而不是报错（WHTEST-1720）
            raise InvalidInput(f"{label}第 {index + 1} 条必须是对象。")
        try:
            out.append(_normalize_one_hook(item, index, label, lenient))
        except InvalidInput:
            if not lenient:
                raise
            # 草稿宽松通道（WHTEST-1716/1720）：输入的中间态也照实存下来（字段限幅），
            # 执行 / 正式保存时再走严格校验。
            hook_type = str(item.get("type") or "").strip().lower()
            hook_type = "setVar" if hook_type == "setvar" else hook_type
            out.append(
                {
                    "id": str(item.get("id") or "").strip() or f"hk-{uuid4().hex[:10]}",
                    "type": hook_type if hook_type in HOOK_TYPES else "setVar",
                    "enabled": _flag(item.get("enabled"), default=True),
                    "name": str(item.get("name") or "")[:64],
                    "value": _body_to_text(item.get("value"))[:MAX_PAIR_VALUE_CHARS] if item.get("value") is not None else "",
                    "ms": min(max(_safe_int(item.get("ms"), MAX_HOOK_WAIT_MS // 10), 1), MAX_HOOK_WAIT_MS),
                    "code": str(item.get("code") or "")[:scripts.MAX_SCRIPT_CHARS],
                    "sql": str(item.get("sql") or "")[:dbquery.MAX_SQL_CHARS],
                    "timeoutMs": min(max(_safe_int(item.get("timeoutMs"), dbquery.DEFAULT_TIMEOUT_MS), 1000), MAX_HOOK_WAIT_MS),
                    "resultVariable": str(item.get("resultVariable") or "")[:64],
                    "params": [str(value)[:MAX_PAIR_VALUE_CHARS] for value in (item.get("params") or []) if isinstance(value, (str, int, float))][:MAX_HOOK_SQL_PARAMS]
                    if isinstance(item.get("params"), list)
                    else [],
                    "columnVariables": [
                        {"column": str(pair.get("column") or "")[:64], "name": str(pair.get("name") or "")[:64]}
                        for pair in (item.get("columnVariables") or [])
                        if isinstance(pair, dict)
                    ][:MAX_HOOK_COLUMN_VARS]
                    if isinstance(item.get("columnVariables"), list)
                    else [],
                }
            )
    return out


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_one_hook(item: dict[str, Any], index: int, label: str, lenient: bool) -> dict[str, Any]:
    hook_type = str(item.get("type") or "").strip().lower()
    hook_type = "setVar" if hook_type == "setvar" else hook_type
    if hook_type not in HOOK_TYPES:
        raise InvalidInput(f"{label}第 {index + 1} 条的类型不合法：{hook_type or '（空）'}")
    hook: dict[str, Any] = {
        "id": str(item.get("id") or "").strip() or f"hk-{uuid4().hex[:10]}",
        "type": hook_type,
        "enabled": _flag(item.get("enabled"), default=True),
    }
    if hook_type == "setVar":
        name = str(item.get("name") or "").strip()
        if not is_valid_variable_name(name):
            raise InvalidInput(f"{label}第 {index + 1} 条的变量名不合法：{name[:40]}")
        value = item.get("value")
        hook["name"] = name[:64]
        hook["value"] = "" if value is None else _body_to_text(value)[:MAX_PAIR_VALUE_CHARS]
    elif hook_type == "wait":
        try:
            ms = int(item.get("ms"))
        except (TypeError, ValueError) as exc:
            raise InvalidInput(f"{label}第 {index + 1} 条的等待毫秒数不合法。") from exc
        if not 1 <= ms <= MAX_HOOK_WAIT_MS:
            raise InvalidInput(
                f"{label}第 {index + 1} 条的等待时长须在 1-{MAX_HOOK_WAIT_MS} 毫秒之间。"
            )
        hook["ms"] = ms
    elif hook_type == "sql":
        sql_text = "" if item.get("sql") is None else str(item.get("sql"))
        if not sql_text.strip():
            raise InvalidInput(f"{label}第 {index + 1} 条缺少 SQL 语句。")
        if len(sql_text) > dbquery.MAX_SQL_CHARS:
            raise InvalidInput(
                f"{label}第 {index + 1} 条的 SQL 过长（上限 {dbquery.MAX_SQL_CHARS} 字符）。"
            )
        hook["sql"] = sql_text
        # 参数绑定（WHTEST-1700）：外部数据只经 ? 占位符作为值进入语句，永不拼接进
        # 语句文本；参数值里的 {{变量}} 在执行时渲染，渲染结果也不会被当成 SQL 解析。
        raw_params = item.get("params")
        if raw_params is None:
            raw_params = []
        if not isinstance(raw_params, list):
            raise InvalidInput(f"{label}第 {index + 1} 条的参数必须是数组。")
        if len(raw_params) > MAX_HOOK_SQL_PARAMS:
            raise InvalidInput(f"{label}第 {index + 1} 条的参数最多 {MAX_HOOK_SQL_PARAMS} 个。")
        params = ["" if value is None else _body_to_text(value) for value in raw_params]
        if any(len(value) > MAX_PAIR_VALUE_CHARS for value in params):
            raise InvalidInput(
                f"{label}第 {index + 1} 条的参数单项过长（上限 {MAX_PAIR_VALUE_CHARS} 字符）。"
            )
        placeholder_count = dbquery.count_placeholders(sql_text)
        if not lenient and placeholder_count != len(params):
            raise InvalidInput(
                f"{label}第 {index + 1} 条的占位符数量不一致：语句里有 {placeholder_count} 个 ?"
                f"（字符串字面量里的 ? 不计），参数给了 {len(params)} 个。"
            )
        if params:
            hook["params"] = params
        try:
            timeout_ms = int(item.get("timeoutMs") or dbquery.DEFAULT_TIMEOUT_MS)
        except (TypeError, ValueError) as exc:
            raise InvalidInput(f"{label}第 {index + 1} 条的超时毫秒数不合法。") from exc
        if not 1000 <= timeout_ms <= MAX_HOOK_WAIT_MS:
            raise InvalidInput(
                f"{label}第 {index + 1} 条的超时须在 1000-{MAX_HOOK_WAIT_MS} 毫秒之间。"
            )
        hook["timeoutMs"] = timeout_ms
        result_variable = str(item.get("resultVariable") or "").strip()
        if result_variable:
            if not is_valid_variable_name(result_variable):
                raise InvalidInput(f"{label}第 {index + 1} 条的结果变量名不合法：{result_variable[:40]}")
            hook["resultVariable"] = result_variable[:64]
        column_variables = item.get("columnVariables")
        if column_variables is None:
            column_variables = []
        if not isinstance(column_variables, list):
            raise InvalidInput(f"{label}第 {index + 1} 条的列变量必须是数组。")
        if len(column_variables) > MAX_HOOK_COLUMN_VARS:
            raise InvalidInput(f"{label}第 {index + 1} 条的列变量最多 {MAX_HOOK_COLUMN_VARS} 个。")
        pairs: list[dict[str, str]] = []
        for column_item in column_variables:
            if not isinstance(column_item, dict):
                raise InvalidInput(f"{label}第 {index + 1} 条的列变量必须是对象。")
            column = str(column_item.get("column") or "").strip()
            name = str(column_item.get("name") or "").strip()
            if not column:
                raise InvalidInput(f"{label}第 {index + 1} 条的列变量缺少列名。")
            if not is_valid_variable_name(name):
                raise InvalidInput(f"{label}第 {index + 1} 条的列变量名不合法：{name[:40]}")
            pairs.append({"column": column[:64], "name": name[:64]})
        if pairs:
            hook["columnVariables"] = pairs
    else:
        code = item.get("code")
        code_text = "" if code is None else str(code)
        if len(code_text) > scripts.MAX_SCRIPT_CHARS:
            raise InvalidInput(
                f"{label}第 {index + 1} 条的脚本过长（上限 {scripts.MAX_SCRIPT_CHARS} 字符）。"
            )
        if scripts.load_engine() is None:
            # Fail closed at save time: storing an unrunnable script would only fail at execution.
            raise InvalidInput(
                f"{label}第 {index + 1} 条的脚本不可用：{scripts.missing_note()}。"
            )
        hook["code"] = code_text
    return hook


def normalize_priority(raw: Any, *, default: str = "P1") -> str:
    value = str(raw or default).strip().upper()
    if value not in PRIORITIES:
        raise InvalidInput("优先级必须是 P0 / P1 / P2。")
    return value


def normalize_method(raw: Any) -> str:
    method = str(raw or "").strip().upper()
    if not _METHOD_RE.match(method):
        raise InvalidInput(f"请求方法不合法：{method[:20]}")
    return method


# ---------- variable substitution ----------


def render_template(text: str, variables: dict[str, str]) -> str:
    """Replace ``{{name}}`` with known variables; unknown placeholders are kept as written."""

    def _sub(match: re.Match[str]) -> str:
        name = match.group(1).strip()
        value = variables.get(name)
        return match.group(0) if value is None else str(value)

    return _VAR_RE.sub(_sub, str(text or ""))


def template_variables(text: str) -> list[str]:
    """Variable names referenced as ``{{name}}`` in text (stripped, in order, duplicates kept).

    与 render_template 同一把正则：保存边的变量来源校验用它收集引用，再对照来源集合判定
    「无来源引用」。未解析的占位符会原样发出去（render_template 的既有语义），所以这里的
    判定与运行时行为同源。
    """
    return [match.group(1).strip() for match in _VAR_RE.finditer(str(text or ""))]


def environment_variables(environment: dict[str, Any] | None) -> dict[str, str]:
    return {
        str(item.get("key")): str(item.get("value") or "")
        for item in (environment or {}).get("variables") or []
        if isinstance(item, dict) and item.get("key")
    }


def _hook_sleep(
    ms: Any, budget_ms: int, sleep: bool, cancelled: Callable[[], bool] | None = None
) -> int:
    """等待一条钩子；总预算耗尽后剩余等待按 0 处理。返回实际消耗的毫秒。

    睡眠按 200ms 小段进行、每段之间看一次取消标记：批量执行取消时，
    卡在等待钩子里的那一拍最多再过 200ms 就能落取消行（WHTEST-1505）。
    """
    try:
        wanted = min(int(ms or 0), budget_ms)
    except (TypeError, ValueError):
        return 0
    if wanted <= 0:
        return 0
    if not sleep:
        return wanted
    remaining = wanted / 1000
    while remaining > 0:
        if cancelled is not None and cancelled():
            break
        step = min(remaining, HOOK_WAIT_SLICE_SECONDS)
        time.sleep(step)
        remaining -= step
    return max(0, round((wanted / 1000 - max(0.0, remaining)) * 1000))


class _HookBudget:
    """一次钩子阶段的共享墙钟预算（毫秒）：等待与脚本一起扣，耗尽后等待按 0、脚本跳过。

    脚本把剩余预算作为这次子进程的墙钟上限传给 ``run_script``，并把实际耗时计入；
    跳过只记一条日志（``hookLogs`` 行数有上限，不能每跳过一条就占一行）。
    """

    def __init__(self, budget_ms: int, on_log: Callable[[str, str], None] | None) -> None:
        self.remaining_ms = max(0, int(budget_ms))
        self._on_log = on_log
        self._skip_logged = False

    def spend_wait(self, ms: Any, sleep: bool, cancelled: Callable[[], bool] | None) -> None:
        self.remaining_ms -= _hook_sleep(ms, self.remaining_ms, sleep, cancelled)

    def run_script(
        self,
        hook: dict[str, Any],
        run_script: Callable[[dict[str, Any], float], dict[str, Any]],
        cancelled: Callable[[], bool] | None,
    ) -> dict[str, Any]:
        if cancelled is not None and cancelled():
            return {"cancelled": True}
        if self.remaining_ms < HOOK_SCRIPT_MIN_BUDGET_MS:
            if self._on_log is not None and not self._skip_logged:
                self._skip_logged = True
                self._on_log("warn", HOOK_SCRIPT_SKIPPED_NOTE)
            return {}
        started = time.monotonic()
        try:
            changes = run_script(hook, self.remaining_ms / 1000)
        finally:
            self.remaining_ms -= max(0, round((time.monotonic() - started) * 1000))
        return changes if isinstance(changes, dict) else {}


def mask_hook_value(name: str, value: str, secrets: list[str]) -> str:
    """A script-assigned variable as it may appear in a stored preview: credential-looking names
    and known secret values are masked, other text is swept of embedded secrets."""
    if is_sensitive_name(name) or value in set(secrets):
        return MASK
    return sweep_secrets(value, secrets)


def script_request_info(request: dict[str, Any]) -> dict[str, Any]:
    """The raw (unrendered) request exposed to hook scripts as ``pm.request``."""

    def pairs(key: str) -> list[list[str]]:
        return [
            [str(item.get("key") or ""), str(item.get("value") or "")]
            for item in request.get(key) or []
            if isinstance(item, dict) and item.get("enabled", True)
        ]

    body_type = str(request.get("bodyType") or "none")
    headers = pairs("headers")
    query = pairs("query")
    auth = request.get("auth")
    for where, key, value in _auth_pairs(auth):
        if where == "query":
            query.append([key, value])
        else:
            headers.append([key, value])
    return {
        "method": str(request.get("method") or "GET"),
        "path": str(request.get("path") or ""),
        "headers": headers,
        "query": query,
        "auth": auth if isinstance(auth, dict) else None,
        "bodyType": body_type,
        "body": _body_to_text(request.get("body")) if body_type != "none" else "",
    }


def run_sql_hook(
    environment: dict[str, Any] | None,
    hook: dict[str, Any],
    variables: dict[str, str],
    *,
    cancelled: Callable[[], bool] | None = None,
    timeout_cap_ms: int | None = None,
) -> tuple[dict[str, str], str]:
    """执行一条数据库钩子：参数渲染 → 环境数据库查询 → 结果写变量。

    语句文本**不做**变量替换：``%s`` 占位符的参数值先按当前变量渲染，再经驱动绑定
    执行——外部数据只作为值进入语句，注入面就此收口（WHTEST-1700）。
    返回 ``(写入的变量, 一句话摘要)``；配置 / 驱动 / 连接 / 语句错误抛 ``SqlHookError``。
    ``timeout_cap_ms`` 是调用方的墙钟余量（调试发送按相位预算钳制，WHTEST-1693）：
    钳到下限 1000ms；余量不足 1000ms 时明确失败——被静默跳过的前置条件会把失败伪装成通过。
    整条结果进 ``resultVariable``（JSON：columns / rows / rowCount / affected，超出单值预算
    时按行、再按列裁剪并标 truncated，永远是合法 JSON，WHTEST-1697/1704），``columnVariables``
    里的每列取首行值写字符串变量（有行但列不存在是配置错误；空结果集写空串，WHTEST-1696）。
    """
    if cancelled is not None and cancelled():
        raise dbquery.SqlHookCancelled()
    db = (environment or {}).get("database")
    sql = str(hook.get("sql") or "")
    params = [
        render_template(str(value or ""), variables)[:MAX_PAIR_VALUE_CHARS]
        for value in hook.get("params") or []
    ]
    timeout_ms = int(hook.get("timeoutMs") or dbquery.DEFAULT_TIMEOUT_MS)
    if timeout_cap_ms is not None:
        cap = max(0, int(timeout_cap_ms))
        if cap < 1000:
            raise dbquery.SqlHookError("钩子时间预算已不足（至少需要 1000ms），SQL 未执行。")
        timeout_ms = min(timeout_ms, cap)
    result = dbquery.run_query(db, sql, timeout_ms, params)
    sets: dict[str, str] = {}
    result_variable = str(hook.get("resultVariable") or "").strip()
    rows = result["rows"]
    if result_variable:
        text, dropped = _fit_sql_result_json(result)
        sets[result_variable] = text
    else:
        dropped = 0
    for pair in hook.get("columnVariables") or []:
        column = str(pair.get("column") or "")
        name = str(pair.get("name") or "")
        if not column or not name:
            continue
        if rows and column not in rows[0]:
            raise dbquery.SqlHookError(f"查询结果里没有列 {column}：请核对列变量配置。")
        sets[name] = str(rows[0][column])[:MAX_PAIR_VALUE_CHARS] if rows else ""
    summary = f"SQL 完成：返回 {result['rowCount']} 行"
    if dropped:
        summary += f"（结果变量只装得下前 {result['rowCount'] - dropped} 行，其余已省略）"
    if result["truncated"]:
        summary += f"（已截断，只保留前 {dbquery.MAX_ROWS} 行）"
    return sets, summary


def _fit_sql_result_json(result: dict[str, Any]) -> tuple[str, int]:
    """Whole-result JSON within one variable's budget: shrink by dropping trailing rows and,
    if even the column metadata is too wide, trailing columns — never by cutting the text
    (a cut payload is not JSON any more, WHTEST-1697/1704). Returns ``(text, rows_dropped)``.
    Row count is found by binary search (WHTEST-1711): re-serializing per dropped row is
    quadratic on the worker's only thread."""
    rows = result["rows"]

    def dump(kept_rows: list[Any], kept_columns: list[Any]) -> str:
        payload = {
            "columns": kept_columns,
            "rows": kept_rows,
            "rowCount": result["rowCount"],
            "affected": result["affected"],
            "truncated": True,
        }
        return json.dumps(payload, ensure_ascii=False)

    if len(dump(rows, result["columns"])) <= MAX_PAIR_VALUE_CHARS:
        payload = {
            "columns": result["columns"],
            "rows": rows,
            "rowCount": result["rowCount"],
            "affected": result["affected"],
            "truncated": result["truncated"],
        }
        return json.dumps(payload, ensure_ascii=False), 0
    # 行数二分：最多 log2(500) ≈ 9 次序列化就能定位装得下的最大前缀。
    lo, hi = 0, len(rows)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(dump(rows[:mid], result["columns"])) <= MAX_PAIR_VALUE_CHARS:
            lo = mid
        else:
            hi = mid - 1
    dropped = len(rows) - lo
    if lo:
        return dump(rows[:lo], result["columns"]), dropped
    columns = result["columns"]
    while columns and len(dump([], columns)) > MAX_PAIR_VALUE_CHARS:
        columns.pop()
    return dump([], columns), len(rows)


def apply_pre_hooks(
    hooks: Any,
    variables: dict[str, str],
    *,
    masked: dict[str, str] | None = None,
    sleep: bool = True,
    budget_ms: int = HOOK_BUDGET_MS,
    cancelled: Callable[[], bool] | None = None,
    run_script: Callable[[dict[str, Any], float], dict[str, Any]] | None = None,
    run_sql: Callable[[dict[str, Any], int], tuple[dict[str, str], str]] | None = None,
    mask_value: Callable[[str, str], str] | None = None,
    on_log: Callable[[str, str], None] | None = None,
) -> dict[str, str]:
    """按顺序执行前置钩子：等待与脚本（共用总预算）、设置变量（写入 ``variables``，后续渲染可用）、
    数据库查询（结果写变量；失败抛 ``SqlHookError`` 由调用方落失败行）。

    ``masked`` 是脱敏预览那份变量表：``setVar`` 在两边分别渲染，脚本只真实执行一次，
    它写入的变量经 ``mask_value`` 映射后同步进 ``masked``——带副作用的脚本绝不能被跑两遍。
    ``run_script(hook, timeout_seconds)`` 拿到当前剩余预算作为这次脚本的墙钟上限；
    预算不足的剩余脚本跳过，经 ``on_log`` 记一条提示。返回脚本与 SQL 写入的变量。
    """
    budget = _HookBudget(budget_ms, on_log)
    set_vars: dict[str, str] = {}
    for hook in hooks or []:
        if not isinstance(hook, dict) or not hook.get("enabled", True):
            continue
        hook_type = hook.get("type")
        if hook_type == "wait":
            budget.spend_wait(hook.get("ms"), sleep, cancelled)
        elif hook_type == "setVar":
            name = str(hook.get("name") or "").strip()
            if name:
                variables[name] = render_template(str(hook.get("value") or ""), variables)
                if masked is not None:
                    masked[name] = render_template(str(hook.get("value") or ""), masked)
        elif hook_type == "sql":
            if run_sql is None:
                continue
            # SQL 与等待 / 脚本共用同一份相位预算（WHTEST-1701）：传入当前余量作超时上限，
            # 实际耗时由预算统一记账，预算见底时 run_sql_hook 明确失败（不静默跳过）。
            started = time.monotonic()
            sets, summary = run_sql(hook, budget.remaining_ms)
            budget.remaining_ms -= max(0, round((time.monotonic() - started) * 1000))
            if on_log is not None:
                on_log("log", summary)
            if sets:
                variables.update(sets)
                set_vars.update(sets)
                if masked is not None and mask_value is not None:
                    for key, value in sets.items():
                        masked[key] = mask_value(key, value)
        elif hook_type == "script":
            if run_script is None:
                continue
            changes = budget.run_script(hook, run_script, cancelled)
            if changes.get("cancelled"):
                break
            sets = changes.get("sets") or {}
            for name in changes.get("unsets") or []:
                variables.pop(str(name), None)
                if masked is not None:
                    masked.pop(str(name), None)
            if sets:
                variables.update(sets)
                set_vars.update(sets)
                if masked is not None and mask_value is not None:
                    for key, value in sets.items():
                        masked[key] = mask_value(key, value)
    return set_vars


def apply_post_hooks(
    hooks: Any,
    variables: dict[str, str],
    *,
    sleep: bool = True,
    budget_ms: int = HOOK_BUDGET_MS,
    cancelled: Callable[[], bool] | None = None,
    run_script: Callable[[dict[str, Any], float], dict[str, Any]] | None = None,
    run_sql: Callable[[dict[str, Any], int], tuple[dict[str, str], str]] | None = None,
    set_vars: dict[str, str] | None = None,
    on_log: Callable[[str, str], None] | None = None,
    outcome: Outcome | None = None,
    secrets: list[str] | None = None,
    redactor: BodyRedactor | None = None,
    assertions_out: list[dict[str, Any]] | None = None,
    extracted_out: dict[str, str] | None = None,
    hook_written: set[str] | None = None,
) -> dict[str, str]:
    """按顺序执行后置操作列表；返回这次设置的变量（并入提取结果，供场景后续步骤使用）。

    列表是统一后置操作：钩子（setVar / wait / script / sql）与断言（assert）/ 变量提取
    （extract）可任意穿插，排在前面的提取 / 写入对后面的 variable 断言与钩子模板可见；
    同名变量按列表顺序后写者胜（提取不再恒压过钩子，WHTEST-1946）。传了
    ``outcome`` 时断言逐条求值进 ``assertions_out``、提取写进 ``extracted_out``；
    只传钩子列表的旧口径照旧。调用方可以传入 ``set_vars`` 作为累加表：某条后置脚本抛
    ScriptError 时，前面已成功钩子写入的变量仍留在表里，不会随异常一起丢掉（WHTEST-1527）。
    ``hook_written`` 只收钩子（setVar / sql / script）写过的名字——预览按名掩码用它们，
    提取结果的名字不进这个集合（提取值走按名 / 按路径的敏感扫描）。
    """
    budget = _HookBudget(budget_ms, on_log)
    out = set_vars if set_vars is not None else {}
    for hook in hooks or []:
        if not isinstance(hook, dict) or not hook.get("enabled", True):
            continue
        hook_type = hook.get("type")
        if hook_type == "assert":
            if assertions_out is None:
                continue
            # 交换失败（outcome=None）也要出「断言未执行」行：报告仍逐条可读。
            assertions_out.extend(
                evaluate_assertions(
                    [hook],
                    outcome,
                    secrets,
                    redactor,
                    variables={**variables, **(extracted_out or {})},
                )
            )
        elif hook_type == "extract":
            if outcome is None or extracted_out is None:
                continue
            found = extract_variables([hook], outcome, variables)
            extracted_out.update(found)
            # 提取也是一次按序的变量写入（WHTEST-1946）：同时进工作变量表与累加表——
            # 排在后面的钩子写同名变量时按列表顺序覆盖它，后面的 setVar / script 模板
            # 也能引用前面刚提取到的值。
            variables.update(found)
            out.update(found)
        elif hook_type == "wait":
            budget.spend_wait(hook.get("ms"), sleep, cancelled)
        elif hook_type == "setVar":
            name = str(hook.get("name") or "").strip()
            if name:
                value = render_template(str(hook.get("value") or ""), variables)
                variables[name] = value
                out[name] = value
                if hook_written is not None:
                    hook_written.add(name)
        elif hook_type == "sql":
            if run_sql is None:
                continue
            # 与等待 / 脚本共用同一份相位预算（WHTEST-1701），同 apply_pre_hooks。
            started = time.monotonic()
            sets, summary = run_sql(hook, budget.remaining_ms)
            budget.remaining_ms -= max(0, round((time.monotonic() - started) * 1000))
            if on_log is not None:
                on_log("log", summary)
            if sets:
                variables.update(sets)
                out.update(sets)
                if hook_written is not None:
                    hook_written.update(sets)
        elif hook_type == "script":
            if run_script is None:
                continue
            changes = budget.run_script(hook, run_script, cancelled)
            if changes.get("cancelled"):
                break
            sets = changes.get("sets") or {}
            for name in changes.get("unsets") or []:
                variables.pop(str(name), None)
                out.pop(str(name), None)  # 取消写入同样撤销累加表里的旧值（下游不再看到）
                if hook_written is not None:
                    hook_written.discard(str(name))
            if sets:
                variables.update(sets)
                out.update(sets)
                if hook_written is not None:
                    hook_written.update(sets)
    return out


def known_secrets(environment: dict[str, Any] | None) -> list[str]:
    """Secret values long enough to be swept out of previews (longest first)."""
    found: set[str] = set()
    for group in ("variables", "headers"):
        for item in (environment or {}).get(group) or []:
            if isinstance(item, dict) and item.get("secret"):
                value = str(item.get("value") or "")
                if len(value) >= MIN_SWEEP_SECRET_LEN:
                    found.add(value)
    return sorted(found, key=len, reverse=True)


def _collect_header_secret(found: set[str], name: str, value: str) -> None:
    if not is_sensitive_header(name):
        return
    # "Bearer abc" is masked as a whole and "abc" on its own (echoed without the scheme).
    for part in (value, value.split(" ", 1)[1] if " " in value else ""):
        if len(part) >= MIN_SWEEP_SECRET_LEN:
            found.add(part)


def request_secrets(environment: dict[str, Any] | None, headers: list[tuple[str, str]]) -> list[str]:
    """Everything that must never appear in a result: environment secrets plus the credential
    headers of the rendered request (a target that echoes the request must not leak them)."""
    found = set(known_secrets(environment))
    for name, value in headers:
        _collect_header_secret(found, name, value)
    return sorted(found, key=len, reverse=True)


def _collect_masked_secrets(found: set[str], masked: set[str]) -> None:
    for value in masked:
        if len(value) >= MIN_SWEEP_SECRET_LEN:
            found.add(value)


def template_request_secrets(
    environment: dict[str, Any] | None, request: dict[str, Any]
) -> list[str]:
    """Known secrets plus the credential literals carried by the unrendered request itself.

    Hook scripts read the raw request (``pm.request``: headers, query, body) before anything is
    rendered; a credential written straight into it (``Authorization: Bearer sk-...``,
    ``?token=...``, form ``token=...``, ``{"password": ...}``) must be swept out of their
    console output just like the rendered request's credential headers (WHTEST-1526).
    """
    found = set(known_secrets(environment))
    _collect_request_secrets(found, script_request_info(request), {})
    return sorted(found, key=len, reverse=True)


def _collect_request_secrets(
    found: set[str], request_info: dict[str, Any], variables: dict[str, str]
) -> None:
    for name, value in request_info.get("headers") or []:
        _collect_header_secret(
            found, str(name), render_template(str(value), variables)
        )
    auth = request_info.get("auth")
    if isinstance(auth, dict):
        kind = str(auth.get("type") or "none").strip().lower()
        if kind == "bearer":
            token = render_template(str(auth.get("token") or ""), variables)
            if len(token) >= MIN_SWEEP_SECRET_LEN:
                found.add(token)
        elif kind == "basic":
            username = render_template(str(auth.get("username") or ""), variables)
            password = render_template(str(auth.get("password") or ""), variables)
            if len(password) >= MIN_SWEEP_SECRET_LEN:
                found.add(password)
            if username or password:
                encoded = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
                if len(encoded) >= MIN_SWEEP_SECRET_LEN:
                    found.add(encoded)
        elif kind == "apikey":
            value = render_template(str(auth.get("value") or ""), variables)
            if len(value) >= MIN_SWEEP_SECRET_LEN:
                found.add(value)
    for name, value in request_info.get("query") or []:
        rendered = render_template(str(value), variables)
        if is_sensitive_name(name) and len(rendered) >= MIN_SWEEP_SECRET_LEN:
            found.add(rendered)
    path = render_template(str(request_info.get("path") or ""), variables)
    if "?" in path:
        _collect_masked_secrets(found, redact_query_collecting(path.partition("?")[2])[1])
    body_type = str(request_info.get("bodyType") or "none")
    if body_type != "none":
        if body_type == "multipart":
            for part in _multipart_loaded_parts(request_info.get("body")):
                if str(part.get("type") or "text").strip().lower() != "text":
                    continue
                if not is_sensitive_name(part.get("key")):
                    continue
                value = render_template(str(part.get("value") or ""), variables)
                if len(value) >= MIN_SWEEP_SECRET_LEN:
                    found.add(value)
        else:
            body = render_template(str(request_info.get("body") or ""), variables)
            if body_type == "form":
                _collect_masked_secrets(found, redact_query_collecting(body)[1])
                # 表单体也允许存成 JSON 对象文本（a=1&b=2 与 {"a":"1"} 都合法）。
                _collect_masked_secrets(found, redact_text_collecting(body)[1])
            else:
                _collect_masked_secrets(found, redact_text_collecting(body)[1])


def script_secrets(
    base: Sequence[str], request_info: dict[str, Any], variables: dict[str, str]
) -> list[str]:
    """Secrets a hook script's console output must be swept of right now.

    ``base`` already holds the environment secrets and the raw-template credentials; the request
    is rendered again with the variables as they stand, because a script can resolve
    ``{{token}}`` placeholders itself (``pm.variables.replaceIn``) before logging them.
    """
    found = set(base)
    _collect_request_secrets(found, request_info, variables)
    return sorted(found, key=len, reverse=True)


def masked_environment(environment: dict[str, Any] | None) -> dict[str, Any] | None:
    """Copy of an environment whose secret values are replaced by the mask (for previews)."""
    if not environment:
        return None

    def _mask(item: Any) -> Any:
        if isinstance(item, dict) and item.get("secret") and item.get("value"):
            return {**item, "value": MASK}
        return item

    return {
        **environment,
        "variables": [_mask(item) for item in environment.get("variables") or []],
        "headers": [_mask(item) for item in environment.get("headers") or []],
    }


def sweep_secrets(text: str, secrets: list[str]) -> str:
    """Replace every occurrence of a secret (raw or percent-encoded) with the mask."""
    result = str(text or "")
    for secret in secrets:
        encoded = quote(secret, safe="")
        forms = {secret, encoded, encoded.lower(), encoded.upper(), quote_plus(secret)}
        for form in forms:
            if form and form in result:
                result = result.replace(form, MASK)
    return result


def redact_value(value: Any, secrets: list[str]) -> Any:
    """Mask secrets inside a parsed value (covers JSON-escaped forms a text sweep cannot see)."""
    if not secrets:
        return value
    if isinstance(value, str):
        return sweep_secrets(value, secrets)
    if isinstance(value, list):
        return [redact_value(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: redact_value(item, secrets) for key, item in value.items()}
    return value


def redact_body(raw_text: str, secrets: list[str]) -> str:
    """Response preview with every known secret masked, including backslash-escaped occurrences."""
    text = sweep_secrets(raw_text, secrets)
    if not secrets:
        return text
    data, _error = _parse_json(text)
    if data is None:
        return text
    try:
        redacted = redact_value(data, secrets)
    except RecursionError:
        # Nested too deeply to walk: the text-level sweep above is what we have. A pathological
        # response must never be what fails a whole run.
        return text
    return text if redacted == data else json.dumps(redacted, ensure_ascii=False)


# ---------- request building ----------


@dataclass
class RenderedRequest:
    method: str
    url: str
    query: str
    headers: list[tuple[str, str]]
    body_type: str
    body_text: str
    body: bytes | None
    content_type: str | None


def _set_header(headers: list[tuple[str, str]], name: str, value: str) -> None:
    lowered = name.lower()
    for index, (existing, _old) in enumerate(headers):
        if existing.lower() == lowered:
            headers[index] = (existing, value)
            return
    headers.append((name, value))


def _auth_pairs(
    auth: Any, render: Callable[[str], str] | None = None
) -> list[tuple[str, str, str]]:
    """Render the request auth helper into ``[(where, key, value)]`` (header / query pairs)."""
    if not isinstance(auth, dict):
        return []
    fn = render or (lambda value: value)
    kind = str(auth.get("type") or "none").strip().lower()
    if kind == "bearer":
        token = fn(str(auth.get("token") or ""))
        return [("header", "Authorization", f"Bearer {token}")] if token else []
    if kind == "basic":
        username = fn(str(auth.get("username") or ""))
        password = fn(str(auth.get("password") or ""))
        if not username and not password:
            return []
        encoded = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        return [("header", "Authorization", f"Basic {encoded}")]
    if kind == "apikey":
        key = fn(str(auth.get("key") or "")).strip() or "X-API-Key"
        value = fn(str(auth.get("value") or ""))
        if not value:
            return []
        location = "query" if str(auth.get("in") or "header").strip().lower() == "query" else "header"
        return [(location, key, value)]
    return []


def _render_form(raw: Any, variables: dict[str, str]) -> str:
    if isinstance(raw, dict):
        pairs = [(str(k), "" if v is None else str(v)) for k, v in raw.items()]
    else:
        text = str(raw or "").strip()
        if text.startswith("{"):
            try:
                loaded = json.loads(text)
            except ValueError as exc:
                raise OutboundError("request_error", "表单请求体不是合法的 JSON 对象。") from exc
            if not isinstance(loaded, dict):
                raise OutboundError("request_error", "表单请求体必须是 JSON 对象或 a=1&b=2 形式。")
            pairs = [(str(k), _text(v) if v is not None else "") for k, v in loaded.items()]
        else:
            pairs = parse_qsl(text, keep_blank_values=True)
    return urlencode([(render_template(k, variables), render_template(v, variables)) for k, v in pairs])


def _multipart_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def _render_multipart(
    raw: Any,
    variables: dict[str, str],
    *,
    load_file: FileLoader | None = None,
    include_body: bool = True,
) -> tuple[bytes | None, str, str]:
    """Build the multipart/form-data body bytes and its readable preview.

    ``include_body=False`` renders the preview only (field notes / filenames) and never loads
    file bytes, so preview builders do not read a stored file a second time.
    """
    boundary = f"----wharttest{uuid4().hex}"
    content_type = f"multipart/form-data; boundary={boundary}"
    chunks: list[bytes] = []
    preview: list[str] = []
    for part in _multipart_loaded_parts(raw):
        if part.get("enabled", True) is False:
            continue
        key = render_template(str(part.get("key") or ""), variables)
        if not key:
            continue
        kind = str(part.get("type") or "text").strip().lower()
        preview.append(f"--{boundary}")
        if kind == "file":
            file_id = str(part.get("fileId") or "").strip()
            fallback = render_template(str(part.get("filename") or ""), variables) or ""
            if include_body:
                if not file_id:
                    raise OutboundError("request_error", f"form-data 文件字段「{key}」还没有选择文件。")
                if load_file is None:
                    raise OutboundError("request_error", f"无法读取文件字段「{key}」的内容。")
                loaded = load_file(file_id)
                if loaded is None:
                    raise OutboundError(
                        "request_error",
                        f"文件字段「{key}」引用的文件不存在或已被删除，请重新选择文件。",
                    )
                filename = clean_filename(loaded.filename) or fallback or "file"
                mime = clean_content_type(loaded.content_type)
                head = (
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{_multipart_escape(key)}"; '
                    f'filename="{_multipart_escape(filename)}"\r\nContent-Type: {mime}\r\n\r\n'
                )
                chunks.append(head.encode("utf-8"))
                chunks.append(loaded.content)
                chunks.append(b"\r\n")
                preview.append(
                    f'Content-Disposition: form-data; name="{_multipart_escape(key)}"; '
                    f'filename="{_multipart_escape(filename)}"'
                )
                preview.append(f"Content-Type: {mime}")
                preview.append("")
                preview.append(f"<文件 {filename}，{len(loaded.content)} 字节>")
            else:
                filename = fallback or "file"
                preview.append(
                    f'Content-Disposition: form-data; name="{_multipart_escape(key)}"; '
                    f'filename="{_multipart_escape(filename)}"'
                )
                preview.append("")
                preview.append(f"<文件 {filename}>")
            continue
        value = render_template(str(part.get("value") or ""), variables)
        if include_body:
            head = (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{_multipart_escape(key)}"\r\n\r\n'
            )
            chunks.append(head.encode("utf-8"))
            chunks.append(value.encode("utf-8"))
            chunks.append(b"\r\n")
        preview.append(f'Content-Disposition: form-data; name="{_multipart_escape(key)}"')
        preview.append("")
        preview.extend(value.split("\r\n"))
    preview.append(f"--{boundary}--")
    body: bytes | None = None
    if include_body:
        chunks.append(f"--{boundary}--\r\n".encode())
        body = b"".join(chunks)
    return body, content_type, "\r\n".join(preview)


def build_request(
    request: dict[str, Any],
    environment: dict[str, Any] | None,
    variables: dict[str, str],
    *,
    load_file: FileLoader | None = None,
    include_body: bool = True,
) -> RenderedRequest:
    """Render one test item request against ``variables``. Raises ``OutboundError`` when unusable."""
    env = environment or {}
    method = str(request.get("method") or "GET").upper()
    path = render_template(str(request.get("path") or ""), variables).strip()
    for item in request.get("pathParams") or []:
        if not isinstance(item, dict) or not item.get("enabled", True):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        value = render_template(str(item.get("value") or ""), variables)
        if value:
            path = path.replace("{" + key + "}", quote(value, safe=""))
    if _ANY_SCHEME_RE.match(path) and not _HTTP_SCHEME_RE.match(path):
        raise OutboundError("invalid_url", "请求地址只支持 http / https。")
    base_url = render_template(str(env.get("baseUrl") or ""), variables).strip()
    if not _HTTP_SCHEME_RE.match(path):
        if not base_url:
            raise OutboundError("invalid_url", "请求路径是相对路径，请先在环境里配置 Base URL。")
        path = f"{base_url.rstrip('/')}/{path.lstrip('/')}" if path.strip("/") else base_url.rstrip("/")
    parts = urlsplit(path)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    for item in request.get("query") or []:
        if item.get("enabled", True) and item.get("key"):
            pairs.append((render_template(item["key"], variables), render_template(item["value"], variables)))
    auth_items = _auth_pairs(
        request.get("auth"), lambda value: render_template(value, variables)
    )
    for where, key, value in auth_items:
        if where == "query":
            pairs.append((key, value))
    query = urlencode(pairs)
    url = urlunsplit((parts.scheme, parts.netloc, quote(parts.path, safe=_PATH_SAFE), query, ""))

    headers: list[tuple[str, str]] = []
    for item in [*(env.get("headers") or []), *(request.get("headers") or [])]:
        if not isinstance(item, dict) or not item.get("enabled", True):
            continue
        key = str(item.get("key") or "").strip()
        if key:
            _set_header(headers, key, render_template(str(item.get("value") or ""), variables))
    for where, key, value in auth_items:
        if where == "header":
            _set_header(headers, key, value)

    body_type = str(request.get("bodyType") or "none")
    body_text = ""
    multipart_body: bytes | None = None
    content_type = str(request.get("contentType") or "").strip() or _DEFAULT_CONTENT_TYPES.get(body_type, "")
    if body_type == "multipart":
        multipart_body, content_type, body_text = _render_multipart(
            request.get("body"), variables, load_file=load_file, include_body=include_body
        )
    elif body_type == "form":
        body_text = _render_form(request.get("body"), variables)
    elif body_type in ("json", "raw"):
        body_text = render_template(_body_to_text(request.get("body")), variables)
    if body_type == "none":
        content_type = ""
    if body_type == "multipart":
        # The generated boundary and its Content-Type belong together: an authored Content-Type
        # header would announce a boundary the body does not carry.
        _set_header(headers, "Content-Type", content_type)
    elif content_type and not any(key.lower() == "content-type" for key, _value in headers):
        headers.append(("Content-Type", content_type))
    if body_type == "multipart":
        rc_body = multipart_body
    else:
        rc_body = body_text.encode("utf-8") if include_body and body_text else None
    return RenderedRequest(
        method=method,
        url=url,
        query=query,
        headers=headers,
        body_type=body_type,
        body_text=body_text,
        body=rc_body,
        content_type=content_type or None,
    )


def _swept_headers(headers: Any, secrets: list[str]) -> dict[str, str]:
    pairs = headers.items() if isinstance(headers, dict) else headers
    return mask_headers([(name, sweep_secrets(str(value or ""), secrets)) for name, value in pairs])


def _plain_mask(text: str) -> str:
    """Show a masked variable as ``******`` even where URL encoding turned it into ``%2A...``."""
    for encoded in _ENCODED_MASKS:
        text = text.replace(encoded, MASK)
    return text


def preview_request(
    rendered: RenderedRequest, secrets: list[str], *, redact_keys: bool = False
) -> dict[str, Any]:
    """Redacted view of a rendered request for results and reports.

    ``redact_keys`` adds the by-name default redaction (credential-like JSON keys, form and query
    parameter names). It is on for the previews a run result stores and off for the debug console,
    where the user is looking at the request they just typed.
    """
    url = _plain_mask(sweep_secrets(rendered.url, secrets))
    query = _plain_mask(sweep_secrets(rendered.query, secrets))
    body = sweep_secrets(rendered.body_text, secrets)
    if redact_keys:
        url, query = redact_url(url), redact_query(query)
        if rendered.body_type == "form":
            body = redact_query(body)
        elif rendered.body_type == "multipart":
            body = redact_multipart(body)
        else:
            body = redact_text(body)
    return {
        "method": rendered.method,
        "url": url,
        "query": query,
        "headers": _swept_headers(rendered.headers, secrets),
        "body": body[:REQUEST_BODY_PREVIEW_CHARS],
    }


def _template_preview(request: dict[str, Any], secrets: list[str]) -> dict[str, Any]:
    """Fallback preview (request could not be rendered): the raw template, still redacted.

    It is stored like any other request preview, so a password typed straight into the template
    body is masked by the same by-name rule.
    """
    headers = [
        (str(item.get("key") or ""), str(item.get("value") or ""))
        for item in request.get("headers") or []
        if isinstance(item, dict) and item.get("enabled", True)
    ]
    query_pairs = [
        (str(item.get("key") or ""), str(item.get("value") or ""))
        for item in request.get("query") or []
        if isinstance(item, dict) and item.get("enabled", True)
    ]
    for where, key, value in _auth_pairs(request.get("auth")):
        if where == "header":
            headers.append((key, value))
        else:
            query_pairs.append((key, value))
    body_type = str(request.get("bodyType") or "none")
    if body_type == "multipart":
        body = redact_multipart(_render_multipart(request.get("body"), {}, include_body=False)[2])
        body = sweep_secrets(body, secrets)
    else:
        body = sweep_secrets(_body_to_text(request.get("body")), secrets) if body_type != "none" else ""
        if body_type == "form":
            body = redact_query(body)
        elif body:
            body = redact_text(body)
    query = redact_query(urlencode(query_pairs))
    return {
        "method": str(request.get("method") or "GET"),
        "url": redact_url(sweep_secrets(str(request.get("path") or ""), secrets)),
        "query": query,
        "headers": _swept_headers(headers, secrets),
        "body": body[:REQUEST_BODY_PREVIEW_CHARS],
    }


# ---------- JSONPath-lite ----------


def _tokenize_path(path: str) -> list[tuple[str, Any]] | None:
    text = path.strip()
    if not text:
        return None
    index = 1 if text.startswith("$") else 0
    segments: list[tuple[str, Any]] = []
    length = len(text)
    while index < length:
        char = text[index]
        if char == ".":
            end = index + 1
            while end < length and text[end] not in ".[":
                end += 1
            name = text[index + 1 : end]
            if not name:
                return None
            segments.append(("key", name))
            index = end
        elif char == "[":
            close = text.find("]", index)
            if close < 0:
                return None
            inner = text[index + 1 : close].strip()
            if inner == "*":
                segments.append(("wild", None))
            elif inner[:1] in ("'", '"'):
                if len(inner) < 2 or inner[-1] != inner[0]:
                    return None
                segments.append(("key", inner[1:-1]))
            else:
                try:
                    segments.append(("index", int(inner)))
                except ValueError:
                    return None
            index = close + 1
        else:
            end = index
            while end < length and text[end] not in ".[":
                end += 1
            segments.append(("key", text[index:end]))
            index = end
    return segments


def query_json(data: Any, path: str) -> list[Any]:
    """Evaluate a JSONPath-lite expression; returns every matched value (possibly none).

    Raises ``ValueError`` when the expression itself is malformed.
    """
    segments = _tokenize_path(path)
    if segments is None:
        raise ValueError(f"invalid JSONPath: {path!r}")
    current = [data]
    for kind, arg in segments:
        found: list[Any] = []
        for value in current:
            if kind == "key":
                if arg == "length" and not (isinstance(value, dict) and "length" in value):
                    if isinstance(value, (list, dict, str)):
                        found.append(len(value))
                elif isinstance(value, dict) and arg in value:
                    found.append(value[arg])
            elif kind == "index":
                key = str(arg)
                if isinstance(value, list) and value and -len(value) <= arg < len(value):
                    found.append(value[arg])
                elif isinstance(value, dict) and key in value:
                    found.append(value[key])
            elif isinstance(value, list):
                found.extend(value)
            elif isinstance(value, dict):
                found.extend(value.values())
        current = found
    return current


# ---------- assertions ----------


@dataclass
class Outcome:
    """Everything an assertion or extract can look at after one exchange."""

    status_code: int | None
    headers: dict[str, str]
    body_text: str
    duration_ms: int
    json_data: Any = None
    json_error: str | None = None


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None or isinstance(value, (list, dict)):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("_", "")
    if not text or text.lower() in ("nan", "inf", "+inf", "-inf", "infinity", "-infinity"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def values_equal(actual: Any, expected: Any) -> bool:
    exp = expected if isinstance(expected, str) else _text(expected)
    num_actual, num_expected = _num(actual), _num(exp)
    if num_actual is not None and num_expected is not None:
        return num_actual == num_expected
    if actual is None:
        return exp.strip().lower() in ("", "null", "none")
    if isinstance(actual, str):
        return actual == exp
    if isinstance(actual, bool):
        return exp.strip().lower() == ("true" if actual else "false")
    if isinstance(actual, (list, dict)):
        try:
            return json.loads(exp) == actual
        except ValueError:
            return False
    return str(actual) == exp.strip()


def _contains(actual: Any, expected: Any) -> bool:
    exp = _text(expected)
    if isinstance(actual, list):
        return any(
            values_equal(item, expected) or (isinstance(item, str) and exp in item) for item in actual
        )
    if isinstance(actual, str):
        return exp in actual
    if isinstance(actual, dict):
        return exp in actual
    return False


def _compare(actual: Any, expected: Any, operator: str) -> bool:
    num_actual, num_expected = _num(actual), _num(expected)
    left: Any
    right: Any
    if num_actual is not None and num_expected is not None:
        left, right = num_actual, num_expected
    elif num_actual is None and num_expected is None:
        left, right = _text(actual), _text(expected)
    else:
        # One number against one non-number is not a meaningful ordering.
        return False
    if operator == "gt":
        return left > right
    if operator == "lt":
        return left < right
    if operator in ("ge", "gte"):
        return left >= right
    return left <= right


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


# Regex assertions are user-supplied patterns evaluated against response bodies: the stdlib `re`
# Regex assertions run user-supplied patterns: the stdlib `re` has no match timeout, so a
# catastrophic-backtracking pattern (e.g. `(a+)+$`) would pin the single executor thread
# forever (WHTEST-828). Hand-rolled static screening cannot be made sound — every shape
# family had bypasses (WHTEST-862/863/869–885). The sound fix: run patterns under the
# third-party `regex` module, whose engine enforces a hard timeout inside its own match
# loop — any pattern, no analysis, no bypasses. Bounds kept for defense in depth: pattern
# length, matched-text length, and the timeout itself. Requires.packages declares the
# `regex` distribution (WHTEST-895); when the running interpreter cannot import it the
# assertion fails closed with an explicit dependency error (WHTEST-894) — stdlib `re` has
# no timeout and its GIL pins the worker through a runaway match, so a silent fallback
# would hang the plugin (a `(a+)+$` body once burned 16.8 s per 27 input characters).
_REGEX_MAX_PATTERN = 500
_REGEX_MAX_INPUT = 16 * 1024
_REGEX_TIMEOUT_SECONDS = 2.0

_REGEX_TIMEOUT_NOTE = "正则匹配超时：模式过于复杂或响应体过长"
_REGEX_INVALID_NOTE = "正则表达式不合法"
_REGEX_MISSING_NOTE = "运行环境缺少 regex 依赖"


def _regex_matches(pattern_text: str, hit_text: str) -> tuple[bool | None, str | None]:
    """Search with a hard timeout. Returns (matched, error); matched=None means the
    assertion could not be evaluated and `error` says why."""
    _regex_module = _load_regex_module()
    if _regex_module is None:
        # Fail closed (WHTEST-894): there is no sound fallback — stdlib `re` cannot be
        # preempted mid-match, so an unbounded path would pin the executor thread.
        return None, _REGEX_MISSING_NOTE
    try:
        matched = (
            _regex_module.compile(pattern_text).search(hit_text, timeout=_REGEX_TIMEOUT_SECONDS)
            is not None
        )
    except TimeoutError:
        # The regex engine raises the builtin TimeoutError from inside its match loop.
        return None, _REGEX_TIMEOUT_NOTE
    except _regex_module.error:
        return False, _REGEX_INVALID_NOTE
    return bool(matched), None


_REGEX_MODULE: Any = None
_REGEX_MODULE_PROBED = False


def _load_regex_module() -> Any:
    """Probe the third-party regex module once; None when not installed."""
    global _REGEX_MODULE, _REGEX_MODULE_PROBED
    if not _REGEX_MODULE_PROBED:
        try:
            import regex as module  # declared in requires.packages
            # The `timeout` kwarg arrived in regex 2024.11.6 (WHTEST-899): an older
            # distribution would raise TypeError mid-assertion and kill the whole run
            # as an internal error — treat it as not provisioned (fail closed).
            module.compile("a").search("a", timeout=_REGEX_TIMEOUT_SECONDS)
            _REGEX_MODULE = module
        except (ImportError, TypeError):
            _REGEX_MODULE = None
        _REGEX_MODULE_PROBED = True
    return _REGEX_MODULE


def _apply_operator(operator: str, hits: list[Any], expected: str) -> tuple[bool, str | None]:
    if operator == "exists":
        return bool(hits), None
    if operator == "notExists":
        return not hits, None
    if not hits:
        # No value to compare: the assertion fails (only ``notExists`` passes above).
        return False, None
    if operator == "eq":
        return any(values_equal(hit, expected) for hit in hits), None
    if operator == "ne":
        return all(not values_equal(hit, expected) for hit in hits), None
    if operator == "contains":
        return any(_contains(hit, expected) for hit in hits), None
    if operator == "notContains":
        return all(not _contains(hit, expected) for hit in hits), None
    if operator == "in":
        wanted = [part.strip() for part in str(expected).split(",") if part.strip()]
        return any(values_equal(hit, part) for hit in hits for part in wanted), None
    if operator in ("gt", "lt", "ge", "le", "gte", "lte"):
        return any(_compare(hit, expected, operator) for hit in hits), None
    if operator == "regex":
        pattern_text = str(expected)
        if len(pattern_text) > _REGEX_MAX_PATTERN:
            return False, f"正则表达式过长（上限 {_REGEX_MAX_PATTERN} 字符）"
        truncated = False
        for hit in hits:
            hit_text = _text(hit)
            if len(hit_text) > _REGEX_MAX_INPUT:
                truncated = True
                hit_text = hit_text[:_REGEX_MAX_INPUT]
            matched, err = _regex_matches(pattern_text, hit_text)
            if err:
                return False, err
            if matched:
                return True, None
        if truncated:
            # A miss on a cut-down value must say so (WHTEST-896): the pattern may simply
            # target content past the 16 KB window, which reads as a silent failure otherwise.
            kb = _REGEX_MAX_INPUT // 1024
            return False, f"响应体超过 {kb} KB，正则仅匹配前 {kb} KB"
        return False, None
    if operator == "type":
        wanted = _TYPE_NAMES.get(str(expected).strip().lower(), str(expected).strip().lower())
        return any(_json_type(hit) == wanted for hit in hits), None
    return False, f"不支持的算子 {operator}"


def _hits(source: str, prop: str, outcome: Outcome) -> tuple[list[Any], str | None]:
    if source == "status":
        return [str(outcome.status_code if outcome.status_code is not None else "")], None
    if source == "time":
        return [outcome.duration_ms], None
    if source == "text":
        return [outcome.body_text], None
    if source == "header":
        wanted = prop.strip().lower()
        if not wanted:
            return [], "缺少请求头名称"
        for name, value in outcome.headers.items():
            if name.lower() == wanted:
                return [value], None
        return [], None
    if outcome.json_data is None:
        return [], "响应体不是合法 JSON"
    try:
        return query_json(outcome.json_data, prop or "$"), None
    except ValueError:
        return [], "JSONPath 表达式不合法"


def _shrink(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        return value if len(value) <= DISPLAY_VALUE_CHARS else value[:DISPLAY_VALUE_CHARS] + "…"
    if isinstance(value, (int, bool)) or value is None:
        return value
    dumped = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value if len(dumped) <= DISPLAY_VALUE_CHARS else dumped[:DISPLAY_VALUE_CHARS] + "…"


def _hide(value: Any, secrets: list[str], redactor: BodyRedactor | None) -> Any:
    """One ``actual`` value as it is stored: known secrets, and what the body redaction hid."""
    if isinstance(value, str):
        if redactor is not None and value in redactor.masked_values:
            return MASK
        # A known secret inside a longer string (a header value, an echoed body) is swept out.
        return sweep_secrets(value, secrets)
    if isinstance(value, (dict, list)):
        # A whole object / array (or the hits of a wildcard path): its own keys decide, as in the body.
        return redact_json(redact_value(value, secrets))
    return value


def _shown(value: Any, secrets: list[str], redactor: BodyRedactor | None) -> Any:
    try:
        return _hide(value, secrets, redactor)
    except RecursionError:
        # Too deeply nested to walk: hide it whole rather than let it fail the run.
        return MASK


def _display(
    source: str, prop: str, hits: list[Any], secrets: list[str], redactor: BodyRedactor | None
) -> Any:
    """The ``actual`` cell of an assertion row. Evaluation itself always saw the raw value."""
    if not hits:
        return None
    if source == "header" and is_sensitive_header(prop):
        return MASK  # the response headers are masked by name; the actual value follows suit
    if source == "text":
        text = sweep_secrets(str(hits[0]), secrets)
        return _shrink(redactor.excerpt(text) if redactor is not None else redact_text(text))
    if len(hits) == 1:
        return _shrink(_shown(hits[0], secrets, redactor))
    return [_shrink(_shown(hit, secrets, redactor)) for hit in hits[:20]]


def evaluate_assertions(
    assertions: list[dict[str, Any]],
    outcome: Outcome | None,
    secrets: list[str] | None = None,
    redactor: BodyRedactor | None = None,
    variables: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate every assertion; returns the per-assertion result rows stored in run results.

    ``outcome`` holds the raw response, so the verdicts are unaffected by redaction. ``redactor``
    only decides what the stored ``actual`` cell shows. ``variables`` feeds the ``variable``
    source and renders ``{{name}}`` in property / expected value — environment, CSV dataset row,
    hook-written and extracted values as they stand at assertion time, same semantics as request
    rendering. Callers pass ``None`` for rows that never ran, which keeps the stored echo as
    written.
    """
    secrets = secrets or []
    context = variables or {}
    # 期望值进报告的展示表：凭据形状的变量名（CSV 密码列 / 钩子写的 token）按名掩码，
    # 与 _iteration_meta / mask_hook_value 同口径；已知秘密值再由 sweep_secrets 兜住。
    display_context = {
        str(name): (MASK if is_sensitive_name(str(name)) else str(value))
        for name, value in context.items()
    }
    rows: list[dict[str, Any]] = []
    for item in assertions:
        raw_value = item.get("value")
        raw_text = "" if raw_value is None else _text(raw_value)  # 0 and False are real values
        # The rendered text is what every operator below compares against; the stored echo is
        # rendered from the template again (credential-named variables masked), so a report
        # never shows what a sensitive variable expanded into.
        value = render_template(raw_text, context)
        property_text = sweep_secrets(render_template(str(item.get("property") or ""), context), secrets)
        shown = sweep_secrets(render_template(raw_text, display_context), secrets)
        row: dict[str, Any] = {
            "source": str(item.get("source") or ""),
            "property": property_text,
            "operator": str(item.get("operator") or ""),
            "value": shown,
            "success": False,
            "expected": shown,
            "actual": None,
            "error": None,
        }
        if outcome is None:
            row["error"] = "请求未成功，断言未执行"
        elif row["source"] == "variable":
            name = property_text.strip()
            raw = context.get(name)
            hits = [raw] if raw is not None else []
            row["actual"] = _display("text", name, hits, secrets, redactor)
            row["success"], row["error"] = _apply_operator(row["operator"], hits, value)
        else:
            hits, error = _hits(row["source"], row["property"], outcome)
            row["actual"] = _display(row["source"], row["property"], hits, secrets, redactor)
            if error:
                row["error"] = error
            else:
                row["success"], row["error"] = _apply_operator(row["operator"], hits, value)
        rows.append(row)
    return rows


def extract_variables(
    extracts: list[dict[str, Any]],
    outcome: Outcome,
    variables: dict[str, str] | None = None,
) -> dict[str, str]:
    """Resolve variable extracts; a path that yields nothing leaves the variable untouched.

    ``variables`` renders ``{{name}}`` in the extract's property (JSONPath / header name) with
    the same semantics as assertions and request rendering.
    """
    context = variables or {}
    found: dict[str, str] = {}
    for item in extracts:
        property_text = render_template(str(item.get("property") or ""), context)
        hits, error = _hits(str(item.get("source") or "json"), property_text, outcome)
        if not error and hits:
            found[str(item.get("variable"))] = hits[0] if isinstance(hits[0], str) else _text(hits[0])
    return found


def extract_previews(
    extracts: list[dict[str, Any]],
    extracted: dict[str, str],
    secrets: list[str],
    *,
    extra_sensitive: set[str] | None = None,
) -> list[dict[str, str]]:
    """The ``extracts`` rows of a stored result.

    A variable whose name or source path looks like a credential (``token``, ``$.session.id`` ...)
    is shown masked: the raw value is what later steps use, but it must not be persisted in clear.
    ``extra_sensitive`` adds names set by post-hooks (they land in the same preview list).
    """
    sensitive = {
        str(item.get("variable"))
        for item in extracts
        if isinstance(item, dict)
        and (is_sensitive_name(item.get("variable")) or is_sensitive_name(item.get("property")))
    } | set(extra_sensitive or ())
    return [
        {"variable": key, "value": MASK if key in sensitive else sweep_secrets(value, secrets)}
        for key, value in extracted.items()
    ]


def _is_form_content(content_type: Any) -> bool:
    return str(content_type or "").split(";", 1)[0].strip().lower() == (
        "application/x-www-form-urlencoded"
    )


# ---------- execution ----------


def _parse_json(text: str) -> tuple[Any, str | None]:
    if not text.strip():
        return None, "响应体为空"
    try:
        return json.loads(text), None
    except (ValueError, RecursionError):
        return None, None


def build_outcome(
    status_code: int | None,
    headers: Any,
    body_text: Any,
    duration_ms: Any,
) -> Outcome | None:
    """Assertion / extract view of a response; ``None`` when no exchange completed."""
    if status_code is None:
        return None
    text = str(body_text or "")
    json_data, _error = _parse_json(text)
    return Outcome(
        status_code=status_code,
        headers=headers if isinstance(headers, dict) else {},
        body_text=text,
        duration_ms=int(duration_ms or 0),
        json_data=json_data,
    )


def _empty_response(duration_ms: int = 0) -> dict[str, Any]:
    return {
        "statusCode": None,
        "statusText": "",
        "durationMs": duration_ms,
        "size": 0,
        "headers": {},
        "body": "",
        "truncated": False,
    }


def _not_executed(
    kind: str,
    item_id: str,
    code: str,
    name: str,
    *,
    status: str,
    error: str,
    assertions: list[dict[str, Any]] | None = None,
    request: dict[str, Any] | None = None,
    secrets: list[str] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "kind": kind,
        "id": item_id,
        "code": code,
        "name": name,
        "status": status,
        "success": False,
        "durationMs": 0,
        "error": error,
        "request": request or {"method": "", "url": "", "query": "", "headers": {}, "body": ""},
        "response": _empty_response(),
        # 停用的断言不进报告（WHTEST-2034）：执行失败 / 取消行不再把停用规则渲染成
        # 「断言未执行」的未通过行。
        "assertions": evaluate_assertions(
            [a for a in (assertions or []) if isinstance(a, dict) and a.get("enabled", True)],
            None,
            secrets,
        ),
        "extracts": [],
    }
    if kind == "scenario":
        row["steps"] = []
    return row


def _hook_script_runner(
    *,
    phase: str,
    variables: dict[str, str],
    request_info: dict[str, Any],
    response_info: dict[str, Any] | None,
    allowed_targets: Sequence[str] | OutboundAllowlist | None,
    insecure_skip_verify: bool,
    base_url: str,
    secrets: list[str],
    hook_logs: list[dict[str, str]],
    cancelled: Callable[[], bool] | None = None,
) -> Callable[[dict[str, Any], float], dict[str, Any]]:
    """Build the ``run_script`` callback for the hook appliers: evaluates one hook's code in the
    sandbox, appends its console lines (bounded, masked) and returns its variable changes."""

    def runner(hook: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
        # 与响应预览同一道脱敏：环境密钥 + 请求凭据（含脚本此刻能渲染出的凭据头）+
        # 按字段名规则（password / token …）的凭证字段。
        active_secrets = script_secrets(secrets, request_info, variables)
        result = scripts.run_script(
            str(hook.get("code") or ""),
            variables=variables,
            request_info=request_info,
            response_info=response_info,
            allowed_targets=allowed_targets,
            insecure_skip_verify=insecure_skip_verify,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            cancelled=cancelled,
            redact=lambda value: sweep_secrets(redact_text(value), active_secrets),
        )
        _extend_hook_logs(hook_logs, phase, result.get("logs"))
        changes: dict[str, Any] = {
            "sets": result.get("sets") or {},
            "unsets": result.get("unsets") or [],
        }
        if result.get("cancelled"):
            changes["cancelled"] = True
        return changes

    return runner


def _extend_hook_logs(
    hook_logs: list[dict[str, str]], phase: str, logs: Any
) -> None:
    for entry in logs if isinstance(logs, list) else []:
        if not isinstance(entry, dict):
            continue
        if len(hook_logs) >= MAX_HOOK_LOG_ROWS:
            return
        hook_logs.append(
            {"phase": phase, "level": str(entry.get("level") or "log"), "message": str(entry.get("message") or "")}
        )


def execute_item(
    item: dict[str, Any],
    environment: dict[str, Any] | None,
    context: dict[str, str],
    *,
    allowed_targets: Sequence[str] | None = (),
    insecure_skip_verify: bool = False,
    sender: SendFn = send,
    cancelled: Callable[[], bool] | None = None,
    load_file: FileLoader | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Run one test item. Returns the result row and the variables it extracted.

    判定口径（WHTEST-2124/2151 统一）：启用的断言全部通过**且**（启用了 status 断言或
    响应为 2xx）才判 passed；没有状态码断言的 4xx/5xx 响应判 failed。
    ``cancelled`` 只用于钩子等待的分段打断与钩子脚本子进程的终止（取消响应不被等待 /
    脚本拖住）；该条目本身照常执行完，取消由调用方在下一条目落地。
    """
    secrets = known_secrets(environment)
    secret_set = set(secrets)
    env = environment or {}
    variables = {**environment_variables(env), **context}
    masked = {
        **environment_variables(masked_environment(environment)),
        **{key: (MASK if value in secret_set else value) for key, value in context.items()},
    }
    # 统一后置操作是唯一执行口径；手工构造的条目（测试 / 直连引擎的调用方）可能仍把
    # 规则放在顶层两数组——统一列表没带规则项时按同一合并规则并入（提取先于断言、钩子最后）。
    request = merge_unified_post(
        item["request"], item.get("assertions") or [], item.get("extracts") or []
    )
    head = {"kind": "item", "id": item["id"], "code": item["code"], "name": item["name"]}
    if not str(request.get("path") or "").strip():
        # A linked item may exist before its request is configured (the page stores "{}" then).
        # Fail this entry only — never reject the run — instead of sending a stray GET to the
        # environment root; the other entries still execute.
        return (
            _not_executed(
                "item",
                item["id"],
                item["code"],
                item["name"],
                status="error",
                error="请求无法构造：请先选择接口或填写请求路径。",
                assertions=item["assertions"],
                request=_template_preview(request, secrets),
                secrets=secrets,
            ),
            {},
        )
    script_request = script_request_info(request)
    # 前置脚本读的是未渲染的原样请求：请求里写死的凭据（敏感请求头、敏感查询 / 表单参数、
    # JSON 凭证字段）与渲染后的凭据头一样进脱敏集合，console 日志不能把它们带进结果行。
    secrets = template_request_secrets(environment, request)
    hook_logs: list[dict[str, str]] = []
    base_url = str(env.get("baseUrl") or "")

    # 前置钩子在确认请求可构造之后才执行：未配置的用例不该被钩子的等待 / 脚本拖住。
    # 脚本只真实执行一次，脱敏预览那份变量表按同一顺序镜像 setVar 与脚本写入。
    # 前置 SQL 写入的变量随条目返回给场景上下文（取数供后续步骤用是数据库前置的主用途；
    # setVar / 脚本保持请求级作用域不变）。SQL 与等待 / 脚本共用相位预算（预算在
    # apply_pre/post_hooks 里记账，见底明确失败，WHTEST-1693/1701）。
    pre_sql_sets: dict[str, str] = {}

    def _pre_sql(hook: dict[str, Any], cap_ms: int) -> tuple[dict[str, str], str]:
        sets, summary = run_sql_hook(
            environment, hook, variables, cancelled=cancelled, timeout_cap_ms=cap_ms
        )
        pre_sql_sets.update(sets)
        return sets, summary

    try:
        apply_pre_hooks(
            request.get("pre"),
            variables,
            masked=masked,
            cancelled=cancelled,
            on_log=lambda level, message: _extend_hook_logs(
                hook_logs, "pre", [{"level": level, "message": message}]
            ),
            run_script=_hook_script_runner(
                phase="pre",
                variables=variables,
                request_info=script_request,
                response_info=None,
                allowed_targets=allowed_targets,
                insecure_skip_verify=insecure_skip_verify,
                base_url=base_url,
                secrets=secrets,
                hook_logs=hook_logs,
                cancelled=cancelled,
            ),
            run_sql=_pre_sql,
            mask_value=lambda name, value: mask_hook_value(name, value, secrets),
        )
    except scripts.ScriptError as exc:
        _extend_hook_logs(hook_logs, "pre", exc.logs)
        row = _not_executed(
            "item",
            item["id"],
            item["code"],
            item["name"],
            status="error",
            error=f"前置脚本执行失败：{exc.message}",
            assertions=item["assertions"],
            request=_template_preview(request, secrets),
            secrets=secrets,
        )
        if hook_logs:
            row["hookLogs"] = hook_logs
        return row, dict(pre_sql_sets)
    except dbquery.SqlHookCancelled:
        # 取消打断了 SQL 钩子：记取消而不是失败，不污染运行统计（WHTEST-1715/1717）。
        row = _not_executed(
            "item",
            item["id"],
            item["code"],
            item["name"],
            status="cancelled",
            error="已取消",
            assertions=item["assertions"],
            request=_template_preview(request, secrets),
            secrets=secrets,
        )
        if hook_logs:
            row["hookLogs"] = hook_logs
        return row, dict(pre_sql_sets)
    except dbquery.SqlHookError as exc:
        # 连接 / 驱动报错可能带着环境信息：进失败行前按同一张秘密表扫一遍。
        message = sweep_secrets(exc.message, secrets)
        _extend_hook_logs(hook_logs, "pre", [{"level": "error", "message": message}])
        row = _not_executed(
            "item",
            item["id"],
            item["code"],
            item["name"],
            status="error",
            error=f"前置数据库查询失败：{message}",
            assertions=item["assertions"],
            request=_template_preview(request, secrets),
            secrets=secrets,
        )
        if hook_logs:
            row["hookLogs"] = hook_logs
        return row, dict(pre_sql_sets)
    started = time.perf_counter()
    try:
        rendered = build_request(request, env, variables, load_file=load_file)
        secrets = sorted(
            set(script_secrets(secrets, script_request, variables))
            | set(request_secrets(environment, rendered.headers)),
            key=len,
            reverse=True,
        )
        preview = preview_request(
            build_request(request, masked_environment(environment), masked, include_body=False),
            secrets,
            redact_keys=True,
        )
    except OutboundError as exc:
        preview = _template_preview(request, secrets)
        row = _not_executed(
            "item",
            item["id"],
            item["code"],
            item["name"],
            status="error",
            error=exc.message,
            assertions=item["assertions"],
            request=preview,
            secrets=secrets,
        )
        if hook_logs:
            row["hookLogs"] = hook_logs
        # 请求没发成也要带上前置 SQL 已取的数：场景后续步骤还指望它们（WHTEST-1694）。
        return row, dict(pre_sql_sets)
    try:
        response = sender(
            PreparedRequest(rendered.method, rendered.url, rendered.headers, rendered.body),
            allowed_targets=allowed_targets,
            insecure_skip_verify=insecure_skip_verify,
        )
    except OutboundError as exc:
        error = (
            f"{exc.code}：{exc.message}"
            if exc.code in ("target_blocked", "target_not_allowed")
            else exc.message
        )
        row = _not_executed(
            "item",
            item["id"],
            item["code"],
            item["name"],
            status="error",
            error=error,
            assertions=item["assertions"],
            request=preview,
            secrets=secrets,
        )
        row["durationMs"] = max(0, round((time.perf_counter() - started) * 1000))
        if hook_logs:
            row["hookLogs"] = hook_logs
        return row, dict(pre_sql_sets)

    duration = max(0, round((time.perf_counter() - started) * 1000))
    raw_body = str(response.get("body") or "")
    # What is stored: known secrets, then the by-name default redaction. Assertions and extracts
    # below keep working on ``raw_body``.
    redactor = BodyRedactor(
        redact_body(raw_body, secrets), form=_is_form_content(response.get("contentType"))
    )
    body_text = redactor.redacted
    response_headers = list((response.get("headers") or {}).items())[:RESPONSE_HEADER_LIMIT]
    response_row = {
        "statusCode": response.get("statusCode"),
        "statusText": str(response.get("statusText") or ""),
        "durationMs": int(response.get("durationMs") or 0) or duration,
        "size": int(response.get("size") or 0),
        "headers": _swept_headers(response_headers, secrets),
        "body": body_text[:RESPONSE_PREVIEW_CHARS],
        "truncated": bool(response.get("truncated")) or len(body_text) > RESPONSE_PREVIEW_CHARS,
    }
    read_error = response.get("error")
    if read_error:
        # The exchange did not complete: assertions on a partial body would be misleading.
        row = _not_executed(
            "item",
            item["id"],
            item["code"],
            item["name"],
            status="error",
            error=f"响应未完整接收：{read_error}",
            assertions=item["assertions"],
            request=preview,
            secrets=secrets,
        )
        row["durationMs"] = response_row["durationMs"]
        row["response"] = response_row
        return row, dict(pre_sql_sets)

    json_data, _json_error = _parse_json(raw_body)
    outcome = Outcome(
        status_code=response.get("statusCode"),
        headers=response.get("headers") or {},
        body_text=raw_body,
        duration_ms=response_row["durationMs"],
        json_data=json_data,
    )
    # 后置操作按列表顺序执行（统一口径）：断言 / 变量提取与钩子（等待 / 变量 / 脚本 / SQL）
    # 可任意穿插，排在前面的提取 / 写入对后面的 variable 断言可见；钩子设置的变量并入提取
    # 结果（场景后续步骤可用），提取列里也带出来让人看到钩子写了什么；同名时显式提取优先。
    post_response = {
        "code": outcome.status_code,
        "status": str(response.get("statusText") or ""),
        "responseTime": response_row["durationMs"],
        "headers": [[str(name), str(value)] for name, value in (response.get("headers") or {}).items()],
        "body": raw_body[: scripts.SCRIPT_RESPONSE_BODY_CHARS],
        "truncated": bool(response.get("truncated"))
        or len(raw_body) > scripts.SCRIPT_RESPONSE_BODY_CHARS,
    }
    post_error: str | None = None
    post_cancelled = False
    hook_set: dict[str, str] = {}
    hook_written: set[str] = set()
    extracted_ops: dict[str, str] = {}
    assertion_rows: list[dict[str, Any]] = []
    try:
        apply_post_hooks(
            request.get("post"),
            variables,
            cancelled=cancelled,
            set_vars=hook_set,
            hook_written=hook_written,
            outcome=outcome,
            secrets=secrets,
            redactor=redactor,
            assertions_out=assertion_rows,
            extracted_out=extracted_ops,
            on_log=lambda level, message: _extend_hook_logs(
                hook_logs, "post", [{"level": level, "message": message}]
            ),
            run_script=_hook_script_runner(
                phase="post",
                variables=variables,
                request_info=script_request,
                response_info=post_response,
                allowed_targets=allowed_targets,
                insecure_skip_verify=insecure_skip_verify,
                base_url=base_url,
                secrets=secrets,
                hook_logs=hook_logs,
                cancelled=cancelled,
            ),
            run_sql=lambda hook, cap: run_sql_hook(
                environment, hook, variables, cancelled=cancelled, timeout_cap_ms=cap
            ),
        )
    except scripts.ScriptError as exc:
        _extend_hook_logs(hook_logs, "post", exc.logs)
        post_error = f"后置脚本执行失败：{exc.message}"
    except dbquery.SqlHookCancelled:
        # 取消打断了后置 SQL：记取消而不是失败（WHTEST-1715/1717）。
        post_error = "已取消"
        post_cancelled = True
    except dbquery.SqlHookError as exc:
        message = sweep_secrets(exc.message, secrets)
        _extend_hook_logs(hook_logs, "post", [{"level": "error", "message": message}])
        post_error = f"后置数据库查询失败：{message}"
        post_cancelled = False
    # 后置脚本失败也要保留失败前已成功钩子写入的变量（WHTEST-1527）。
    # post 里的每一次写入（钩子与提取）都落同一张按序累加表，同名时后写者胜（WHTEST-1946）；
    # 前置 SQL 最早，任何 post 写入都覆盖它。
    extracted = {**pre_sql_sets, **hook_set}
    success = all(item["success"] for item in assertion_rows)
    # 统一判定口径（WHTEST-2124/2151）：没有启用 status 来源断言的条目，响应状态码在 2xx
    # 之外即判 failed——单用例运行、场景步骤、场景聚合与「失败即停」策略消费同一行状态。
    # 启用了状态码断言的条目以断言为准（错误路径用例显式断言 4xx/5xx 照常通过）；停用的
    # 断言视同未启用（与执行侧跳过停用行、「未校验」显示只数启用行同一口径）。存储层的
    # 断言都经 normalize_assertions 小写化，source 可直接比较。
    status_asserted = any(
        isinstance(op, dict)
        and op.get("type") == "assert"
        and op.get("source") == "status"
        and op.get("enabled", True)
        for op in request.get("post") or []
    )
    response_code = response_row["statusCode"]
    status_code_failed = (
        not post_cancelled
        and not post_error
        and not status_asserted
        and isinstance(response_code, int)
        and not 200 <= response_code < 300
    )
    row = {
        **head,
        "status": "cancelled"
        if post_cancelled
        else ("error" if post_error else ("passed" if success and not status_code_failed else "failed")),
        "success": not post_cancelled and not post_error and success and not status_code_failed,
        "durationMs": response_row["durationMs"],
        "error": (
            f"响应状态码 {response_code} 非 2xx（未启用状态码断言）"
            if status_code_failed
            else ("已取消" if post_cancelled else post_error)
        ),
        "request": preview,
        "response": response_row,
        "assertions": assertion_rows,
        "extracts": extract_previews(
            [*item["extracts"], *(op for op in request.get("post") or [] if isinstance(op, dict) and op.get("type") == "extract")],
            extracted,
            secrets,
            extra_sensitive={
                str(h.get("name") or "")
                for h in request.get("post") or []
                if isinstance(h, dict)
            }
            | hook_written,
        ),
    }
    if hook_logs:
        row["hookLogs"] = hook_logs
    return row, extracted


def _wait_row(ms: int, status: str, error: str | None = None) -> dict[str, Any]:
    """A scenario wait step's result row: no exchange happened, only time passed."""
    return {
        "kind": "item",
        "id": "",
        "code": "",
        "name": f"等待 {ms} 毫秒",
        "status": status,
        "success": status == "passed",
        "durationMs": ms if status == "passed" else 0,
        "error": error,
        "request": {"method": "", "url": "", "query": "", "headers": {}, "body": ""},
        "response": _empty_response(ms if status == "passed" else 0),
        "assertions": [],
        "extracts": [],
    }


def _synthetic_step_item(step, source_item):
    """场景步骤的可执行条目（Apifox 语义）：内嵌副本优先，纯引用步骤原样返回源。

    case 步骤带 request 副本时按副本执行（改名 / 改参数不影响源用例，同步才回源）；
    没带副本的步骤沿用引用语义（实时取源，存量行为不变）。api 步骤在保存时已按接口
    定义预填请求（store 保证），这里只读步骤自带配置；规则在 request.post 里。
    """
    if str(step.get("type") or "") == "api" or (isinstance(step.get("request"), dict) and step["request"]):
        request = step.get("request")
        if not isinstance(request, dict) or not request:
            return source_item
        base = source_item or {}
        return {
            "id": str(step.get("itemId") or step.get("apiId") or step.get("id") or ""),
            "code": str(base.get("code") or ""),
            "name": str(step.get("name") or base.get("name") or "（场景步骤）"),
            "request": request,
            "assertions": [],
            "extracts": [],
        }
    return source_item


def run_scenario(
    scenario: dict[str, Any],
    steps: list[dict[str, Any]],
    environment: dict[str, Any] | None,
    *,
    cancelled: Callable[[], bool],
    allowed_targets: Sequence[str] | None = (),
    insecure_skip_verify: bool = False,
    sender: SendFn = send,
    initial_variables: Mapping[str, str] | None = None,
    load_file: FileLoader | None = None,
) -> dict[str, Any]:
    """Run a scenario's steps in order with a shared variable context.

    ``steps`` 是已解析的对齐表：每项 ``{step, item}``——``step`` 是步骤定义（case / wait），
    ``item`` 是该步骤的接口用例（case 步骤取不到时为 None）。步骤级 enabled 跳过不执行；
    场景级失败策略 ``failureStrategy``：continue（默认，失败继续）/ stop（一步未通过，
    剩余步骤全部跳过；「未通过」含非 2xx 且未启用状态码断言的步骤，见 execute_item）；等待步骤是场景级定时（单条 ≤60s，取消打断）。
    ``initial_variables`` 是场景初始变量（CSV 数据集当前行的列值）；每步提取 / 钩子写入
    继续累加在这个上下文里。
    """
    secrets = known_secrets(environment)
    context: dict[str, str] = dict(initial_variables or {})
    rows: list[dict[str, Any]] = []
    stop_on_failure = str(scenario.get("failureStrategy") or "continue") == "stop"
    stopped = False
    for entry in steps:
        step = entry["step"]
        test_item = entry.get("item")
        kind = str(step.get("type") or "case")
        if cancelled():
            rows.append(
                _wait_row(min(max(int(step.get("ms") or 0), 0), MAX_HOOK_WAIT_MS), "cancelled", "已取消")
                if kind == "wait"
                else (
                    _not_executed(
                        "item",
                        test_item["id"],
                        test_item["code"],
                        test_item["name"],
                        status="cancelled",
                        error="已取消",
                        assertions=test_item["assertions"],
                        secrets=secrets,
                    )
                    if test_item is not None
                    else _not_executed("item", "", "", "", status="cancelled", error="已取消")
                )
            )
            continue
        if stopped:
            # 失败即停：剩余步骤整段跳过（与被删步骤的 skipped 区分——带 stoppedReason，
            # 不把场景聚合状态推向 error）。
            rows.append(
                _wait_row(int(step.get("ms") or 0), "skipped", "失败即停：前一步未通过")
                if kind == "wait"
                else _not_executed(
                    "item",
                    test_item["id"] if test_item else "",
                    test_item["code"] if test_item else "",
                    test_item["name"] if test_item else "",
                    status="skipped",
                    error="失败即停：前一步未通过",
                    assertions=test_item["assertions"] if test_item else [],
                    secrets=secrets,
                )
            )
            rows[-1]["stoppedReason"] = "stop"
            continue
        if not step.get("enabled", True):
            rows.append(
                _wait_row(int(step.get("ms") or 0), "skipped", "步骤已停用")
                if kind == "wait"
                else _not_executed(
                    "item",
                    test_item["id"] if test_item else "",
                    test_item["code"] if test_item else "",
                    test_item["name"] if test_item else "",
                    status="skipped",
                    error="步骤已停用",
                    assertions=test_item["assertions"] if test_item else [],
                    secrets=secrets,
                )
            )
            rows[-1]["stoppedReason"] = "disabled"
            continue
        if kind == "wait":
            ms = min(max(int(step.get("ms") or 0), 0), MAX_HOOK_WAIT_MS)
            _hook_sleep(ms, ms, True, cancelled)
            if cancelled():
                rows.append(_wait_row(ms, "cancelled", "已取消"))
                continue
            rows.append(_wait_row(ms, "passed"))
            continue
        if test_item is None:
            rows.append(
                _not_executed(
                    "item", "", "", "（接口用例已删除）", status="skipped", error="接口用例不存在或已删除"
                )
            )
            continue
        row, extracted = execute_item(
            test_item,
            environment,
            context,
            allowed_targets=allowed_targets,
            insecure_skip_verify=insecure_skip_verify,
            sender=sender,
            cancelled=cancelled,
            load_file=load_file,
        )
        rows.append(row)
        context.update(extracted)
        if stop_on_failure and row["status"] in ("failed", "error"):
            stopped = True
    statuses = [row["status"] for row in rows]
    hard_error = sum(
        1
        for row in rows
        if row["status"] == "error" or (row["status"] == "skipped" and not row.get("stoppedReason"))
    )
    if not statuses:
        # 空场景（没有任何步骤）不是通过：与旧 itemIds 时代的 failed 语义一致（WHTEST-1726）。
        status, error = "failed", "场景没有任何步骤"
    elif all(status == "passed" for status in statuses):
        status, error = "passed", None
    elif "cancelled" in statuses:
        status, error = "cancelled", "执行已取消"
    elif hard_error:
        status = "error"
        error = f"{hard_error} 步无法执行"
    elif any(row["status"] == "failed" for row in rows):
        status, error = "failed", None
    else:
        # 只剩停用 / 失败即停的跳过行：没有任何失败，场景算通过（跳过明细在步骤行里）。
        status, error = "passed", None
    duration = sum(int(row["durationMs"] or 0) for row in rows)
    response = _empty_response(duration)
    response["headers"] = {}
    return {
        "kind": "scenario",
        "id": scenario["id"],
        "code": scenario["code"],
        "name": scenario["name"],
        "status": status,
        "success": status == "passed",
        "durationMs": duration,
        "error": error,
        "request": {"method": "", "url": "", "query": "", "headers": {}, "body": ""},
        "response": response,
        "assertions": [item for row in rows for item in row["assertions"]],
        "extracts": [item for row in rows for item in row["extracts"]],
        "steps": rows,
    }


def _scenario_iterations(scenario: dict[str, Any] | None) -> list[dict[str, str]]:
    """Rows of a scenario's CSV dataset as variable maps ([] = no dataset, run once)."""
    if not isinstance(scenario, dict):
        return []
    dataset = scenario.get("dataset")
    if not isinstance(dataset, dict):
        return []
    columns = [str(name) for name in dataset.get("columns") or []]
    rows = dataset.get("rows")
    if not columns or not isinstance(rows, list) or not rows:
        return []
    out: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, (list, tuple)):
            continue
        values: dict[str, str] = {}
        for index, name in enumerate(columns):
            value = row[index] if index < len(row) else ""
            values[name] = "" if value is None else str(value)
        out.append(values)
    return out


def _iteration_meta(
    iteration: dict[str, Any] | None, secrets: Sequence[str]
) -> dict[str, Any] | None:
    """The stored metadata of one dataset iteration: row number + masked row values."""
    if iteration is None:
        return None
    values = iteration.get("values")
    data = values if isinstance(values, dict) else {}
    masked: dict[str, str] = {}
    for raw_key, raw_value in data.items():
        key = str(raw_key)
        text = "" if raw_value is None else str(raw_value)
        if is_sensitive_name(key) and text:
            masked[key] = MASK
        else:
            masked[key] = sweep_secrets(text[:MAX_PAIR_VALUE_CHARS], list(secrets))
    return {
        "index": int(iteration.get("index") or 0),
        "total": int(iteration.get("total") or 0),
        "data": masked,
    }


def count_results(results: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "passed": sum(1 for row in results if row.get("status") == "passed"),
        "failed": sum(1 for row in results if row.get("status") == "failed"),
        "error": sum(1 for row in results if row.get("status") == "error"),
    }


class RunEngine:
    """Executes one run item by item, persisting progress after each of them."""

    def __init__(
        self,
        store: ApiTestingStore,
        *,
        sender: SendFn = send,
        extracted_sink: Callable[[str, dict[str, str]], None] | None = None,
    ) -> None:
        self.store = store
        self.sender = sender
        # 每条接口用例执行完的「原始提取值」回调（run_id, {变量名: 值}）。落库的 extracts 预览
        # 对凭据形名字是掩码（原始值不持久化是不变量），AI 自测要把 token 这类值带回模型侧，
        # 只能走这条进程内的旁路——由调用方自己决定内存缓存的生命周期。
        self.extracted_sink = extracted_sink

    def execute(
        self,
        tenant_id: str,
        project_id: str,
        run_id: str,
        cancelled: Callable[[], bool],
        *,
        allowed_targets: Sequence[str] | None = (),
        environment: dict[str, Any] | None = None,
        prefetched_files: Mapping[str, LoadedFile] | None = None,
    ) -> None:
        """Must only be called on the background thread; never raises."""
        try:
            self._execute(
                tenant_id,
                project_id,
                run_id,
                cancelled,
                allowed_targets=allowed_targets,
                environment=environment,
                prefetched_files=prefetched_files,
            )
        except Exception as exc:  # noqa: BLE001 - a run must always land in a terminal state
            self.store.finish_run(tenant_id, project_id, run_id, status="failed", error_message=str(exc)[:500])

    def build_plan(
        self,
        tenant_id: str,
        project_id: str,
        scope: Mapping[str, Any],
        *,
        items: Mapping[str, dict[str, Any]] | None = None,
        scenarios: Mapping[str, dict[str, Any]] | None = None,
    ) -> list[tuple[str, dict[str, Any] | None, dict[str, Any] | None]]:
        """Expand run scope (itemIds + scenarioIds × CSV dataset rows) into an ordered execution plan."""
        store = self.store
        # Only the current scope key is read: runs started by the old case design carry caseIds
        # and are simply executed with the items this build can resolve (none), which the
        # per-entry placeholder reports — old history is never rewritten.
        # Items and scenarios are each loaded in ONE store session: a lookup per id opens a
        # SQLite connection each, which on the network volume a deployment keeps its plugin
        # data on holds the first request back by seconds on a full suite (WHTEST-2555).
        item_ids = scope.get("itemIds") or []
        scenario_ids = scope.get("scenarioIds") or []
        loaded_items = (
            items if items is not None else store.find_test_items(tenant_id, project_id, item_ids)
        )
        loaded_scenarios = (
            scenarios
            if scenarios is not None
            else store.find_scenarios(tenant_id, project_id, scenario_ids)
        )
        plan: list[tuple[str, dict[str, Any] | None, dict[str, Any] | None]] = [
            ("item", loaded_items.get(item_id), None) for item_id in item_ids
        ]
        for scenario_id in scenario_ids:
            scenario = loaded_scenarios.get(scenario_id)
            rows = _scenario_iterations(scenario)
            if rows:
                total = len(rows)
                for index, values in enumerate(rows, start=1):
                    plan.append(
                        ("scenario", scenario, {"index": index, "total": total, "values": values})
                    )
            else:
                plan.append(("scenario", scenario, None))
        return plan

    def execute_plan_entry(
        self,
        tenant_id: str,
        project_id: str,
        run_id: str,
        seq: int,
        kind: str,
        entry: dict[str, Any] | None,
        iteration: dict[str, Any] | None,
        *,
        environment: dict[str, Any] | None,
        allowed_targets: Sequence[str] | None,
        insecure: bool,
        secrets: list[str],
        stop_on_fail: bool,
        stopped: bool,
        failure: str | None,
        cancelled: Callable[[], bool],
        load_file: Callable[[str], LoadedFile | None],
        sender: SendFn | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Execute and persist one entry from the run plan; returns ``(row, new_stopped)``."""
        store = self.store
        active_sender = sender or self.sender
        if cancelled():
            row = self._placeholder(kind, entry, status="cancelled", error="已取消", secrets=secrets)
        elif failure:
            row = self._placeholder(kind, entry, status="error", error=failure, secrets=secrets)
        elif stopped:
            # 与场景步骤的「失败即停：前一步未通过」同句式；被停的条目不执行，也不进通过/失败计数。
            row = self._placeholder(
                kind, entry, status="skipped", error="失败即停：前一用例未通过", secrets=secrets
            )
        elif entry is None:
            label = "场景用例" if kind == "scenario" else "接口用例"
            row = self._placeholder(
                kind, None, status="skipped", error=f"{label}不存在或已删除", secrets=secrets
            )
        elif kind == "item":
            row, _extracted = execute_item(
                entry,
                environment,
                {},
                allowed_targets=allowed_targets,
                insecure_skip_verify=insecure,
                sender=active_sender,
                cancelled=cancelled,
                load_file=load_file,
            )
            if self.extracted_sink is not None and _extracted:
                try:
                    self.extracted_sink(run_id, _extracted)
                except Exception:  # noqa: BLE001 - 提取旁路失败不影响执行与落库
                    pass
        else:
            aligned: list[dict[str, Any]] = []
            for step in entry.get("steps") or []:
                if not isinstance(step, dict):
                    continue
                source = (
                    store.find_test_item(tenant_id, project_id, str(step.get("itemId") or ""))
                    if step.get("type") == "case"
                    else None
                )
                aligned.append({"step": step, "item": _synthetic_step_item(step, source)})
            row = run_scenario(
                entry,
                aligned,
                environment,
                cancelled=cancelled,
                allowed_targets=allowed_targets,
                insecure_skip_verify=insecure,
                sender=active_sender,
                load_file=load_file,
                initial_variables=(iteration.get("values") if iteration else None),
            )
        meta = _iteration_meta(iteration, secrets)
        if meta is not None:
            row["iteration"] = meta
        store.append_run_result(tenant_id, project_id, run_id, seq, row)
        new_stopped = stopped or (stop_on_fail and row["status"] in ("failed", "error"))
        return row, new_stopped

    def _execute(
        self,
        tenant_id: str,
        project_id: str,
        run_id: str,
        cancelled: Callable[[], bool],
        *,
        allowed_targets: Sequence[str] | None = (),
        environment: dict[str, Any] | None = None,
        prefetched_files: Mapping[str, LoadedFile] | None = None,
    ) -> None:
        store = self.store
        run = store.get_run(tenant_id, project_id, run_id)
        if run["status"] not in ("queued", "running"):
            return
        # 环境快照由宿主在 runs/start 时解析并随线程带进来：执行过程中底座改环境不影响本次运行。
        scope = run.get("scope") or {}
        plan = self.build_plan(tenant_id, project_id, scope)
        store.mark_run_running(tenant_id, project_id, run_id)
        failure = None if environment else "执行环境不存在或已被删除"
        stop_on_fail = bool(scope.get("stopOnFail"))
        stopped = False
        insecure = bool(environment and environment.get("insecureSkipVerify"))
        secrets = known_secrets(environment)

        prefetched = dict(prefetched_files or {})

        def load_file(file_id: str) -> LoadedFile | None:
            cached = prefetched.get(file_id)
            if cached is not None:
                return cached
            return store.load_file(tenant_id, project_id, file_id)

        # One row per item, persisted immediately: appending is O(1) (run_results table), so the
        # page sees each result the moment it lands and nothing accumulates in memory.
        seq = 0
        for kind, entry, iteration in plan:
            seq += 1
            _row, stopped = self.execute_plan_entry(
                tenant_id,
                project_id,
                run_id,
                seq,
                kind,
                entry,
                iteration,
                environment=environment,
                allowed_targets=allowed_targets,
                insecure=insecure,
                secrets=secrets,
                stop_on_fail=stop_on_fail,
                stopped=stopped,
                failure=failure,
                cancelled=cancelled,
                load_file=load_file,
                sender=self.sender,
            )
        if failure:
            status = "failed"
        elif cancelled():
            status = "cancelled"
        else:
            status = "done"
        store.finish_run(tenant_id, project_id, run_id, status=status, error_message=failure)

    @staticmethod
    def _placeholder(
        kind: str,
        item: dict[str, Any] | None,
        *,
        status: str,
        error: str,
        secrets: list[str] | None = None,
    ) -> dict[str, Any]:
        if item is None:
            label = "接口用例" if kind == "item" else "场景用例"
            return _not_executed(kind, "", "", f"（{label}已删除）", status=status, error=error)
        return _not_executed(
            kind,
            item["id"],
            item["code"],
            item["name"],
            status=status,
            error=error,
            assertions=item.get("assertions") or [],
            secrets=secrets,
        )
