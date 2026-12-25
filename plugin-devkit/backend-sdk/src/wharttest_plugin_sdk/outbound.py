"""Outbound guard and pinned HTTP(S) sender for T1 plugin workers.

T1 workers have no host credentials and no unrestricted network access. A project-scoped plugin
that declares the ``outbound:http`` manifest capability receives the project's outbound target
allowlist in ``_host.outboundTargets`` on every invoke. Every outbound request should go through
this module:

- only ``http`` / ``https`` URLs without embedded credentials are accepted;
- link-local / cloud-metadata, multicast, unspecified and reserved address ranges are refused
  before (and regardless of) the allowlist;
- hostnames resolve up front under a hard timeout; every resolved address must hit an exact
  hostname entry or an IP / CIDR entry of the allowlist, and an empty or missing allowlist denies
  everything (fail-closed);
- the connection is pinned to one of the addresses that were actually checked, so a second DNS
  lookup cannot rebind the target between decision and connect;
- TLS still verifies the real hostname (SNI + certificate) even though the socket connects to
  the pinned address.

Redirects are not followed automatically: callers that follow a ``Location`` must re-check the
next hop through the same client so an open redirect cannot escape the allowlist.
"""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

DEFAULT_TIMEOUT_SECONDS = 15.0
RESOLVE_TIMEOUT_SECONDS = 5.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_URL_CHARS = 8192
MAX_HEADER_VALUE_CHARS = 8192
MAX_BODY_BYTES = 5 * 1024 * 1024

_IP = ipaddress.IPv4Address | ipaddress.IPv6Address
_Net = ipaddress.IPv4Network | ipaddress.IPv6Network

# Hard floor enforced before any allowlist: link-local (cloud metadata lives here), multicast,
# unspecified and reserved 240/4 blocks, plus well-known cloud metadata endpoints.
BLOCKED_NETWORKS: tuple[_Net, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.100.100.200/32"),  # Alibaba Cloud ECS metadata
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
    ipaddress.ip_network("fd00:ec2::254/128"),  # AWS IMDS IPv6
)
# IPv6 ranges whose low 32 bits carry an IPv4 address (compatible, NAT64 well-known, NAT64 local).
_EMBEDDED_LOW32_NETWORKS: tuple[_Net, ...] = (
    ipaddress.ip_network("::/96"),
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)

_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9._~%-]+$")
_CHARSET_RE = re.compile(r'charset\s*=\s*"?([A-Za-z0-9._:-]+)', re.IGNORECASE)


class OutboundError(Exception):
    """Blocked, invalid or failed outbound request surfaced cleanly to the worker."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


@dataclass
class PreparedRequest:
    """A fully rendered request, ready for the wire."""

    method: str
    url: str
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes | None = None


@dataclass(frozen=True)
class Target:
    scheme: str
    hostname: str
    port: int
    path: str
    addresses: tuple[str, ...]
    host_header: str


@dataclass(frozen=True)
class OutboundAllowlist:
    """Compiled project outbound allowlist. ``empty()`` is the default-deny state.

    Entries come from the project policy and are injected by the host (trusted source, never
    taken from the request). Three entry kinds:
    - IP literal (``10.0.0.5``, ``fd12::1``): matches that exact address;
    - CIDR (``10.0.0.0/8``): matches any address inside the network;
    - hostname (``api.example.com``): matches the requested hostname exactly (case-insensitive,
      one optional trailing root dot, no wildcards or suffixes).
    Unparseable entries are dropped here, so a malformed entry can never widen access.
    """

    addresses: frozenset[str] = frozenset()
    networks: tuple[_Net, ...] = ()
    hostnames: frozenset[str] = frozenset()

    def empty(self) -> bool:
        return not (self.addresses or self.networks or self.hostnames)

    def has_ip_entries(self) -> bool:
        return bool(self.addresses or self.networks)


def _normalize_hostname_key(hostname: str) -> str:
    """Canonical comparison key for a hostname: lowercase, no trailing root dot."""
    return hostname.strip().rstrip(".").lower()


def parse_allowlist(entries: Sequence[str] | str | None) -> OutboundAllowlist:
    """Compile raw allowlist entries; anything that does not parse is ignored (fail-closed)."""
    if isinstance(entries, str):
        # A bare string is one entry; iterating it would allowlist every character as a hostname.
        entries = [entries]
    addresses: set[str] = set()
    networks: list[_Net] = []
    hostnames: set[str] = set()
    for raw in entries or ():
        text = str(raw or "").strip()
        if not text:
            continue
        parsed_ip = _parse_ip(text)
        if parsed_ip is not None and "/" not in text:
            # A bare IP literal: canonical string form so equivalent spellings agree.
            addresses.add(str(parsed_ip))
            continue
        try:
            # strict=False: 10.0.0.1/24 means its network (10.0.0.0/24).
            networks.append(ipaddress.ip_network(text, strict=False))
            continue
        except ValueError:
            pass
        if _HOSTNAME_RE.match(text):
            hostnames.add(_normalize_hostname_key(text))
    return OutboundAllowlist(
        addresses=frozenset(addresses),
        networks=tuple(networks),
        hostnames=frozenset(hostnames),
    )


def _parse_ip(text: str) -> _IP | None:
    clean = text.strip().strip("[]")
    if "%" in clean:
        clean = clean.split("%", 1)[0]
    try:
        return ipaddress.ip_address(clean)
    except ValueError:
        return None


def _embedded_ipv4(addr: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address carried inside an IPv6 address, if any (mapped / 6to4 / NAT64 ...)."""
    if addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    if addr.sixtofour is not None:
        return addr.sixtofour
    if addr.is_unspecified or addr.is_loopback:
        # ``::`` and ``::1`` are not "IPv4 0.0.0.x" in disguise.
        return None
    if any(addr in net for net in _EMBEDDED_LOW32_NETWORKS):
        return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    return None


def is_blocked_ip(addr: _IP) -> bool:
    """True when *addr* falls into a network no plugin may talk to regardless of allowlist."""
    if isinstance(addr, ipaddress.IPv6Address):
        embedded = _embedded_ipv4(addr)
        if embedded is not None:
            addr = embedded
    if addr.is_multicast or addr.is_unspecified or addr.is_link_local:
        return True
    return any(addr in net for net in BLOCKED_NETWORKS)


def _allowlist_hits_address(addr: _IP, allowlist: OutboundAllowlist) -> bool:
    if str(addr) in allowlist.addresses:
        return True
    if isinstance(addr, ipaddress.IPv6Address):
        embedded = _embedded_ipv4(addr)
        if embedded is not None:
            # ``::ffff:10.0.0.5`` is ``10.0.0.5`` in disguise: judge it as the IPv4 address the
            # socket will actually open, exactly like the block check does.
            return str(embedded) in allowlist.addresses or any(
                embedded in net for net in allowlist.networks
            )
    return any(addr in net for net in allowlist.networks)


def _target_allowed(
    hostname: str, addresses: tuple[str, ...], allowlist: OutboundAllowlist
) -> bool:
    """The allowlist decision for an already-resolved, already block-checked target.

    - An exact hostname entry is sufficient on its own: the admin named this host, DNS may
      return any of its addresses and all of them belong to it.
    - Otherwise every resolved address must hit an IP / CIDR entry — the connection may pin to
      any one of them, so a single outside address would already be an unlisted target.
    """
    if _normalize_hostname_key(hostname) in allowlist.hostnames:
        return True
    if not addresses:
        return False
    for address in addresses:
        parsed = _parse_ip(address)
        if parsed is None or not _allowlist_hits_address(parsed, allowlist):
            return False
    return True


def _target_not_allowed_error(hostname: str, allowlist: OutboundAllowlist) -> OutboundError:
    if allowlist.empty():
        return OutboundError(
            "target_not_allowed",
            "项目尚未配置出网目标白名单，出网请求默认全部拒绝；"
            "请联系管理员在项目配置的「出网白名单」中添加目标后重试。",
        )
    return OutboundError(
        "target_not_allowed",
        f"目标 {hostname} 不在项目的出网白名单内，已拒绝访问；"
        "请联系管理员在项目配置的「出网白名单」中添加该目标后重试。",
    )


def resolve_host(host: str, port: int, *, timeout: float = RESOLVE_TIMEOUT_SECONDS) -> list[str]:
    """Resolve *host* with a hard time bound (``getaddrinfo`` itself has no timeout)."""
    outcome: dict[str, Any] = {}

    def _run() -> None:
        try:
            infos = socket.getaddrinfo(host, type=socket.SOCK_STREAM, port=port)
        except OSError as exc:
            outcome["error"] = exc
            return
        outcome["addresses"] = list(
            dict.fromkeys(str(info[4][0]) for info in infos if info[4])
        )

    worker = threading.Thread(target=_run, name="wharttest-plugin-sdk-dns", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise OutboundError("dns_error", f"域名 {host} 解析超时。")
    if "error" in outcome:
        raise OutboundError("dns_error", f"域名 {host} 解析失败。")
    return [str(item) for item in outcome.get("addresses") or []]


def _clean_url(url: Any) -> str:
    text = str(url or "").strip()
    if not text:
        raise OutboundError("invalid_url", "请求地址不能为空。")
    if len(text) > MAX_URL_CHARS:
        raise OutboundError("invalid_url", "请求地址过长。")
    if any(ch.isspace() or ord(ch) < 0x20 or ch == "\x7f" for ch in text):
        raise OutboundError("invalid_url", "请求地址包含空白或控制字符。")
    # The request line must stay ASCII: percent-encode anything else, keeping existing escapes.
    return quote(text, safe=":/?#[]@!$&'()*+,;=%~")


def resolve_target(
    url: Any, *, allowed: OutboundAllowlist | Sequence[str] | str | None = ()
) -> Target:
    """Validate *url* and run the outbound guard. Raises :class:`OutboundError` on rejection.

    The project allowlist is judged after — and in addition to — the hard floor: link-local /
    multicast / unspecified / reserved addresses are always ``target_blocked``; everything else
    must hit *allowed* (IP literal, CIDR or exact hostname) or the request is refused with
    ``target_not_allowed``. An empty or missing allowlist denies every target.
    """
    allowlist = allowed if isinstance(allowed, OutboundAllowlist) else parse_allowlist(allowed)
    cleaned = _clean_url(url)
    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise OutboundError("invalid_url", "只允许 http / https 地址。")
    if parts.username is not None or parts.password is not None:
        raise OutboundError("invalid_url", "请求地址中不允许包含用户名或密码。")
    try:
        raw_port = parts.port
    except ValueError as exc:
        raise OutboundError("invalid_url", "请求地址的端口无效。") from exc
    hostname = (parts.hostname or "").strip().rstrip(".")
    if not hostname:
        raise OutboundError("invalid_url", "请求地址缺少主机名。")
    default_port = 443 if scheme == "https" else 80
    port = raw_port or default_port

    literal = _parse_ip(hostname)
    if literal is not None:
        if is_blocked_ip(literal):
            raise OutboundError("target_blocked", f"目标 {hostname} 属于受限网段，已拒绝访问。")
        if not _allowlist_hits_address(literal, allowlist):
            raise _target_not_allowed_error(hostname, allowlist)
        addresses: tuple[str, ...] = (str(literal),)
    else:
        if not _HOSTNAME_RE.match(hostname):
            raise OutboundError("invalid_url", "请求地址的主机名不合法。")
        resolved = resolve_host(hostname, port)
        if not resolved:
            raise OutboundError("dns_error", f"域名 {hostname} 没有解析到任何地址。")
        for address in resolved:
            parsed = _parse_ip(address)
            if parsed is not None and is_blocked_ip(parsed):
                raise OutboundError(
                    "target_blocked",
                    f"目标 {hostname} 解析到受限网段（{address}），已拒绝访问。",
                )
        if not _target_allowed(hostname, tuple(resolved), allowlist):
            raise _target_not_allowed_error(hostname, allowlist)
        addresses = tuple(resolved)

    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    host_header = f"[{hostname}]" if ":" in hostname else hostname
    if port != default_port:
        host_header = f"{host_header}:{port}"
    return Target(scheme, hostname, port, path, addresses, host_header)


def preflight_url(
    url: Any, *, allowed: OutboundAllowlist | Sequence[str] | str | None = ()
) -> dict[str, str] | None:
    """Static, DNS-free verdict for one URL judged against the project allowlist.

    Config-time mirror of :func:`resolve_target` for host-side hints — e.g. warning about a
    project environment's Base URL when it is saved instead of at first send. It never
    touches the network, so it cannot consult DNS: hostname decisions are exact. An
    allowlisted hostname is allowed outright (same rule as :func:`_target_allowed`); any
    other hostname is only reported as ``target_not_listed`` when the allowlist carries
    IP / CIDR entries, because only those could still admit it depending on the addresses
    DNS returns at send time. The runtime guard stays the only authority and this function
    never widens access.

    Returns ``None`` when the target is allowed, or when the URL is malformed in a way
    :func:`resolve_target` would refuse with ``invalid_url`` anyway (callers surface that
    separately). Otherwise ``{"code": ..., "host": ...}``:

    - ``target_blocked``: the host is a literal in a range no allowlist entry can open;
    - ``target_not_allowed``: deterministic denial — no hostname entry and no IP entries;
    - ``target_not_listed``: hostname absent from an allowlist that carries IP / CIDR
      entries; admission depends on where DNS resolves it at send time.
    """
    allowlist = allowed if isinstance(allowed, OutboundAllowlist) else parse_allowlist(allowed)
    text = str(url or "").strip()
    if not text or len(text) > MAX_URL_CHARS:
        return None
    try:
        parts = urlsplit(text)
        _ = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or parts.username or parts.password:
        return None
    hostname = (parts.hostname or "").strip().rstrip(".")
    if not hostname:
        return None
    literal = _parse_ip(hostname)
    if literal is not None:
        if is_blocked_ip(literal):
            return {"code": "target_blocked", "host": hostname}
        if not _allowlist_hits_address(literal, allowlist):
            return {"code": "target_not_allowed", "host": hostname}
        return None
    if not _HOSTNAME_RE.match(hostname):
        return None
    if _normalize_hostname_key(hostname) in allowlist.hostnames:
        return None
    if allowlist.has_ip_entries():
        return {"code": "target_not_listed", "host": hostname}
    return {"code": "target_not_allowed", "host": hostname}


# ---------- sender ----------


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, target: Target, address: str, timeout: float) -> None:
        super().__init__(target.hostname, target.port, timeout=timeout)
        self._address = address

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._address, self.port), self.timeout, self.source_address
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self, target: Target, address: str, timeout: float, context: ssl.SSLContext
    ) -> None:
        super().__init__(target.hostname, target.port, timeout=timeout, context=context)
        self._address = address

    def connect(self) -> None:
        # Connect to the checked address but keep the real hostname for SNI and the cert check.
        sock = socket.create_connection(
            (self._address, self.port), self.timeout, self.source_address
        )
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


_TLS_CONTEXTS: dict[bool, ssl.SSLContext] = {}


def _tls_context(insecure_skip_verify: bool) -> ssl.SSLContext:
    context = _TLS_CONTEXTS.get(insecure_skip_verify)
    if context is None:
        context = ssl.create_default_context()
        if insecure_skip_verify:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        _TLS_CONTEXTS[insecure_skip_verify] = context
    return context


def _validated_headers(headers: list[tuple[str, str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_name, raw_value in headers:
        name = str(raw_name or "").strip()
        value = "" if raw_value is None else str(raw_value)
        if not name:
            continue
        if not _TOKEN_RE.match(name):
            raise OutboundError("request_error", f"请求头名称不合法：{name[:40]}")
        if any(ch in value for ch in ("\r", "\n", "\x00")):
            # Never let a rendered value break out of its own header line.
            raise OutboundError("request_error", f"请求头 {name[:40]} 的值包含换行或控制字符。")
        if len(value) > MAX_HEADER_VALUE_CHARS:
            raise OutboundError("request_error", f"请求头 {name[:40]} 的值过长。")
        try:
            value.encode("latin-1")
        except UnicodeEncodeError as exc:
            raise OutboundError(
                "request_error", f"请求头 {name[:40]} 的值包含无法编码的字符。"
            ) from exc
        out[name] = value
    return out


def _timeout_error(timeout: float) -> OutboundError:
    return OutboundError("timeout", f"请求超时（超过 {timeout:g} 秒）。")


def _arm(sock: socket.socket, deadline: float, timeout: float) -> None:
    """Shrink the socket timeout to what is left of the total request budget."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _timeout_error(timeout)
    sock.settimeout(remaining)


def _transport_error(exc: BaseException, timeout: float) -> OutboundError:
    if isinstance(exc, OutboundError):
        return exc
    if isinstance(exc, TimeoutError):
        return _timeout_error(timeout)
    if isinstance(exc, ssl.SSLCertVerificationError):
        detail = exc.verify_message or "证书无效"
        return OutboundError("tls_error", f"TLS 证书校验失败：{detail}")
    if isinstance(exc, ssl.SSLError):
        return OutboundError("tls_error", f"TLS 握手失败：{exc.reason or type(exc).__name__}")
    if isinstance(exc, http.client.IncompleteRead):
        return OutboundError("response_error", "响应不完整（连接提前关闭）。")
    if isinstance(exc, http.client.HTTPException):
        return OutboundError("response_error", f"目标返回了无法解析的响应（{type(exc).__name__}）。")
    if isinstance(exc, OSError):
        return OutboundError(
            "connect_error", f"无法连接到目标：{exc.strerror or type(exc).__name__}。"
        )
    return OutboundError("send_error", f"发送失败：{type(exc).__name__}。")


def _connect(
    target: Target, deadline: float, *, timeout: float, insecure: bool
) -> http.client.HTTPConnection:
    last_error: BaseException | None = None
    for address in target.addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _timeout_error(timeout)
        if target.scheme == "https":
            conn: http.client.HTTPConnection = _PinnedHTTPSConnection(
                target, address, remaining, _tls_context(insecure)
            )
        else:
            conn = _PinnedHTTPConnection(target, address, remaining)
        try:
            conn.connect()
            return conn
        except (OSError, http.client.HTTPException) as exc:
            last_error = exc
            conn.close()
    if last_error is None:  # pragma: no cover - resolve_target always yields an address
        raise OutboundError("connect_error", "目标没有可连接的地址。")
    raise _transport_error(last_error, timeout)


def _read_body(
    response: http.client.HTTPResponse,
    sock: socket.socket,
    deadline: float,
    timeout: float,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> tuple[bytes, str | None]:
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining > 0:
        try:
            _arm(sock, deadline, timeout)
        except OutboundError as exc:
            return b"".join(chunks), exc.message
        except OSError:
            # The response object already closed the socket: the body is complete.
            break
        try:
            chunk = response.read1(min(65536, remaining))
        except (OSError, http.client.HTTPException) as exc:
            return b"".join(chunks), _transport_error(exc, timeout).message
        if not chunk:
            # read1() reports a peer that closed before delivering the announced Content-Length
            # as a plain EOF instead of IncompleteRead; response.length still holds what the
            # response owed. Chunked and EOF-delimited responses leave it None.
            if response.length:
                return b"".join(chunks), "响应不完整（连接提前关闭）。"
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks), None


def _decompress(
    raw: bytes,
    encoding: str,
    input_truncated: bool,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> tuple[bytes, bool]:
    """Best-effort gzip / deflate decoding under the same output ceiling as the raw read."""
    enc = encoding.strip().lower()
    if enc not in ("gzip", "x-gzip", "deflate"):
        return raw, input_truncated
    candidates = (zlib.MAX_WBITS, -zlib.MAX_WBITS) if enc == "deflate" else (16 + zlib.MAX_WBITS,)
    for wbits in candidates:
        engine = zlib.decompressobj(wbits)
        try:
            out = engine.decompress(raw, max_bytes + 1)
        except zlib.error:
            continue
        truncated = input_truncated or len(out) > max_bytes or bool(engine.unconsumed_tail)
        return out[:max_bytes], truncated
    return b"", True


def _charset(content_type: str) -> str:
    match = _CHARSET_RE.search(content_type or "")
    charset = (match.group(1) if match else "utf-8") or "utf-8"
    try:
        b"".decode(charset)
    except LookupError:
        return "utf-8"
    return charset


def _response_headers(response: http.client.HTTPResponse) -> dict[str, str]:
    merged: dict[str, str] = {}
    lowered: dict[str, str] = {}
    for raw_name, raw_value in response.getheaders():
        name = raw_name.strip()
        existing = lowered.get(name.lower())
        if existing is not None:
            merged[existing] = f"{merged[existing]}, {raw_value}"
        else:
            merged[name] = raw_value
            lowered[name.lower()] = name
    return merged


def send(
    request: PreparedRequest,
    *,
    allowed_targets: OutboundAllowlist | Sequence[str] | str | None = (),
    insecure_skip_verify: bool = False,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
    with_raw_body: bool = False,
) -> dict[str, Any]:
    """Send one request and return the raw outcome.

    *allowed_targets* is the project outbound allowlist: raw entries or a precompiled
    :class:`OutboundAllowlist` from ``_host.outboundTargets``. The default (absent or empty)
    denies every target — a caller that forgets to pass it can never open the net.

    Raises :class:`OutboundError` whenever there is no response: ``invalid_url``,
    ``target_blocked``, ``target_not_allowed``, ``dns_error``, ``request_error``, ``timeout``,
    ``tls_error``, ``connect_error``. A response that arrives is always returned, even when
    reading its body stops early — ``error`` then carries the reason and ``size`` / ``body``
    what was read. ``with_raw_body`` adds ``bodyBytes`` with the decoded body as bytes.
    """
    target = resolve_target(request.url, allowed=allowed_targets)
    payload = request.body or b""
    if len(payload) > MAX_BODY_BYTES:
        raise OutboundError("request_error", "请求体过大（上限 5 MB）。")
    headers = _validated_headers(request.headers)
    if not any(name.lower() == "host" for name in headers):
        headers["Host"] = target.host_header

    started = time.perf_counter()
    deadline = time.monotonic() + timeout
    conn = _connect(target, deadline, timeout=timeout, insecure=insecure_skip_verify)
    try:
        sock = conn.sock
        if sock is None:  # pragma: no cover - defensive: connect() always sets a socket
            raise OutboundError("connect_error", "连接未建立。")
        _arm(sock, deadline, timeout)
        conn.putrequest(request.method, target.path, skip_host=True)
        for name, value in headers.items():
            conn.putheader(name, value)
        has_length = any(name.lower() == "content-length" for name in headers)
        if (payload or request.method in ("POST", "PUT", "PATCH")) and not has_length:
            # An empty-bodied POST still announces its length (some servers send 411).
            conn.putheader("Content-Length", str(len(payload)))
        conn.endheaders()
        for offset in range(0, len(payload), 256 * 1024):
            _arm(sock, deadline, timeout)
            conn.send(payload[offset : offset + 256 * 1024])
        _arm(sock, deadline, timeout)
        response = conn.getresponse()
    except (OSError, http.client.HTTPException, ValueError) as exc:
        conn.close()
        raise _transport_error(exc, timeout) from exc

    try:
        raw, read_error = _read_body(response, sock, deadline, timeout, max_response_bytes)
        truncated = len(raw) > max_response_bytes
        raw = raw[:max_response_bytes]
        encoding = next((v for k, v in response.getheaders() if k.lower() == "content-encoding"), "")
        content_type = next((v for k, v in response.getheaders() if k.lower() == "content-type"), "")
        raw, truncated = _decompress(raw, encoding, truncated, max_response_bytes)
        result: dict[str, Any] = {
            "statusCode": response.status,
            "statusText": response.reason or "",
            "durationMs": max(0, round((time.perf_counter() - started) * 1000)),
            "size": len(raw),
            "headers": _response_headers(response),
            "body": raw.decode(_charset(content_type), errors="replace"),
            "truncated": truncated or bool(read_error),
            "contentType": content_type,
            "error": read_error,
        }
        if with_raw_body:
            result["bodyBytes"] = raw
        return result
    finally:
        response.close()
        conn.close()


class OutboundClient:
    """Convenience client bound to one project allowlist and default request options.

    ``OutboundClient.from_host(ctx.host)`` or ``ctx.outbound`` uses the allowlist the host
    injected for the current call. An absent / empty allowlist denies every target.
    """

    def __init__(
        self,
        allowed: OutboundAllowlist | Sequence[str] | str | None = (),
        *,
        insecure_skip_verify: bool = False,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self.allowlist = allowed if isinstance(allowed, OutboundAllowlist) else parse_allowlist(allowed)
        self.insecure_skip_verify = bool(insecure_skip_verify)
        self.timeout = float(timeout)
        self.max_response_bytes = max(0, int(max_response_bytes))

    @classmethod
    def from_host(cls, host: Any, **kwargs: Any) -> OutboundClient:
        """Build a client from a :class:`HostContext` (duck-typed: needs outbound_allowlist)."""
        return cls(host.outbound_allowlist, **kwargs)

    def check_url(self, url: str) -> Target:
        """Validate *url* against the hard floor and allowlist without sending a request."""
        return resolve_target(url, allowed=self.allowlist)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
        body: bytes | str | None = None,
        timeout: float | None = None,
        max_response_bytes: int | None = None,
        with_raw_body: bool = False,
    ) -> dict[str, Any]:
        """Send one HTTP request through the guard; redirects are returned, not followed."""
        if headers is None:
            pairs: list[tuple[str, str]] = []
        elif isinstance(headers, Mapping):
            pairs = [(str(name), str(value)) for name, value in headers.items()]
        else:
            pairs = [(str(name), str(value)) for name, value in headers]
        if isinstance(body, str):
            payload: bytes | None = body.encode("utf-8")
        elif body is None:
            payload = None
        else:
            payload = bytes(body)
        prepared = PreparedRequest(str(method or "GET").upper(), str(url), pairs, payload)
        return send(
            prepared,
            allowed_targets=self.allowlist,
            insecure_skip_verify=self.insecure_skip_verify,
            timeout=self.timeout if timeout is None else float(timeout),
            max_response_bytes=(
                self.max_response_bytes
                if max_response_bytes is None
                else max(0, int(max_response_bytes))
            ),
            with_raw_body=with_raw_body,
        )
