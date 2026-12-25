"""Real-browser regressions for the UI automation outbound guard (WHTEST-1060 / 1061 / 1062).

These run the *product* engine path (``execute_cases_playwright``) against two local HTTP
servers: A on whitelisted 127.0.0.1 and B on off-whitelist 127.0.0.2. They reproduce the
original defects — server redirects (301/302/307) and WebSocket handshakes reaching B
without ever hitting the route guard — and assert the enforcing proxy now refuses them,
that allowed redirects / WebSockets keep working, and that blocked subresources produce
actionable feedback. Skipped automatically when Playwright or a browser binary is absent
(e.g. CI without the optional browser dependency); the fake-object unit coverage lives in
``test_ui_automation_bundled_plugin.py``.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/


def _load_engine_modules() -> dict[str, Any]:
    """Load the guard/engine modules under isolated aliases (same pattern as the main test file)."""
    cache_key = "_wharttest_ui_automation_guard_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]
    prev_path = list(sys.path)
    saved: dict[str, Any] = {}
    names = ("redact", "outbound", "outbound_proxy", "browser_engine")
    for name in names:
        if name in sys.modules:
            saved[name] = sys.modules.pop(name)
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
        sys.path[:] = prev_path
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
    sys.modules[cache_key] = loaded  # type: ignore[assignment]
    return loaded


def _engine_ready() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
    except Exception:  # noqa: BLE001 - optional dependency; absence means skip, not error
        return False
    exe, _source = _load_engine_modules()["browser_engine"].find_browser_executable()
    return bool(exe)


pytestmark = pytest.mark.skipif(
    not _engine_ready(), reason="real-browser regression needs Playwright and a Chromium/Chrome binary"
)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


@pytest.fixture()
def guard_servers():
    """A (whitelisted 127.0.0.1) and B (off-whitelist 127.0.0.2) with hit recording."""
    hits: list[tuple[str, str, str]] = []  # (bind host, path, upgrade header)
    ports: dict[str, int] = {}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            pass

        def _html(self, body: str) -> None:
            raw = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _redirect(self, code: int, location: str) -> None:
            self.send_response(code)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _ws_echo(self) -> None:
            key = self.headers.get("Sec-WebSocket-Key", "")
            accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
            self.wfile.write(
                (
                    "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                    f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode()
            )
            self.wfile.flush()
            while True:
                hdr = self.rfile.read(2)
                if len(hdr) < 2:
                    break
                opcode = hdr[0] & 0x0F
                masked = bool(hdr[1] & 0x80)
                length = hdr[1] & 0x7F
                if length == 126:
                    length = int.from_bytes(self.rfile.read(2), "big")
                elif length == 127:
                    length = int.from_bytes(self.rfile.read(8), "big")
                mask = self.rfile.read(4) if masked else b""
                data = self.rfile.read(length)
                if masked:
                    data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
                if opcode == 8:
                    break
                if opcode in (1, 2):
                    payload = b"pong:" + data
                    self.wfile.write(bytes([0x81, len(payload)]) + payload)
                    self.wfile.flush()
            self.close_connection = True

        def do_GET(self) -> None:
            bind_host = self.server.server_address[0]
            hits.append((bind_host, self.path, self.headers.get("Upgrade", "")))
            pa, pb = ports["A"], ports["B"]
            if self.path == "/ws-echo" and self.headers.get("Upgrade", "").lower() == "websocket":
                self._ws_echo()
            elif self.path in ("/redirect301", "/redirect302", "/redirect307"):
                code = int(self.path.removeprefix("/redirect"))
                self._redirect(code, f"http://127.0.0.2:{pb}/x")
            elif self.path == "/chain1":
                self._redirect(302, f"http://127.0.0.1:{pa}/chain2")
            elif self.path == "/chain2":
                self._redirect(307, f"http://127.0.0.2:{pb}/x")
            elif self.path == "/ok-redirect":
                self._redirect(302, f"http://127.0.0.1:{pa}/final")
            elif self.path == "/page":
                self._html(
                    "<html><body><div id='ws'>pending</div><div id='fetch'>pending</div><script>"
                    f"try {{ const ws = new WebSocket('ws://127.0.0.2:{pb}/ws-page');"
                    "ws.onopen = () => { document.getElementById('ws').textContent='OPEN'; ws.send('hello'); };"
                    "ws.onerror = () => { const e=document.getElementById('ws'); if(e.textContent==='pending') e.textContent='ERROR'; };"
                    "ws.onclose = () => { const e=document.getElementById('ws'); if(e.textContent==='pending') e.textContent='CLOSED'; };"
                    "} catch(e) { document.getElementById('ws').textContent='THROW'; }"
                    f"fetch('http://127.0.0.2:{pb}/fetch-probe')"
                    ".then(()=>document.getElementById('fetch').textContent='OK')"
                    ".catch(()=>document.getElementById('fetch').textContent='BLOCKED');"
                    "</script></body></html>"
                )
            elif self.path == "/ws-page":
                self._html(
                    "<html><body><div id='wsval'>pending</div><script>"
                    f"const ws = new WebSocket('ws://127.0.0.1:{pa}/ws-echo');"
                    "ws.onopen = () => ws.send('ping');"
                    "ws.onmessage = (e) => { document.getElementById('wsval').textContent = e.data; };"
                    "ws.onerror = () => { const el=document.getElementById('wsval'); if(el.textContent==='pending') el.textContent='ERROR'; };"
                    "</script></body></html>"
                )
            elif self.path == "/subres":
                self._html(
                    f"<html><body><h1>subres</h1><script src='http://127.0.0.2:{pb}/app.js'></script></body></html>"
                )
            else:
                self._html("<html><body>landed</body></html>")

    try:
        srv_a = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv_b = ThreadingHTTPServer(("127.0.0.2", 0), Handler)
    except OSError as exc:
        pytest.skip(f"loopback alias 127.0.0.2 unavailable on this host: {exc}")
    ports["A"] = srv_a.server_address[1]
    ports["B"] = srv_b.server_address[1]
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (srv_a, srv_b)]
    for t in threads:
        t.start()
    try:
        yield ports["A"], ports["B"], hits
    finally:
        for s in (srv_a, srv_b):
            s.shutdown()
            s.server_close()


def _step(no: int, action: str, **kw: Any) -> dict[str, Any]:
    return {"id": f"s{no}", "no": no, "name": kw.pop("name", action), "action": action, **kw}


def _run(cases: list[dict[str, Any]], port_a: int):
    engine = _load_engine_modules()["browser_engine"]
    return engine.execute_cases_playwright(
        cases,
        environment={"baseUrl": f"http://127.0.0.1:{port_a}", "timeoutMs": 8000, "headless": True},
        element_map={},
        artifact_saver=lambda _raw: "",
        cancel_event=threading.Event(),
        allowed_targets=["127.0.0.1/32"],
    )


@pytest.mark.parametrize("code", [301, 302, 307])
def test_redirect_to_offwhitelist_host_is_blocked(guard_servers, code: int) -> None:
    """WHTEST-1060: a 301/302/307 hop off the whitelist must never reach the target."""
    port_a, port_b, hits = guard_servers
    case = {
        "id": "c1", "code": "C1", "name": "blocked redirect",
        "steps": [_step(1, "goto", value=f"http://127.0.0.1:{port_a}/redirect{code}")],
    }
    _status, results, _p, _f, _e, _s, _msg = _run([case], port_a)
    assert [h for h in hits if h[0] == "127.0.0.2"] == []  # B received nothing
    row = results[0]
    assert row["status"] in ("failed", "error")
    assert row["steps"][0]["status"] in ("failed", "error")
    assert "127.0.0.2" not in row["lastUrl"]
    assert any(b["host"] == "127.0.0.2" for b in row["blockedRequests"])
    assert "被出网白名单拦截" in row["message"] and "127.0.0.2" in row["message"]


def test_multihop_redirect_chain_blocked_at_second_hop(guard_servers) -> None:
    """WHTEST-1060: A -> A -> B must be refused at the B hop, not just the first."""
    port_a, port_b, hits = guard_servers
    case = {
        "id": "c1", "code": "C1", "name": "chain",
        "steps": [_step(1, "goto", value=f"http://127.0.0.1:{port_a}/chain1")],
    }
    _status, results, *_ = _run([case], port_a)
    assert [h for h in hits if h[0] == "127.0.0.2"] == []
    assert results[0]["status"] in ("failed", "error")
    assert any(b["host"] == "127.0.0.2" for b in results[0]["blockedRequests"])


def test_allowed_redirect_preserves_navigation_semantics(guard_servers) -> None:
    """A whitelisted redirect chain still lands on the final URL (page.url / extract intact)."""
    port_a, port_b, hits = guard_servers
    case = {
        "id": "c1", "code": "C1", "name": "ok redirect",
        "steps": [
            _step(1, "goto", value=f"http://127.0.0.1:{port_a}/ok-redirect"),
            _step(2, "assert", assertType="urlContains", expected="/final"),
            _step(3, "extract", extractSource="url", extractVar="landing"),
        ],
    }
    _status, results, passed, failed, error, *_ = _run([case], port_a)
    assert (passed, failed, error) == (1, 0, 0), results
    assert results[0]["lastUrl"].endswith("/final")
    extracted = results[0]["steps"][2]["extracted"]
    assert extracted["value"].endswith("/final")
    assert [h for h in hits if h[0] == "127.0.0.2"] == []


def test_websocket_to_offwhitelist_host_is_blocked(guard_servers) -> None:
    """WHTEST-1061: page JS must not open a WebSocket to an off-whitelist host."""
    port_a, port_b, hits = guard_servers
    case = {
        "id": "c1", "code": "C1", "name": "ws blocked",
        "steps": [
            _step(1, "goto", value=f"http://127.0.0.1:{port_a}/page"),
            _step(2, "wait", value="1200"),
            _step(3, "extract", extractSource="text", extractVar="wsres", locator={"strategy": "css", "value": "#ws"}),
            _step(4, "extract", extractSource="text", extractVar="fetchres", locator={"strategy": "css", "value": "#fetch"}),
        ],
    }
    _status, results, passed, failed, error, *_ = _run([case], port_a)
    assert (passed, failed, error) == (1, 0, 0), results
    ws_hits = [h for h in hits if h[0] == "127.0.0.2"]
    assert ws_hits == []  # no handshake, no upgrade, no payload ever reached B
    steps = results[0]["steps"]
    assert steps[2]["extracted"]["value"] in ("ERROR", "CLOSED", "THROW")
    assert steps[3]["extracted"]["value"] == "BLOCKED"
    assert any(b["host"] == "127.0.0.2" for b in results[0]["blockedRequests"])


def test_allowed_websocket_still_works(guard_servers) -> None:
    """The guard must not break legitimate WebSockets to whitelisted hosts."""
    port_a, port_b, hits = guard_servers
    case = {
        "id": "c1", "code": "C1", "name": "ws allowed",
        "steps": [
            _step(1, "goto", value=f"http://127.0.0.1:{port_a}/ws-page"),
            _step(2, "wait", value="1200"),
            _step(3, "extract", extractSource="text", extractVar="wsval", locator={"strategy": "css", "value": "#wsval"}),
        ],
    }
    _status, results, passed, failed, error, *_ = _run([case], port_a)
    assert (passed, failed, error) == (1, 0, 0), results
    assert results[0]["steps"][2]["extracted"]["value"] == "pong:ping"
    assert any(h[0] == "127.0.0.1" and h[1] == "/ws-echo" and h[2] == "websocket" for h in hits)
    assert [h for h in hits if h[0] == "127.0.0.2"] == []


def test_blocked_subresource_produces_actionable_feedback(guard_servers) -> None:
    """WHTEST-1062: a refused CDN script explains the later locator timeout in the case message."""
    port_a, port_b, hits = guard_servers
    case = {
        "id": "c1", "code": "C1", "name": "subresource",
        "steps": [
            _step(1, "goto", value=f"http://127.0.0.1:{port_a}/subres"),
            _step(2, "assert", assertType="visible", locator={"strategy": "css", "value": "#from-cdn"}, timeoutMs=2000),
        ],
    }
    _status, results, _p, _f, _e, *_ = _run([case], port_a)
    assert [h for h in hits if h[0] == "127.0.0.2"] == []
    row = results[0]
    assert row["status"] in ("failed", "error")
    assert row["steps"][0]["status"] == "passed"  # the document itself is whitelisted
    assert any(b["host"] == "127.0.0.2" for b in row["steps"][0]["blockedRequests"])
    assert "被出网白名单拦截" in row["message"] and "127.0.0.2" in row["message"]
    assert "管理员" in row["message"]


def test_goto_after_blocked_goto_recovers(guard_servers) -> None:
    """A blocked navigation must not poison the next goto (error-page commit race)."""
    port_a, port_b, hits = guard_servers
    case = {
        "id": "c1", "code": "C1", "name": "recovery",
        "steps": [
            _step(1, "goto", value=f"http://127.0.0.1:{port_a}/redirect302", continueOnFail=True),
            _step(2, "goto", value=f"http://127.0.0.1:{port_a}/ok-redirect"),
            _step(3, "assert", assertType="urlContains", expected="/final"),
        ],
    }
    _status, results, _p, _f, _e, *_ = _run([case], port_a)
    assert [h for h in hits if h[0] == "127.0.0.2"] == []
    steps = results[0]["steps"]
    assert steps[0]["status"] in ("failed", "error")
    assert steps[1]["status"] == "passed", steps[1]
    assert steps[2]["status"] == "passed", steps[2]
