"""Outbound URL and target network guard for the WHartTest UI Automation plugin.

Every URL navigated to or inspected by Playwright goes through this guard — the navigation
target in ``validate_url``, every page-initiated request in the ``context.route`` handler,
and *every* connection the browser opens (server-redirect hops, WebSocket handshakes,
subresources) in the local enforcing proxy (``outbound_proxy.py``): Chromium never fires
request interception for the follow-up request of a 301/302/307/308 redirect and
``page.route`` does not match ``ws://`` / ``wss://``, so the proxy is the enforcement point
that closes those gaps (WHTEST-1060 / WHTEST-1061).
- Only ``http://`` / ``https://`` navigation targets are permitted (rejects ``file://``,
  ``javascript:``, ``data:``, ``chrome://``, ``ftp://``, and URLs with embedded userinfo);
  the subrequest/proxy predicate additionally understands ``ws://`` / ``wss://``.
- Resolves hostnames up front with a bounded timeout and rejects cloud metadata / link-local,
  multicast, unspecified, and reserved IP ranges (including IPv6-embedded IPv4 forms).
- Targets are whitelisted per project (WHTEST-948, the same semantics as api-testing /
  WHTEST-826): the host injects the project's outbound allowlist via ``_host.outboundTargets``
  (admin-maintained, trusted source) and every target must hit it — an empty or missing
  allowlist denies everything (fail-closed). Intranet and loopback addresses are reachable
  only when the project whitelist says so; they have no exemption of their own.
- Every refusal is observable (WHTEST-1062): ``OutboundBlockLog`` records redacted URLs
  deduplicated per host, echoes the first refusal per host to stderr, and feeds the
  ``blockedRequests`` field of step/case results plus the admin guidance in failure messages.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

from redact import redact_url

MAX_URL_CHARS = 8192
RESOLVE_TIMEOUT_SECONDS = 5.0
# Subrequest / proxy lookups get a much shorter budget than the navigation target: a page
# pulling dozens of third-party resources must not pay the full timeout per host, and a
# timed-out lookup is treated as a refusal (fail-closed), never as an allowance (WHTEST-1063).
SUBREQUEST_RESOLVE_TIMEOUT_SECONDS = 1.0
# Failed lookups are cached for this long so every resource of the same unreachable host
# reuses one refusal instead of waiting out the timeout again (WHTEST-1063).
DNS_NEGATIVE_TTL_SECONDS = 30.0

_IP = ipaddress.IPv4Address | ipaddress.IPv6Address
_Net = ipaddress.IPv4Network | ipaddress.IPv6Network

BLOCKED_NETWORKS: tuple[_Net, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),  # Alibaba Cloud ECS metadata
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
    ipaddress.ip_network("fd00:ec2::254/128"),  # AWS IMDS IPv6
)

_EMBEDDED_LOW32_NETWORKS: tuple[_Net, ...] = (
    ipaddress.ip_network("::/96"),
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)

_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9._~%-]+$")
# Well-known cloud metadata hostnames, refused before any DNS lookup in the subrequest guard.
_METADATA_HOSTNAMES = frozenset({"metadata.google.internal", "metadata", "instance-data"})


class OutboundError(Exception):
    """Blocked or malformed navigation target surfaced cleanly to the worker."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class CheckedUrl:
    url: str
    scheme: str
    hostname: str
    port: int
    addresses: tuple[str, ...]


@dataclass(frozen=True)
class OutboundAllowlist:
    """Compiled project outbound whitelist. ``empty()`` is the default-deny state.

    Entries come from the project policy (admin-maintained, injected by the host — never
    taken from the request). Three entry kinds:
    - IP literal (``10.0.0.5``, ``fd12::1``): matches that exact address;
    - CIDR (``10.0.0.0/8``): matches any address inside the network;
    - hostname (``api.example.com``): matches the requested hostname exactly
      (case-insensitive, one optional trailing root dot, no wildcards/suffixes).
    Unparseable entries are dropped here, so a malformed entry can never widen access.
    """

    addresses: frozenset[str] = frozenset()
    networks: tuple[_Net, ...] = ()
    hostnames: frozenset[str] = frozenset()

    def empty(self) -> bool:
        return not (self.addresses or self.networks or self.hostnames)

    def has_ip_entries(self) -> bool:
        return bool(self.addresses or self.networks)


def _parse_ip(text: str) -> _IP | None:
    clean = text.strip().strip("[]")
    if "%" in clean:
        clean = clean.split("%", 1)[0]
    try:
        return ipaddress.ip_address(clean)
    except ValueError:
        return None


def _embedded_ipv4(addr: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    if addr.sixtofour is not None:
        return addr.sixtofour
    if addr.is_unspecified or addr.is_loopback:
        return None
    if any(addr in net for net in _EMBEDDED_LOW32_NETWORKS):
        return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    return None


def is_blocked_ip(addr: _IP) -> bool:
    """True when ``addr`` falls into a forbidden network (metadata / link-local / multicast / reserved)."""
    if isinstance(addr, ipaddress.IPv6Address):
        embedded = _embedded_ipv4(addr)
        if embedded is not None:
            addr = embedded
    if addr.is_multicast or addr.is_unspecified or addr.is_link_local:
        return True
    return any(addr in net for net in BLOCKED_NETWORKS)


# ---------- project allowlist (WHTEST-948) ----------


def _normalize_hostname_key(hostname: str) -> str:
    """Canonical comparison key for a whitelist/URL hostname: lowercase, no trailing root dot."""
    return hostname.strip().rstrip(".").lower()


def parse_allowlist(entries: Sequence[str] | None) -> OutboundAllowlist:
    """Compile raw whitelist entries; anything that does not parse is ignored (fail-closed)."""
    addresses: set[str] = set()
    networks: list[_Net] = []
    hostnames: set[str] = set()
    for raw in entries or ():
        text = str(raw or "").strip()
        if not text:
            continue
        parsed_ip = _parse_ip(text)
        if parsed_ip is not None and "/" not in text:
            # A bare IP literal: canonical string form so ``::ffff:a9fe:a9fe`` spellings agree.
            addresses.add(str(parsed_ip))
            continue
        try:
            # strict=False: ``10.0.0.1/24`` means its network (``10.0.0.0/24``).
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


def _allowlist_hits_address(addr: _IP, allowlist: OutboundAllowlist) -> bool:
    if str(addr) in allowlist.addresses:
        return True
    if isinstance(addr, ipaddress.IPv6Address):
        embedded = _embedded_ipv4(addr)
        if embedded is not None:
            # ``::ffff:10.0.0.5`` is ``10.0.0.5`` in disguise: judge it as the IPv4 address
            # Chromium will actually connect to, exactly like the block check does.
            return str(embedded) in allowlist.addresses or any(
                embedded in net for net in allowlist.networks
            )
    return any(addr in net for net in allowlist.networks)


def _target_allowed(hostname: str, addresses: tuple[str, ...], allowlist: OutboundAllowlist) -> bool:
    """The whitelist decision for an already-resolved, already block-checked target.

    - An exact hostname entry is sufficient on its own: the admin named this host, DNS may
      return any of its addresses (round-robin, IPv4+IPv6) and all of them belong to it.
    - Otherwise every resolved address must hit an IP/CIDR entry: the browser may connect to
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
            "项目尚未配置出网目标白名单，浏览器访问默认全部拒绝；"
            "请联系管理员在项目配置的「出网白名单」中添加目标后重试。",
        )
    return OutboundError(
        "target_not_allowed",
        f"目标 {hostname} 不在项目的出网白名单内，已拒绝访问；"
        "请联系管理员在项目配置的「出网白名单」中添加该目标后重试。",
    )


def resolve_host(host: str, port: int, *, timeout: float = RESOLVE_TIMEOUT_SECONDS) -> list[str]:
    """Resolve ``host`` with a hard timeout."""
    outcome: dict[str, Any] = {}

    def _run() -> None:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            outcome["error"] = exc
            return
        outcome["addresses"] = list(dict.fromkeys(str(info[4][0]) for info in infos if info[4]))

    worker = threading.Thread(target=_run, name="ui-automation-dns", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise OutboundError("dns_error", f"域名 {host} 解析超时。")
    if "error" in outcome:
        raise OutboundError("dns_error", f"域名 {host} 解析失败。")
    return [str(item) for item in outcome.get("addresses") or []]


def combine_url(target: str, base_url: str = "") -> str:
    """Resolve relative paths against an environment base URL."""
    raw = str(target or "").strip()
    base = str(base_url or "").strip()
    if not raw:
        if not base:
            raise OutboundError("invalid_url", "目标地址不能为空。")
        return base
    if "://" in raw or raw.startswith(("javascript:", "data:", "file:", "chrome:", "about:")):
        return raw
    if not base:
        raise OutboundError("invalid_url", "相对路径需要配置环境的 Base URL，或请填写完整 http(s):// 地址。")
    return urljoin(base.rstrip("/") + "/", raw.lstrip("/")) if not raw.startswith("/") else urljoin(base, raw)


def validate_url(
    url: Any,
    *,
    base_url: str = "",
    resolve_dns: bool = True,
    allowed: OutboundAllowlist | Sequence[str] | None = (),
) -> CheckedUrl:
    """Validate URL scheme/syntax, enforce the outbound IP blocklist, then the project allowlist.

    ``allowed`` is the project outbound whitelist (WHTEST-948): raw entries or a precompiled
    ``OutboundAllowlist`` from ``_host.outboundTargets``. The default (absent or empty) denies
    every target — a caller that forgets to pass it can never open the net. The decision order
    is the same as api-testing: hard floor (``target_blocked``) first and regardless of any
    entry, then the whitelist (``target_not_allowed``): an exact hostname entry is enough,
    otherwise every resolved address must land in an IP / CIDR entry. Without DNS resolution
    only a hostname entry can admit a hostname target.
    """
    allowlist = allowed if isinstance(allowed, OutboundAllowlist) else parse_allowlist(allowed)
    combined = combine_url(str(url or ""), base_url)
    if len(combined) > MAX_URL_CHARS:
        raise OutboundError("invalid_url", "目标地址过长。")
    if any(ch.isspace() or ord(ch) < 0x20 or ch == "\x7f" for ch in combined):
        raise OutboundError("invalid_url", "目标地址包含空白或控制字符。")
    cleaned = quote(combined, safe=":/?#[]@!$&'()*+,;=%~")
    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise OutboundError("invalid_url", "仅允许访问 http:// 或 https:// 地址。")
    if parts.username is not None or parts.password is not None:
        raise OutboundError("invalid_url", "目标地址不允许内嵌用户名或密码，请使用环境变量配置。")
    try:
        raw_port = parts.port
    except ValueError as exc:
        raise OutboundError("invalid_url", "目标地址端口无效。") from exc
    hostname = (parts.hostname or "").strip().rstrip(".")
    if not hostname:
        raise OutboundError("invalid_url", "目标地址缺少主机名。")
    port = raw_port or (443 if scheme == "https" else 80)

    literal = _parse_ip(hostname)
    if literal is not None:
        if is_blocked_ip(literal):
            raise OutboundError("target_blocked", f"目标 {hostname} 属于受限网段，已拒绝访问。")
        if not _allowlist_hits_address(literal, allowlist):
            raise _target_not_allowed_error(hostname, allowlist)
        addresses: tuple[str, ...] = (str(literal),)
    else:
        if not _HOSTNAME_RE.match(hostname):
            raise OutboundError("invalid_url", "目标地址主机名不合法。")
        resolved: list[str] = []
        if resolve_dns:
            resolved = resolve_host(hostname, port)
            if not resolved:
                raise OutboundError("dns_error", f"域名 {hostname} 未解析到任何地址。")
            for addr_str in resolved:
                parsed = _parse_ip(addr_str)
                if parsed is not None and is_blocked_ip(parsed):
                    raise OutboundError(
                        "target_blocked",
                        f"目标 {hostname} 解析到受限网段（{addr_str}），已拒绝访问。",
                    )
        if not _target_allowed(hostname, tuple(resolved), allowlist):
            raise _target_not_allowed_error(hostname, allowlist)
        addresses = tuple(resolved)
    return CheckedUrl(url=cleaned, scheme=scheme, hostname=hostname, port=port, addresses=addresses)


def _subrequest_allowed(
    url: str,
    allowlist: OutboundAllowlist,
    resolve: Callable[[str, int], list[str]] = resolve_host,
) -> bool:
    """One browser-request decision: hard floor, then the project allowlist.

    A hostname without an exact hostname entry is resolved here and must land entirely in
    IP / CIDR entries — the same rule ``validate_url`` applies to the navigation target, so a
    redirect or subresource can never reach a host the whitelist would refuse up front.
    ``ws://`` / ``wss://`` are judged by the same host rules (WHTEST-1061); ``data:`` /
    ``blob:`` / ``about:`` never leave the browser and stay allowed.
    """
    raw = str(url or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if low.startswith(("data:", "blob:", "about:")):
        return True
    scheme = low.split(":", 1)[0]
    if scheme not in ("http", "https", "ws", "wss"):
        return False
    try:
        parts = urlsplit(raw)
        port = parts.port or (443 if scheme in ("https", "wss") else 80)
    except ValueError:
        return False
    hostname = (parts.hostname or "").strip().rstrip(".")
    if not hostname:
        return False
    literal = _parse_ip(hostname)
    if literal is not None:
        if is_blocked_ip(literal):
            return False
        return _allowlist_hits_address(literal, allowlist)
    # Fast-reject well-known metadata hostnames even before DNS.
    if hostname.lower() in _METADATA_HOSTNAMES:
        return False
    if _normalize_hostname_key(hostname) in allowlist.hostnames:
        return True
    if not allowlist.has_ip_entries():
        # No IP / CIDR entry an answer could match: skip the lookup, deny.
        return False
    try:
        addresses = tuple(resolve(hostname, port))
    except OutboundError:
        return False
    if not addresses:
        return False
    for address in addresses:
        parsed = _parse_ip(address)
        if parsed is not None and is_blocked_ip(parsed):
            return False
    return _target_allowed(hostname, addresses, allowlist)


def is_allowed_subrequest(
    url: str, *, allowed: OutboundAllowlist | Sequence[str] | None = ()
) -> bool:
    """One-off browser-request decision without the DNS cache.

    The browser engine wires ``SubrequestGuard`` (same decision, answers cached for the
    lifetime of one browser context); this is the uncached form for callers and tests.
    """
    allowlist = allowed if isinstance(allowed, OutboundAllowlist) else parse_allowlist(allowed)
    return _subrequest_allowed(url, allowlist)


def refusal_reason(url: str) -> str:
    """Coarse refusal reason for the block log: hard floor vs whitelist miss."""
    try:
        hostname = (urlsplit(str(url or "")).hostname or "").strip().rstrip(".")
    except ValueError:
        return "invalid_url"
    if not hostname:
        return "invalid_url"
    literal = _parse_ip(hostname)
    if literal is not None and is_blocked_ip(literal):
        return "target_blocked"
    if hostname.lower() in _METADATA_HOSTNAMES:
        return "target_blocked"
    return "target_not_allowed"


def proxy_connect_addresses(
    hostname: str,
    port: int,
    allowlist: OutboundAllowlist,
    resolve: Callable[[str, int], list[str]] = resolve_host,
) -> tuple[tuple[str, ...], str]:
    """Allowlist decision for the enforcing proxy, with the addresses it may connect to.

    Unlike the route predicate, the proxy opens the upstream socket itself, so it needs the
    resolved addresses; connecting to the *checked* addresses (instead of letting the browser
    resolve again) also closes the DNS-rebinding gap between decision and connection. The
    hard floor applies to every resolved address even when a hostname entry admits the host,
    exactly like ``validate_url``. Returns ``(addresses, reason)``; empty addresses refuse.
    """
    host = str(hostname or "").strip().rstrip(".")
    if not host:
        return (), "invalid_url"
    literal = _parse_ip(host)
    if literal is not None:
        if is_blocked_ip(literal):
            return (), "target_blocked"
        if not _allowlist_hits_address(literal, allowlist):
            return (), "target_not_allowed"
        return (str(literal),), "ok"
    if host.lower() in _METADATA_HOSTNAMES:
        return (), "target_blocked"
    try:
        addresses = tuple(resolve(host, port))
    except OutboundError:
        return (), "dns_error"
    if not addresses:
        return (), "dns_error"
    for addr in addresses:
        parsed = _parse_ip(addr)
        if parsed is not None and is_blocked_ip(parsed):
            return (), "target_blocked"
    if not _target_allowed(host, addresses, allowlist):
        return (), "target_not_allowed"
    return addresses, "ok"


class SubrequestGuard:
    """``page.route`` / proxy predicate (hard floor + project allowlist) with a DNS cache.

    Chromium resolves hostnames again on its own, but the whitelist decision is made here, so
    hostnames without a hostname entry are resolved with a bounded lookup. One guard is shared
    by every context and the enforcing proxy of a whole engine session (one run or one URL
    inspection), so a page pulling dozens of resources from one host pays for a single lookup
    and the policy judged is the one injected when the run started (WHTEST-1063).

    Cache rules (WHTEST-1063):
    - successes live for the guard's lifetime (the allowlist is fixed for the session);
    - failures / timeouts are *also* cached, for a short TTL — in a slow / no-DNS environment
      every resource of an unreachable host otherwise waits out the full timeout again and
      ``goto`` dies on a deadline that has nothing to do with the whitelist;
    - lookups use the short subrequest timeout, and concurrent requests for the same host
      share one in-flight lookup instead of each starting its own.
    A cached failure is a refusal: nothing here can widen access.
    """

    def __init__(
        self,
        allowed: OutboundAllowlist | Sequence[str] | None = (),
        *,
        resolve_timeout: float = SUBREQUEST_RESOLVE_TIMEOUT_SECONDS,
        negative_ttl: float = DNS_NEGATIVE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._allowlist = (
            allowed if isinstance(allowed, OutboundAllowlist) else parse_allowlist(allowed)
        )
        self._resolve_timeout = max(0.05, float(resolve_timeout))
        self._negative_ttl = max(0.0, float(negative_ttl))
        self._clock = clock
        self._lock = threading.Lock()
        self._resolved: dict[tuple[str, int], list[str]] = {}
        self._failed_until: dict[tuple[str, int], float] = {}
        self._inflight: dict[tuple[str, int], threading.Event] = {}

    def allows(self, url: str) -> bool:
        return _subrequest_allowed(url, self._allowlist, self.resolve_cached)

    def resolve_cached(self, hostname: str, port: int) -> list[str]:
        """Bounded DNS lookup cached for the session lifetime (shared with the proxy).

        Raises ``OutboundError`` on failure / timeout — immediately, from the negative cache,
        while a previous refusal is still fresh.
        """
        key = (hostname, port)
        while True:
            with self._lock:
                cached = self._resolved.get(key)
                if cached is not None:
                    return cached
                failed_until = self._failed_until.get(key)
                if failed_until is not None:
                    if self._clock() < failed_until:
                        raise OutboundError("dns_error", f"域名 {hostname} 解析失败。")
                    del self._failed_until[key]
                event = self._inflight.get(key)
                leader = event is None
                if leader:
                    event = threading.Event()
                    self._inflight[key] = event
            if not leader:
                # Another request is already resolving this host: wait for its answer instead
                # of paying a second timeout. Bounded — the leader always settles within its
                # own resolve timeout; if it somehow does not, refuse (fail-closed).
                assert event is not None
                if not event.wait(self._resolve_timeout + 2.0):
                    raise OutboundError("dns_error", f"域名 {hostname} 解析等待超时。")
                continue
            assert event is not None
            try:
                try:
                    addresses = resolve_host(hostname, port, timeout=self._resolve_timeout)
                except OutboundError:
                    with self._lock:
                        self._failed_until[key] = self._clock() + self._negative_ttl
                    raise
                with self._lock:
                    self._resolved[key] = addresses
            finally:
                with self._lock:
                    self._inflight.pop(key, None)
                event.set()
            return addresses


class OutboundBlockLog:
    """Thread-safe observability for outbound guard refusals (WHTEST-1062).

    Shared by the ``context.route`` handler and the enforcing proxy (which runs on its own
    threads). Records redacted URLs deduplicated per host, bounded in size; the first refusal
    per host also goes to stderr so operators see it in the worker log. Steps and cases take
    a ``marker()`` before they run and attach ``blocks_since(marker)`` afterwards, so a
    failure message can name exactly the hosts the admin needs to whitelist.

    Chromium's own background telemetry (component update / safe browsing / optimization
    guide / signin / autofill endpoints) also hits the proxy and is refused like everything
    else, but it is not page content: proxy refusals to the well-known endpoints below are
    classified as background and kept out of the user-facing step/case feedback (they appear in
    stderr). Page-initiated requests to the same hosts are refused *and* reported by the
    route guard, so a test that really needs one of them still gets the whitelist hint.
    Classification never affects enforcement — every refusal is fail-closed regardless.
    """

    MAX_HOSTS = 100
    _HINT_HOST_LIMIT = 8
    _SEQ_HISTORY = 200
    _BACKGROUND_HOSTS = frozenset({
        "www.google.com",
        "accounts.google.com",
        "android.clients.google.com",
        "clients2.google.com",
        "clients4.google.com",
        "safebrowsingohttpgateway.googleapis.com",
        "safebrowsing.googleapis.com",
        "content-autofill.googleapis.com",
        "optimizationguide-pa.googleapis.com",
        "update.googleapis.com",
        "dl.google.com",
        "redirector.gvt1.com",
        "edgedl.me.gvt1.com",
    })

    def __init__(self, secrets: Collection[str] = ()) -> None:
        self._secrets = tuple(secrets)
        self._lock = threading.Lock()
        self._seq = 0
        self._hosts: dict[str, dict[str, Any]] = {}
        self._overflow = 0

    def record(self, url: str, *, reason: str = "target_not_allowed", source: str = "route") -> None:
        """Record one refusal; ``source`` is ``route`` (page request) or ``proxy`` (connection)."""
        redacted = redact_url(str(url or ""), self._secrets)
        host = _block_host_key(redacted)
        background = source == "proxy" and host in self._BACKGROUND_HOSTS
        with self._lock:
            self._seq += 1
            entry = self._hosts.get(host)
            if entry is None:
                if len(self._hosts) >= self.MAX_HOSTS:
                    self._overflow += 1
                    return
                entry = {
                    "host": host,
                    "url": redacted[:500],
                    "reason": reason,
                    "source": source,
                    "count": 0,
                    "firstSeq": self._seq,
                    "seqs": deque(maxlen=self._SEQ_HISTORY),
                }
                self._hosts[host] = entry
                print(
                    f"[ui-automation] 出网拦截（{reason}）：{redacted[:500]}",
                    file=sys.stderr,
                    flush=True,
                )
            entry["count"] += 1
            entry["lastSeq"] = self._seq
            if not background:
                # Only page-relevant refusals enter the window history; a later route-guard
                # refusal of the same host makes it visible again (page content needs it).
                entry["seqs"].append(self._seq)

    def marker(self) -> int:
        with self._lock:
            return self._seq

    def blocks_since(self, marker: int) -> list[dict[str, Any]]:
        """Page-relevant refusals inside the window after ``marker``, oldest first.

        ``count`` is the number of refusals within the window (bounded by the per-host
        history), not the session total, so step/case feedback stays scoped.
        """
        with self._lock:
            entries = [
                e for e in self._hosts.values()
                if any(seq > marker for seq in e["seqs"])
            ]
            entries.sort(key=lambda e: e["firstSeq"])
            return [
                {
                    "host": e["host"],
                    "url": e["url"],
                    "reason": e["reason"],
                    "count": sum(1 for seq in e["seqs"] if seq > marker),
                }
                for e in entries
            ]

    def summary_since(self, marker: int = 0) -> str:
        """Admin-facing hint appended to failure messages; empty when nothing was blocked."""
        blocks = self.blocks_since(marker)
        if not blocks:
            return ""
        total = sum(int(b["count"]) for b in blocks)
        hosts = [str(b["host"]) for b in blocks]
        shown = "、".join(hosts[: self._HINT_HOST_LIMIT])
        if len(hosts) > self._HINT_HOST_LIMIT:
            shown += " 等"
        return (
            f"{total} 个请求被出网白名单拦截：{shown}；"
            "请联系管理员在项目配置的「出网白名单」中添加这些目标后重试。"
        )




def _block_host_key(redacted_url: str) -> str:
    """Dedup key for the block log: the hostname when parseable, else the raw target."""
    try:
        parts = urlsplit(redacted_url)
    except ValueError:
        return redacted_url[:200]
    host = (parts.hostname or "").strip().rstrip(".").lower()
    if host:
        return host
    return redacted_url[:200]
