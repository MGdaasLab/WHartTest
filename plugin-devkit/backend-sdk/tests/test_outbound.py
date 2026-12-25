from __future__ import annotations

import gzip
import http.server
import ipaddress
import json
import threading
from collections.abc import Iterator

import pytest

import wharttest_plugin_sdk.outbound as outbound_mod
from wharttest_plugin_sdk import (
    MAX_BODY_BYTES,
    HostContext,
    OutboundAllowlist,
    OutboundClient,
    OutboundError,
    PreparedRequest,
    is_blocked_ip,
    parse_allowlist,
    preflight_url,
    resolve_target,
    send,
)


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib signature
        return

    def _finish(self, status: int, body: bytes, *, content_type: str = "text/plain; charset=utf-8",
                extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        if self.path == "/ok":
            self._finish(200, b"hello", extra={"X-Test": "ok"})
        elif self.path == "/large":
            self._finish(200, b"hello world")
        elif self.path == "/gzip":
            compressed = gzip.compress(b"zipped hello")
            self._finish(200, compressed, extra={"Content-Encoding": "gzip"})
        elif self.path == "/redirect":
            self._finish(
                302,
                b"",
                extra={"Location": "http://169.254.169.254/latest/meta-data/"},
            )
        else:
            self._finish(404, b"not found")

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        if self.path == "/echo":
            self._finish(201, body, content_type="application/octet-stream")
        else:
            self._finish(404, b"not found")


@pytest.fixture()
def http_server() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_parse_allowlist_compiles_and_drops_invalid_entries() -> None:
    allowlist = parse_allowlist(
        [
            "10.0.0.5",
            "10.0.0.1/24",
            "API.Example.com.",
            "bad host!",
            "::1",
            "",
            None,  # type: ignore[list-item]
        ]
    )
    assert allowlist.addresses == frozenset({"10.0.0.5", "::1"})
    assert [str(net) for net in allowlist.networks] == ["10.0.0.0/24"]
    assert allowlist.hostnames == frozenset({"api.example.com"})
    assert allowlist.empty() is False
    assert allowlist.has_ip_entries() is True
    assert parse_allowlist(None).empty() is True
    assert parse_allowlist(["not valid", "bad?host"]).empty() is True
    bare = parse_allowlist("api.example.com")
    assert bare.hostnames == frozenset({"api.example.com"})


@pytest.mark.parametrize(
    "address",
    [
        "169.254.169.254",
        "224.0.0.1",
        "240.0.0.1",
        "0.1.2.3",
        "100.100.100.200",
        "fe80::1",
        "ff02::1",
        "::ffff:169.254.169.254",
        "64:ff9b::a9fe:a9fe",
        "fd00:ec2::254",
    ],
)
def test_blocked_ip_floor(address: str) -> None:
    assert is_blocked_ip(ipaddress.ip_address(address)) is True


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.1", "8.8.8.8", "::1", "2001:4860:4860::8888"])
def test_public_and_loopback_ips_are_not_hard_blocked(address: str) -> None:
    assert is_blocked_ip(ipaddress.ip_address(address)) is False


def test_resolve_target_rejects_invalid_urls() -> None:
    allowlist = parse_allowlist(["example.com", "127.0.0.1"])
    for url in (
        "",
        "ftp://example.com/x",
        "http://user:pass@example.com/",
        "http://exa mple.com/",
        "http://",
        "file:///etc/passwd",
    ):
        with pytest.raises(OutboundError) as exc_info:
            resolve_target(url, allowed=allowlist)
        assert exc_info.value.code == "invalid_url"


def test_resolve_target_allowlist_and_hard_floor() -> None:
    with pytest.raises(OutboundError) as exc_info:
        resolve_target("http://127.0.0.1:8080/", allowed=())
    assert exc_info.value.code == "target_not_allowed"

    target = resolve_target("http://127.0.0.1:8080/a?b=1", allowed=parse_allowlist(["127.0.0.1"]))
    assert target.scheme == "http"
    assert target.port == 8080
    assert target.path == "/a?b=1"
    assert target.addresses == ("127.0.0.1",)
    assert target.host_header == "127.0.0.1:8080"

    ipv6 = resolve_target("https://[::1]/x", allowed=parse_allowlist(["::1"]))
    assert ipv6.port == 443
    assert ipv6.host_header == "[::1]"

    mapped = resolve_target(
        "http://[::ffff:10.0.0.5]:81/x", allowed=parse_allowlist(["10.0.0.0/8"])
    )
    assert mapped.addresses == ("::ffff:10.0.0.5",)

    with pytest.raises(OutboundError) as exc_info:
        resolve_target("http://169.254.169.254/latest", allowed=parse_allowlist(["169.254.169.254"]))
    assert exc_info.value.code == "target_blocked"


def test_resolve_target_hostname_allowlist_and_dns_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        outbound_mod,
        "resolve_host",
        lambda host, port, timeout=5.0: ["93.184.216.34", "93.184.216.35"],
    )
    by_hostname = resolve_target("https://api.example.com/v1", allowed=parse_allowlist(["api.example.com"]))
    assert by_hostname.addresses == ("93.184.216.34", "93.184.216.35")
    assert by_hostname.port == 443

    with pytest.raises(OutboundError) as exc_info:
        resolve_target("https://api.example.com/", allowed=parse_allowlist(["93.184.216.34"]))
    assert exc_info.value.code == "target_not_allowed", "every resolved address must be allowed"

    monkeypatch.setattr(
        outbound_mod, "resolve_host", lambda host, port, timeout=5.0: ["93.184.216.34"]
    )
    assert resolve_target(
        "https://api.example.com/", allowed=parse_allowlist(["93.184.216.0/24"])
    ).addresses == ("93.184.216.34",)

    monkeypatch.setattr(
        outbound_mod, "resolve_host", lambda host, port, timeout=5.0: ["169.254.169.254"]
    )
    with pytest.raises(OutboundError) as exc_info:
        resolve_target("http://metadata.example.com/", allowed=parse_allowlist(["metadata.example.com"]))
    assert exc_info.value.code == "target_blocked"

    monkeypatch.setattr(outbound_mod, "resolve_host", lambda host, port, timeout=5.0: [])
    with pytest.raises(OutboundError) as exc_info:
        resolve_target("http://empty.example.com/", allowed=parse_allowlist(["empty.example.com"]))
    assert exc_info.value.code == "dns_error"


def test_resolve_host_reports_dns_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> object:
        raise OSError("no such host")

    monkeypatch.setattr(outbound_mod.socket, "getaddrinfo", fail)
    with pytest.raises(OutboundError) as exc_info:
        outbound_mod.resolve_host("nowhere.invalid", 80, timeout=2.0)
    assert exc_info.value.code == "dns_error"


def test_client_from_host_uses_injected_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        outbound_mod, "resolve_host", lambda host, port, timeout=5.0: ["93.184.216.34"]
    )
    host = HostContext(tenant_id="t-1", project_id="p-1", outbound_targets=("api.example.com",))
    client = OutboundClient.from_host(host)
    assert client.check_url("https://api.example.com/").hostname == "api.example.com"

    denied = OutboundClient.from_host(HostContext())
    with pytest.raises(OutboundError) as exc_info:
        denied.check_url("https://api.example.com/")
    assert exc_info.value.code == "target_not_allowed"


def test_send_and_client_against_local_server(http_server: str) -> None:
    client = OutboundClient(parse_allowlist(["127.0.0.1"]), timeout=5.0)

    response = client.request("GET", f"{http_server}/ok")
    assert response["statusCode"] == 200
    assert response["statusText"] == "OK"
    assert response["body"] == "hello"
    assert response["size"] == 5
    assert response["contentType"] == "text/plain; charset=utf-8"
    assert response["truncated"] is False
    assert response["error"] is None
    assert response["headers"]["X-Test"] == "ok"
    assert isinstance(response["durationMs"], int) and response["durationMs"] >= 0

    raw = client.request("GET", f"{http_server}/ok", with_raw_body=True)
    assert raw["bodyBytes"] == b"hello"

    posted = client.request("POST", f"{http_server}/echo", body="ping")
    assert posted["statusCode"] == 201
    assert posted["body"] == "ping"

    clipped = client.request("GET", f"{http_server}/large", max_response_bytes=4)
    assert clipped["truncated"] is True
    assert len(clipped["body"]) <= 4
    assert "hello world".startswith(clipped["body"])

    zipped = client.request("GET", f"{http_server}/gzip")
    assert zipped["body"] == "zipped hello"
    assert zipped["truncated"] is False

    redirected = client.request("GET", f"{http_server}/redirect")
    assert redirected["statusCode"] == 302
    assert redirected["headers"]["Location"] == "http://169.254.169.254/latest/meta-data/"


def test_send_function_defaults_to_deny_all(http_server: str) -> None:
    request = PreparedRequest("GET", f"{http_server}/ok")
    with pytest.raises(OutboundError) as exc_info:
        send(request)
    assert exc_info.value.code == "target_not_allowed"

    response = send(request, allowed_targets=["127.0.0.1"], timeout=5.0)
    assert response["statusCode"] == 200
    assert response["body"] == "hello"


def test_request_validation_happens_before_connecting(http_server: str) -> None:
    client = OutboundClient(parse_allowlist(["127.0.0.1"]), timeout=5.0)
    with pytest.raises(OutboundError) as exc_info:
        client.request("GET", f"{http_server}/ok", headers={"X-Bad": "a\r\nb"})
    assert exc_info.value.code == "request_error"

    with pytest.raises(OutboundError) as exc_info:
        client.request("GET", f"{http_server}/ok", headers={"Bad Name": "v"})
    assert exc_info.value.code == "request_error"

    with pytest.raises(OutboundError) as exc_info:
        client.request("POST", f"{http_server}/echo", body=b"x" * (MAX_BODY_BYTES + 1))
    assert exc_info.value.code == "request_error"


def test_outbound_error_serializes_cleanly() -> None:
    error = OutboundError("timeout", "timed out")
    assert error.code == "timeout"
    assert error.message == "timed out"
    assert str(error) == "timed out"
    assert isinstance(parse_allowlist([]), OutboundAllowlist)
    assert json.dumps({"code": error.code}) == '{"code": "timeout"}'


# ---------- preflight_url: config-time, DNS-free mirror of the guard ----------


def test_preflight_url_verdicts_match_guard_semantics() -> None:
    cases: list[tuple[str, list[str], str | None]] = [
        # exact hostname entry admits the host outright (same rule as _target_allowed)
        ("http://api.example.com/x", ["api.example.com"], None),
        ("http://API.Example.COM./x", ["api.example.com"], None),
        ("https://api.example.com:8443", ["api.example.com"], None),
        # no hostname entry, no IP entries (incl. the empty default): deterministic denial
        ("http://api.example.com", [], "target_not_allowed"),
        ("http://api.example.com", ["other.example.com"], "target_not_allowed"),
        # wildcard entries are not a thing: they never match, exactly like the guard
        ("https://sub.example.com", ["*.example.com"], "target_not_allowed"),
        # IP literal judged by address entries only
        ("http://10.0.0.5:8080", ["10.0.0.0/8"], None),
        ("http://10.0.0.5:8080", ["10.0.0.6"], "target_not_allowed"),
        ("http://10.0.0.5", [], "target_not_allowed"),
        ("http://[::1]:9000/", ["::1"], None),
        # blocked ranges win over any allowlist entry, exactly like resolve_target
        ("http://169.254.169.254/latest", ["169.254.0.0/16"], "target_blocked"),
        # hostname absent but IP/CIDR entries exist: DNS-dependent, softer verdict
        ("http://internal.corp", ["10.0.0.0/8"], "target_not_listed"),
        ("http://internal.corp", ["internal.corp", "10.0.0.0/8"], None),
        # malformed URLs yield no hint at all (runtime guard reports invalid_url separately)
        ("ftp://example.com", [], None),
        ("http://a b.com", [], None),
        ("", [], None),
        ("http://", [], None),
    ]
    for url, targets, expected in cases:
        verdict = preflight_url(url, allowed=targets)
        code = None if verdict is None else verdict["code"]
        assert code == expected, (url, targets, code, expected)
        if verdict is not None:
            assert set(verdict) == {"code", "host"}
            assert verdict["host"]


def test_preflight_url_agrees_with_resolve_target_without_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deterministic preflight verdicts must agree with the runtime guard.

    DNS is pinned to a fixed address so ``resolve_target`` runs offline. The
    ``target_not_listed`` verdict is skipped on purpose: it is exactly the case where the
    guard's decision needs the real resolved addresses, which is why preflight reports it
    separately instead of guessing.
    """

    def _pinned_resolve(host: str, port: int, *, timeout: float = 5.0) -> list[str]:
        assert host, "resolve must be called with a hostname"
        return ["203.0.113.9"]  # TEST-NET-3: ordinary unblocked address

    monkeypatch.setattr(outbound_mod, "resolve_host", _pinned_resolve)
    cases: list[tuple[str, list[str]]] = [
        ("http://api.example.com", ["api.example.com"]),
        ("http://api.example.com", []),
        ("http://api.example.com", ["203.0.113.0/24"]),  # preflight: not listed (skipped below)
        ("http://10.0.0.5:8080", ["10.0.0.0/8"]),
        ("http://10.0.0.5:8080", []),
        ("http://169.254.169.254", ["169.254.0.0/16"]),
        ("http://[::1]:8080/", ["::1"]),
        ("http://[::1]:8080/", []),
    ]
    for url, targets in cases:
        verdict = preflight_url(url, allowed=targets)
        if verdict is not None and verdict["code"] == "target_not_listed":
            continue
        try:
            resolve_target(url, allowed=targets)
            guarded: str | None = None
        except OutboundError as exc:
            guarded = exc.code
        preflight_code = None if verdict is None else verdict["code"]
        assert preflight_code == guarded, (url, targets, preflight_code, guarded)


def test_preflight_url_never_touches_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def _explode(host: str, port: int, *, timeout: float = 5.0) -> list[str]:
        raise AssertionError("preflight must stay offline")

    monkeypatch.setattr(outbound_mod, "resolve_host", _explode)
    assert preflight_url("http://api.example.com", allowed=[]) == {
        "code": "target_not_allowed",
        "host": "api.example.com",
    }
    assert preflight_url("http://169.254.169.254", allowed=[]) == {
        "code": "target_blocked",
        "host": "169.254.169.254",
    }
