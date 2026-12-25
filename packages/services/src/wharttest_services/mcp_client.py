"""远程外部 MCP 客户端（仅支持 Streamable HTTP 与 HTTP+SSE，暂不支持 stdio）。"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import os
import socket
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from wharttest_contracts import ServiceError

# httpx.Client 原始符号：用于识别「客户端已被整体替换」的注入 seam（见 _open_http_client）。
_HTTPX_CLIENT_ORIGINAL = httpx.Client

MCP_PROTOCOL_VERSION = "2025-03-26"
MAX_TOOLS_LIST_PAGES = 20
MAX_TOOL_OUTPUT_CHARS = 16000
# OAuth 访问令牌在到期前 60 秒内先刷新，避免请求正好卡在过期瞬间。
OAUTH_REFRESH_SKEW_SECONDS = 60


def normalize_remote_transport(raw: str) -> str:
    """将请求里的 transport 归一化为 HTTP（Streamable HTTP）或 SSE，拒绝 stdio。"""
    text = (raw or "").strip().lower()
    if text in ("http", "streamable-http", "streamable_http"):
        return "HTTP"
    if text == "sse":
        return "SSE"
    if text == "stdio":
        raise ServiceError(
            "unsupported_mcp_transport",
            "暂不支持 stdio 本地进程传输，当前仅支持 Streamable HTTP（HTTP）与 SSE 远程 MCP 服务。",
            http_status=400,
        )
    raise ServiceError(
        "invalid_mcp_transport",
        f"不支持的 MCP 传输类型: {raw!r}，仅支持 HTTP（Streamable HTTP）或 SSE。",
        http_status=400,
    )


_MCP_BLOCK_PRIVATE_ENV = "WHARTTEST_MCP_BLOCK_PRIVATE_NETWORKS"
_BLOCKED_METADATA_HOSTS = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "169.254.169.254",
        "100.100.100.200",
        "169.254.170.2",
        "fd00:ec2::254",
    }
)
_BLOCKED_MCP_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fd00:ec2::254/128"),
    ipaddress.ip_network("2002::/16"),
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


def _is_blocked_mcp_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_blocked_mcp_ip(ip_obj.ipv4_mapped)
    if any(ip_obj in net for net in _BLOCKED_MCP_NETS):
        return True
    block_private = os.environ.get(_MCP_BLOCK_PRIVATE_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if block_private and (ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_reserved or ip_obj.is_multicast):
        return True
    return False


def _default_port(scheme: str, port: int | None) -> int:
    if port is not None:
        return port
    return 443 if scheme.lower() == "https" else 80


def _is_same_origin(base_url: str, target_url: str) -> bool:
    a = urlparse(base_url)
    b = urlparse(target_url)
    return (
        a.scheme.lower() == b.scheme.lower()
        and (a.hostname or "").rstrip(".").lower() == (b.hostname or "").rstrip(".").lower()
        and _default_port(a.scheme, a.port) == _default_port(b.scheme, b.port)
    )


# DNS 校验结果短 TTL 缓存：校验期解析一次，连接期钉住同一批已校验 IP（WHTEST-999 防 rebinding），
# 也避免每次构造 RemoteMcpClient 都重复解析（WHTEST-1000）。
_MCP_DNS_CACHE_TTL_SECONDS = 30.0
_MCP_DNS_CACHE_MAX_ENTRIES = 512
_MCP_DNS_CACHE: dict[str, tuple[float, tuple[str, ...]]] = {}
_MCP_DNS_CACHE_SWEEP_AT = 0.0
# 手动跟随重定向的跳数上限（WHTEST-1004）：尾斜杠 / http→https 升级通常只有 1 跳。
_MAX_MCP_REDIRECTS = 5
_MCP_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# 中间重定向响应的排空上限（WHTEST-1159）：只为把连接还回连接池，不为回收连接无界读入对端可控的响应体。
_MAX_REDIRECT_BODY_DRAIN_BYTES = 64 * 1024
_CREDENTIAL_HEADER_NAMES = frozenset(
    {"authorization", "cookie", "proxy-authorization", "mcp-session-id"}
)


def _validate_mcp_url_structure(url: str) -> tuple[str, str, bool]:
    """结构校验：仅 http/https、禁元数据主机名与受限 IP 字面量。

    返回 (cleaned_url, hostname, 是否 IP 字面量)；DNS 解析交给同步 / 异步解析器。
    """
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    hostname = (parsed.hostname or "").rstrip(".").lower()
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not hostname:
        raise ServiceError(
            "invalid_mcp_url",
            "远程 MCP 服务地址必须以 http:// 或 https:// 开头且包含有效主机名。",
            http_status=400,
        )
    if hostname in _BLOCKED_METADATA_HOSTS:
        raise ServiceError(
            "blocked_mcp_url",
            "出于安全限制，不允许将远程 MCP 服务指向云厂商元数据地址。",
            http_status=400,
        )
    try:
        ip_literal = ipaddress.ip_address(hostname)
    except ValueError:
        return cleaned, hostname, False
    if _is_blocked_mcp_ip(ip_literal):
        raise ServiceError(
            "blocked_mcp_url",
            "出于安全限制，远程 MCP 服务不允许访问元数据或保留网段地址。",
            http_status=400,
        )
    return cleaned, hostname, True


def _checked_mcp_ips(infos: list[Any]) -> tuple[str, ...]:
    """过滤 getaddrinfo 结果：任一地址命中黑名单即整体拒绝（fail-closed），返回可连接 IP。"""
    ips: list[str] = []
    for info in infos:
        addr_raw = str(info[4][0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(addr_raw)
        except ValueError:
            continue
        if _is_blocked_mcp_ip(resolved_ip):
            raise ServiceError(
                "blocked_mcp_url",
                "远程 MCP 服务解析到了受限制的元数据或保留网段地址，已拒绝连接。",
                http_status=400,
            )
        if addr_raw not in ips:
            ips.append(addr_raw)
    return tuple(ips)


def _mcp_dns_cache_lookup(hostname: str) -> tuple[str, ...] | None:
    entry = _MCP_DNS_CACHE.get(hostname)
    if entry is None:
        return None
    expires_at, ips = entry
    if time.monotonic() >= expires_at:
        _MCP_DNS_CACHE.pop(hostname, None)
        return None
    return ips


def _mcp_dns_cache_store(hostname: str, ips: tuple[str, ...]) -> None:
    global _MCP_DNS_CACHE_SWEEP_AT
    now = time.monotonic()
    if now - _MCP_DNS_CACHE_SWEEP_AT >= _MCP_DNS_CACHE_TTL_SECONDS:
        _MCP_DNS_CACHE_SWEEP_AT = now
        for key in [k for k, (exp, _) in _MCP_DNS_CACHE.items() if exp <= now]:
            _MCP_DNS_CACHE.pop(key, None)
    if len(_MCP_DNS_CACHE) >= _MCP_DNS_CACHE_MAX_ENTRIES:
        _MCP_DNS_CACHE.clear()
    _MCP_DNS_CACHE[hostname] = (now + _MCP_DNS_CACHE_TTL_SECONDS, ips)


def _resolve_mcp_host_sync(hostname: str) -> tuple[str, ...]:
    """同步解析（工作线程 / 无事件循环上下文）：缓存优先，解析结果过黑名单后缓存。"""
    cached = _mcp_dns_cache_lookup(hostname)
    if cached is not None:
        return cached
    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except OSError:
        return ()
    ips = _checked_mcp_ips(infos)
    if ips:
        _mcp_dns_cache_store(hostname, ips)
    return ips


async def _resolve_mcp_host_async(hostname: str) -> tuple[str, ...]:
    """异步解析：loop.getaddrinfo 不阻塞事件循环（AGENTS §9，WHTEST-1000）。"""
    cached = _mcp_dns_cache_lookup(hostname)
    if cached is not None:
        return cached
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except OSError:
        return ()
    ips = _checked_mcp_ips(infos)
    if ips:
        _mcp_dns_cache_store(hostname, ips)
    return ips


async def validate_remote_mcp_url_async(url: str) -> str:
    """异步版 URL 校验：DNS 经 loop.getaddrinfo，结果写入短 TTL 缓存供连接期钉住。"""
    cleaned, hostname, is_literal = _validate_mcp_url_structure(url)
    if not is_literal:
        await _resolve_mcp_host_async(hostname)
    return cleaned


def validate_remote_mcp_url(url: str) -> str:
    """校验远程 MCP 服务 URL（仅允许 http / https，且禁止指向云厂商元数据或链路本地地址）。

    DNS 缓存优先；在事件循环上且缓存未命中时不做阻塞解析（WHTEST-1000），解析与黑名单
    复核推迟到连接期由 _PinnedMcpTransport 完成——连接只发往已过黑名单的 IP，fail-closed 不降级。
    """
    cleaned, hostname, is_literal = _validate_mcp_url_structure(url)
    if is_literal:
        return cleaned
    cached = _mcp_dns_cache_lookup(hostname)
    if cached is not None:
        for addr in cached:
            if _is_blocked_mcp_ip(ipaddress.ip_address(addr)):
                _MCP_DNS_CACHE.pop(hostname, None)
                raise ServiceError(
                    "blocked_mcp_url",
                    "远程 MCP 服务解析到了受限制的元数据或保留网段地址，已拒绝连接。",
                    http_status=400,
                )
        return cleaned
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # 无事件循环（同步调用 / 工作线程）：允许阻塞解析并缓存。
        _resolve_mcp_host_sync(hostname)
    return cleaned


class _PinnedMcpTransport(httpx.HTTPTransport):
    """用校验期解析并过黑名单的 IP 建立连接（钉住），消除 check-then-connect 的 rebinding 窗口。

    URL 主机改写为已校验 IP 后 httpcore 不再二次 DNS 解析；Host 头保持原始域名，
    TLS SNI / 证书校验名经 sni_hostname 扩展保持原始域名。多条 A/AAAA 记录仅在
    连接阶段失败时按序切换（请求发出后不重试，避免非幂等 POST 重复提交）。
    """

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        hostname = request.url.host
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            pass
        else:
            # IP 字面量：结构校验已覆盖黑名单，直接连接。
            return super().handle_request(request)
        ips = _resolve_mcp_host_sync(hostname)
        if not ips:
            raise httpx.ConnectError(
                f"无法解析远程 MCP 服务主机名：{hostname}", request=request
            )
        original_url = request.url
        if original_url.scheme == "https":
            request.extensions["sni_hostname"] = hostname
        last_exc: httpx.ConnectError | httpx.ConnectTimeout | None = None
        for ip in ips:
            request.url = original_url.copy_with(host=ip)
            try:
                return super().handle_request(request)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc


def validate_remote_mcp_url_before_connect(url: str) -> None:
    """连接前的同步复核（注入路径专用，WHTEST-1151）：结构校验 + 缓存复核 + 阻塞解析过黑名单。

    validate_remote_mcp_url 在事件循环上、缓存未命中时不做阻塞解析，把 DNS 复核与连接期
    IP 钉住都交给 _PinnedMcpTransport；注入的 http 客户端若自带传输，这两道防护就同时落空。
    调用点紧邻阻塞握手、必在非循环线程，所以这里允许阻塞解析。解析不到不在这里报错
    （连接期自然失败，与默认路径同口径）；解析到黑名单地址则 fail-closed。
    """
    cleaned = validate_remote_mcp_url(url)
    _, hostname, is_literal = _validate_mcp_url_structure(cleaned)
    if not is_literal:
        _resolve_mcp_host_sync(hostname)


def release_redirect_response(resp: httpx.Response) -> None:
    """释放中间重定向响应：读完响应体再 close，连接才能回连接池（WHTEST-1159）。

    httpcore 只在响应体读到 EOF 时把连接置回 IDLE 供复用；未读完就 close 会直接断开
    连接、只能等下次重新建连。排空有上限：超过 _MAX_REDIRECT_BODY_DRAIN_BYTES 的响应体
    直接 close（连接断开、不回池），避免为回收连接无界读入内存。
    """
    try:
        if not resp.is_closed and not resp.is_stream_consumed:
            drained = 0
            for chunk in resp.iter_bytes():
                drained += len(chunk)
                if drained >= _MAX_REDIRECT_BODY_DRAIN_BYTES:
                    break
    except httpx.HTTPError:
        # 排空失败（连接中断 / 解码失败）不改变重定向语义：下面的 close 仍会释放连接。
        pass
    finally:
        resp.close()


def _mcp_redirect_keeps_credentials(base_url: str, target_url: str) -> bool:
    """重定向是否保留凭据：同主机同端口且 scheme 相同或 http→https 升级才保留。

    跨源重定向剥离凭据（对齐 httpx 语义）；https→http 降级同样剥离，防止明文降级泄露令牌。
    """
    a = urlparse(base_url)
    b = urlparse(target_url)
    if (a.hostname or "").rstrip(".").lower() != (b.hostname or "").rstrip(".").lower():
        return False
    pa = a.port if a.port is not None and a.port != _default_port(a.scheme, None) else None
    pb = b.port if b.port is not None and b.port != _default_port(b.scheme, None) else None
    if pa != pb:
        return False
    sa, sb = a.scheme.lower(), b.scheme.lower()
    return sa == sb or (sa == "http" and sb == "https")


def mask_secret_value(value: str) -> str:
    """对认证令牌做脱敏掩码，避免接口对外返回明文凭据。"""
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) <= 8:
        return "••••"
    return f"{text[:3]}••••{text[-4:]}"


def _iter_sse_events(lines: Iterator[str]) -> Iterator[tuple[str, str]]:
    """按 SSE 协议逐块解析 (event_name, data) 事件，忽略心跳注释行。"""
    event_name = "message"
    data_lines: list[str] = []
    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if line == "":
            if data_lines:
                yield (event_name, "\n".join(data_lines))
                event_name = "message"
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip() or "message"
        elif line.startswith("data:"):
            data_lines.append(line[6:] if line.startswith("data: ") else line[5:])
    if data_lines:
        yield (event_name, "\n".join(data_lines))


def _parse_sse_jsonrpc(text: str, expected_id: int) -> dict[str, Any]:
    """从 SSE 文本响应体中找出与请求 id 匹配的 JSON-RPC 应答。"""
    for event_name, data in _iter_sse_events(iter(text.splitlines())):
        if event_name not in ("", "message"):
            continue
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("id") == expected_id:
            return payload
    raise ServiceError(
        "mcp_protocol_error",
        f"SSE 响应中未包含匹配的 JSON-RPC 应答（id={expected_id}）。",
        http_status=502,
    )


def _extract_jsonrpc_result(payload: Any, method: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ServiceError(
            "mcp_protocol_error",
            f"MCP {method} 返回了非对象 JSON-RPC 响应。",
            http_status=502,
        )
    if "error" in payload and payload["error"] is not None:
        err = payload["error"]
        if isinstance(err, dict):
            code = err.get("code")
            msg = err.get("message") or str(err)
            detail = f"[{code}] {msg}" if code is not None else str(msg)
        else:
            detail = str(err)
        raise ServiceError(
            "mcp_rpc_error",
            f"MCP {method} 返回错误：{detail}",
            http_status=502,
        )
    result = payload.get("result")
    return result if isinstance(result, dict) else {}


def _normalize_tool_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    if not name:
        return None
    schema = raw.get("inputSchema")
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    return {
        "name": name,
        "description": str(raw.get("description") or "").strip(),
        "inputSchema": schema,
    }


def format_mcp_tool_result(result: dict[str, Any]) -> tuple[str, bool]:
    """将 MCP `tools/call` 结果格式化为适合回传大模型的紧凑文本。"""
    is_error = bool(result.get("isError", False))
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                parts.append(str(item))
                continue
            kind = str(item.get("type") or "")
            if kind == "text":
                text = str(item.get("text") or "")
                if text:
                    parts.append(text)
            elif kind == "resource":
                res = item.get("resource") if isinstance(item.get("resource"), dict) else {}
                res_text = str(res.get("text") or res.get("uri") or "")
                if res_text:
                    parts.append(res_text)
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
    if not parts and "structuredContent" in result and result["structuredContent"] is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False, indent=2))
    if not parts:
        parts.append(json.dumps(result, ensure_ascii=False) if result else "(空响应)")
    output = "\n".join(parts).strip()
    if len(output) > MAX_TOOL_OUTPUT_CHARS:
        output = f"{output[:MAX_TOOL_OUTPUT_CHARS]}\n...(已截断)"
    return output, is_error


_PINNED_TRANSPORT_SEARCH_LIMIT = 64
_PINNED_TRANSPORT_SEARCH_DEPTH = 3


def _factory_takes_transport(constructor: Callable[..., httpx.Client]) -> bool:
    """按签名探测注入方是否接收 ``transport`` 关键字（WHTEST-1206）。

    显式声明了 ``transport`` 形参、或带 ``**kwargs`` 的都算接收——收下之后有没有真用上，
    由构造后的 ``_pinned_transport_in_use`` 复核。签名探测不了的可调用对象也按接收处理：
    真不接收时这一次调用的 TypeError 原样抛出，不再靠「先带 transport 试、失败后裸参重试」
    让同一个工厂跑两遍。
    """
    try:
        signature = inspect.signature(constructor)
    except (TypeError, ValueError):
        return True
    for param in signature.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == "transport" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _pinned_transport_in_use(client: Any, pinned: _PinnedMcpTransport) -> bool:
    """注入方交回的客户端是否真的绑定了钉住传输（WHTEST-1206）。

    httpx 把构造时传入的 transport 存在 ``_transport``（私有属性：httpx 没有公开的读取口，
    这里只读不写）；包装传输（重试 / 记日志）会把它持在自己的属性里。所以在传输对象的属性图里
    按恒等查找：广度优先、深度与访问数封顶，不会顺着连接池无限翻；找不到即视为被弃用。
    """
    transport = getattr(client, "_transport", None)
    if transport is None:
        return False
    pending: list[tuple[Any, int]] = [(transport, 0)]
    visited: set[int] = set()
    while pending and len(visited) < _PINNED_TRANSPORT_SEARCH_LIMIT:
        current, depth = pending.pop(0)
        if current is pinned:
            return True
        if id(current) in visited:
            continue
        visited.add(id(current))
        if depth >= _PINNED_TRANSPORT_SEARCH_DEPTH:
            continue
        if isinstance(current, dict):
            pending.extend((value, depth + 1) for value in current.values())
        elif isinstance(current, (list, tuple, set, frozenset)):
            pending.extend((item, depth + 1) for item in current)
        elif hasattr(current, "__dict__"):
            pending.extend((value, depth + 1) for value in vars(current).values())
    return False


class RemoteMcpClient:
    """支持 Streamable HTTP 与 HTTP+SSE 的远程 MCP 客户端。

    ``http_client_factory`` 是 http 客户端的注入 seam（生产无注入点）。客户端按签名探测决定
    是否把钉住传输（连接只发往校验期已过黑名单的 IP）作为 ``transport`` 关键字交给工厂，工厂
    只构造一次：签名接收 ``transport``（显式形参或 ``**kwargs``）却没把它用上的，构造后复核
    会 fail-closed 报错（WHTEST-1206）；签名明确不接收的视为自带传输，须自行保证等效的连接期
    防护。无论哪一种，连接前都会做一次同步 DNS 复核，解析到受限地址即拒绝（WHTEST-1151）。
    """

    def __init__(
        self,
        *,
        url: str,
        transport: str,
        auth_token: str = "",
        headers: dict[str, str] | None = None,
        timeout: float = 15.0,
        http_client_factory: Callable[..., httpx.Client] | None = None,
        oauth_access_token: str = "",
        oauth_expires_at: str | None = None,
        oauth_refresh: Callable[[], dict[str, Any] | None] | None = None,
        on_oauth_error: Callable[[str], None] | None = None,
    ) -> None:
        self.url = validate_remote_mcp_url(url)
        self.transport = normalize_remote_transport(transport)
        self.auth_token = (auth_token or "").strip()
        self.headers = {str(k): str(v) for k, v in (headers or {}).items() if str(k).strip()}
        self.timeout = float(max(1.0, timeout))
        self._client_factory = http_client_factory
        self._req_seq = 0
        # OAuth 授权令牌：一旦存在就覆盖静态 authToken 注入 Authorization。
        # 过期前 60 秒调用 oauth_refresh 刷新；刷新失败必须冒泡成可读错误并回写 lastError。
        self.oauth_access_token = (oauth_access_token or "").strip()
        self.oauth_expires_at = (oauth_expires_at or "").strip() or None
        self._oauth_refresh = oauth_refresh
        self._on_oauth_error = on_oauth_error

    def _next_id(self) -> int:
        self._req_seq += 1
        return self._req_seq

    def _open_http_client(self) -> httpx.Client:
        # 自动重定向保持禁用：由 _request_following_redirects 手动跟随并逐跳做 SSRF 校验与
        # 凭据判定（WHTEST-1004）；默认传输钉住校验期解析的 IP，杜绝 rebinding（WHTEST-999）。
        pinned = _PinnedMcpTransport()
        if self._client_factory is None and httpx.Client is _HTTPX_CLIENT_ORIGINAL:
            return httpx.Client(timeout=self.timeout, follow_redirects=False, transport=pinned)
        # 注入路径（http_client_factory / 被整体替换的 httpx.Client，WHTEST-1151）：构造前先做一次
        # 同步解析 + 黑名单复核——循环上冷缓存构造时 validate_remote_mcp_url 跳过了解析，注入的
        # 客户端又未必走钉住传输，不能让 URL 校验与连接期钉住在这一支上同时落空。
        validate_remote_mcp_url_before_connect(self.url)
        return self._build_injected_http_client(pinned)

    def _build_injected_http_client(self, pinned: _PinnedMcpTransport) -> httpx.Client:
        """构造注入的 http 客户端：工厂只调用一次，钉住传输要么被用上、要么是注入方显式声明自带。

        按签名探测（WHTEST-1206）决定是否传 ``transport``，不再「先带 transport 试、TypeError 后
        裸参重试」——那会让带副作用的工厂跑两遍，``**kwargs`` 工厂悄悄丢掉钉住传输也无人知晓：

        - 签名接收 ``transport``（显式形参或 ``**kwargs``）：传进去，构造后复核客户端确实绑定了
          钉住传输；没绑定即 fail-closed 报错——收下了关键字却弃用，等于静默拆掉连接期防护。
        - 签名明确不接收：沿用 WHTEST-1151 的既有契约，视为注入方自带传输，裸参构造一次。签名
          就是它「自带传输、自证等效防护」的显式声明（改成报错会让代理 / 传输替身这类合法注入
          无处安放）；连接前的同步 DNS 复核已在 _open_http_client 里对注入路径一并完成。
        """
        constructor = self._client_factory if self._client_factory is not None else httpx.Client
        kwargs: dict[str, Any] = {"timeout": self.timeout, "follow_redirects": False}
        if not _factory_takes_transport(constructor):
            return constructor(**kwargs)
        client = constructor(**kwargs, transport=pinned)
        if _pinned_transport_in_use(client, pinned):
            return client
        close = getattr(client, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 - 回收被拒绝的客户端不该盖掉真正的契约错误
                pass
        raise ServiceError(
            "mcp_injected_transport_unpinned",
            "注入的 MCP http 客户端未使用钉住传输（接收了 transport 却没有用上），已拒绝连接。",
            http_status=500,
        )

    def _strip_credential_headers(self, headers: dict[str, str]) -> dict[str, str]:
        """跨源 / 降级重定向时剥离凭据：Authorization 等协议凭据头 + 用户自定义头（可能带密钥）。"""
        custom = {k.lower() for k in self.headers}
        return {
            k: v
            for k, v in headers.items()
            if k.lower() not in _CREDENTIAL_HEADER_NAMES and k.lower() not in custom
        }

    def _request_following_redirects(
        self,
        client: httpx.Client,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """手动跟随重定向（WHTEST-1004）：每跳复用 validate_remote_mcp_url 的 SSRF 校验；
        同源（含 http→https 升级）保留凭据，跨源 / 降级剥离；301/302/303 的 POST 按 httpx 语义转 GET。
        """
        current_url = url
        current_method = method
        current_headers = dict(headers)
        body = json_body
        for _ in range(_MAX_MCP_REDIRECTS + 1):
            if body is not None:
                resp = client.request(
                    current_method, current_url, headers=current_headers, json=body
                )
            else:
                resp = client.request(current_method, current_url, headers=current_headers)
            if resp.status_code not in _MCP_REDIRECT_STATUSES:
                return resp
            # 中间重定向响应立即读完并关闭（WHTEST-1159）：此后只用到已收到的响应头，
            # 无论是跟随下一跳还是因缺 Location / 目标被拒而中止，连接都已回池。
            release_redirect_response(resp)
            location = (resp.headers.get("location") or "").strip()
            if not location:
                raise ServiceError(
                    "mcp_protocol_error",
                    f"MCP 服务返回 HTTP {resp.status_code} 重定向但缺少 Location 头。",
                    http_status=502,
                )
            target = validate_remote_mcp_url(urljoin(current_url, location))
            if not _mcp_redirect_keeps_credentials(url, target):
                current_headers = self._strip_credential_headers(current_headers)
            if resp.status_code in (301, 302, 303) and current_method == "POST":
                current_method = "GET"
                body = None
            current_url = target
        raise ServiceError(
            "mcp_protocol_error",
            f"MCP 服务重定向次数超过上限（{_MAX_MCP_REDIRECTS} 次），已停止跟随。",
            http_status=502,
        )

    @contextmanager
    def _stream_get_following_redirects(
        self,
        client: httpx.Client,
        url: str,
        *,
        headers: dict[str, str],
    ) -> Iterator[tuple[httpx.Response, str]]:
        """SSE GET 流的重定向跟随：yield (最终流响应, 最终逻辑 URL)，重定向逐跳校验。"""
        current_url = url
        current_headers = dict(headers)
        for _ in range(_MAX_MCP_REDIRECTS + 1):
            with client.stream("GET", current_url, headers=current_headers) as resp:
                if resp.status_code not in _MCP_REDIRECT_STATUSES:
                    yield resp, current_url
                    return
                # 流式响应若不读体就随 with 退出，httpcore 会直接断开连接而不是回池（WHTEST-1159）：
                # 跟随下一跳前先把中间响应排空并关闭。
                release_redirect_response(resp)
                location = (resp.headers.get("location") or "").strip()
                if not location:
                    raise ServiceError(
                        "mcp_protocol_error",
                        f"MCP 服务返回 HTTP {resp.status_code} 重定向但缺少 Location 头。",
                        http_status=502,
                    )
                target = validate_remote_mcp_url(urljoin(current_url, location))
                if not _mcp_redirect_keeps_credentials(url, target):
                    current_headers = self._strip_credential_headers(current_headers)
                current_url = target
        raise ServiceError(
            "mcp_protocol_error",
            f"MCP 服务重定向次数超过上限（{_MAX_MCP_REDIRECTS} 次），已停止跟随。",
            http_status=502,
        )

    def _report_oauth_error(self, message: str) -> None:
        if self._on_oauth_error is not None:
            self._on_oauth_error(message)

    def _oauth_token_expiring(self) -> bool:
        """expiresAt 落在 60 秒刷新窗口内（或已过期）时返回 True；无法解析时视为未过期。"""
        raw = (self.oauth_expires_at or "").strip()
        if not raw:
            return False
        try:
            expires = datetime.fromisoformat(raw)
        except ValueError:
            return False
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        return (expires - datetime.now(UTC)).total_seconds() <= OAUTH_REFRESH_SKEW_SECONDS

    def _resolve_oauth_token(self) -> str:
        """取当前可用的 OAuth access token；到期前 60 秒自动刷新，失败不静默。"""
        token = (self.oauth_access_token or "").strip()
        if token and not self._oauth_token_expiring():
            return token
        if not token and self._oauth_refresh is None:
            return ""
        if self._oauth_refresh is None:
            message = "OAuth 访问令牌已过期或即将过期，且未保存 refresh token，请重新授权。"
            self._report_oauth_error(message)
            raise ServiceError("mcp_oauth_token_expired", message, http_status=401)
        try:
            refreshed = self._oauth_refresh()
        except ServiceError as exc:
            self._report_oauth_error(exc.message or "OAuth 访问令牌刷新失败，请重新授权。")
            raise
        except Exception as exc:  # noqa: BLE001 - 刷新失败必须转成可读错误而不是静默重试
            message = "OAuth 访问令牌刷新失败，请重新授权。"
            self._report_oauth_error(f"{message}（{type(exc).__name__}）")
            raise ServiceError(
                "mcp_oauth_refresh_failed", message, http_status=502
            ) from exc
        if not isinstance(refreshed, dict):
            message = "OAuth 访问令牌刷新未返回有效令牌，请重新授权。"
            self._report_oauth_error(message)
            raise ServiceError("mcp_oauth_refresh_failed", message, http_status=502)
        new_token = str(refreshed.get("accessToken") or "").strip()
        if not new_token:
            message = "OAuth 访问令牌刷新未返回有效令牌，请重新授权。"
            self._report_oauth_error(message)
            raise ServiceError("mcp_oauth_refresh_failed", message, http_status=502)
        self.oauth_access_token = new_token
        expires_at = refreshed.get("expiresAt")
        if isinstance(expires_at, str) and expires_at.strip():
            self.oauth_expires_at = expires_at.strip()
        return new_token

    def base_headers(self) -> dict[str, str]:
        """所有请求共用的基础请求头：自定义 headers + 凭证。

        「测试连接」与对话链路（AgentScope MCPClient）都从这里取凭证，两条通道保持一致。
        """
        merged: dict[str, str] = {"User-Agent": "WHartTest-MCP/3.0"}
        has_auth = False
        for key, value in self.headers.items():
            merged[key] = value
            if key.lower() == "authorization":
                has_auth = True
        oauth_token = self._resolve_oauth_token()
        if oauth_token:
            # OAuth 令牌优先：覆盖静态 authToken 以及手工配置的 Authorization 头。
            merged["Authorization"] = f"Bearer {oauth_token}"
        elif self.auth_token and not has_auth:
            merged["Authorization"] = f"Bearer {self.auth_token}"
        return merged

    @staticmethod
    def _raise_for_http_error(resp: httpx.Response, *, allow_405_hint: bool = False) -> None:
        if resp.status_code in (401, 403):
            # 把 WWW-Authenticate 挑战带给上层：OAuth 发现入口（resource_metadata）依赖它。
            challenge = resp.headers.get("www-authenticate") or ""
            raise ServiceError(
                "mcp_auth_failed",
                f"MCP 认证失败（HTTP {resp.status_code}），请检查访问令牌或请求头。",
                data={"wwwAuthenticate": challenge} if challenge else None,
                http_status=resp.status_code,
            )
        if allow_405_hint and resp.status_code == 405:
            raise ServiceError(
                "mcp_transport_mismatch",
                "目标服务不支持 Streamable HTTP POST（HTTP 405），请尝试切换为 SSE 传输。",
                http_status=400,
            )
        if resp.status_code >= 400:
            snippet = (resp.text or "")[:200].strip()
            suffix = f"：{snippet}" if snippet else ""
            raise ServiceError(
                "mcp_http_error",
                f"MCP 服务返回 HTTP {resp.status_code}{suffix}",
                http_status=502,
            )

    def _http_rpc(
        self,
        client: httpx.Client,
        method: str,
        params: dict[str, Any] | None,
        session_id: str | None,
    ) -> tuple[dict[str, Any], str | None]:
        req_id = self._next_id()
        req_headers = {
            **self.base_headers(),
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session_id:
            req_headers["Mcp-Session-Id"] = session_id
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            body["params"] = params
        try:
            resp = self._request_following_redirects(
                client, "POST", self.url, headers=req_headers, json_body=body
            )
        except httpx.HTTPError as exc:
            raise ServiceError("mcp_unreachable", f"连接远程 MCP 服务失败：{exc}", http_status=502) from exc
        self._raise_for_http_error(resp, allow_405_hint=True)

        next_session = (
            resp.headers.get("Mcp-Session-Id")
            or resp.headers.get("mcp-session-id")
            or session_id
        )
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in ctype:
            payload = _parse_sse_jsonrpc(resp.text, req_id)
        else:
            try:
                payload = resp.json()
            except ValueError as exc:
                raise ServiceError(
                    "mcp_protocol_error",
                    "MCP 服务返回的不是合法 JSON 响应。",
                    http_status=502,
                ) from exc
        return _extract_jsonrpc_result(payload, method), next_session

    def _http_notify(self, client: httpx.Client, method: str, session_id: str | None) -> None:
        req_headers = {
            **self.base_headers(),
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session_id:
            req_headers["Mcp-Session-Id"] = session_id
        try:
            self._request_following_redirects(
                client,
                "POST",
                self.url,
                headers=req_headers,
                json_body={"jsonrpc": "2.0", "method": method},
            )
        except httpx.HTTPError:
            pass

    def _sse_open_post_url(
        self,
        stream: httpx.Response,
        events_iter: Iterator[tuple[str, str]],
        base_url: str | None = None,
    ) -> str:
        self._raise_for_http_error(stream)
        for event_name, data in events_iter:
            if event_name == "endpoint" and data.strip():
                # 相对 endpoint 以重定向后的最终 URL 为基准解析；同源判定仍锚定原始 self.url。
                resolved = validate_remote_mcp_url(urljoin(base_url or self.url, data.strip()))
                if not _is_same_origin(self.url, resolved):
                    raise ServiceError(
                        "mcp_protocol_error",
                        "SSE endpoint 事件返回了跨域地址，已按同源安全策略拒绝连接。",
                        http_status=502,
                    )
                return resolved
        raise ServiceError(
            "mcp_protocol_error",
            "SSE 握手未收到 endpoint 事件，无法确定消息上报地址。",
            http_status=502,
        )

    def _sse_rpc(
        self,
        client: httpx.Client,
        events_iter: Iterator[tuple[str, str]],
        post_url: str,
        method: str,
        params: dict[str, Any] | None,
    ) -> dict[str, Any]:
        req_id = self._next_id()
        req_headers = {
            **self.base_headers(),
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            body["params"] = params
        try:
            resp = self._request_following_redirects(
                client, "POST", post_url, headers=req_headers, json_body=body
            )
        except httpx.HTTPError as exc:
            raise ServiceError("mcp_unreachable", f"向 SSE 端点发送消息失败：{exc}", http_status=502) from exc
        self._raise_for_http_error(resp)

        if resp.status_code == 200 and resp.content.strip():
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/event-stream" in ctype:
                return _extract_jsonrpc_result(_parse_sse_jsonrpc(resp.text, req_id), method)
            try:
                inline = resp.json()
                if isinstance(inline, dict) and inline.get("id") == req_id:
                    return _extract_jsonrpc_result(inline, method)
            except ValueError:
                pass

        for event_name, data in events_iter:
            if event_name not in ("", "message"):
                continue
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and payload.get("id") == req_id:
                return _extract_jsonrpc_result(payload, method)
        raise ServiceError(
            "mcp_protocol_error",
            f"SSE 事件流在返回 {method} 应答前已关闭。",
            http_status=502,
        )

    def _sse_notify(self, client: httpx.Client, post_url: str, method: str) -> None:
        req_headers = {
            **self.base_headers(),
            "Content-Type": "application/json",
        }
        try:
            self._request_following_redirects(
                client,
                "POST",
                post_url,
                headers=req_headers,
                json_body={"jsonrpc": "2.0", "method": method},
            )
        except httpx.HTTPError:
            pass

    @staticmethod
    def _initialize_params() -> dict[str, Any]:
        return {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "WHartTest", "version": "3.0.0"},
        }

    def _run_session(self, action: Callable[[Callable[[str, dict[str, Any] | None], dict[str, Any]]], Any]) -> Any:
        with self._open_http_client() as client:
            if self.transport == "HTTP":
                session_id: str | None = None

                def rpc_http(method: str, params: dict[str, Any] | None) -> dict[str, Any]:
                    nonlocal session_id
                    res, session_id = self._http_rpc(client, method, params, session_id)
                    return res

                init_res = rpc_http("initialize", self._initialize_params())
                self._http_notify(client, "notifications/initialized", session_id)
                return init_res, action(rpc_http)

            sse_headers = {
                **self.base_headers(),
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
            }
            try:
                with self._stream_get_following_redirects(
                    client, self.url, headers=sse_headers
                ) as (stream, stream_url):
                    events_iter = _iter_sse_events(stream.iter_lines())
                    post_url = self._sse_open_post_url(stream, events_iter, base_url=stream_url)

                    def rpc_sse(method: str, params: dict[str, Any] | None) -> dict[str, Any]:
                        return self._sse_rpc(client, events_iter, post_url, method, params)

                    init_res = rpc_sse("initialize", self._initialize_params())
                    self._sse_notify(client, post_url, "notifications/initialized")
                    return init_res, action(rpc_sse)
            except httpx.HTTPError as exc:
                raise ServiceError("mcp_unreachable", f"建立 SSE 连接失败：{exc}", http_status=502) from exc

    def discover_tools(self) -> dict[str, Any]:
        """执行完整 MCP 握手并分页拉取远端暴露的工具清单。"""
        t0 = time.perf_counter()

        def _fetch_all_tools(rpc: Callable[[str, dict[str, Any] | None], dict[str, Any]]) -> list[dict[str, Any]]:
            tools: list[dict[str, Any]] = []
            cursor: str | None = None
            seen_cursors: set[str] = set()
            for _ in range(MAX_TOOLS_LIST_PAGES):
                params: dict[str, Any] = {"cursor": cursor} if cursor else {}
                page = rpc("tools/list", params)
                raw_tools = page.get("tools")
                if isinstance(raw_tools, list):
                    for raw in raw_tools:
                        entry = _normalize_tool_entry(raw)
                        if entry is not None:
                            tools.append(entry)
                next_cursor = str(page.get("nextCursor") or "").strip()
                if not next_cursor or next_cursor in seen_cursors:
                    break
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            return tools

        init_res, tools = self._run_session(_fetch_all_tools)
        latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
        return {
            "serverInfo": init_res.get("serverInfo") if isinstance(init_res.get("serverInfo"), dict) else None,
            "protocolVersion": str(init_res.get("protocolVersion") or MCP_PROTOCOL_VERSION),
            "tools": tools,
            "latencyMs": latency_ms,
        }

    def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """调用远端 MCP 服务的指定工具。"""
        t0 = time.perf_counter()
        _, raw_result = self._run_session(
            lambda rpc: rpc(
                "tools/call",
                {"name": tool_name, "arguments": arguments if isinstance(arguments, dict) else {}},
            )
        )
        latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
        output, is_error = format_mcp_tool_result(raw_result)
        return {
            "ok": not is_error,
            "isError": is_error,
            "output": output,
            "raw": raw_result,
            "latencyMs": latency_ms,
        }
