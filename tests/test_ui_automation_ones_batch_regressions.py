"""ONES batch regressions for the UI automation plugin: WHTEST-1149 / 1150 / 1156 / 1163 /
1165 / 1177 / 1180 / 1203.

No browser is needed: the exporter is driven directly (and its generated script executed
against a page double), the step runner and URL inspector run against page doubles, and the
enforcing proxy is exercised over real loopback sockets.
"""

from __future__ import annotations

import importlib.util
import io
import os
import socket
import socketserver
import sys
import threading
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, quote, quote_plus, urlparse

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/
MASK = "******"


def _load_modules() -> dict[str, Any]:
    """Load the plugin modules under isolated ``sys.modules`` aliases (same pattern as the main file)."""
    cache_key = "_wharttest_ui_automation_ones_batch_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]
    names = ("redact", "outbound", "outbound_proxy", "browser_engine", "script_export")
    saved = {name: sys.modules.pop(name) for name in names if name in sys.modules}
    sys.path.insert(0, str(BACKEND_DIR))
    loaded: dict[str, Any] = {}
    try:
        for name in names:
            spec = importlib.util.spec_from_file_location(name, BACKEND_DIR / f"{name}.py")
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            loaded[name] = mod
    finally:
        del sys.path[0]
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
    sys.modules[cache_key] = loaded  # type: ignore[assignment]
    return loaded


# ---------- generated-script execution double ----------


class _Recorder:
    """Chainable stand-in for a Playwright locator / assertion."""

    @property
    def first(self) -> _Recorder:
        return self

    def __getattr__(self, _name: str) -> Any:
        return lambda *_args, **_kwargs: _Recorder()


class _RecordingPage:
    def __init__(self) -> None:
        self.goto_targets: list[str] = []
        self.role_calls: list[tuple[str, str | None]] = []
        self.url = "about:blank"

    def goto(self, url: str, **_kwargs: Any) -> None:
        self.goto_targets.append(url)
        self.url = url

    def get_by_role(self, role: str, **kwargs: Any) -> _Recorder:
        self.role_calls.append((role, kwargs.get("name")))
        return _Recorder()

    def __getattr__(self, _name: str) -> Any:
        return lambda *_args, **_kwargs: _Recorder()


def _run_exported(
    code: str,
    filename: str,
    env: dict[str, str],
    page: _RecordingPage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Execute a generated script the way pytest would and run its ``test_*`` functions."""
    fake_api = ModuleType("playwright.sync_api")
    fake_api.Page = Any  # type: ignore[attr-defined]
    fake_api.expect = lambda *_args, **_kwargs: _Recorder()
    monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace(sync_api=fake_api))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_api)
    saved = {key: os.environ.get(key) for key in env}
    try:
        for key, value in env.items():
            os.environ[key] = value
        module = ModuleType(filename.removesuffix(".py"))
        exec(compile(code, filename, "exec"), module.__dict__)  # noqa: S102 - code under test
        for name, obj in vars(module).items():
            if name.startswith("test_") and callable(obj):
                obj(page)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# ---------- WHTEST-1177 (+ the WHTEST-1145 detection it builds on) ----------


def test_export_keeps_url_encoded_secret_variants_intact_at_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A credential typed in its URL-encoded form is neither exported verbatim nor rendered
    raw: the script re-encodes it with the very function that produced the form, so the URL
    the browser sees is byte-for-byte the one the author wrote."""
    export_mod = _load_modules()["script_export"]
    secret = "p@ss word!"
    enc = quote(secret, safe="")  # p%40ss%20word%21
    enc_plus = quote_plus(secret)  # p%40ss+word%21
    assert enc != secret and enc_plus != secret and enc != enc_plus
    env = {
        "baseUrl": "http://app.test",
        "variables": [
            {"key": "ADMIN_PASSWORD", "value": secret, "secret": True},
            {"key": "ADMIN_USER", "value": "alice", "secret": False},
        ],
    }
    cases = [
        {
            "id": "c1",
            "code": "UIC-1",
            "name": f"登录 {enc}",
            "steps": [
                {"no": 1, "action": "goto", "value": f"http://app.test/login?pw={enc}"},
                {"no": 2, "action": "goto", "value": f"http://app.test/login?pw={enc_plus}"},
                {
                    "no": 3,
                    "action": "fill",
                    "locator": {"strategy": "css", "value": "#note"},
                    "value": enc,
                },
                {
                    "no": 4,
                    "action": "goto",
                    "value": "http://app.test/login?pw=" + enc + "&u={{ADMIN_USER}}",
                },
                {"no": 5, "action": "goto", "value": f"http://app.test/login?pw={secret}"},
            ],
        }
    ]
    filename, code = export_mod.generate_playwright_script(cases, environment=env, element_map={})
    for leak in (secret, enc, enc_plus):
        assert leak not in code, leak
        assert leak not in filename
    assert MASK in code  # title / comment masking covers the encoded variant too
    var = "_var(ctx, 'ADMIN_PASSWORD')"
    assert (
        "'http://app.test/login?pw=' + quote("
        + var
        + ", safe='') + '&u=' + _var(ctx, 'ADMIN_USER')"
        in code
    )
    assert "'http://app.test/login?pw=' + quote(" + var + ", safe='')" in code
    assert "'http://app.test/login?pw=' + quote_plus(" + var + ")" in code
    assert "#note').first.fill(quote(" + var + ", safe=''))" in code
    # The raw form keeps the readable template it always had.
    assert "_render('http://app.test/login?pw={{ADMIN_PASSWORD}}', ctx)" in code
    assert "安全提示" in code and "SECURITY" in code
    assert "URL 编码形态" in code and "URL-encoded" in code

    page = _RecordingPage()
    _run_exported(
        code, filename, {"ADMIN_PASSWORD": secret, "ADMIN_USER": "alice"}, page, monkeypatch
    )
    assert page.goto_targets == [
        f"http://app.test/login?pw={enc}",
        f"http://app.test/login?pw={enc_plus}",
        f"http://app.test/login?pw={enc}&u=alice",
        f"http://app.test/login?pw={secret}",
    ]

    _zip_name, raw_zip = export_mod.build_script_zip(cases, environment=env, element_map={})
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        for name in zf.namelist():
            content = zf.read(name).decode("utf-8")
            for leak in (secret, enc, enc_plus):
                assert leak not in content, (name, leak)

    # A credential carrying a query separator stays one parameter: no parameter injection.
    tricky = "s3cret&admin=1"
    env2 = {
        "baseUrl": "http://app.test",
        "variables": [{"key": "PW", "value": tricky, "secret": True}],
    }
    case2 = [
        {
            "id": "c2",
            "code": "UIC-2",
            "name": "t",
            "steps": [
                {"no": 1, "action": "goto", "value": "http://app.test/login?pw=s3cret%26admin%3D1"}
            ],
        }
    ]
    filename2, code2 = export_mod.generate_playwright_script(
        case2, environment=env2, element_map={}
    )
    assert "s3cret" not in code2 and "admin=1" not in code2
    page2 = _RecordingPage()
    _run_exported(code2, filename2, {"PW": tricky}, page2, monkeypatch)
    assert page2.goto_targets == ["http://app.test/login?pw=s3cret%26admin%3D1"]
    assert parse_qs(urlparse(page2.goto_targets[0]).query) == {"pw": [tricky]}


# ---------- WHTEST-1156 ----------


def test_export_role_locator_never_emits_credentials_from_the_role_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``<role>:<accessible name>`` — the part before the colon goes through the same credential
    check as the accessible name after it."""
    export_mod = _load_modules()["script_export"]
    secret = "s3cret"
    env = {
        "baseUrl": "http://app.test",
        "variables": [
            {"key": "ADMIN_PASSWORD", "value": secret, "secret": True},
            {"key": "ROLE", "value": "button", "secret": False},
        ],
    }
    roles = [
        f"{secret}:Submit",
        f"button {secret}:Submit",
        secret,
        "button:Submit",
        "{{ROLE}}:Submit",
        "button: {{ADMIN_USER}} ",  # a templated name is trimmed like a literal one
    ]
    cases = [
        {
            "id": "c1",
            "code": "UIC-1",
            "name": "t",
            "steps": [
                {"no": no, "action": "click", "locator": {"strategy": "role", "value": role}}
                for no, role in enumerate(roles, start=1)
            ],
        }
    ]
    filename, code = export_mod.generate_playwright_script(cases, environment=env, element_map={})
    assert secret not in code and secret not in filename
    assert "page.get_by_role(_var(ctx, 'ADMIN_PASSWORD'), name='Submit').first.click()" in code
    assert (
        "page.get_by_role(_render('button {{ADMIN_PASSWORD}}', ctx), name='Submit').first.click()"
        in code
    )
    assert "page.get_by_role(_var(ctx, 'ADMIN_PASSWORD')).first.click()" in code
    assert (
        "page.get_by_role('button', name='Submit').first.click()" in code
    )  # plain roles stay literal
    assert "page.get_by_role(_var(ctx, 'ROLE'), name='Submit').first.click()" in code
    assert "page.get_by_role('button', name=_var(ctx, 'ADMIN_USER')).first.click()" in code
    assert "安全提示" in code and "ADMIN_PASSWORD" in code

    page = _RecordingPage()
    _run_exported(
        code,
        filename,
        {"ADMIN_PASSWORD": secret, "ROLE": "button", "ADMIN_USER": "alice"},
        page,
        monkeypatch,
    )
    assert page.role_calls == [
        (secret, "Submit"),
        (f"button {secret}", "Submit"),
        (secret, None),
        ("button", "Submit"),
        ("button", "Submit"),
        ("button", "alice"),
    ]


# ---------- WHTEST-1163 ----------


def test_export_duplicate_secret_values_reference_the_shortest_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Among keys sharing one secret value the shortest key wins, alphabetically first among
    equals — the documented contract is what the exporter does."""
    export_mod = _load_modules()["script_export"]
    secret, other = "SuperSecret99!", "other-pass"
    env = {
        "variables": [
            {"key": "ADMIN_PASSWORD", "value": secret, "secret": True},
            {"key": "PW", "value": secret, "secret": True},  # listed later, shorter name
            {"key": "PWD_B", "value": other, "secret": True},
            {"key": "PWD_A", "value": other, "secret": True},  # equal length: alphabetical
        ]
    }
    cases = [
        {
            "id": "c1",
            "code": "UIC-1",
            "name": "t",
            "steps": [
                {
                    "no": 1,
                    "action": "fill",
                    "locator": {"strategy": "css", "value": "#a"},
                    "value": secret,
                },
                {
                    "no": 2,
                    "action": "fill",
                    "locator": {"strategy": "css", "value": "#b"},
                    "value": other,
                },
                {
                    "no": 3,
                    "action": "extract",
                    "extractSource": "count",
                    "extractVar": "n",
                    "locator": {"strategy": "css", "value": secret},
                },
            ],
        }
    ]
    filename, code = export_mod.generate_playwright_script(cases, environment=env, element_map={})
    assert secret not in code and other not in code
    assert "#a').first.fill(_var(ctx, 'PW'))" in code
    assert "#b').first.fill(_var(ctx, 'PWD_A'))" in code
    assert (
        "str(page.locator(_var(ctx, 'PW')).count())" in code
    )  # the rewritten call stays well-formed
    assert "_var(ctx, 'ADMIN_PASSWORD')" not in code and "_var(ctx, 'PWD_B')" not in code
    # Every secret key still has to be exported by the operator, whichever one the steps reference.
    secret_keys_line = next(ln for ln in code.splitlines() if ln.startswith("SECRET_VAR_KEYS"))
    assert (
        secret_keys_line
        == "SECRET_VAR_KEYS: tuple[str, ...] = ('ADMIN_PASSWORD', 'PW', 'PWD_A', 'PWD_B')"
    )
    page = _RecordingPage()
    _run_exported(
        code, filename, {"PW": secret, "PWD_A": other}, page, monkeypatch
    )  # runs, so it compiles


# ---------- WHTEST-1149 ----------


def test_goto_landing_on_chrome_error_fails_even_without_visible_block_record() -> None:
    """A redirect onto Chromium's background telemetry is refused by the proxy and deliberately
    kept out of the step feedback — the error page itself must be the failure."""
    mods = _load_modules()
    engine_mod, outbound_mod = mods["browser_engine"], mods["outbound"]
    log = outbound_mod.OutboundBlockLog()
    common: dict[str, Any] = {
        "base_url": "",
        "variables": {},
        "secrets": set(),
        "element_map": {},
        "default_timeout_ms": 1000,
        "artifact_saver": lambda _raw: "",
        "allowlist": outbound_mod.parse_allowlist(["127.0.0.0/8"]),
        "block_log": log,
    }
    step = {
        "id": "s1",
        "no": 1,
        "name": "打开",
        "action": "goto",
        "value": "http://127.0.0.1:8080/",
    }

    class BackgroundRefused:
        url = ""

        def goto(self, url: str, **_kwargs: Any) -> None:
            self.url = "chrome-error://chromewebdata/"
            log.record(
                "https://dl.google.com/chrome/x", reason="target_not_allowed", source="proxy"
            )

    res = engine_mod._run_single_step(BackgroundRefused(), step, **common)
    assert log.summary_since(0) == ""  # precondition: background refusals are not page feedback
    assert res["status"] == "failed"
    assert "chrome-error" in res["message"] and "被出网白名单拦截" not in res["message"]
    assert res["blockedRequests"] == []

    class NetworkFailure:  # nothing recorded at all: the hop simply did not load
        url = ""

        def goto(self, url: str, **_kwargs: Any) -> None:
            self.url = "chrome-error://chromewebdata/"

    res2 = engine_mod._run_single_step(NetworkFailure(), {**step, "id": "s2"}, **common)
    assert res2["status"] == "failed" and "chrome-error" in res2["message"]

    class PageRefused:  # a visible refusal still names the host for the admin
        url = ""

        def goto(self, url: str, **_kwargs: Any) -> None:
            self.url = "chrome-error://chromewebdata/"
            log.record("http://sso.test/login", reason="target_not_allowed", source="proxy")

    res3 = engine_mod._run_single_step(PageRefused(), {**step, "id": "s3"}, **common)
    assert res3["status"] == "failed"
    assert "被出网白名单拦截" in res3["message"] and "sso.test" in res3["message"]


def test_probe_page_landing_on_chrome_error_reports_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe engine shares the rule: an error page is never scraped as if it were content."""
    mods = _load_modules()
    engine_mod, outbound_mod = mods["browser_engine"], mods["outbound"]

    class _ErrorPage:
        url = ""

        def set_default_timeout(self, _ms: int) -> None:
            return None

        def goto(self, url: str, **_kwargs: Any) -> None:
            self.url = "chrome-error://chromewebdata/"

    page = _ErrorPage()
    context = SimpleNamespace(new_page=lambda: page, close=lambda: None, route=lambda *_args: None)
    browser = SimpleNamespace(new_context=lambda **_kwargs: context, close=lambda: None)
    fake_api = SimpleNamespace(sync_playwright=lambda: nullcontext(SimpleNamespace()))
    monkeypatch.setitem(sys.modules, "playwright", SimpleNamespace(sync_api=fake_api))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_api)
    monkeypatch.setattr(
        engine_mod,
        "probe_engine_status",
        lambda _data_dir=None: {"playwrightInstalled": True, "browserReady": True, "hint": ""},
    )
    monkeypatch.setattr(engine_mod, "_launch_chromium", lambda *_args, **_kwargs: browser)

    with pytest.raises(outbound_mod.OutboundError) as excinfo:
        engine_mod.probe_page_playwright(
            "http://127.0.0.1:8080/",
            environment={"baseUrl": "http://127.0.0.1:8080"},
            artifact_saver=lambda _raw: "",
            allowed_targets=["127.0.0.0/8"],
        )
    assert excinfo.value.code == "navigation_failed"
    assert "chrome-error" in excinfo.value.message


# ---------- enforcing proxy over loopback sockets ----------


def _recv_all(sock: socket.socket) -> bytes:
    """Read until the proxy closes; a reset is a valid fail-closed ending too."""
    chunks: list[bytes] = []
    try:
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    except ConnectionResetError:
        pass
    return b"".join(chunks)


def _exchange(proxy_addr: tuple[str, int], raw: bytes, *, abortable: bool = False) -> bytes:
    """Send one request through the proxy and return everything that came back.

    ``abortable``: the proxy is expected to hang up while the request is still being sent.
    """
    with socket.create_connection(proxy_addr, timeout=10) as sock:
        try:
            sock.sendall(raw)
        except (ConnectionResetError, BrokenPipeError):
            if not abortable:
                raise
        return _recv_all(sock)


class _Peer:
    """Buffered reader over one socket (the test's mirror of the proxy's own reader)."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._buf = b""

    def _fill(self) -> None:
        data = self._sock.recv(65536)
        if not data:
            raise ConnectionError("peer closed")
        self._buf += data

    def read_until(self, sep: bytes) -> bytes:
        while sep not in self._buf:
            self._fill()
        out, _, self._buf = self._buf.partition(sep)
        return out

    def read_exactly(self, n: int) -> bytes:
        while len(self._buf) < n:
            self._fill()
        out, self._buf = self._buf[:n], self._buf[n:]
        return out


def _chunked(data: bytes, piece: int) -> bytes:
    out = bytearray()
    for start in range(0, len(data), piece):
        part = data[start : start + piece]
        out += f"{len(part):x}\r\n".encode() + part + b"\r\n"
    return bytes(out) + b"0\r\n\r\n"


def _body_of(resp: bytes) -> bytes:
    """Decode the body of a (possibly truncated) proxy response."""
    head, _, rest = resp.partition(b"\r\n\r\n")
    if b"transfer-encoding: chunked" not in head.lower():
        return rest
    body = bytearray()
    while True:
        line, _, rest = rest.partition(b"\r\n")
        size = int(line.split(b";")[0] or b"0", 16)
        if size == 0 or len(rest) < size:
            return bytes(body)
        body += rest[:size]
        rest = rest[size + 2 :]


class _RawUpstream(socketserver.BaseRequestHandler):
    """Just enough HTTP on the upstream side: records the body it received, answers by path."""

    seen: list[tuple[str, str, str | None, int]] = []
    responses: dict[str, bytes] = {}

    def handle(self) -> None:
        peer = _Peer(self.request)
        try:
            head = peer.read_until(b"\r\n\r\n")
            start, *header_lines = head.decode("latin1").split("\r\n")
            method, path = start.split(" ")[:2]
            headers = {
                name.strip().lower(): value.strip()
                for name, _, value in (line.partition(":") for line in header_lines)
            }
            body = self._read_body(peer, headers)
        except (ConnectionError, ValueError):
            return  # the proxy hung up mid-request: nothing completed
        type(self).seen.append((method, path, headers.get("transfer-encoding"), len(body)))
        try:
            self.request.sendall(type(self).responses[path])
        except OSError:
            pass  # the proxy cut the connection on purpose

    @staticmethod
    def _read_body(peer: _Peer, headers: dict[str, str]) -> bytes:
        if "chunked" in headers.get("transfer-encoding", "").lower():
            body = bytearray()
            while True:
                size = int(peer.read_until(b"\r\n").split(b";")[0] or b"0", 16)
                if size == 0:
                    while peer.read_until(b"\r\n"):
                        pass  # trailers end at the blank line
                    return bytes(body)
                body += peer.read_exactly(size)
                peer.read_exactly(2)
        return peer.read_exactly(int(headers.get("content-length", "0")))


@contextmanager
def _serving(handler: type[socketserver.BaseRequestHandler]) -> Iterator[socketserver.TCPServer]:
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _proxy_addr(proxy_url: str) -> tuple[str, int]:
    host, _, port = proxy_url.removeprefix("http://").rpartition(":")
    return host, int(port)


# ---------- WHTEST-1150 ----------


def test_proxy_budgets_are_bounded_by_default() -> None:
    """The shipped bounds are sanity limits: no chunk above 16 MiB, no body above 256 MiB, and a
    concurrency ceiling well above Chromium's own 32-sockets-per-proxy limit."""
    proxy_mod = _load_modules()["outbound_proxy"]
    assert 1024 * 1024 <= proxy_mod._MAX_CHUNK_BYTES <= 16 * 1024 * 1024
    assert proxy_mod._MAX_CHUNK_BYTES < proxy_mod._MAX_BODY_BYTES <= 256 * 1024 * 1024
    assert 32 < proxy_mod._MAX_CONCURRENT_CONNECTIONS <= 128


def test_enforcing_proxy_relays_bodies_in_bounded_pieces(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bodies move in 64 KiB pieces whatever the framing — a single chunk larger than one piece
    is streamed, never buffered whole — and every framing still arrives intact."""
    mods = _load_modules()
    outbound_mod, proxy_mod = mods["outbound"], mods["outbound_proxy"]
    payload = bytes(range(256)) * 600  # 153,600 bytes: more than two relay pieces
    piece = proxy_mod._CHUNK
    assert 2 * piece < len(payload)

    class Upstream(_RawUpstream):
        seen = []
        responses = {
            "/echo-chunked": (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n"
                b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                + _chunked(payload, 70_000)
            ),
            "/echo-length": (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nConnection: close\r\n"
                b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
            ),
            "/early-hint": (
                b"HTTP/1.1 103 Early Hints\r\nLink: </style.css>; rel=preload\r\n\r\n"
                b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
            ),
            "/head-only": b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\n",
        }

    requested: list[int] = []
    original = proxy_mod._SocketReader.read_exactly

    def _spy(self: Any, n: int) -> bytes:
        requested.append(n)
        return original(self, n)

    monkeypatch.setattr(proxy_mod._SocketReader, "read_exactly", _spy)

    with _serving(Upstream) as upstream:
        port = upstream.server_address[1]
        allow = outbound_mod.parse_allowlist(["127.0.0.1/32"])
        with proxy_mod.enforcing_proxy(allow, outbound_mod.OutboundBlockLog()) as proxy_url:
            addr = _proxy_addr(proxy_url)
            base = f"http://127.0.0.1:{port}"
            host_header = f"Host: 127.0.0.1:{port}\r\n"

            # Chunked upload carrying one 153,600-byte chunk: streamed in pieces, answered chunked.
            post = (
                f"POST {base}/echo-chunked HTTP/1.1\r\n{host_header}Transfer-Encoding: chunked\r\n\r\n"
            ).encode() + _chunked(payload, len(payload))
            resp = _exchange(addr, post)
            assert resp.startswith(b"HTTP/1.1 200") and _body_of(resp) == payload

            # Content-Length in both directions.
            post = (
                f"POST {base}/echo-length HTTP/1.1\r\n{host_header}"
                f"Content-Length: {len(payload)}\r\n\r\n"
            ).encode() + payload
            resp = _exchange(addr, post)
            assert resp.startswith(b"HTTP/1.1 200") and resp.endswith(payload)

            # An informational response before the final one, and a bodiless HEAD response.
            get = f"GET {base}/early-hint HTTP/1.1\r\n{host_header}\r\n".encode()
            assert _exchange(addr, get) == Upstream.responses["/early-hint"]
            head = f"HEAD {base}/head-only HTTP/1.1\r\n{host_header}\r\n".encode()
            assert _exchange(addr, head) == Upstream.responses["/head-only"]

    assert sorted(Upstream.seen) == [
        ("GET", "/early-hint", None, 0),
        ("HEAD", "/head-only", None, 0),
        ("POST", "/echo-chunked", "chunked", len(payload)),
        ("POST", "/echo-length", None, len(payload)),
    ]
    assert requested and max(requested) <= piece


def test_enforcing_proxy_refuses_bodies_over_the_budget(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every framing is bounded in both directions: a declared oversized upload gets a 413 before
    any upstream byte, a declared oversized download a clean 502 instead of the real head, and
    undeclared streams (chunked / close-delimited) are cut at the budget."""
    mods = _load_modules()
    outbound_mod, proxy_mod = mods["outbound"], mods["outbound_proxy"]
    budget = 200_000
    monkeypatch.setattr(proxy_mod, "_MAX_BODY_BYTES", budget)
    oversized = b"x" * (budget + 1)

    class Upstream(_RawUpstream):
        seen = []
        responses = {
            "/big-length": (
                b"HTTP/1.1 200 OK\r\nContent-Length: "
                + str(len(oversized)).encode()
                + b"\r\nConnection: close\r\n\r\n"
                + oversized
            ),
            "/big-chunked": (
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                + _chunked(oversized, 70_000)
            ),
            "/big-close": b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + oversized,
        }

    with _serving(Upstream) as upstream:
        port = upstream.server_address[1]
        allow = outbound_mod.parse_allowlist(["127.0.0.1/32"])
        with proxy_mod.enforcing_proxy(allow, outbound_mod.OutboundBlockLog()) as proxy_url:
            addr = _proxy_addr(proxy_url)
            base = f"http://127.0.0.1:{port}"
            host_header = f"Host: 127.0.0.1:{port}\r\n"

            post = (
                f"POST {base}/upload-length HTTP/1.1\r\n{host_header}"
                f"Content-Length: {len(oversized)}\r\n\r\n"
            ).encode() + oversized
            resp = _exchange(addr, post)
            assert resp.startswith(b"HTTP/1.1 413")
            assert b"X-WhartTest-Proxy-Reason: request_body_too_large" in resp

            post = (
                f"POST {base}/upload-chunked HTTP/1.1\r\n{host_header}"
                f"Transfer-Encoding: chunked\r\n\r\n"
            ).encode() + _chunked(oversized, 70_000)
            assert _exchange(addr, post, abortable=True) == b""  # cut mid-stream, no response

            get = f"GET {base}/big-length HTTP/1.1\r\n{host_header}\r\n".encode()
            resp = _exchange(addr, get)
            assert resp.startswith(b"HTTP/1.1 502")
            assert b"X-WhartTest-Proxy-Reason: response_body_too_large" in resp
            assert oversized[:1024] not in resp  # the real head / body never reached the browser

            for path in ("/big-chunked", "/big-close"):
                get = f"GET {base}{path} HTTP/1.1\r\n{host_header}\r\n".encode()
                resp = _exchange(addr, get)
                assert resp.startswith(b"HTTP/1.1 200")
                assert len(_body_of(resp)) <= budget

    assert [row for row in Upstream.seen if row[1].startswith("/upload")] == []
    assert {row[1] for row in Upstream.seen} == {"/big-length", "/big-chunked", "/big-close"}
    # One operator-facing line per reason per session, host only — never the URL or body.
    err = capsys.readouterr().err
    assert err.count("request_body_too_large") == 1 and err.count("response_body_too_large") == 1
    assert "[ui-automation]" in err


def test_enforcing_proxy_caps_concurrent_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    """Above the ceiling a connection is refused (503) rather than given a thread; the slot is
    returned as soon as a connection ends."""
    mods = _load_modules()
    outbound_mod, proxy_mod = mods["outbound"], mods["outbound_proxy"]
    monkeypatch.setattr(proxy_mod, "_MAX_CONCURRENT_CONNECTIONS", 2, raising=False)

    class BlackHole(socketserver.BaseRequestHandler):  # accepts, never answers
        def handle(self) -> None:
            try:
                while self.request.recv(4096):
                    pass
            except OSError:
                pass

    class Upstream(_RawUpstream):
        seen = []
        responses = {"/ok": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"}

    finished = threading.Semaphore(0)
    original = proxy_mod._ProxyServer.process_request_thread

    def _spy(self: Any, request: Any, client_address: Any) -> None:
        try:
            original(self, request, client_address)
        finally:
            finished.release()

    monkeypatch.setattr(proxy_mod._ProxyServer, "process_request_thread", _spy)

    with _serving(BlackHole) as hole, _serving(Upstream) as upstream:
        hole_port, port = hole.server_address[1], upstream.server_address[1]
        allow = outbound_mod.parse_allowlist(["127.0.0.1/32"])
        with proxy_mod.enforcing_proxy(allow, outbound_mod.OutboundBlockLog()) as proxy_url:
            addr = _proxy_addr(proxy_url)
            holders: list[socket.socket] = []
            try:
                for _ in range(2):
                    sock = socket.create_connection(addr, timeout=10)
                    sock.sendall(
                        f"CONNECT 127.0.0.1:{hole_port} HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{hole_port}\r\n\r\n".encode()
                    )
                    # Established: the handler now sits in the tunnel and holds its slot.
                    assert sock.recv(1024).startswith(b"HTTP/1.1 200")
                    holders.append(sock)
                get = f"GET http://127.0.0.1:{port}/ok HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n"
                resp = _exchange(addr, get.encode())
                assert resp.startswith(b"HTTP/1.1 503")
                assert b"X-WhartTest-Proxy-Reason: proxy_busy" in resp
                assert Upstream.seen == []  # refused before any upstream byte
            finally:
                for sock in holders:
                    sock.close()
            assert finished.acquire(timeout=10) and finished.acquire(timeout=10)
            resp = _exchange(addr, get.encode())
            assert resp.endswith(b"ok") and len(Upstream.seen) == 1


# ---------- WHTEST-1203 ----------


def test_enforcing_proxy_bounds_trailer_train_after_the_zero_chunk(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Trailer lines after the 0-chunk count against the body budget: a whitelisted upstream
    that keeps feeding non-empty trailers has the relay cut and its handler thread released
    instead of pinning a proxy thread forever (WHTEST-1150's per-connection bounds)."""
    mods = _load_modules()
    outbound_mod, proxy_mod = mods["outbound"], mods["outbound_proxy"]
    budget = 200_000
    monkeypatch.setattr(proxy_mod, "_MAX_BODY_BYTES", budget)
    trailer = b"x" * 1024  # every line well under the 64 KiB line cap

    class TrailerTrain(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            try:
                _Peer(self.request).read_until(b"\r\n\r\n")
                self.request.sendall(
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n0\r\n"
                )
                while True:
                    self.request.sendall(trailer + b"\r\n")  # trailer train that never ends
            except OSError:
                pass  # the proxy cut the train at the budget: stop sending

    finished = threading.Semaphore(0)
    original = proxy_mod._ProxyServer.process_request_thread

    def _spy(self: Any, request: Any, client_address: Any) -> None:
        try:
            original(self, request, client_address)
        finally:
            finished.release()

    monkeypatch.setattr(proxy_mod._ProxyServer, "process_request_thread", _spy)

    with _serving(TrailerTrain) as upstream:
        port = upstream.server_address[1]
        allow = outbound_mod.parse_allowlist(["127.0.0.1/32"])
        with proxy_mod.enforcing_proxy(allow, outbound_mod.OutboundBlockLog()) as proxy_url:
            with socket.create_connection(_proxy_addr(proxy_url), timeout=10) as sock:
                get = f"GET http://127.0.0.1:{port}/ HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n"
                sock.sendall(get.encode())
                chunks: list[bytes] = []
                relayed = b""
                while True:
                    data = sock.recv(65536)
                    if not data:
                        break  # the proxy hung up: the train did not run forever
                    chunks.append(data)
                    relayed += data
                    # head + 0-chunk + the trailers that fit the budget — nothing beyond it
                    assert len(relayed) <= budget + 65536
            assert relayed.startswith(b"HTTP/1.1 200")

    assert finished.acquire(timeout=10)  # the handler thread was released, not pinned
    err = capsys.readouterr().err
    assert err.count("response_body_too_large") == 1 and "[ui-automation]" in err


# ---------- WHTEST-1165 ----------


def test_proxy_handler_crash_logs_one_structured_line_instead_of_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unexpected handler exception stays fail-closed and is logged as one structured line:
    socketserver's default traceback never reaches stderr, and neither does request data that
    the exception text happens to quote."""
    mods = _load_modules()
    outbound_mod, proxy_mod = mods["outbound"], mods["outbound_proxy"]

    def _boom(self: Any) -> None:
        raise RuntimeError("internal bug while relaying Cookie: session=SuperSecret99!")

    monkeypatch.setattr(proxy_mod._ProxyHandler, "handle", _boom)
    with proxy_mod.enforcing_proxy(
        outbound_mod.parse_allowlist(["127.0.0.1/32"]), outbound_mod.OutboundBlockLog()
    ) as proxy_url:
        resp = _exchange(
            _proxy_addr(proxy_url), b"GET http://127.0.0.1/ HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        )
    assert resp == b""  # closed without a response
    err = capsys.readouterr().err
    assert "Traceback" not in err and "SuperSecret99!" not in err and "Cookie" not in err
    assert err.count("RuntimeError") == 1 and "[ui-automation]" in err


# ---------- WHTEST-1180 ----------


def _recv_exactly(sock: socket.socket, n: int, *, expected: str) -> bytes:
    """Read exactly `n` bytes; a short read (peer closed or 5 s idle) fails naming what was expected."""
    buf = bytearray()
    try:
        while len(buf) < n:
            data = sock.recv(65536)
            if not data:
                break
            buf += data
    except TimeoutError:
        pass
    assert len(buf) == n, f"proxy relayed {len(buf)} of {n} bytes expected{expected}"
    return bytes(buf)


@pytest.mark.parametrize("scheme", ["http", "ws"])
def test_enforcing_proxy_forwards_bytes_that_arrived_with_the_101_head(
    monkeypatch: pytest.MonkeyPatch, scheme: str
) -> None:
    """WHTEST-1180：上游把 101 响应头与首帧放在同一个 TCP 段发出时，随头一起被读进缓冲的字节
    必须原样送到客户端（它们已经是隧道流量），随后的隧道往返照常。

    浏览器对 ws:// 握手发的是绝对形式的 GET + Upgrade；http / ws 两种拼法都要成立。
    """
    mods = _load_modules()
    outbound_mod, proxy_mod = mods["outbound"], mods["outbound_proxy"]
    head = (
        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n\r\n"
    )
    frames = b"\x81\x05hello" + b"\x81\x05world"  # two unmasked server text frames

    class UpgradeThenFirstFrames(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            buf = b""
            while b"\r\n\r\n" not in buf:
                data = self.request.recv(4096)
                if not data:
                    return
                buf += data
            # ONE write for the handshake and the first frames: on loopback they land in the
            # proxy's pending receive together, i.e. in the reader's buffer behind the head.
            self.request.sendall(head + frames)
            data = self.request.recv(1024)
            if data:
                self.request.sendall(b"ws:" + data)

    # Bytes the proxy had buffered behind each head it parsed: proves the head and the frames
    # really arrived in one receive (otherwise the test would pass vacuously on a split).
    leftovers: list[int] = []
    read_head = proxy_mod._SocketReader.read_head

    def _spy(self: Any) -> bytes:
        parsed = read_head(self)
        leftovers.append(len(self._buf))
        return parsed

    monkeypatch.setattr(proxy_mod._SocketReader, "read_head", _spy)

    with _serving(UpgradeThenFirstFrames) as upstream:
        port = upstream.server_address[1]
        allow = outbound_mod.parse_allowlist(["127.0.0.1/32"])
        with proxy_mod.enforcing_proxy(allow, outbound_mod.OutboundBlockLog()) as proxy_url:
            with socket.create_connection(_proxy_addr(proxy_url), timeout=5) as sock:
                sock.sendall(
                    f"GET {scheme}://127.0.0.1:{port}/ws HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                    "Sec-WebSocket-Version: 13\r\n\r\n".encode()
                )
                upgraded = _recv_exactly(
                    sock, len(head + frames), expected=" (the 101 head plus the frames with it)"
                )
                assert upgraded == head + frames  # nothing that rode along with the head is lost
                # The tunnel is intact afterwards, in both directions.
                sock.sendall(b"ping")
                assert _recv_exactly(sock, len(b"ws:ping"), expected=" (tunnel echo)") == b"ws:ping"

    assert leftovers[-1] == len(frames)
