"""Local enforcing outbound proxy for the UI automation browser (WHTEST-1060 / WHTEST-1061).

Chromium's request interception (Playwright ``context.route``) never fires for the follow-up
request of a server redirect (301/302/307/308), and it does not match WebSocket handshakes,
so a route-only guard can be bypassed by an open redirect on a whitelisted host or by page
JavaScript opening ``ws://`` / ``wss://`` to any host. A browser-level proxy closes both
gaps: with ``--proxy-server`` (Playwright's default ``<-loopback>`` bypass override keeps even
loopback traffic on the proxy) *every* connection the browser opens — redirect hops,
subresources, WebSocket CONNECT tunnels — arrives here first. Each target is judged against
the project allowlist (hard floor first) and only then does the proxy open an upstream socket
to the *checked* addresses, so DNS rebinding between decision and connection cannot widen
access either. ``--disable-quic`` at launch keeps HTTP/3 / WebTransport from sidestepping the
proxy over UDP.

The proxy binds 127.0.0.1 on an ephemeral port, lives only for one engine session (one run or
one URL inspection), and is fail-closed: anything it cannot parse or judge is refused with
403 and recorded in the shared ``OutboundBlockLog`` (WHTEST-1062). It is not a general-purpose
proxy: only absolute-form HTTP requests and CONNECT tunnels are served, one request per
connection (``Connection: close`` towards the upstream), which is all a browser needs here.

Resource bounds (WHTEST-1150): header blocks are limited to 64 KiB and every body — request or
response, whatever its framing — to ``_MAX_BODY_BYTES``, relayed in 64 KiB pieces so nothing
larger than one piece is ever buffered. At most ``_MAX_CONCURRENT_CONNECTIONS`` are served at
once; beyond that a connection is refused (503) instead of being given a thread. A handler
that crashes on something unexpected is still fail-closed and logs one structured line
(WHTEST-1165).
"""

from __future__ import annotations

import socket
import socketserver
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import SplitResult, urlsplit

from outbound import (
    OutboundAllowlist,
    OutboundBlockLog,
    SubrequestGuard,
    proxy_connect_addresses,
)
from redact import redact_url

_MAX_HEAD_BYTES = 64 * 1024
# Per-message body budget, whatever the framing (Content-Length, chunked or close-delimited)
# and whichever the direction. Bodies are relayed in `_CHUNK` pieces, so the budget bounds
# time and bandwidth rather than memory: nothing larger than one piece is ever buffered.
_MAX_BODY_BYTES = 256 * 1024 * 1024
# Sanity ceiling for one chunk of a chunked body: real encoders emit chunks of at most a few
# MiB, anything larger is absurd framing rather than content.
_MAX_CHUNK_BYTES = 16 * 1024 * 1024
# ThreadingTCPServer starts one thread per connection. Chromium caps itself at 32 sockets per
# proxy, so a ceiling well above that only ever bites on abuse — which is refused, not queued.
_MAX_CONCURRENT_CONNECTIONS = 64
_CHUNK = 64 * 1024
_HEAD_TIMEOUT = 30.0
# An upstream that accepted the connection but sends no response head within this window is
# almost certainly hung (the login-spinner black hole this diagnostic exists for). One
# operator-facing warning line goes to stderr per affected HTTP connection — with the
# secret-masked target URL and the seconds actually waited — while the relay itself keeps
# waiting and still forwards the response if it arrives later (within the head timeout).
SLOW_UPSTREAM_HEADER_SECONDS = 30.0
_CONNECT_TIMEOUT = 10.0
# Idle backstop for tunnels (CONNECT / WebSocket): a live case never idles this long, and it
# guarantees handler threads cannot outlive a crashed peer by more than this window.
_TUNNEL_IDLE_TIMEOUT = 600.0



class _SocketReader:
    """Buffered reads over one socket: header blocks, lines and exact byte counts."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._buf = b""

    def _fill(self) -> None:
        data = self._sock.recv(_CHUNK)
        if not data:
            raise ConnectionError("peer closed")
        self._buf += data

    def read_head(self) -> bytes:
        while b"\r\n\r\n" not in self._buf:
            if len(self._buf) > _MAX_HEAD_BYTES:
                raise ValueError("header block too large")
            self._fill()
        head, _, rest = self._buf.partition(b"\r\n\r\n")
        self._buf = rest
        return head

    def read_line(self) -> bytes:
        while b"\r\n" not in self._buf:
            if len(self._buf) > _MAX_HEAD_BYTES:
                raise ValueError("line too large")
            self._fill()
        line, _, rest = self._buf.partition(b"\r\n")
        self._buf = rest
        return line

    def read_exactly(self, n: int) -> bytes:
        while len(self._buf) < n:
            self._fill()
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def read_some(self) -> bytes:
        """Buffered bytes if any, else one receive; empty at end of stream."""
        if self._buf:
            data, self._buf = self._buf[:_CHUNK], self._buf[_CHUNK:]
            return data
        return self._sock.recv(_CHUNK)

    def drain(self) -> bytes:
        data, self._buf = self._buf, b""
        return data


def _parse_head(head: bytes) -> tuple[str, list[tuple[str, str]]]:
    """Split a header block into the start line and (name, value) pairs (names kept as sent)."""
    lines = head.decode("latin1").split("\r\n")
    start = lines[0]
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if not line:
            continue
        name, sep, value = line.partition(":")
        if not sep or not name.strip():
            raise ValueError("malformed header line")
        headers.append((name.strip(), value.strip()))
    return start, headers


def _header_map(headers: list[tuple[str, str]]) -> dict[str, str]:
    return {name.lower(): value for name, value in headers}


def _split_host_port(target: str, default_port: int) -> tuple[str, int]:
    """CONNECT authority: ``host:port``, ``[v6]:port`` or bare host."""
    text = target.strip()
    if text.startswith("["):
        host, _, rest = text.partition("]")
        host = host[1:]
        port = rest.lstrip(":")
    else:
        host, _, port = text.rpartition(":")
        if not host:
            host, port = port, ""
    if not host:
        raise ValueError("empty CONNECT authority")
    return host, int(port) if port else default_port


class _BodyTooLarge(ValueError):
    """A body exceeded the per-message budget; `direction` is `request` or `response`."""

    def __init__(self, direction: str) -> None:
        super().__init__(f"{direction} body exceeds the proxy budget")
        self.direction = direction


def _body_framing(hmap: dict[str, str], direction: str) -> tuple[str, int]:
    """Classify a message body from its headers: `("none" | "length" | "chunked", length)`.

    `Connection: close` delimits a body that has no `Content-Length`. A declared length beyond
    the budget is refused here, before a single body byte is read or forwarded.
    """
    if "chunked" in hmap.get("transfer-encoding", "").lower():
        return "chunked", 0
    raw_len = hmap.get("content-length", "").strip()
    if not raw_len:
        return "none", 0
    try:
        length = int(raw_len)
    except ValueError:
        raise ValueError("malformed Content-Length") from None
    if length < 0:
        raise ValueError("malformed Content-Length")
    if length > _MAX_BODY_BYTES:
        raise _BodyTooLarge(direction)
    return "length", length


def _relay_length(reader: _SocketReader, dst: socket.socket, length: int) -> None:
    remaining = length
    while remaining > 0:
        piece = reader.read_exactly(min(remaining, _CHUNK))
        dst.sendall(piece)
        remaining -= len(piece)


def _relay_chunked(reader: _SocketReader, dst: socket.socket, direction: str) -> None:
    """Forward chunked framing verbatim (sizes, data, trailers) until the 0-chunk.

    Data moves in `_CHUNK` pieces and the decoded total — chunk data plus its framing CRLF and
    every trailer line — stays within `_MAX_BODY_BYTES`: a single huge chunk is never buffered
    whole, and neither an endless chunk stream nor an endless trailer train after the 0-chunk
    can run past the budget or pin the handler thread (WHTEST-1150, WHTEST-1203).
    """
    total = 0
    while True:
        line = reader.read_line()
        try:
            size = int(line.split(b";", 1)[0].strip() or b"0", 16)
        except ValueError:
            raise ValueError("malformed chunk size") from None
        if size < 0:
            raise ValueError("malformed chunk size")
        if size == 0:
            dst.sendall(line + b"\r\n")
            while True:
                trailer = reader.read_line()
                total += len(trailer) + 2  # trailer line plus its CRLF
                if total > _MAX_BODY_BYTES:
                    raise _BodyTooLarge(direction)
                dst.sendall(trailer + b"\r\n")
                if not trailer:
                    return
        total += size + 2  # chunk data plus its CRLF; framing counts against the budget too
        if size > _MAX_CHUNK_BYTES or total > _MAX_BODY_BYTES:
            raise _BodyTooLarge(direction)
        dst.sendall(line + b"\r\n")
        remaining = size + 2  # chunk data plus its CRLF
        while remaining > 0:
            piece = reader.read_exactly(min(remaining, _CHUNK))
            dst.sendall(piece)
            remaining -= len(piece)


def _relay_until_close(sock: socket.socket, reader: _SocketReader) -> None:
    """No framing (we forced `Connection: close`): relay until the upstream closes, bounded."""
    total = 0
    try:
        while True:
            data = reader.read_some()
            if not data:
                return
            total += len(data)
            if total > _MAX_BODY_BYTES:
                raise _BodyTooLarge("response")
            sock.sendall(data)
    except OSError:
        # The idle backstop fired or a side vanished: the stream is cut, the caller closes.
        pass


def _send_simple(sock: socket.socket, code: int, reason: str, *, policy: str = "") -> None:
    """Answer from the proxy itself; `policy` names the limit that refused (visible in HAR / devtools)."""
    head = f"HTTP/1.1 {code} {reason}\r\nConnection: close\r\nContent-Length: 0\r\n"
    if policy:
        head += f"X-WhartTest-Proxy-Reason: {policy}\r\n"
    try:
        sock.sendall((head + "\r\n").encode("latin1"))
    except OSError:
        pass


def _redact_target(url: str, block_log: OutboundBlockLog) -> str:
    """Mask a proxy target URL with the session's secret set.

    The block log is the session's single secrets holder — its tuple is exactly the set the
    refusal records redact with (name heuristics + known secret values), so the slow-upstream
    log below never prints credentials either.
    """
    return redact_url(str(url or ""), tuple(getattr(block_log, "_secrets", ()) or ()))


class _SlowHeaderWatch:
    """One warning line for an upstream that sent no response head within the threshold.

    Started once the forwarded request is on the wire; the timer emits while the connection
    is still waiting — the log never blocks or cuts the relay, and a response that arrives
    later is forwarded as usual. ``finish`` records the actual outcome of the head read: on
    success the pending warning is cancelled, and when the read has already ended without a
    head past the threshold (the head timeout racing the timer, a reset, an EOF) the same
    line is emitted from there — a hung upstream always logs exactly once.
    """

    def __init__(self, url: str) -> None:
        self._url = url
        self._started = time.monotonic()
        self._done = threading.Event()
        self._logged = threading.Event()
        self._timer: threading.Timer | None = None

    def start(self) -> None:
        self._timer = threading.Timer(SLOW_UPSTREAM_HEADER_SECONDS, self._on_threshold)
        self._timer.daemon = True
        self._timer.start()

    def finish(self, arrived: bool) -> None:
        """Record the head-read outcome; warn if it ended without a head past the threshold."""
        self._done.set()
        if self._timer is not None:
            self._timer.cancel()
        if not arrived and (time.monotonic() - self._started) >= SLOW_UPSTREAM_HEADER_SECONDS:
            self._emit()

    def _on_threshold(self) -> None:
        if not self._done.is_set():
            self._emit()

    def _emit(self) -> None:
        if self._logged.is_set():
            return
        self._logged.set()
        waited = time.monotonic() - self._started
        print(
            f"[ui-automation] 出站代理慢上游（slow_upstream_header）："
            f"{waited:.1f}s 未收到响应头 {self._url}",
            file=sys.stderr,
            flush=True,
        )


class _ProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 128

    def __init__(
        self,
        allowlist: OutboundAllowlist,
        block_log: OutboundBlockLog,
        guard: SubrequestGuard | None = None,
    ) -> None:
        self.allowlist = allowlist
        self.block_log = block_log
        # One cached resolver per engine session, shared by every proxy connection — and with
        # the route guards when the engine passes its session guard in (WHTEST-1063).
        self.guard = guard if guard is not None else SubrequestGuard(allowlist)
        self._slots = threading.BoundedSemaphore(_MAX_CONCURRENT_CONNECTIONS)
        self._note_lock = threading.Lock()
        self._noted: set[str] = set()
        super().__init__(("127.0.0.1", 0), _ProxyHandler)

    def process_request(self, request: socket.socket, client_address: Any) -> None:
        # ThreadingTCPServer gives every connection a thread. Above the ceiling the connection
        # is refused instead of queued, so threads can never pile up (WHTEST-1150).
        if not self._slots.acquire(blocking=False):
            self.note("proxy_busy", f"并发上限 {_MAX_CONCURRENT_CONNECTIONS}")
            try:
                _send_simple(request, 503, "Service Unavailable", policy="proxy_busy")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: socket.socket, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # socketserver's default dumps a full traceback to stderr. The handler is already
        # fail-closed (its caller closes the socket), so one structured line is enough — and it
        # carries the exception type only: the message may quote request data (WHTEST-1165).
        exc = sys.exc_info()[1]
        kind = type(exc).__name__ if exc is not None else "unknown"
        print(
            f"[ui-automation] 出站代理连接处理异常（{kind}），已关闭该连接。",
            file=sys.stderr,
            flush=True,
        )

    def note(self, reason: str, detail: str) -> None:
        """One operator-facing stderr line per refusal reason and session (bounded output).

        For proxy-side limits that are *not* whitelist matters — they must not enter the
        block log, whose hint tells the admin to whitelist a host that already is.
        """
        with self._note_lock:
            if reason in self._noted:
                return
            self._noted.add(reason)
        print(f"[ui-automation] 出站代理拒绝（{reason}）：{detail}", file=sys.stderr, flush=True)


class _ProxyHandler(socketserver.BaseRequestHandler):
    """One browser→proxy connection: judge first, then relay; never relay unjudged bytes."""

    server: _ProxyServer

    def handle(self) -> None:
        sock = self.request
        sock.settimeout(_HEAD_TIMEOUT)
        try:
            reader = _SocketReader(sock)
            start, headers = _parse_head(reader.read_head())
            parts = start.split(" ")
            if len(parts) != 3 or not parts[2].upper().startswith("HTTP/"):
                raise ValueError("malformed request line")
            method, target = parts[0].upper(), parts[1]
            if method == "CONNECT":
                self._handle_connect(sock, target)
            else:
                self._handle_http(sock, reader, method, target, headers)
        except (OSError, ValueError):
            # Malformed, oversized or timed-out: fail closed, the socket closes below.
            return
        finally:
            try:
                sock.close()
            except OSError:
                pass

    # -- refusals & upstream connections --

    def _refuse(self, sock: socket.socket, url: str, reason: str) -> None:
        self.server.block_log.record(url, reason=reason, source="proxy")
        try:
            sock.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        except OSError:
            pass

    def _connect_upstream(self, addresses: tuple[str, ...], port: int) -> socket.socket | None:
        for addr in addresses:
            try:
                upstream = socket.create_connection((addr, port), timeout=_CONNECT_TIMEOUT)
            except OSError:
                continue
            # Connect budget stays tight; once connected, allow slower response/body reads.
            upstream.settimeout(_HEAD_TIMEOUT)
            return upstream
        return None

    # -- CONNECT (HTTPS and WebSocket tunnels) --

    def _handle_connect(self, sock: socket.socket, target: str) -> None:
        host, port = _split_host_port(target, 443)
        addresses, reason = proxy_connect_addresses(
            host, port, self.server.allowlist, self.server.guard.resolve_cached
        )
        if not addresses:
            self._refuse(sock, f"https://{host}:{port}", reason)
            return
        upstream = self._connect_upstream(addresses, port)
        if upstream is None:
            _send_simple(sock, 502, "Bad Gateway")
            return
        try:
            sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self._tunnel(sock, upstream)
        finally:
            upstream.close()

    # -- absolute-form HTTP (includes ws:// handshakes sent as GET + Upgrade) --

    def _handle_http(
        self,
        sock: socket.socket,
        reader: _SocketReader,
        method: str,
        target: str,
        headers: list[tuple[str, str]],
    ) -> None:
        parts = urlsplit(target)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "ws") or not parts.hostname:
            # https/wss must arrive as CONNECT; origin-form or foreign schemes cannot be judged.
            self._refuse(sock, target, "invalid_url")
            return
        port = parts.port or 80
        addresses, reason = proxy_connect_addresses(
            parts.hostname, port, self.server.allowlist, self.server.guard.resolve_cached
        )
        if not addresses:
            self._refuse(sock, target, reason)
            return
        hmap = _header_map(headers)
        if "content-length" in hmap and "transfer-encoding" in hmap:
            # Ambiguous framing is a smuggling vector; browsers never send both.
            _send_simple(sock, 400, "Bad Request", policy="ambiguous_framing")
            return
        peer = f"{parts.hostname}:{port}"
        try:
            framing, length = _body_framing(hmap, "request")
        except _BodyTooLarge:
            # Refused before any upstream byte: an oversized upload never leaves the host.
            self.server.note("request_body_too_large", peer)
            _send_simple(sock, 413, "Content Too Large", policy="request_body_too_large")
            return
        except ValueError:
            _send_simple(sock, 400, "Bad Request", policy="malformed_framing")
            return
        upstream = self._connect_upstream(addresses, port)
        if upstream is None:
            _send_simple(sock, 502, "Bad Gateway")
            return
        slow_url = _redact_target(target, self.server.block_log)
        try:
            self._forward_request(sock, reader, upstream, method, parts, headers, hmap, framing, length)
            self._relay_response(sock, upstream, method, peer, slow_url)
        except _BodyTooLarge as exc:
            # An undeclared body ran past its budget mid-stream: the head is already out, so
            # cutting the connection is the only honest outcome.
            self.server.note(f"{exc.direction}_body_too_large", peer)
            raise
        finally:
            upstream.close()

    def _forward_request(
        self,
        sock: socket.socket,
        reader: _SocketReader,
        upstream: socket.socket,
        method: str,
        parts: SplitResult,
        headers: list[tuple[str, str]],
        hmap: dict[str, str],
        framing: str,
        length: int,
    ) -> None:
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        upgrade = hmap.get("upgrade", "")
        expect_100 = hmap.get("expect", "").lower() == "100-continue"
        if expect_100:
            # Satisfy the expectation ourselves so the client releases the body; the upstream
            # never sees Expect and answers with the final response directly.
            sock.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        lines = [f"{method} {path} HTTP/1.1"]
        for name, value in headers:
            low = name.lower()
            if low in ("proxy-connection", "expect"):
                continue
            if low == "connection" and not upgrade:
                value = "close"
            lines.append(f"{name}: {value}")
        if not upgrade and "connection" not in hmap:
            lines.append("Connection: close")
        upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin1"))
        if framing == "chunked":
            _relay_chunked(reader, upstream, "request")
        elif framing == "length":
            _relay_length(reader, upstream, length)

    # -- responses --

    def _read_first_head(self, reader: _SocketReader, slow_url: str) -> bytes:
        """Read the upstream's first response head, watching for a slow (likely hung) upstream.

        The watch is diagnostic only: it never blocks or cuts the relay, and a response that
        arrives after the threshold is forwarded as usual (within the head timeout).
        """
        watch = _SlowHeaderWatch(slow_url) if slow_url else None
        if watch is not None:
            watch.start()
        arrived = False
        try:
            head = reader.read_head()
            arrived = True
            return head
        finally:
            if watch is not None:
                watch.finish(arrived)

    def _relay_response(
        self,
        sock: socket.socket,
        upstream: socket.socket,
        method: str,
        peer: str,
        slow_url: str = "",
    ) -> None:
        reader = _SocketReader(upstream)
        head = self._read_first_head(reader, slow_url)
        while True:
            start, headers = _parse_head(head)
            status_parts = start.split(" ", 2)
            if len(status_parts) < 2 or not status_parts[1].isdigit():
                raise ValueError("malformed response status")
            status = int(status_parts[1])
            if status not in (100, 103):
                break
            # Informational: forward this head alone; the final response is still to come.
            sock.sendall(head + b"\r\n\r\n")
            head = reader.read_head()
        if status == 101 or method == "HEAD" or status in (204, 304):
            # No body by definition, so no body budget applies (a 304 or a HEAD response may
            # carry the Content-Length of a representation that is not sent). Whatever the same
            # receive brought in behind the head goes out with it, at most one piece: after a 101
            # those bytes are already tunnel traffic (the first WebSocket frame), which the raw
            # socket pump in `_tunnel` could never recover from the reader's buffer (WHTEST-1180).
            sock.sendall(head + b"\r\n\r\n" + reader.drain())
            if status == 101:
                self._tunnel(sock, upstream)
            return
        try:
            framing, length = _body_framing(_header_map(headers), "response")
        except _BodyTooLarge:
            # The head has not reached the browser yet: a clean 502 beats a response that
            # dies mid-stream.
            self.server.note("response_body_too_large", peer)
            _send_simple(sock, 502, "Bad Gateway", policy="response_body_too_large")
            return
        # Whatever arrived with the head is body data: it stays in the reader for the
        # framing-aware relays (draining it here would desynchronise a chunked body).
        sock.sendall(head + b"\r\n\r\n")
        if framing == "chunked":
            _relay_chunked(reader, sock, "response")
        elif framing == "length":
            _relay_length(reader, sock, length)
        else:
            _relay_until_close(sock, reader)

    # -- relays --

    def _tunnel(self, sock: socket.socket, upstream: socket.socket) -> None:
        """Bidirectional blind relay (CONNECT / WebSocket); ends when either side closes."""
        sock.settimeout(_TUNNEL_IDLE_TIMEOUT)
        upstream.settimeout(_TUNNEL_IDLE_TIMEOUT)

        def pump(src: socket.socket, dst: socket.socket) -> None:
            try:
                while True:
                    data = src.recv(_CHUNK)
                    if not data:
                        break
                    dst.sendall(data)
            except OSError:
                pass
            finally:
                for s in (src, dst):
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        threads = [
            threading.Thread(target=pump, args=(sock, upstream), daemon=True),
            threading.Thread(target=pump, args=(upstream, sock), daemon=True),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()


@contextmanager
def enforcing_proxy(
    allowlist: OutboundAllowlist,
    block_log: OutboundBlockLog,
    guard: SubrequestGuard | None = None,
) -> Iterator[str]:
    """Run the enforcing proxy for one engine session; yield its loopback URL.

    ``guard`` lets the engine share one DNS cache between the proxy and every route guard of
    the session (WHTEST-1063); absent, the proxy keeps its own. Bind failure propagates: the
    engine must refuse to launch an unguarded browser rather than fall back to a route-only
    guard (fail-closed).
    """
    server = _ProxyServer(allowlist, block_log, guard)
    thread = threading.Thread(
        target=server.serve_forever, name="ui-automation-outbound-proxy", daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
