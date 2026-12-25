"""Unit & end-to-end tests for the bundled `com.wharttest.api-testing` plugin (backend).

The send path and the execution engine run against a local throw-away HTTP(S) server on
127.0.0.1; the end-to-end tests boot the real host (``PlatformRuntime`` + ``TestClient``) and talk
to the plugin's T1 worker subprocess through ``/api/v1/x/<plugin>/...``.
"""

from __future__ import annotations

import ast
import base64
import contextlib
import gzip
import importlib.util
import ipaddress
import json
import os
import re
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import yaml
from fastapi.testclient import TestClient
from wharttest_server.app import create_app
from wharttest_server.runtime import PlatformRuntime

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "api-testing"
PLUGIN_ID = "com.wharttest.api-testing"
# The plugin's modules in dependency order.
_MODULE_NAMES = (
    "redact", "outbound", "scripts", "dbquery", "executor", "dataset", "store", "importers",
    "exports", "ai_prompts", "worker",
)
_ADMIN_LOGIN = {
    "email": "admin@admin.com",
    "password": os.environ.get("WHARTTEST_ADMIN_PASSWORD", "123456"),
}
MASK = "******"
RUN_FINAL = ("done", "cancelled", "failed")

_CONTRACT_ACTIONS = frozenset(
    {
        "status",
        "overview/metric",
        "environments/list",
        "environments/get",
        "environments/create",
        "environments/update",
        "environments/delete",
        "environments/set-default",
        "apis/list",
        "apis/get",
        "debug/draft",
        "debug/preview",
        "debug/save-draft",
        "apis/import-preview",
        "apis/import-preview-url",
        "apis/apply-import",
        "apis/create",
        "apis/update",
        "apis/set-status",
        "apis/delete",
        "modules/create",
        "modules/rename",
        "modules/delete",
        "models/list",
        "models/get",
        "models/expand",
        "models/apply-import",
        "models/update",
        "models/delete",
        "tests/list",
        "tests/get",
        "tests/linked-case-ids",
        "tests/create",
        "tests/update",
        "tests/delete",
        "tests/unlink",
        "scenarios/list",
        "scenarios/get",
        "scenarios/parse-dataset",
        "scenarios/create",
        "scenarios/update",
        "scenarios/delete",
        "scenarios/unlink",
        "links/notify-case-change",
        "ai/job-create",
        "ai/job-get",
        "ai/job-resume",
        "ai/job-interrupt",
        "ai/job-heartbeat",
        "ai/job-cancel",
        "ai/job-batch",
        "ai/job-discard",
        "ai/prepare-generate",
        "ai/list-apis",
        "ai/get-api",
        "ai/list-scenarios",
        "ai/get-scenario",
        "ai/list-test-items",
        "ai/get-test-item",
        "ai/get-environment",
        "ai/run-cases",
        "ai/get-run",
        "ai/list-runs",
        "ai/save-api",
        "ai/save-scenario",
        "ai/save-test-item",
        "ai/delete-api",
        "ai/delete-scenario",
        "ai/delete-test-item",
        # 宿主工具（provider: host）：action 登记在 actionPermissions、写路径在宿主
        "environment.set-variables",
        "runs/list",
        "runs/get",
        "runs/start",
        "runs/cancel",
        "runs/delete",
        "suites/list",
        "suites/get",
        "suites/create",
        "suites/update",
        "suites/delete",
        "suites/run",
        "debug/send",
        "exports/run",
        "library/clone-from-version",
        "files/upload",
        "nodes/list",
    }
)
# Server-driven AI job & node-run internals: registered handlers that are deliberately NOT in the
# manifest's actionPermissions (HTTP callers need plugin.manage; the host calls the T1 client directly).
_INTERNAL_ACTIONS = frozenset(
    {
        "ai/job-state",
        "ai/job-list-pending",
        "ai/job-mark-applied",
        "runs/node-step",
        "runs/node-finalize",
    }
)
_CONTRACT_WRITE_ACTIONS = frozenset(
    {
        "debug/send",
        "debug/save-draft",
        "environments/create",
        "environments/update",
        "environments/delete",
        "environments/set-default",
        "apis/apply-import",
        "apis/import-preview-url",
        "apis/create",
        "apis/update",
        "apis/set-status",
        "apis/delete",
        "modules/create",
        "modules/rename",
        "modules/delete",
        "models/apply-import",
        "models/update",
        "models/delete",
        "tests/create",
        "tests/update",
        "tests/delete",
        "tests/unlink",
        "scenarios/create",
        "scenarios/update",
        "scenarios/delete",
        "scenarios/unlink",
        "links/notify-case-change",
        "ai/run-cases",
        "ai/save-scenario",
        "ai/save-test-item",
        "ai/save-api",
        "ai/delete-api",
        "ai/delete-scenario",
        "ai/delete-test-item",
        "runs/start",
        "runs/cancel",
        "runs/delete",
        "suites/create",
        "suites/update",
        "suites/delete",
        "suites/run",
        "library/clone-from-version",
        "files/upload",
    }
)


# ---------- loading the plugin in-process ----------


def _load_plugin_modules() -> dict[str, ModuleType]:
    """Load the plugin's modules under private names and return them by short name.

    The sibling bundled plugins use the same top-level module names (``store``, ``worker`` ...),
    so the generic names are borrowed from ``sys.modules`` only while this plugin's files execute
    and restored right after: nothing leaks into another test module.
    """
    if _MODULES is not None:
        return _MODULES
    saved = {name: sys.modules.get(name) for name in _MODULE_NAMES}
    private_names: list[str] = []
    old_flag = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # never leave __pycache__ inside the plugin source dir
    try:
        modules: dict[str, ModuleType] = {}
        for name in _MODULE_NAMES:
            private = f"_wharttest_api_testing_test_{name}"
            spec = importlib.util.spec_from_file_location(
                private, PLUGIN_DIR / "backend" / f"{name}.py"
            )
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules[private] = module
            sys.modules[name] = module
            private_names.append(private)
            modules[name] = module
        # The plugin's sealing moved into the backend SDK: tests that exercise the behavior
        # (fail-closed writes, silent reads, the round-trip) run against the SDK's seal module.
        modules["seal"] = importlib.import_module("wharttest_plugin_sdk.seal")
        for name in _MODULE_NAMES:
            modules[name].__spec__.loader.exec_module(modules[name])
    finally:
        sys.dont_write_bytecode = old_flag
        for private in private_names:
            sys.modules.pop(private, None)
        for name, original in saved.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original
    return modules


_MODULES: dict[str, ModuleType] | None = None


@pytest.fixture(scope="module")
def at() -> SimpleNamespace:
    """The plugin's backend modules: ``at.outbound``, ``at.executor``, ``at.store`` ..."""
    global _MODULES
    if _MODULES is None:
        _MODULES = _load_plugin_modules()
    return SimpleNamespace(**_MODULES)


_SEAL_KEY_ENV = "WHARTTEST_PLUGIN_SEAL_KEY"


@pytest.fixture(scope="module", autouse=True)
def _worker_seal_key() -> Iterator[None]:
    """Give the in-process plugin modules a seal key (the host injects one for the real worker).

    The sealing primitive reads the variable per call, so tests that exercise the fail-closed
    branch delete it with a function-scoped ``monkeypatch.delenv`` — this fixture restores it.
    """
    old = os.environ.get(_SEAL_KEY_ENV)
    os.environ[_SEAL_KEY_ENV] = base64.b64encode(os.urandom(32)).decode("ascii")
    try:
        yield
    finally:
        if old is None:
            os.environ.pop(_SEAL_KEY_ENV, None)
        else:
            os.environ[_SEAL_KEY_ENV] = old


# ---------- a local HTTP target ----------

_BIG_BODY = json.dumps({"code": 0, "blob": "x" * (3 * 1024 * 1024)}).encode()
# What the local target's login route hands out. None of it may be stored in clear.
SESSION_ID = "sess-live-SECRET-0001"
ACCESS_TOKEN = "at-live-SECRET-0002"
USER_PASSWORD = "pw-live-SECRET-0003"
REFRESH_TOKENS = ("rt-live-SECRET-0004", "rt-live-SECRET-0005")
LOGIN_SECRETS = (SESSION_ID, ACCESS_TOKEN, USER_PASSWORD, *REFRESH_TOKENS)
# Credentials a case puts into its own request; they must not come back in the stored preview.
QUERY_SECRET = "query-SECRET-0006"
HEADER_SECRET = "header-SECRET-0007"
BODY_SECRET = "body-SECRET-0008"


class _TargetHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: Any) -> None:
        pass

    def _respond(
        self,
        body: bytes,
        status: int = 200,
        content_type: str = "application/json; charset=utf-8",
        extra: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Request-Id", "req-42")
        self.send_header("Set-Cookie", "sid=session-cookie-value")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _respond_cut_short(self, body: bytes, content_type: str = "application/json; charset=utf-8") -> None:
        """Announce the full length, deliver half, then close: a peer that walks away mid-body."""
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body[: len(body) // 2])
        self.wfile.flush()
        self.close_connection = True

    def _handle(self) -> None:
        parsed = urlsplit(self.path)
        query = {key: values[0] for key, values in parse_qs(parsed.query, keep_blank_values=True).items()}
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        route = parsed.path
        status = 200
        if route == "/slow":
            time.sleep(float(query.get("sec", "1")))
            payload: dict[str, Any] = {"code": 0}
        elif route == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/echo")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        elif route == "/redirect-openapi":
            self.send_response(302)
            self.send_header("Location", "/openapi.json")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        elif route == "/redirect-loop":
            self.send_response(302)
            self.send_header("Location", "/redirect-loop")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        elif route == "/openapi.json":
            self._respond(json.dumps(_OPENAPI).encode())
            return
        elif route == "/openapi.yaml":
            self._respond(
                yaml.safe_dump(_OPENAPI, allow_unicode=True, sort_keys=False).encode("utf-8"),
                content_type="application/yaml; charset=utf-8",
            )
            return
        elif route == "/text":
            self._respond(b"hello world", content_type="text/plain; charset=utf-8")
            return
        elif route == "/big":
            self._respond(_BIG_BODY)
            return
        elif route == "/blob":
            # A body of ``kb`` kilobytes: big enough to be cut in a result preview, small to serve.
            size = int(float(query.get("kb", "9")) * 1024)
            self._respond(json.dumps({"code": 0, "blob": "x" * size}).encode())
            return
        elif route == "/headers":
            count = int(query.get("n", "40"))
            self._respond(b"{}", extra={f"X-R-{index:03d}": str(index) for index in range(count)})
            return
        elif route == "/gzip":
            self._respond(gzip.compress(json.dumps({"code": 0, "gz": True}).encode()), extra={"Content-Encoding": "gzip"})
            return
        elif route == "/drip":
            # Headers and a first chunk arrive at once; the rest only arrives much later.
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2000")
            self.end_headers()
            self.wfile.write(b'{"first": true, ')
            self.wfile.flush()
            time.sleep(float(query.get("sec", "3")))
            self.wfile.write(b' "rest": "' + b"x" * 1970 + b'"}')
            return
        elif route == "/cut-short.json":
            self._respond_cut_short(json.dumps(_OPENAPI).encode())
            return
        elif route == "/cut-short.yaml":
            self._respond_cut_short(
                yaml.safe_dump(_OPENAPI, allow_unicode=True, sort_keys=False).encode("utf-8"),
                content_type="application/yaml; charset=utf-8",
            )
            return
        elif route == "/login":
            # Shaped like a real login response: credentials under the usual key names.
            payload = {
                "code": 0,
                "data": {"token": "tok-live-123456"},
                "session": {"sessionId": SESSION_ID, "role": "admin"},
                "accessToken": ACCESS_TOKEN,
                "user": {"id": "u-1", "displayName": "Tester", "password": USER_PASSWORD},
                "refresh": [{"refreshToken": token} for token in REFRESH_TOKENS],
            }
        elif route == "/deep":
            # Valid JSON nested far deeper than a Python recursion can walk (built as text).
            depth = int(query.get("n", "1500"))
            body = '{"deep": ' + '{"a":' * depth + f'{{"sessionId": "{SESSION_ID}"}}' + "}" * depth
            body += f', "sessionId": "{SESSION_ID}"}}'
            self._respond(body.encode())
            return
        elif route == "/form-login":
            # The OAuth style token response: application/x-www-form-urlencoded.
            self._respond(
                urlencode({"access_token": ACCESS_TOKEN, "token_type": "Bearer", "expires_in": "3600"}).encode(),
                content_type="application/x-www-form-urlencoded",
            )
            return
        elif route.startswith("/status/"):
            status = int(route.rsplit("/", 1)[1])
            payload = {"code": status, "error": "boom" if status >= 400 else None}
        else:
            payload = {
                "code": 0,
                "message": "ok",
                "method": self.command,
                "path": route,
                "query": query,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "body": body.decode("utf-8", "replace"),
                "token": "tok-live-123456",
                "items": [{"id": 1, "status": "paid"}, {"id": 2, "status": "new"}],
                "nested": {"a": {"b": "deep"}},
            }
        self._respond(json.dumps(payload).encode(), status=status)

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_PATCH = _handle
    do_DELETE = _handle


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A client that stops reading a truncated body closes early; that is expected here.
        return


def _serve(server: ThreadingHTTPServer) -> Iterator[str]:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def target() -> Iterator[str]:
    """Base URL of the local HTTP target used by every send / execution test."""
    yield from _serve(_QuietServer(("127.0.0.1", 0), _TargetHandler))


@pytest.fixture(scope="module")
def https_target(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, str]]:
    """A self-signed HTTPS target: ``https://localhost:<port>`` and its 127.0.0.1 spelling."""
    pytest.importorskip("cryptography")
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    folder = tmp_path_factory.mktemp("api-testing-tls")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = folder / "cert.pem", folder / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert_path), str(key_path))
    server = _QuietServer(("127.0.0.1", 0), _TargetHandler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"https://localhost:{port}", f"https://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


# ---------- helpers ----------

# The outbound guard is default-deny (WHTEST-826) and the whitelist travels through
# _host.outboundTargets. Tests talk to a local throw-away server on 127.0.0.1: the default host
# context injects the loopback whitelist, exactly the shape a configured project policy has.
LOCAL_ALLOWLIST = ("127.0.0.0/8", "::1", "localhost")


def _host(
    project: str = "p-1",
    tenant: str = "t-1",
    user: str = "Tester",
    outbound: list[str] | None = None,
) -> dict[str, Any]:
    host: dict[str, Any] = {
        "tenantId": tenant,
        "projectId": project,
        "userId": f"u-{user}",
        "userDisplayName": user,
    }
    # None = a project whose whitelist covers the loopback range (what the e2e bootstrap
    # configures); [] = a project with no whitelist at all (every send denied).
    host["outboundTargets"] = list(LOCAL_ALLOWLIST if outbound is None else outbound)
    return host


def _invoke(runtime: Any, action: str, payload: dict[str, Any] | None = None, **scope: str) -> dict[str, Any]:
    return runtime.handle_invoke(action, {**(payload or {}), "_host": _host(**scope)})


def _ok(runtime: Any, action: str, payload: dict[str, Any] | None = None, **scope: str) -> dict[str, Any]:
    res = _invoke(runtime, action, payload, **scope)
    assert res.get("ok") is True, (action, res)
    return res


def _item(runtime: Any, action: str, payload: dict[str, Any] | None = None, **scope: str) -> dict[str, Any]:
    return _ok(runtime, action, payload, **scope)["item"]


def _wait_until(predicate: Callable[[], bool], timeout: float = 20.0, interval: float = 0.03) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError("condition not met in time")


def _wait_run(runtime: Any, run_id: str, **scope: str) -> dict[str, Any]:
    state: dict[str, Any] = {}

    def _poll() -> bool:
        state["item"] = _item(runtime, "runs/get", {"id": run_id}, **scope)
        return state["item"]["status"] in RUN_FINAL

    _wait_until(_poll)
    return state["item"]


@pytest.fixture
def runtime(at: SimpleNamespace, tmp_path: Path) -> Iterator[Any]:
    """A fresh plugin runtime on an empty data directory; every background run is joined on exit."""
    rt = at.worker.ApiTestingRuntime(at.store.ApiTestingStore(tmp_path / "data"))
    yield rt
    for active in list(rt._active.values()):
        active.thread.join(20)


def _seed_environment(runtime: Any, base_url: str, project: str = "p-1", **extra: Any) -> dict[str, Any]:
    return _item(
        runtime,
        "environments/create",
        {"name": "测试环境", "baseUrl": base_url, "insecureSkipVerify": False, **extra},
        project=project,
    )


def _seed_api(runtime: Any, name: str, path: str, *, method: str = "GET", version: str = "v1", **extra: Any) -> dict[str, Any]:
    return _item(
        runtime,
        "apis/create",
        {"projectVersionId": version, "name": name, "method": method, "path": path, **extra},
    )


def _create_item(runtime: Any, name: str, path: str, *, method: str = "GET", **fields: Any) -> dict[str, Any]:
    # 接口用例必须挂接口（树上不再有「独立用例」分组）：夹具默认按 method+path 就地建一个接口
    # 挂上去；要挂到测试自己准备的接口时显式传 apiId。
    if not fields.get("apiId"):
        fields = {
            **fields,
            "apiId": _seed_api(runtime, name, path, method=method, version=str(fields.get("projectVersionId") or "v1"))["id"],
        }
    return _item(
        runtime,
        "tests/create",
        {"projectVersionId": "v1", "name": name, "request": {"method": method, "path": path}, **fields},
    )


def _sample_outcome(at: SimpleNamespace, body: str | None = None, status: int = 200) -> Any:
    text = body if body is not None else (
        '{"code": 0, "msg": "hello world", "ok": true, "price": "9.5", "nothing": null, '
        '"items": [1, 2, 3], "list": [{"id": 1, "tags": ["a", "b"]}, {"id": 2, "tags": []}], '
        '"deep": {"a": {"b": "found"}}}'
    )
    data, _error = at.executor._parse_json(text)
    return at.executor.Outcome(
        status_code=status,
        headers={"Content-Type": "application/json; charset=utf-8", "X-Token": "t-1"},
        body_text=text,
        duration_ms=42,
        json_data=data,
    )


def _assert(at: SimpleNamespace, outcome: Any, source: str, prop: str, operator: str, value: str) -> dict[str, Any]:
    return at.executor.evaluate_assertions(
        [{"source": source, "property": prop, "operator": operator, "value": value}], outcome
    )[0]


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


# ======================================================================
# outbound: guard + sender
# ======================================================================



def _send(at_ns: SimpleNamespace, request: Any, **options: Any) -> dict[str, Any]:
    return at_ns.outbound.send(request, allowed_targets=LOCAL_ALLOWLIST, **options)




def test_outbound_guard_blocks_metadata_multicast_and_reserved(at: SimpleNamespace) -> None:
    guard = at.outbound
    blocked = [
        "169.254.169.254",  # cloud metadata
        "169.254.0.1",
        "224.0.0.1",
        "239.255.255.250",
        "240.0.0.1",
        "255.255.255.255",
        "0.0.0.0",
        "fe80::1",
        "fe80::a9fe:a9fe",
        "ff02::1",
        "::",
        # IPv6 spellings of 169.254.169.254
        "::ffff:169.254.169.254",
        "64:ff9b::a9fe:a9fe",
        "2002:a9fe:a9fe::1",
        "::a9fe:a9fe",
    ]
    for text in blocked:
        assert guard.is_blocked_ip(ipaddress.ip_address(text)), text
        url = f"http://[{text}]/x" if ":" in text else f"http://{text}/x"
        with pytest.raises(guard.OutboundError) as excinfo:
            guard.resolve_target(url)
        assert excinfo.value.code == "target_blocked", text

    allowed = [
        "127.0.0.1", "127.8.8.8", "::1",
        "10.1.2.3", "172.16.5.6", "172.31.255.1", "192.168.1.20",
        "172.32.0.1", "8.8.8.8", "fc00::1", "fd12::1", "2001:4860:4860::8888",
    ]
    for text in allowed:
        assert not guard.is_blocked_ip(ipaddress.ip_address(text)), text
        url = f"http://[{text}]/x" if ":" in text else f"http://{text}/x"
        # Default-deny (WHTEST-826): an address only resolves when its own entry whitelists it.
        assert guard.resolve_target(url, allowed=[text]).addresses == (text,), text
        with pytest.raises(guard.OutboundError) as excinfo:
            guard.resolve_target(url, allowed=[])
        assert excinfo.value.code == "target_not_allowed", text


def test_outbound_guard_resolves_hostnames_and_rejects_on_any_blocked_address(
    at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard = at.outbound
    # The guard lives in the backend SDK: patching its module-level ``resolve_host`` is what
    # ``resolve_target`` actually calls (the plugin's outbound only re-exports the surface).
    sdk_outbound = importlib.import_module("wharttest_plugin_sdk.outbound")
    seen: list[tuple[str, int]] = []

    def _resolve_to_mixed(host: str, port: int, **_kwargs: Any) -> list[str]:
        seen.append((host, port))
        return ["10.0.0.5", "169.254.169.254"]

    monkeypatch.setattr(sdk_outbound, "resolve_host", _resolve_to_mixed)
    with pytest.raises(guard.OutboundError) as excinfo:
        guard.resolve_target("http://metadata.google.internal:8080/computeMetadata/v1/")
    assert excinfo.value.code == "target_blocked"
    assert seen == [("metadata.google.internal", 8080)]
    # The hard floor beats any whitelist entry: a covered block can never be allowed.
    with pytest.raises(guard.OutboundError) as excinfo:
        guard.resolve_target(
            "http://metadata.google.internal:8080/computeMetadata/v1/", allowed=["0.0.0.0/0"]
        )
    assert excinfo.value.code == "target_blocked"

    monkeypatch.setattr(
        sdk_outbound, "resolve_host", lambda host, port, **_kw: ["10.0.0.5", "192.168.1.9"]
    )
    resolved = guard.resolve_target(
        "https://intranet.example.test/api?x=1", allowed=["intranet.example.test"]
    )
    assert resolved.addresses == ("10.0.0.5", "192.168.1.9")
    assert (resolved.scheme, resolved.port, resolved.path) == ("https", 443, "/api?x=1")
    with pytest.raises(guard.OutboundError) as excinfo:
        guard.resolve_target("https://intranet.example.test/api?x=1", allowed=[])
    assert excinfo.value.code == "target_not_allowed"


def test_outbound_guard_real_resolution_is_bounded(at: SimpleNamespace) -> None:
    guard = at.outbound
    local = guard.resolve_target("http://localhost:8080/echo", allowed=["localhost", "127.0.0.0/8"])
    assert local.port == 8080
    assert local.addresses and all(ipaddress.ip_address(a).is_loopback for a in local.addresses)
    assert local.host_header == "localhost:8080"
    with pytest.raises(guard.OutboundError) as excinfo:
        guard.resolve_target("http://does-not-exist.invalid/", allowed=["does-not-exist.invalid"])
    assert excinfo.value.code == "dns_error"


def test_outbound_guard_rejects_non_http_urls(at: SimpleNamespace) -> None:
    guard = at.outbound
    bad_urls = [
        "ftp://example.com/x",
        "file:///etc/passwd",
        "gopher://127.0.0.1/",
        "http://",
        "http://user:pass@example.com/",
        "http://example.com:bad/",
        "http://example.com/a b",
        "http://example.com/\r\nX-Injected: 1",
        "",
        "   ",
    ]
    for url in bad_urls:
        with pytest.raises(guard.OutboundError) as excinfo:
            guard.resolve_target(url)
        assert excinfo.value.code == "invalid_url", url


def test_outbound_allowlist_parsing_is_fail_closed(at: SimpleNamespace) -> None:
    guard = at.outbound
    allowlist = guard.parse_allowlist(
        [" 10.0.0.5 ", "10.0.0.0/8", "API.Example.COM.", "myhost", "", "not a host!", "*.corp"]
    )
    # IP literal entries are canonicalized (mapped spellings agree), CIDRs stay networks,
    # hostnames are lowercased without their root dot; garbage entries are dropped, never widened.
    assert allowlist.addresses == frozenset({"10.0.0.5"})
    assert [str(net) for net in allowlist.networks] == ["10.0.0.0/8"]
    assert allowlist.hostnames == frozenset({"api.example.com", "myhost"})
    assert not allowlist.empty()

    assert guard.parse_allowlist([]).empty()
    assert guard.parse_allowlist(None).empty()
    assert guard.parse_allowlist(["", "  "]).empty()


def test_outbound_whitelist_semantics(at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    guard = at.outbound
    # Deterministic DNS: each name resolves to a fixed address set (no network in tests).
    # Patched on the SDK's outbound module — that is where ``resolve_target`` resolves.
    sdk_outbound = importlib.import_module("wharttest_plugin_sdk.outbound")
    monkeypatch.setattr(
        sdk_outbound,
        "resolve_host",
        lambda host, port, **_kw: {
            "api.example.com": ["93.184.216.34"],
            "a.api.example.com": ["93.184.216.34"],
            "api.example.com.evil.test": ["6.6.6.6"],
            "intra.corp": ["10.1.2.3", "10.1.2.4"],
            "mixed.corp": ["10.1.2.3", "8.8.8.8"],
            "cdn.example.com": ["8.8.8.8", "1.1.1.1"],
        }.get(host, []),
    )

    def _reject(url: str, allowed: Any) -> None:
        with pytest.raises(guard.OutboundError) as excinfo:
            guard.resolve_target(url, allowed=allowed)
        assert excinfo.value.code == "target_not_allowed", url

    # An empty (or missing) allowlist denies everything, loopback included.
    _reject("http://127.0.0.1:8080/x", [])
    _reject("http://127.0.0.1:8080/x", None)
    _reject("https://api.example.com/x", [])

    # Literal IP: exact entry or covering CIDR; anything else misses.
    assert guard.resolve_target("http://10.0.0.5/x", allowed=["10.0.0.5"]).addresses == ("10.0.0.5",)
    assert guard.resolve_target("http://192.168.1.20/x", allowed=["192.168.0.0/16"]).addresses == (
        "192.168.1.20",
    )
    _reject("http://10.0.0.6/x", ["10.0.0.5"])

    # Hostname entries match exactly (case-insensitive, one root dot) — no suffix/wildcard magic.
    assert guard.resolve_target("https://api.example.com/x", allowed=["API.Example.com."]).hostname
    _reject("https://a.api.example.com/x", ["api.example.com"])
    _reject("https://api.example.com.evil.test/x", ["api.example.com"])
    _reject("https://api.example.com/x", ["example.com"])

    # A bare IPv6 literal must carry its own entry; mapped IPv4-in-IPv6 spellings hit the IPv4 one.
    assert guard.resolve_target("http://[fd12::1]/x", allowed=["fd12::1"]).addresses == ("fd12::1",)
    assert guard.resolve_target("http://[::ffff:10.0.0.5]/x", allowed=["10.0.0.5"]).addresses
    _reject("http://[::ffff:8.8.8.8]/x", ["10.0.0.5"])

    # Hostname resolution: every resolved address must land in a listed CIDR — the connection may
    # pin to any one of them. A single outside address rejects the target.
    assert guard.resolve_target("http://intra.corp/x", allowed=["10.0.0.0/8"]).addresses == (
        "10.1.2.3",
        "10.1.2.4",
    )
    _reject("http://mixed.corp/x", ["10.0.0.0/8"])
    # An exact hostname entry alone is sufficient regardless of what DNS returns.
    assert guard.resolve_target("http://cdn.example.com/x", allowed=["cdn.example.com"]).addresses

    # The error names the remedy: configure the project whitelist.
    with pytest.raises(guard.OutboundError) as excinfo:
        guard.resolve_target("http://9.9.9.9/x", allowed=[])
    assert "白名单" in excinfo.value.message
    with pytest.raises(guard.OutboundError) as excinfo:
        guard.resolve_target("http://9.9.9.9/x", allowed=["10.0.0.5"])
    assert "9.9.9.9" in excinfo.value.message and "白名单" in excinfo.value.message


def test_send_without_allowlist_never_leaves_loopback_policy(
    at: SimpleNamespace, target: str
) -> None:
    # send() with no allowlist at all is the fail-closed default: a caller that forgets the
    # project policy can never open the net, even to a reachable local server.
    with pytest.raises(at.outbound.OutboundError) as excinfo:
        at.outbound.send(at.outbound.PreparedRequest("GET", f"{target}/echo"))
    assert excinfo.value.code == "target_not_allowed"


def test_send_request_against_local_http_server(at: SimpleNamespace, target: str) -> None:
    guard = at.outbound

    res = _send(at, guard.PreparedRequest("GET", f"{target}/echo?page=1&q=%E4%B8%AD%E6%96%87"))
    assert res["statusCode"] == 200 and res["statusText"] == "OK"
    assert res["error"] is None and res["truncated"] is False
    assert res["headers"]["X-Request-Id"] == "req-42"
    body = json.loads(res["body"])
    assert body["method"] == "GET" and body["path"] == "/echo"
    assert body["query"] == {"page": "1", "q": "中文"}
    assert res["size"] == len(res["body"].encode("utf-8"))

    res = _send(
        at,
        guard.PreparedRequest(
            "POST", f"{target}/echo", [("Content-Type", "application/json"), ("X-Custom", "v1")], b'{"a": 1}'
        )
    )
    body = json.loads(res["body"])
    assert body["method"] == "POST" and json.loads(body["body"]) == {"a": 1}
    assert body["headers"]["content-type"] == "application/json"
    assert body["headers"]["x-custom"] == "v1"
    assert body["headers"]["host"] == urlsplit(target).netloc
    assert res["durationMs"] >= 0

    # An empty-bodied POST announces Content-Length: 0 (like curl) and sends no body.
    body = json.loads(_send(at, guard.PreparedRequest("POST", f"{target}/echo"))["body"])
    assert body["headers"]["content-length"] == "0" and body["body"] == ""


def test_send_does_not_follow_redirects_and_handles_special_bodies(at: SimpleNamespace, target: str) -> None:
    guard = at.outbound

    res = _send(at, guard.PreparedRequest("GET", f"{target}/redirect"))
    assert res["statusCode"] == 302 and res["headers"]["Location"] == "/echo"

    res = _send(at, guard.PreparedRequest("GET", f"{target}/status/503"))
    assert res["statusCode"] == 503 and json.loads(res["body"])["error"] == "boom"

    # The body is cut at 2 MB and flagged, never buffered without limit.
    res = _send(at, guard.PreparedRequest("GET", f"{target}/big"))
    assert res["statusCode"] == 200 and res["truncated"] is True
    assert res["size"] == 2 * 1024 * 1024

    # A peer that closes before delivering the announced Content-Length is flagged as an
    # incomplete read, not mistaken for the end of a complete body.
    res = _send(at, guard.PreparedRequest("GET", f"{target}/cut-short.json"))
    assert res["truncated"] is True and "不完整" in (res["error"] or "")

    res = _send(at, guard.PreparedRequest("GET", f"{target}/gzip"))
    assert json.loads(res["body"]) == {"code": 0, "gz": True} and res["truncated"] is False

    res = _send(at, guard.PreparedRequest("GET", f"{target}/text"))
    assert res["body"] == "hello world"

    # URL import raises the ceiling and keeps the raw bytes so the document's own encoding can
    # be detected; both switches are per call and never change the defaults exercised above.
    res = _send(at, guard.PreparedRequest("GET", f"{target}/echo"), max_response_bytes=64, with_raw_body=True)
    assert res["truncated"] is True and res["size"] == len(res["bodyBytes"]) == 64
    assert "bodyBytes" not in _send(at, guard.PreparedRequest("GET", f"{target}/echo"))


def test_send_failures_are_typed_errors(at: SimpleNamespace, target: str) -> None:
    guard = at.outbound

    with pytest.raises(guard.OutboundError) as excinfo:
        _send(at, guard.PreparedRequest("GET", "http://169.254.169.254/latest/meta-data/"))
    assert excinfo.value.code == "target_blocked"

    # One total budget per request, not per socket read.
    with pytest.raises(guard.OutboundError) as excinfo:
        _send(at, guard.PreparedRequest("GET", f"{target}/slow?sec=1.5"), timeout=0.3)
    assert excinfo.value.code == "timeout"

    res = _send(at, guard.PreparedRequest("GET", f"{target}/drip?sec=2"), timeout=0.5)
    assert res["statusCode"] == 200 and res["truncated"] is True
    assert res["error"] and "超时" in res["error"]
    assert res["body"].startswith('{"first": true, ')

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    with pytest.raises(guard.OutboundError) as excinfo:
        _send(at, guard.PreparedRequest("GET", f"http://127.0.0.1:{closed_port}/echo"), timeout=3)
    assert excinfo.value.code == "connect_error"

    # A rendered value must never break out of its own header line.
    with pytest.raises(guard.OutboundError) as excinfo:
        _send(at, guard.PreparedRequest("GET", f"{target}/echo", [("X-Test", "a\r\nInjected: 1")]))
    assert excinfo.value.code == "request_error"

    with pytest.raises(guard.OutboundError) as excinfo:
        _send(at, guard.PreparedRequest("POST", f"{target}/echo", [], b"x" * (5 * 1024 * 1024 + 1)))
    assert excinfo.value.code == "request_error"


def test_send_over_https_verifies_certificates_unless_disabled(
    at: SimpleNamespace, https_target: tuple[str, str]
) -> None:
    guard = at.outbound
    by_name, by_ip = https_target
    with pytest.raises(guard.OutboundError) as excinfo:
        _send(at, guard.PreparedRequest("GET", f"{by_ip}/echo"))
    assert excinfo.value.code == "tls_error"

    res = _send(at, guard.PreparedRequest("GET", f"{by_ip}/echo"), insecure_skip_verify=True)
    assert res["statusCode"] == 200 and json.loads(res["body"])["code"] == 0

    # ``localhost`` may resolve to ::1 first: the sender falls through to the next address.
    res = _send(at, guard.PreparedRequest("GET", f"{by_name}/echo"), insecure_skip_verify=True)
    assert res["statusCode"] == 200


# ======================================================================
# redact: by-name default redaction of everything a run result stores
# ======================================================================


def test_redact_masks_credential_like_keys_at_any_depth(at: SimpleNamespace) -> None:
    redact = at.redact
    mask = redact.MASK
    document = {
        "sessionId": SESSION_ID,
        "ACCESS_TOKEN": ACCESS_TOKEN,
        "refresh_token": "rt-1234",
        "Password": "pw-1234",
        "passwd": "pw-2345",
        "PWD": "pw-3456",
        "api_key": "k-1234",
        "apiKey": "k-2345",
        "X-Access-Key": "k-3456",
        "credentials": "c-1234",
        "Authorization": "a-1234",
        "Cookie": "co-1234",
        "userSecret": "s-1234",
        "nested": {
            "sessionId": SESSION_ID,
            "name": "visible",
            "list": [{"password": "pw-4567", "note": "keep"}, {"name": "second"}],
            "deeper": [[{"apiKey": "k-4567"}, "plain"], 3.5, None, True],
        },
        "session": {"sessionId": SESSION_ID, "role": "admin"},
        "items": ["plain", 7, 1.5, None, False],
        "role": "admin",
        "id": 7,
        "ok": True,
        "count": 0,
        "password": None,
        "emptyToken": "",
        "token": "abc",
    }
    original = json.dumps(document)
    masked: set[str] = set()
    out = redact.redact_json(document, masked)

    assert out == {
        "sessionId": mask,
        "ACCESS_TOKEN": mask,
        "refresh_token": mask,
        "Password": mask,
        "passwd": mask,
        "PWD": mask,
        "api_key": mask,
        "apiKey": mask,
        "X-Access-Key": mask,
        "credentials": mask,
        "Authorization": mask,
        "Cookie": mask,
        "userSecret": mask,
        "nested": {
            "sessionId": mask,
            "name": "visible",
            "list": [{"password": mask, "note": "keep"}, {"name": "second"}],
            "deeper": [[{"apiKey": mask}, "plain"], 3.5, None, True],
        },
        # A container under a matching key is kept; its own keys decide what is hidden inside.
        "session": {"sessionId": mask, "role": "admin"},
        "items": ["plain", 7, 1.5, None, False],
        "role": "admin",
        "id": 7,
        "ok": True,
        "count": 0,
        "password": None,
        "emptyToken": "",
        "token": mask,
    }
    assert json.dumps(document) == original  # the caller's data is never touched
    # The masked values are reported so that other previews can hide the very same strings ...
    assert {SESSION_ID, ACCESS_TOKEN, "pw-1234", "rt-1234", "pw-4567", "k-4567"} <= masked
    assert "admin" not in masked
    # ... but very short ones are not: matching "abc" elsewhere would hide unrelated values.
    assert out["token"] == mask and "abc" not in masked
    # Documented gap: a container under a matching key is only masked by its own inner keys.
    nested_token = {"token": {"value": "abc-12345", "kind": "Bearer"}}
    assert redact.redact_json(nested_token) == nested_token
    assert redact.redact_json(document) == out  # works without a collector
    assert redact.redact_json("plain") == "plain" and redact.redact_json(7) == 7

    sensitive = redact.is_sensitive_name
    for name in ("sessionId", "X-SESSION-ID", "apikey", "API_KEY", "accessKey", "access-key",
                 "refreshToken", "pwd", "credentials", "user_credentials", "sessions", "csrftoken"):
        assert sensitive(name), name
    for name in ("id", "role", "name", "tok", "key", "keyword", "count", "", None):
        assert not sensitive(name), name


def test_redact_text_handles_json_and_plain_text(at: SimpleNamespace) -> None:
    redact = at.redact
    mask = redact.MASK

    pretty = json.dumps({"sessionId": SESSION_ID, "role": "admin", "n": 1}, ensure_ascii=False, indent=2)
    assert redact.redact_text_collecting(pretty) == (
        json.dumps({"sessionId": mask, "role": "admin", "n": 1}, ensure_ascii=False),
        {SESSION_ID},
    )
    # Nothing to mask: the text comes back byte for byte, formatting included.
    plain = '{ "role": "admin",  "n" : 1 }'
    assert redact.redact_text_collecting(plain) == (plain, set())
    assert json.loads(redact.redact_text('[{"password": "pw-12345"}, "x"]')) == [{"password": mask}, "x"]

    # Not JSON (or no longer parseable): the "key": "value" form is masked wherever it appears.
    prose = f'login ok {{"sessionId": "{SESSION_ID}", "role": "admin"}} done'
    assert redact.redact_text(prose) == f'login ok {{"sessionId": "{mask}", "role": "admin"}} done'
    fragment = f'"accessToken": "{ACCESS_TOKEN}", "role": "admin"'  # a cut-off body
    assert redact.redact_text(fragment) == f'"accessToken": "{mask}", "role": "admin"'
    refresh = REFRESH_TOKENS[0]
    assert redact.redact_text_collecting(f'{{"refresh_token": "{refresh}"}}') == (
        f'{{"refresh_token": "{mask}"}}',
        {refresh},
    )

    # Values that merely look like a pair are left alone, because the string escapes are respected.
    tricky = '{"note": "say \\"token\\": \\"abc\\" at home", "token": "tok-12345"}'
    assert json.loads(redact.redact_text(tricky)) == {"note": 'say "token": "abc" at home', "token": mask}

    # Case-insensitive keys; an empty value has nothing to hide; single quotes are not JSON.
    assert redact.redact_text('{"PASSWORD": "pw-12345"}') == f'{{"PASSWORD": "{mask}"}}'
    assert redact.redact_text('{"password": ""}') == '{"password": ""}'
    assert redact.redact_text("{Password: 'pw-12345'}") == "{Password: 'pw-12345'}"
    # Robust inputs: empty, None, scalars, a byte-order mark, JSON nested far too deep to walk.
    assert redact.redact_text("") == "" and redact.redact_text(None) == ""
    assert redact.redact_text("just text") == "just text" and redact.redact_text("42") == "42"
    with_bom = chr(0xFEFF) + f'{{"sessionId": "{SESSION_ID}"}}'
    assert SESSION_ID not in redact.redact_text(with_bom)
    deep = "[" * 3000 + '"x"' + "]" * 3000
    assert redact.redact_text(deep) == deep


def test_redact_query_url_and_body_redactor(at: SimpleNamespace) -> None:
    redact = at.redact
    mask = redact.MASK

    query = f"page=1&token=abc-12345&access%5Ftoken={ACCESS_TOKEN}&ACCESS_TOKEN=x-12345&name=n&empty=&pwd="
    out, masked = redact.redact_query_collecting(query)
    assert out == f"page=1&token={mask}&access%5Ftoken={mask}&ACCESS_TOKEN={mask}&name=n&empty=&pwd="
    assert masked == {"abc-12345", ACCESS_TOKEN, "x-12345"}
    assert redact.redact_url(f"http://h.test/login?{query}") == f"http://h.test/login?{out}"
    assert redact.redact_url("http://h.test/path") == "http://h.test/path"
    assert redact.redact_query("") == "" and redact.redact_url(None) == ""

    form_body = f"access_token={ACCESS_TOKEN}&token_type=Bearer&expires_in=3600"
    form = redact.BodyRedactor(form_body, form=True)
    # The rule is a substring match on the name: ``token_type`` is masked along with the token.
    assert form.redacted == f"access_token={mask}&token_type={mask}&expires_in=3600"
    assert form.masked_values == {ACCESS_TOKEN, "Bearer"}
    assert form.excerpt("access_token=abc-12345&x=1") == f"access_token={mask}&x=1"
    body = redact.BodyRedactor(f'{{"sessionId": "{SESSION_ID}", "role": "admin"}}')
    assert body.form is False and body.masked_values == {SESSION_ID}
    assert json.loads(body.redacted) == {"sessionId": mask, "role": "admin"}
    assert body.excerpt(f'"sessionId": "{SESSION_ID}"') == f'"sessionId": "{mask}"'


# ======================================================================
# executor: variables, request building, JSONPath-lite, assertions
# ======================================================================

_ENV = {
    "baseUrl": "https://{{host}}/api",
    "variables": [
        {"key": "host", "value": "api.test"},
        {"key": "token", "value": "secret-token", "secret": True},
        {"key": "page", "value": "1"},
    ],
    "headers": [
        {"key": "X-Env", "value": "e"},
        {"key": "Authorization", "value": "Bearer {{token}}"},
    ],
}
# Every string the previews must never contain: the secret variable's value.
_SECRET = "secret-token"


def test_render_template_keeps_unknown_placeholders(at: SimpleNamespace) -> None:
    render = at.executor.render_template
    assert render("{{ a }} x {{b}} {{}} {{c}}", {"a": "1", "b": 2}) == "1 x 2 {{}} {{c}}"
    assert render("", {"a": "1"}) == ""
    assert render("plain", {}) == "plain"
    variables = at.executor.environment_variables(_ENV)
    assert variables == {"host": "api.test", "token": "secret-token", "page": "1"}


def test_build_request_renders_url_query_headers_and_body(at: SimpleNamespace) -> None:
    executor = at.executor
    variables = executor.environment_variables(_ENV)
    request = executor.normalize_request(
        {
            "method": "post",
            "path": "/orders/{{page}}?x=1",
            "query": [
                {"key": "q", "value": "中 文&"},
                {"key": "skip", "value": "1", "enabled": False},
            ],
            "headers": [
                {"key": "x-env", "value": "override"},
                {"key": "X-Missing", "value": "{{nope}}"},
            ],
            "bodyType": "json",
            "body": '{"token": "{{token}}", "keep": "{{unknown}}"}',
        }
    )
    assert request["method"] == "POST"
    assert request["query"][0] == {"key": "q", "value": "中 文&", "enabled": True}

    rendered = executor.build_request(request, _ENV, variables)
    assert rendered.method == "POST"
    assert rendered.url == "https://api.test/api/orders/1?x=1&q=%E4%B8%AD+%E6%96%87%26"
    assert rendered.query == "x=1&q=%E4%B8%AD+%E6%96%87%26"
    headers = dict(rendered.headers)
    assert headers["X-Env"] == "override"
    assert headers["Authorization"] == "Bearer secret-token"
    assert headers["X-Missing"] == "{{nope}}"
    assert headers["Content-Type"] == "application/json"
    assert json.loads(rendered.body_text) == {"token": "secret-token", "keep": "{{unknown}}"}

    # The same request rendered for a report: secret variables and credential headers are masked.
    masked_env = executor.masked_environment(_ENV)
    assert executor.known_secrets(_ENV) == ["secret-token"]
    preview = executor.preview_request(
        executor.build_request(request, masked_env, executor.environment_variables(masked_env)),
        executor.known_secrets(_ENV),
    )
    assert preview["headers"]["Authorization"] == MASK
    assert json.loads(preview["body"]) == {"token": MASK, "keep": "{{unknown}}"}
    assert "secret-token" not in json.dumps(preview)

    # A secret substituted into the query is masked in the encoded URL as well.
    secret_query = executor.normalize_request(
        {"method": "GET", "path": "/echo", "query": [{"key": "t", "value": "{{token}}"}]}
    )
    masked = executor.build_request(secret_query, masked_env, executor.environment_variables(masked_env))
    preview_of_masked = executor.preview_request(masked, executor.known_secrets(_ENV))
    assert masked.url == "https://api.test/api/echo?t=%2A%2A%2A%2A%2A%2A"
    assert (preview_of_masked["url"], preview_of_masked["query"]) == (
        "https://api.test/api/echo?t=******",
        "t=******",
    )
    real = executor.build_request(secret_query, _ENV, variables)
    assert real.url == "https://api.test/api/echo?t=secret-token"
    assert executor.preview_request(real, ["secret-token"])["url"] == "https://api.test/api/echo?t=******"


def test_build_request_url_and_body_types(at: SimpleNamespace) -> None:
    executor = at.executor
    build = executor.build_request

    absolute = build(executor.normalize_request({"method": "GET", "path": "HTTP://other.test/x"}), None, {})
    assert absolute.url == "http://other.test/x"

    base = build(executor.normalize_request({"method": "GET", "path": "/orders"}), {"baseUrl": "https://h.test/api/v1/"}, {})
    assert base.url == "https://h.test/api/v1/orders"

    with pytest.raises(at.outbound.OutboundError) as excinfo:
        build(executor.normalize_request({"method": "GET", "path": "/orders"}), None, {})
    assert excinfo.value.code == "invalid_url"
    with pytest.raises(at.outbound.OutboundError) as excinfo:
        build(executor.normalize_request({"method": "GET", "path": "ftp://h.test/x"}), {"baseUrl": "https://h.test"}, {})
    assert excinfo.value.code == "invalid_url"

    form = build(
        executor.normalize_request({"method": "POST", "path": "/f", "bodyType": "form", "body": "a=1&b={{page}}"}),
        {"baseUrl": "https://h.test", "variables": [{"key": "page", "value": "2"}]},
        {"page": "2"},
    )
    assert (form.body_text, dict(form.headers)["Content-Type"]) == (
        "a=1&b=2",
        "application/x-www-form-urlencoded",
    )
    raw = build(
        executor.normalize_request({"method": "POST", "path": "/r", "bodyType": "raw", "body": "<x/>", "contentType": "application/xml"}),
        {"baseUrl": "https://h.test"},
        {},
    )
    assert (raw.body, dict(raw.headers)["Content-Type"]) == (b"<x/>", "application/xml")
    none = build(executor.normalize_request({"method": "GET", "path": "/n"}), {"baseUrl": "https://h.test"}, {})
    assert none.body is None and "Content-Type" not in dict(none.headers)

    # WHTEST-2120：bodyType none 只控制不发送请求体；归一化保留 body / contentType，切回 json 不丢内容。
    kept = executor.normalize_request(
        {"method": "POST", "path": "/n", "bodyType": "none", "body": '{"a": 1}', "contentType": "application/json"}
    )
    assert (kept["bodyType"], kept["body"], kept["contentType"]) == ("none", '{"a": 1}', "application/json")
    hidden = build(kept, {"baseUrl": "https://h.test"}, {})
    assert hidden.body is None and "Content-Type" not in dict(hidden.headers)


def test_normalize_request_assertions_and_extracts(at: SimpleNamespace) -> None:
    executor = at.executor

    request = executor.normalize_request({"path": "/only-path"}, {"method": "put", "path": "/api", "contentType": "text/plain"})
    assert request["method"] == "PUT" and request["path"] == "/only-path" and request["contentType"] == "text/plain"
    assert request["query"] == [] and request["bodyType"] == "none"

    with pytest.raises(executor.InvalidInput) as excinfo:
        executor.normalize_request({"method": "BAD METHOD", "path": "/x"})
    assert excinfo.value.code == "invalid_input"
    with pytest.raises(executor.InvalidInput):
        executor.normalize_request({"method": "GET", "path": "   "})

    assertions = executor.normalize_assertions(
        [
            {"source": "JSON", "property": "", "operator": "EQ", "value": 0},
            {"source": "status", "operator": "gte", "value": "200"},
            {"source": "json", "property": "$.a", "operator": "gte", "value": "1"},
        ]
    )
    assert [item["operator"] for item in assertions] == ["eq", "gte", "ge"]
    assert assertions[0]["property"] == "$" and assertions[0]["value"] == "0"
    assert all(item["id"] for item in assertions)

    # WHTEST-2130：前端下拉与存量数据存的是驼峰算子（notContains / notExists），解析必须
    # 大小写无关命中规范拼写，任何来源都不能再把「不包含」拒成不支持算子。
    camel = executor.normalize_assertions(
        [
            {"source": "text", "operator": "notContains", "value": "x"},
            {"source": "json", "property": "$.a", "operator": "notExists", "value": ""},
            {"source": "text", "operator": "NOTCONTAINS", "value": "x"},
        ]
    )
    assert [item["operator"] for item in camel] == ["notContains", "notExists", "notContains"]

    for bad in (
        [{"source": "html", "operator": "eq", "value": "1"}],
        [{"source": "status", "operator": "regex", "value": "1"}],
        [{"source": "json", "operator": "eq", "value": "1", "property": ""}, "not-a-dict"],
        [{"source": "header", "operator": "eq", "value": "1"}],
    ):
        with pytest.raises(executor.InvalidInput):
            executor.normalize_assertions(bad)

    extracts = executor.normalize_extracts([{"variable": "order_id", "source": "json", "property": "$.data.id"}])
    assert extracts[0]["variable"] == "order_id"
    with pytest.raises(executor.InvalidInput):
        executor.normalize_extracts([{"variable": "1bad name", "source": "json"}])
    with pytest.raises(executor.InvalidInput):
        executor.normalize_priority("P9")


def test_stored_definitions_are_bounded(at: SimpleNamespace, runtime: Any) -> None:
    """A record is returned in full by its detail action, so it must fit in one RPC frame."""
    executor = at.executor
    with pytest.raises(executor.InvalidInput) as excinfo:
        executor.normalize_request({"method": "POST", "path": "/x", "bodyType": "raw", "body": "x" * 200_000})
    assert "128 KB" in excinfo.value.message
    clipped = executor.normalize_request(
        {"method": "GET", "path": "/x", "query": [{"key": "q", "value": "v" * 9000}]}
    )
    assert len(clipped["query"][0]["value"]) == executor.MAX_PAIR_VALUE_CHARS
    with pytest.raises(executor.InvalidInput):
        executor.normalize_request(
            {"method": "GET", "path": "/x", "query": [{"key": f"q{n}", "value": "v"} for n in range(201)]}
        )

    def _env(name: str, variables: list[dict[str, Any]]) -> dict[str, Any]:
        return _invoke(
            runtime, "environments/create", {"name": name, "baseUrl": "http://127.0.0.1:1", "variables": variables}
        )

    # A single over-long value is clipped where it is stored (and still masked where it is shown) ...
    long_value = _env("长值", [{"key": "token", "value": "v" * 9000, "secret": True}])["item"]
    kept = runtime.store.get_environment("t-1", "p-1", long_value["id"], reveal=True)["variables"][0]
    assert len(kept["value"]) == 4096
    assert _item(runtime, "environments/get", {"id": long_value["id"]})["variables"][0]["value"] == MASK
    # ... while too many entries, or too much text in total, are refused outright.
    too_many = _env("太多", [{"key": f"v{n:03d}", "value": "x"} for n in range(101)])
    assert too_many["code"] == "invalid_input" and "100" in too_many["message"]
    heavy = _env("太重", [{"key": f"v{n:02d}", "value": "x" * 4096} for n in range(40)])
    assert heavy["code"] == "invalid_input" and "总量" in heavy["message"]
    api = _item(
        runtime,
        "apis/create",
        {
            "projectVersionId": "v1",
            "name": "参数很多",
            "method": "GET",
            "path": "/x",
            "params": [
                {"name": f"p{n:03d}", "in": "query", "example": "e" * 900, "description": "d" * 900}
                for n in range(150)
            ],
            "bodyExample": "b" * 100_000,
        },
    )
    assert len(api["params"]) == 100 and len(api["params"][0]["example"]) == 500
    assert len(api["bodyExample"]) == 65536


def test_jsonpath_lite(at: SimpleNamespace) -> None:
    query = at.executor.query_json
    data = {"a": {"b": [10, {"c": "x"}, {"c": "y"}]}, "n": None, "s": "abcd", "length": 7}
    assert query(data, "$") == [data]
    assert query(data, "$.a.b") == [[10, {"c": "x"}, {"c": "y"}]]
    assert query(data, "$.a.b[0]") == [10]
    assert query(data, "$.a.b[-1]") == [{"c": "y"}]
    assert query(data, "$.a.b[*].c") == ["x", "y"]
    assert query(data, "$.a.b.length") == [3]
    assert query(data, "$.s.length") == [4]
    assert query(data, "$.length") == [7]  # a real member wins over the length pseudo-property
    assert query(data, "$['a']['b'][1].c") == ["x"]
    assert query(data, "a.b[2]") == [{"c": "y"}]  # the leading $ is optional
    assert query(data, "$.n") == [None]
    assert query(data, "$.missing.deep[3]") == []
    assert query(data, "$.a.b[*].zzz") == []
    assert query({"a": []}, "$.a[*].b") == []
    assert query([1, 2], "$[*]") == [1, 2]
    assert query(data, "$.a.length") == [1]
    assert query("abcd", "$.length") == [4]
    for invalid in ("$.a[", "$..a", "$.", "$.a[0,1]", "$.a[]", "  "):
        with pytest.raises(ValueError):
            query(data, invalid)


def test_assertion_operators(at: SimpleNamespace) -> None:
    outcome = _sample_outcome(at)

    def check(source: str, prop: str, operator: str, value: Any) -> dict[str, Any]:
        return _assert(at, outcome, source, prop, operator, value)

    def passed(row: dict[str, Any]) -> bool:
        return (row["success"], row["error"]) == (True, None)

    def failed(row: dict[str, Any]) -> bool:
        return (row["success"], row["error"]) == (False, None)

    # status
    assert passed(check("status", "", "eq", "200")) and passed(check("status", "", "eq", 200))
    assert passed(check("status", "", "ne", "500")) and failed(check("status", "", "ne", "200"))
    assert passed(check("status", "", "in", "200, 201")) and failed(check("status", "", "in", "404,500"))
    assert passed(check("status", "", "lt", "300")) and passed(check("status", "", "gte", "200"))
    assert passed(check("status", "", "lte", "200")) and failed(check("status", "", "gt", "200"))

    # json
    assert passed(check("json", "$.code", "eq", "0")) and passed(check("json", "$.code", "eq", 0))
    assert passed(check("json", "$.ok", "eq", "true"))
    assert passed(check("json", "$.nothing", "eq", "null")) and passed(check("json", "$.nothing", "exists", ""))
    assert passed(check("json", "$.deep.a.b", "eq", "found"))
    assert passed(check("json", "$.list[*].id", "eq", "2"))  # any hit counts
    assert failed(check("json", "$.list[*].id", "ne", "2"))  # negations need every hit
    assert passed(check("json", "$.list[*].tags", "contains", "a"))
    assert failed(check("json", "$.list[*].tags", "contains", "zzz"))
    assert passed(check("json", "$.list.length", "eq", "2"))
    assert passed(check("json", "$.items", "contains", "3")) and failed(check("json", "$.items", "contains", "9"))
    assert passed(check("json", "$.items", "notContains", "9")) and failed(check("json", "$.items", "notContains", "3"))
    assert passed(check("json", "$.msg", "contains", "lo wo")) and failed(check("json", "$.msg", "notContains", "world"))
    assert passed(check("json", "$.price", "gt", "9")) and passed(check("json", "$.price", "ge", "9.5"))
    assert passed(check("json", "$.price", "le", "9.5")) and failed(check("json", "$.price", "lt", "9.5"))
    assert passed(check("json", "$.price", "lte", "9.500"))
    assert failed(check("json", "$.msg", "gt", "1"))  # number against text: no ordering
    assert passed(check("json", "$.msg", "lt", "i"))
    assert passed(check("json", "$.msg", "regex", r"^h(el)lo\s"))
    assert passed(check("json", "$.code", "regex", "^0$"))
    assert passed(check("json", "$.code", "type", "integer")) and passed(check("json", "$.price", "type", "string"))
    assert passed(check("json", "$.ok", "type", "boolean")) and passed(check("json", "$.items", "type", "array"))
    assert passed(check("json", "$.deep", "type", "object")) and passed(check("json", "$.nothing", "type", "null"))
    assert failed(check("json", "$.code", "type", "string"))
    assert passed(check("json", "$.code", "gte", "0"))  # alias of ge

    # no value at all: everything fails except notExists
    assert failed(check("json", "$.missing", "exists", "")) and passed(check("json", "$.missing", "notExists", ""))
    assert failed(check("json", "$.missing", "eq", "x")) and failed(check("json", "$.missing", "ne", "x"))
    assert failed(check("json", "$.missing", "notContains", "x"))

    # header
    assert passed(check("header", "Content-Type", "eq", "application/json; charset=utf-8"))
    assert passed(check("header", "content-type", "contains", "json"))
    assert passed(check("header", "X-TOKEN", "eq", "t-1"))
    assert passed(check("header", "x-token", "regex", "^t-\\d$"))
    assert failed(check("header", "X-Missing", "exists", "")) and passed(check("header", "X-Missing", "notExists", ""))
    assert failed(check("header", "X-Missing", "eq", "x"))

    # text
    assert passed(check("text", "", "contains", "hello"))
    assert passed(check("text", "", "notContains", "zzz")) and failed(check("text", "", "contains", "zzz"))
    assert passed(check("text", "", "regex", '"code":\\s*0'))
    assert passed(check("text", "", "eq", outcome.body_text)) and failed(check("text", "", "eq", "hello"))

    # time (milliseconds)
    assert passed(check("time", "", "lt", "100")) and passed(check("time", "", "ge", "42"))
    assert passed(check("time", "", "lte", "42")) and failed(check("time", "", "gt", "42"))

    # evaluation problems are reported, never raised
    row = check("json", "$.msg", "regex", "(")
    assert row["success"] is False and row["error"] == "正则表达式不合法"
    row = check("json", "$.msg[", "eq", "x")
    assert row["success"] is False and "JSONPath" in row["error"]
    assert check("json", "$.code", "eq", "0")["actual"] == 0
    assert check("status", "", "eq", "200")["actual"] == "200"
    assert check("json", "$.missing", "eq", "0")["actual"] is None


def test_regex_assertions_are_bounded_against_catastrophic_backtracking(
    at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """User-supplied regex runs under the third-party `regex` module's hard timeout
    (WHTEST-828/862/863/869-885 family): every catastrophic shape the guardian found now
    costs at most one timeout, linear patterns keep matching, no static analysis to bypass."""
    outcome = _sample_outcome(at, body="a" * 4000 + "X")

    catastrophic = [
        r"(a+)+$",
        r"a+a+$",
        r"(a+)(a+)$",
        r"a+(a+)$",
        r"(a|aa)+c",
        r"a+x?a+$",
        r"a+\s*a+$",
        r"a+(?=a)a+$",
        r"a{1,1000}a{1,1000}$",
    ]
    started = time.perf_counter()
    for pattern in catastrophic:
        rows = at.executor.evaluate_assertions(
            [{"source": "text", "property": "", "operator": "regex", "value": pattern}],
            outcome,
        )
        assert rows[0]["success"] is False and "超时" in (rows[0]["error"] or ""), pattern
    elapsed = time.perf_counter() - started
    assert elapsed < 60  # each timeout is 2 s; nothing hangs

    # Linear patterns keep matching — including complement pairs and whitespace/word
    # mixes that the removed static screen misjudged.
    linear = [
        (r"^[A-Z]+\d+$", "AB123"),
        (r"\d{4}\d{2}", "20261203"),
        (r"\s+\S+", "a b"),
        (r"\S+\s+\S+", "a b c"),
        (r"^\s*\w+\s*$", " ab "),
        (r"\d+\D+", "1a"),
        (r"\w+\W+", "ab -"),
    ]
    for pattern, body in linear:
        row = at.executor.evaluate_assertions(
            [{"source": "text", "property": "", "operator": "regex", "value": pattern}],
            _sample_outcome(at, body=body),
        )[0]
        assert row["success"] is True and row["error"] is None, (pattern, row["error"])

    # An invalid pattern keeps its message; over-long patterns are rejected at save time.
    invalid = at.executor.evaluate_assertions(
        [{"source": "text", "property": "", "operator": "regex", "value": "("}],
        outcome,
    )
    assert invalid[0]["success"] is False and invalid[0]["error"] == "正则表达式不合法"
    with pytest.raises(at.executor.InvalidInput, match="正则过长"):
        at.executor.normalize_assertions(
            [{"source": "text", "property": "", "operator": "regex", "value": "a" * 501}]
        )
    normalized = at.executor.normalize_assertions(
        [{"source": "text", "property": "", "operator": "regex", "value": "a" * 400}]
    )
    assert normalized[0]["value"] == "a" * 400


def test_regex_assertions_fail_closed_without_the_regex_module(
    at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-894: when the running interpreter cannot import `regex`, the assertion fails
    closed with an explicit dependency error. The removed stdlib fallback ran `re` inside a
    daemon thread the GIL would not preempt, so `(a+)+$` pinned the worker thread forever."""
    # Warm the probe first so monkeypatch records the real module: the re-probe below
    # rewrites the module-level cache to None, and the restore must bring the module back
    # for the tests that follow (the cache is process-global on a module-scoped fixture).
    real = at.executor._load_regex_module()
    monkeypatch.setattr(at.executor, "_REGEX_MODULE", real)
    monkeypatch.setattr(at.executor, "_REGEX_MODULE_PROBED", False)  # force the re-probe
    monkeypatch.setitem(sys.modules, "regex", None)  # `import regex` raises ImportError

    # Save time: regex assertions are refused with the dependency note.
    with pytest.raises(at.executor.InvalidInput, match="缺少 regex"):
        at.executor.normalize_assertions(
            [{"source": "text", "property": "", "operator": "regex", "value": "ok"}]
        )
    # Run time: a catastrophic pattern returns the dependency error immediately — no
    # backtracking burn, no daemon-thread limbo.
    outcome = _sample_outcome(at, body="a" * 30 + "X")
    started = time.perf_counter()
    rows = at.executor.evaluate_assertions(
        [{"source": "text", "property": "", "operator": "regex", "value": "(a+)+$"}],
        outcome,
    )
    elapsed = time.perf_counter() - started
    assert rows[0]["success"] is False and "regex" in (rows[0]["error"] or "")
    assert elapsed < 2


def test_regex_probe_rejects_engine_without_timeout_support(
    at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-899: a regex distribution older than 2024.11.6 has no search(timeout=);
    the probe must treat it as not provisioned instead of letting TypeError kill the
    whole run as an internal error mid-assertion."""
    legacy = ModuleType("regex")

    def _compile(_pattern_text: str) -> Any:
        def _search(_pattern: str, _flags: int = 0) -> Any:
            return None  # legacy signature: no `timeout` kwarg, passing one raises TypeError

        return SimpleNamespace(search=_search)

    legacy.compile = _compile  # type: ignore[attr-defined]
    # Warm the probe first so monkeypatch records the real module (the re-probe below
    # rewrites the module-level cache; the restore must bring the module back).
    real = at.executor._load_regex_module()
    monkeypatch.setattr(at.executor, "_REGEX_MODULE", real)
    monkeypatch.setattr(at.executor, "_REGEX_MODULE_PROBED", False)  # force the re-probe
    monkeypatch.setitem(sys.modules, "regex", legacy)

    with pytest.raises(at.executor.InvalidInput, match="缺少 regex"):
        at.executor.normalize_assertions(
            [{"source": "text", "property": "", "operator": "regex", "value": "ok"}]
        )
    rows = at.executor.evaluate_assertions(
        [{"source": "text", "property": "", "operator": "regex", "value": "x"}],
        _sample_outcome(at, body="abc"),
    )
    assert rows[0]["success"] is False and "regex" in (rows[0]["error"] or "")


def test_regex_truncation_says_so_when_the_window_misses(at: SimpleNamespace) -> None:
    """WHTEST-896: bodies over 16 KB are matched on their first 16 KB only; when nothing
    matches inside that window the row explains the cut instead of failing silently."""
    pattern = [{"source": "text", "property": "", "operator": "regex", "value": "TOKEN"}]
    inside = at.executor.evaluate_assertions(
        pattern, _sample_outcome(at, body="x" * 20 + "TOKEN")
    )[0]
    assert inside["success"] is True and inside["error"] is None
    past = at.executor.evaluate_assertions(
        pattern, _sample_outcome(at, body="x" * (16 * 1024 + 10) + "TOKEN")
    )[0]
    assert past["success"] is False and "16 KB" in (past["error"] or "")


def test_regex_engine_agrees_with_stdlib_re_on_common_patterns(at: SimpleNamespace) -> None:
    """WHTEST-897 baseline: swapping the engine to the third-party `regex` module (V0) must
    not flip verdicts for the patterns interface cases actually use. The semantic drift
    lives in exotic Unicode boundaries and regex-only extensions, documented in the README."""
    module = at.executor._load_regex_module()
    assert module is not None  # this suite runs where `regex` is importable
    cases = [
        (r"^\d{4}-\d{2}-\d{2}$", "2026-12-03"),
        (r"\w+@\w+\.com", "mail: user@example.com;"),
        (r"\s+", "a \t b"),
        (r"(GET|POST) /api/(\d+)", "POST /api/42 ok"),
        (r"[A-Za-z]\w*", "Var1"),
        (r"\bword\b", "a word here"),
        (r"^https?://", "https://example.com"),
        (r"(?i)token", "Bearer TOKEN"),
        (r"\d+\.\d+", "v1.2"),
        (r"a+b", "aaab"),
        (r"\w+", "接口用例-01"),
        (r"^$", ""),
        (r"abc", "xyz"),  # a miss on both engines
    ]
    for pattern, text in cases:
        assert bool(re.search(pattern, text)) == bool(
            module.compile(pattern).search(text)
        ), pattern

    # regex-only extensions compile where stdlib `re` would reject them: legal, still
    # bounded by the same 2 s timeout, and documented — not a silent behavior change.
    assert module.compile(r"[[:alpha:]]+").search("abc123") is not None


def test_runs_start_caps_the_batch_size(at: SimpleNamespace, runtime: Any) -> None:
    """An unbounded selection would stretch the one-run-per-project lock into hours and grow the
    progress rewrites quadratically (WHTEST-829): 501 entries are refused with a split hint."""
    res = _invoke(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "itemIds": [f"case-{i}" for i in range(501)]},
    )
    assert res["ok"] is False and res["code"] == "invalid_input"
    assert "500" in res["message"] and "分批" in res["message"]
    # Exactly at the cap the request passes the size gate (the fake ids then fail as not found).
    env = _seed_environment(runtime, "http://127.0.0.1:1")
    res = _invoke(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "itemIds": [f"case-{i}" for i in range(500)], "environmentId": env["id"]},
    )
    assert res["code"] == "not_found"

    # The budget counts scenario STEPS as requests (WHTEST-833): a 499-step scenario plus two
    # cases is 501 requests behind the one-run-per-project lock and is refused. The scenario is
    # inserted directly (bypassing create-time case validation) to keep the test cheap.
    store_handle = runtime.store
    case_a = _create_item(runtime, "场景外 1", "/api/health")
    case_b = _create_item(runtime, "场景外 2", "/api/health")
    with store_handle._session() as conn:
        scenario = store_handle._insert_scenario(
            conn,
            "t-1",
            "p-1",
            "v1",
            name="大场景",
            description="",
            item_ids=[f"fake-{i}" for i in range(499)],
            steps=[
                {"id": f"st-{i}", "type": "case", "enabled": True, "itemId": f"fake-{i}"}
                for i in range(499)
            ],
            failure_strategy="continue",
            test_case=None,
            now="2026-12-02T00:00:00Z",
        )
    res = _invoke(
        runtime,
        "runs/start",
        {
            "projectVersionId": "v1",
            "itemIds": [case_a["id"], case_b["id"]],
            "scenarioIds": [scenario["id"]],
            "environmentId": env["id"],
        },
    )
    assert res["code"] == "invalid_input" and "501" in res["message"]
    # 499 steps alone stay under the cap (the fake ids then fail per item at execution time).
    started = _item(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "scenarioIds": [scenario["id"]], "environmentId": env["id"]},
    )
    _wait_run(runtime, started["id"])


def test_run_results_storage_per_item_and_legacy_fallback(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    """New bounds beyond the existing pagination test: the list view never loads results, the
    summary counters increment per item while the run is still going (WHTEST-829), and runs
    written the old way (results_json on the run) still read back (WHTEST-832 fallback)."""
    env = _seed_environment(runtime, target)
    # /slow?sec=0.6 keeps the run going long enough to observe per-item persistence mid-run.
    item_ids = [_create_item(runtime, f"用例 {i}", "/slow?sec=0.6")["id"] for i in range(4)]
    started = _item(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "itemIds": item_ids, "environmentId": env["id"]},
    )["id"]

    # Wait for the first result to land conditionally (a fixed sleep races on slow machines,
    # WHTEST-861): then the first visible snapshot is the baseline for the mid-run assertions.
    running: dict[str, Any] = {}

    def _first_result_visible() -> bool:
        running.clear()
        running.update(_ok(runtime, "runs/get", {"id": started, "projectVersionId": "v1"}))
        return int(running.get("resultsTotal") or 0) >= 1

    _wait_until(_first_result_visible, timeout=10)
    assert running["item"]["status"] == "running"
    assert 0 < running["resultsTotal"] < 4
    assert running["item"]["passed"] == len(
        [r for r in running["item"]["results"] if r["status"] == "passed"]
    )
    _wait_run(runtime, started)
    done = _ok(runtime, "runs/get", {"id": started, "projectVersionId": "v1"})
    assert done["resultsTotal"] == 4 and done["item"]["status"] == "done" and done["item"]["passed"] == 4
    assert "results" not in _ok(runtime, "runs/list", {"projectVersionId": "v1"})["items"][0]

    # A run row written the old way (results_json on the run) still reads back page by page.
    legacy_results = [
        {"status": "passed", "code": "ATC-9001", "title": "旧格式 1"},
        {"status": "failed", "code": "ATC-9002", "title": "旧格式 2"},
    ]
    store = runtime.store
    legacy = store.create_run(
        "t-1", "p-1", "v1", name="旧格式", environment_id=env["id"], item_ids=[], scenario_ids=[], actor="u"
    )
    with store._session() as conn:
        conn.execute(
            "UPDATE runs SET results_json = ? WHERE id = ?",
            (json.dumps(legacy_results, ensure_ascii=False), legacy["id"]),
        )
    legacy_page = _ok(
        runtime, "runs/get", {"id": legacy["id"], "resultLimit": 1, "projectVersionId": "v1"}
    )
    assert legacy_page["resultsTotal"] == 2
    assert legacy_page["item"]["results"][0]["code"] == "ATC-9001"
    assert legacy_page["nextResultOffset"] == 1


def test_run_delete_cascades_to_run_results(at: SimpleNamespace, runtime: Any, target: str) -> None:
    """run_results has no foreign key, so deleting a run must drop its per-item rows explicitly
    and in the same transaction — otherwise the table keeps them forever (WHTEST-858)."""
    env = _seed_environment(runtime, target)
    item_ids = [_create_item(runtime, f"用例 {i}", "/echo")["id"] for i in range(2)]
    started = _item(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "itemIds": item_ids, "environmentId": env["id"]},
    )["id"]
    _wait_run(runtime, started)

    def _result_rows(run_id: str) -> int:
        with runtime.store._session() as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM run_results WHERE run_id = ?", (run_id,)
                ).fetchone()["cnt"]
            )

    assert _result_rows(started) == 2
    _ok(runtime, "runs/delete", {"runId": started})
    assert _result_rows(started) == 0
    gone = _invoke(runtime, "runs/get", {"id": started, "projectVersionId": "v1"})
    assert gone["ok"] is False and gone["code"] == "not_found"


def test_runs_get_single_oversized_result_degrades(at: SimpleNamespace, runtime: Any) -> None:
    """A lone oversized result must come back body-trimmed with ``truncated`` (``_fit_frame``'s
    degradation) instead of failing the whole page with result_too_large (WHTEST-859)."""
    run = runtime.store.create_run(
        "t-1", "p-1", "v1", name="超大结果", environment_id=None, item_ids=[], scenario_ids=[], actor="u"
    )
    huge = {
        "status": "passed",
        "code": "ATC-9001",
        "title": "超大",
        "response": {"statusCode": 200, "body": "x" * 2_000_000, "truncated": False},
    }
    with runtime.store._session() as conn:
        conn.execute(
            "INSERT INTO run_results (tenant_id, project_id, run_id, seq, result_json) VALUES (?, ?, ?, ?, ?)",
            ("t-1", "p-1", run["id"], 0, json.dumps(huge, ensure_ascii=False)),
        )
    res = _ok(runtime, "runs/get", {"id": run["id"], "resultLimit": 1, "projectVersionId": "v1"})
    assert res["resultsTotal"] == 1
    page = res["item"]["results"]
    assert len(page) == 1
    assert len(page[0]["response"]["body"]) <= at.worker._BODY_CAPS[0]
    assert page[0]["response"]["truncated"] is True
    assert res["truncated"] is True


def test_yaml_import_gets_a_tighter_size_cap(at: SimpleNamespace) -> None:
    """YAML parses on the worker's single thread (without libyaml ≈ 90 s for 20 MB); JSON stays
    at 20 MB while YAML/cURL text is capped at 5 MB so one import cannot pin the plugin
    (WHTEST-830)."""
    big_yaml = "a: " + "b" * (6 * 1024 * 1024)
    with pytest.raises(at.store.StoreError) as too_large:
        at.importers.parse_import("big.yaml", _b64(big_yaml.encode()))
    assert too_large.value.code == "file_too_large" and "5 MB" in too_large.value.message

    yaml_module = pytest.importorskip("yaml")
    small = at.importers.parse_import(
        "small.yaml", _b64(yaml_module.safe_dump(_OPENAPI, allow_unicode=True).encode("utf-8"))
    )
    assert {"GET", "POST"} <= {item["method"] for item in small["items"]}

    # JSON keeps the 20 MB cap: a 7 MB document passes the size guard (empty paths then fail
    # as a parse error, which proves the request got past the size gate).
    big_json = '{"openapi": "3.0.0", "paths": {}, "pad": "' + "b" * (7 * 1024 * 1024) + '"}'
    with pytest.raises(at.store.StoreError) as no_apis:
        at.importers.parse_import("big.json", _b64(big_json.encode()))
    assert no_apis.value.code == "parse_failed"


def test_assertions_on_non_json_body_or_failed_request(at: SimpleNamespace) -> None:
    executor = at.executor
    text_outcome = _sample_outcome(at, body="<html>oops</html>", status=502)
    rows = executor.evaluate_assertions(
        [
            {"source": "status", "property": "", "operator": "eq", "value": "200"},
            {"source": "json", "property": "$.x", "operator": "notExists", "value": ""},
            {"source": "json", "property": "$.x", "operator": "eq", "value": "1"},
            {"source": "text", "property": "", "operator": "contains", "value": "oops"},
        ],
        text_outcome,
    )
    assert [row["success"] for row in rows] == [False, False, False, True]
    assert rows[1]["error"] == rows[2]["error"] == "响应体不是合法 JSON"

    rows = executor.evaluate_assertions([{"source": "status", "property": "", "operator": "eq", "value": "200"}], None)
    assert rows[0]["success"] is False and rows[0]["error"] == "请求未成功，断言未执行"
    assert executor.extract_variables(
        [
            {"variable": "id", "source": "json", "property": "$.list[0].id"},
            {"variable": "first", "source": "json", "property": "$.items[0]"},
            {"variable": "rid", "source": "header", "property": "X-Request-Id"},
        ],
        at.executor.Outcome(
            status_code=200, headers={"X-Request-Id": "req-9"}, body_text="{}", duration_ms=1, json_data={}
        ),
    ) == {"rid": "req-9"}
    assert executor.extract_variables(
        [{"variable": "id", "source": "json", "property": "$.list[0].id"}], _sample_outcome(at)
    ) == {"id": "1"}
    assert executor.extract_variables(
        [{"variable": "id", "source": "json", "property": "$.missing"}], _sample_outcome(at)
    ) == {}


def test_assertions_and_extracts_render_variables(at: SimpleNamespace) -> None:
    """Assertion property / expected value and extract property share the request's {{name}}
    semantics — environment variables, CSV dataset rows, hook-written and extracted values all
    land in the same table. The stored echo shows the rendered value, credential-shaped
    variable names are masked in the report, never-run rows keep the template as written."""
    executor = at.executor
    outcome = _sample_outcome(at)  # msg="hello world", items=[1,2,3], list=[{id:1},{id:2}]
    rows = executor.evaluate_assertions(
        [
            {"source": "json", "property": "$.msg", "operator": "eq", "value": "{{greet}} world"},
            {"source": "json", "property": "$.items[{{idx}}]", "operator": "eq", "value": "2"},
            {"source": "header", "property": "X-{{suffix}}", "operator": "eq", "value": "t-1"},
            {"source": "variable", "property": "who", "operator": "eq", "value": "{{who}}"},
            {"source": "json", "property": "$.msg", "operator": "eq", "value": "{{missing}}"},
            {"source": "variable", "property": "password", "operator": "eq", "value": "{{password}}"},
        ],
        outcome,
        variables={
            "greet": "hello",
            "idx": "1",
            "suffix": "Token",
            "who": "hello world",
            "password": "p1",
        },
    )
    assert [row["success"] for row in rows] == [True, True, True, True, False, True]
    # The echo is what was compared; unknown placeholders stay as written.
    assert rows[0]["expected"] == "hello world"
    assert rows[1]["property"] == "$.items[1]"
    assert rows[3]["expected"] == "hello world"
    assert rows[4]["expected"] == "{{missing}}"
    # Credential-shaped names render into the verdict but are masked in the stored report.
    assert rows[5]["success"] is True and rows[5]["expected"] == MASK

    # Rows that never ran keep the configured template (nothing was compared).
    pending = executor.evaluate_assertions(
        [{"source": "json", "property": "$.msg", "operator": "eq", "value": "{{greet}} world"}], None
    )[0]
    assert pending["expected"] == "{{greet}} world"

    # Extract properties render too: a JSONPath can pick a slot from a dataset column.
    assert executor.extract_variables(
        [{"variable": "picked", "source": "json", "property": "$.list[{{i}}].id"}],
        outcome,
        {"i": "1"},
    ) == {"picked": "2"}
    assert executor.extract_variables(
        [{"variable": "picked", "source": "json", "property": "$.list[{{i}}].id"}], outcome
    ) == {}


def test_execute_item_redacts_secrets_and_masks_credential_headers(at: SimpleNamespace, target: str) -> None:
    executor = at.executor
    environment = {
        "baseUrl": target,
        "variables": [
            {"key": "token", "value": "topsecret-token-value", "secret": True},
            {"key": "note", "value": "x=topsecret-token-value"},
        ],
        "headers": [],
    }
    case = {
        "id": "case-1",
        "code": "ATC-0001",
        "name": "回显",
        "request": executor.normalize_request(
            {
                "method": "POST",
                "path": "/echo",
                "query": [{"key": "t", "value": "{{token}}"}, {"key": "n", "value": "{{note}}"}],
                "headers": [
                    {"key": "Authorization", "value": "Bearer {{token}}"},
                    {"key": "Cookie", "value": "sid=cookie-value"},
                    {"key": "X-Api-Key", "value": "plain-key"},
                    {"key": "X-Normal", "value": "ok"},
                ],
                "bodyType": "json",
                "body": '{"token": "{{token}}"}',
            }
        ),
        "assertions": executor.normalize_assertions(
            [
                {"source": "status", "operator": "eq", "value": "200"},
                {"source": "json", "property": "$.headers.authorization", "operator": "eq", "value": "Bearer topsecret-token-value"},
                {"source": "json", "property": "$.body", "operator": "contains", "value": "topsecret"},
            ]
        ),
        "extracts": [{"variable": "token", "source": "json", "property": "$.token"}],
    }
    row, extracted = executor.execute_item(case, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["kind"] == "item"
    assert row["status"] == "passed" and row["success"] is True
    assert extracted == {"token": "tok-live-123456"}

    dumped = json.dumps(row, ensure_ascii=False)
    assert "topsecret-token-value" not in dumped  # secret never leaves the worker in any field
    assert "cookie-value" not in dumped and "plain-key" not in dumped
    request = row["request"]
    assert request["headers"]["Authorization"] == "******"
    assert request["headers"]["Cookie"] == request["headers"]["X-Api-Key"] == "******"
    assert request["headers"]["X-Normal"] == "ok"
    assert request["url"].endswith("/echo?t=******&n=x%3D******")  # the real secret went out encoded
    assert request["query"] == "t=******&n=x%3D******"
    assert json.loads(request["body"]) == {"token": "******"}
    # The target echoes the request: its response is scrubbed the same way.
    echoed = json.loads(row["response"]["body"])
    assert echoed["headers"]["authorization"] == MASK
    assert echoed["headers"]["cookie"] == MASK and echoed["headers"]["x-api-key"] == MASK
    assert echoed["query"]["t"] == MASK and echoed["query"]["n"] == f"x={MASK}"
    assert json.loads(echoed["body"]) == {"token": MASK}
    assert row["response"]["headers"]["Set-Cookie"] == "******"
    assert row["assertions"][1]["actual"] == MASK  # the real value was compared, the mask is shown
    assert row["assertions"][1]["expected"] == MASK
    assert [item["success"] for item in row["assertions"]] == [True, True, True]
    # The raw value went into the scenario context; the stored row only shows the mask, because
    # both the variable name and its source path look like credentials.
    assert row["extracts"] == [{"variable": "token", "value": MASK}]

    # A credential echoed without its scheme ("abc" of "Bearer abc") is masked as well.
    schemeless = {
        **case,
        "id": "case-2",
        "code": "ATC-0002",
        "assertions": executor.normalize_assertions(
            [{"source": "json", "property": "$.query.q", "operator": "eq", "value": "tok-echo-9876"}]
        ),
        "extracts": [],
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo",
                "query": [{"key": "q", "value": "tok-echo-9876"}],
                "headers": [{"key": "Authorization", "value": "Bearer tok-echo-9876"}],
            }
        ),
    }
    row2, _ = executor.execute_item(schemeless, {"baseUrl": target}, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row2["status"] == "passed"  # the real value is what got compared
    assert json.loads(row2["response"]["body"])["query"]["q"] == MASK
    assert row2["assertions"][0]["expected"] == MASK and row2["assertions"][0]["actual"] == MASK
    assert "tok-echo-9876" not in json.dumps(row2)


def test_execute_item_reports_blocked_invalid_and_failed_requests(at: SimpleNamespace, target: str) -> None:
    executor = at.executor
    assertions = executor.normalize_assertions([{"source": "status", "operator": "eq", "value": "200"}])

    def _case(name: str, path: str) -> dict[str, Any]:
        return {
            "id": f"case-{name}",
            "code": f"ATC-{name}",
            "name": name,
            "request": executor.normalize_request({"method": "GET", "path": path}),
            "assertions": assertions,
            "extracts": [],
        }

    blocked, _ = executor.execute_item(
        _case("blocked", "http://169.254.169.254/latest"),
        {"baseUrl": target, "variables": [], "headers": []},
        {},
        allowed_targets=LOCAL_ALLOWLIST,
    )
    assert blocked["status"] == "error" and blocked["error"].startswith("target_blocked")
    assert blocked["assertions"][0]["success"] is False

    no_base, _ = executor.execute_item(_case("nobase", "/echo"), None, {})
    assert no_base["status"] == "error" and "Base URL" in no_base["error"]

    failed, _ = executor.execute_item(_case("failed", "/status/500"), {"baseUrl": target}, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert failed["status"] == "failed" and failed["response"]["statusCode"] == 500
    assert failed["assertions"][0]["actual"] == "500"

    passed, _ = executor.execute_item(_case("passed", "/echo"), {"baseUrl": target}, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert passed["status"] == "passed" and "steps" not in passed


def _login_case(executor: Any, **overrides: Any) -> dict[str, Any]:
    """A case against the local login route: credentials in the query, a header and the body."""
    case: dict[str, Any] = {
        "id": "case-login",
        "code": "ATC-9001",
        "name": "登录",
        "request": executor.normalize_request(
            {
                "method": "POST",
                "path": "/login",
                "bodyType": "json",
                "query": [
                    {"key": "redirect", "value": "/home"},
                    {"key": "access_token", "value": QUERY_SECRET},
                ],
                "headers": [{"key": "X-Session-Id", "value": HEADER_SECRET}],
                "body": json.dumps({"username": "tester", "password": BODY_SECRET, "remember": True}),
            }
        ),
        "assertions": executor.normalize_assertions(
            [
                {"source": "status", "operator": "eq", "value": "200"},
                {"source": "json", "property": "$.session.role", "operator": "eq", "value": "admin"},
                {"source": "json", "property": "$.session.sessionId", "operator": "exists", "value": ""},
                {"source": "json", "property": "$.session.sessionId", "operator": "regex", "value": "^sess-live-"},
                {"source": "json", "property": "$.session", "operator": "type", "value": "object"},
                {"source": "json", "property": "$.user", "operator": "type", "value": "object"},
                {"source": "text", "property": "", "operator": "contains", "value": "admin"},
            ]
        ),
        "extracts": executor.normalize_extracts(
            [
                {"variable": "sessionId", "source": "json", "property": "$.session.sessionId"},
                {"variable": "sid", "source": "json", "property": "$.session.sessionId"},
                {"variable": "role", "source": "json", "property": "$.session.role"},
                {"variable": "displayName", "source": "json", "property": "$.user.displayName"},
            ]
        ),
    }
    case.update(overrides)
    return case


def test_execute_item_stores_redacted_previews_but_asserts_on_the_raw_response(
    at: SimpleNamespace, target: str
) -> None:
    executor = at.executor
    case = _login_case(executor)
    row, extracted = executor.execute_item(case, {"baseUrl": target, "variables": [], "headers": {}}, {}, allowed_targets=LOCAL_ALLOWLIST)

    # The verdicts come from the raw response ...
    assert row["status"] == "passed"
    assert extracted == {
        "sessionId": SESSION_ID, "sid": SESSION_ID, "role": "admin", "displayName": "Tester"
    }
    verdicts = row["assertions"]
    assert [verdict["success"] for verdict in verdicts] == [True] * 7
    # ... only what gets stored is redacted: no credential of this exchange survives anywhere.
    dumped = json.dumps(row, ensure_ascii=False)
    for secret in (*LOGIN_SECRETS, QUERY_SECRET, HEADER_SECRET, BODY_SECRET):
        assert secret not in dumped, secret

    body = json.loads(row["response"]["body"])
    assert body["session"] == {"sessionId": MASK, "role": "admin"}
    assert body["accessToken"] == MASK and body["data"] == {"token": MASK}
    assert body["user"] == {"id": "u-1", "displayName": "Tester", "password": MASK}
    assert body["refresh"] == [{"refreshToken": MASK}, {"refreshToken": MASK}]
    assert row["request"]["url"].endswith(f"/login?redirect=%2Fhome&access_token={MASK}")
    assert row["request"]["query"] == f"redirect=%2Fhome&access_token={MASK}"
    assert row["request"]["headers"]["X-Session-Id"] == MASK
    assert json.loads(row["request"]["body"]) == {"username": "tester", "password": MASK, "remember": True}
    # A variable is masked when its name or its source path looks like a credential.
    assert row["extracts"] == [
        {"variable": "sessionId", "value": MASK},
        {"variable": "sid", "value": MASK},
        {"variable": "role", "value": MASK},  # an innocent name, but the path $.session.role gives it away
        {"variable": "displayName", "value": "Tester"},
    ]
    # The actual cell follows the body redaction exactly: a value hidden there is hidden here,
    # anything else stays readable.
    text_excerpt = verdicts[6]["actual"]
    assert [verdict["actual"] for verdict in verdicts] == [
        "200",
        "admin",
        MASK,
        MASK,
        {"sessionId": MASK, "role": "admin"},
        {"id": "u-1", "displayName": "Tester", "password": MASK},
        text_excerpt,
    ]
    assert "admin" in text_excerpt and SESSION_ID not in text_excerpt


def test_execute_item_redacts_form_bodies_and_unrenderable_templates(
    at: SimpleNamespace, target: str
) -> None:
    executor = at.executor
    # An OAuth style token response: application/x-www-form-urlencoded, not JSON.
    oauth = {
        "id": "case-oauth",
        "code": "ATC-9002",
        "name": "取令牌",
        "request": executor.normalize_request({"method": "POST", "path": "/form-login"}),
        "assertions": executor.normalize_assertions(
            [{"source": "status", "operator": "eq", "value": "200"}]
        ),
        "extracts": [],
    }
    row, _ = executor.execute_item(oauth, {"baseUrl": target}, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "passed"
    # ``token_type`` is masked too: its name contains "token" (the rule is a substring match).
    assert row["response"]["body"] == f"access_token={MASK}&token_type={MASK}&expires_in=3600"
    assert ACCESS_TOKEN not in json.dumps(row)

    # A password typed into a form body.
    form = _login_case(executor, id="case-form", code="ATC-9003")
    form["request"] = executor.normalize_request(
        {
            "method": "POST",
            "path": "/login",
            "bodyType": "form",
            "body": {"username": "tester", "password": BODY_SECRET},
        }
    )
    row, _ = executor.execute_item(form, {"baseUrl": target}, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["request"]["body"] == f"username=tester&password={MASK}"
    assert BODY_SECRET not in json.dumps(row)

    # A request that cannot even be rendered still stores its raw template: it is masked the same way.
    broken = _login_case(executor, id="case-broken", code="ATC-9004")
    broken["request"] = executor.normalize_request(
        {
            "method": "POST",
            "path": "/login",
            "bodyType": "json",
            "query": [{"key": "token", "value": QUERY_SECRET}],
            "body": json.dumps({"username": "tester", "password": BODY_SECRET}),
        }
    )
    row, _ = executor.execute_item(broken, None, {})  # no environment: no base URL to render against
    assert row["status"] == "error" and "Base URL" in row["error"]
    assert QUERY_SECRET not in json.dumps(row) and BODY_SECRET not in json.dumps(row)
    assert row["request"]["query"] == f"token={MASK}"
    assert json.loads(row["request"]["body"]) == {"username": "tester", "password": MASK}


def test_execute_item_survives_a_pathologically_nested_response(
    at: SimpleNamespace, target: str
) -> None:
    """A response nested too deeply to walk is still redacted (by pattern) and never fails the run."""
    executor = at.executor
    case = {
        "id": "case-deep",
        "code": "ATC-9005",
        "name": "深层响应",
        "request": executor.normalize_request({"method": "GET", "path": "/deep?n=1500"}),
        "assertions": executor.normalize_assertions(
            [
                {"source": "status", "operator": "eq", "value": "200"},
                {"source": "json", "property": "$.deep", "operator": "exists", "value": ""},
            ]
        ),
        "extracts": [],
    }
    # With a known secret in the environment (the data-level sweep walks the whole body) ...
    environment = {
        "baseUrl": target,
        "variables": [{"key": "token", "value": "env-SECRET-0020", "secret": True}],
        "headers": [],
    }
    row, _ = executor.execute_item(case, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    # ... and without one (only the by-name redaction runs).
    plain, _ = executor.execute_item(case, {"baseUrl": target}, {}, allowed_targets=LOCAL_ALLOWLIST)
    for result in (row, plain):
        assert result["error"] is None and result["status"] in {"passed", "failed"}
        assert result["response"]["statusCode"] == 200
        assert SESSION_ID not in json.dumps(result)

    # The actual cell of an assertion whose value is too deep to walk is hidden whole.
    deep: dict[str, Any] = {"sessionId": SESSION_ID}
    for _ in range(3000):
        deep = {"a": deep}
    assert executor._display("json", "$.deep", [deep], [], None) == MASK
    # The data-level known-secret sweep gives up on such a body; its text sweep has already run.
    deep_text = '{"a":' * 1500 + '{"sessionId": "env-SECRET-0020"}' + "}" * 1500
    assert "env-SECRET-0020" not in executor.redact_body(deep_text, ["env-SECRET-0020"])



def _steps_of(*items: Any) -> list[dict[str, Any]]:
    """run_scenario 的新对齐表：每个接口用例包一层步骤（case 步骤）。"""
    return [{"step": {"id": f"st-{i}", "type": "case", "enabled": True, "itemId": item["id"]}, "item": item}
            if item is not None else {"step": {"id": f"st-{i}", "type": "case", "enabled": True, "itemId": "gone"}, "item": None}
            for i, item in enumerate(items)]


def test_scenario_shares_context_and_keeps_going_after_failures(at: SimpleNamespace, target: str) -> None:
    executor = at.executor
    environment = {"baseUrl": target, "variables": [], "headers": []}
    login = {
        "id": "case-login",
        "code": "ATC-0001",
        "name": "登录",
        "request": executor.normalize_request({"method": "POST", "path": "/login"}),
        "assertions": [],
        "extracts": [{"variable": "token", "source": "json", "property": "$.data.token"}],
    }
    uses_token = {
        "id": "case-use",
        "code": "ATC-0002",
        "name": "带令牌访问",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo?t={{token}}",
                "headers": [{"key": "Authorization", "value": "Bearer {{token}}"}],
            }
        ),
        "assertions": executor.normalize_assertions(
            [
                {"source": "json", "property": "$.headers.authorization", "operator": "eq", "value": "Bearer tok-live-123456"},
                {"source": "json", "property": "$.query.t", "operator": "eq", "value": "tok-live-123456"},
            ]
        ),
        "extracts": [],
    }
    failing = {
        "id": "case-fail",
        "code": "ATC-0003",
        "name": "必然失败",
        "request": executor.normalize_request({"method": "GET", "path": "/echo"}),
        "assertions": executor.normalize_assertions([{"source": "status", "operator": "eq", "value": "500"}]),
        "extracts": [],
    }
    passing = {
        "id": "case-ok",
        "code": "ATC-0004",
        "name": "正常",
        "request": executor.normalize_request({"method": "GET", "path": "/echo"}),
        "assertions": executor.normalize_assertions([{"source": "status", "operator": "eq", "value": "200"}]),
        "extracts": [],
    }
    scenario = {"id": "scn-1", "code": "SC-0001", "name": "链路", "itemIds": []}

    ok = executor.run_scenario(scenario, _steps_of(login, uses_token), environment, cancelled=lambda: False, allowed_targets=LOCAL_ALLOWLIST)
    assert ok["status"] == "passed" and ok["success"] is True
    assert [step["kind"] for step in ok["steps"]] == ["item", "item"]
    assert [step["status"] for step in ok["steps"]] == ["passed", "passed"]
    assert ok["steps"][1]["request"]["headers"]["Authorization"] == "******"
    assert len(ok["assertions"]) == 2 and ok["extracts"] == [{"variable": "token", "value": MASK}]

    mixed = executor.run_scenario(scenario, _steps_of(failing, passing), environment, cancelled=lambda: False, allowed_targets=LOCAL_ALLOWLIST)
    assert mixed["status"] == "failed"  # a failed step does not stop the next one
    assert [step["status"] for step in mixed["steps"]] == ["failed", "passed"]

    broken = executor.run_scenario(scenario, _steps_of(failing, None, passing), environment, cancelled=lambda: False, allowed_targets=LOCAL_ALLOWLIST)
    assert broken["status"] == "error" and "1 步无法执行" in broken["error"]
    assert broken["steps"][1]["status"] == "skipped"

    flags = iter([False, True, True])
    cancelled = executor.run_scenario(
        scenario, _steps_of(passing, passing, passing), environment, cancelled=lambda: next(flags), allowed_targets=LOCAL_ALLOWLIST
    )
    assert cancelled["status"] == "cancelled"
    assert [step["status"] for step in cancelled["steps"]] == ["passed", "cancelled", "cancelled"]

    assert executor.count_results([ok, mixed, broken, cancelled]) == {"passed": 1, "failed": 1, "error": 1}


def test_hooks_run_around_the_exchange_and_feed_scenarios(at: SimpleNamespace, target: str) -> None:
    """前置钩子在发送前设置变量（可链式引用、参与渲染），后置钩子的变量并入提取结果供后续步骤使用。"""
    executor = at.executor
    environment = {"baseUrl": target, "variables": [], "headers": []}
    hooked = {
        "id": "case-hook",
        "code": "ATC-0001",
        "name": "带钩子",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo?o={{order}}",
                "pre": [
                    {"type": "setVar", "name": "prefix", "value": "ORD"},
                    {"type": "setVar", "name": "order", "value": "{{prefix}}-42"},
                    {"type": "wait", "ms": 60000, "enabled": False},
                ],
                "post": [
                    {"type": "wait", "ms": 1, "enabled": False},
                    {"type": "setVar", "name": "mark", "value": "ok-{{order}}"},
                ],
            }
        ),
        "assertions": executor.normalize_assertions(
            [{"source": "json", "property": "$.query.o", "operator": "eq", "value": "ORD-42"}]
        ),
        "extracts": [],
    }
    row, extracted = executor.execute_item(hooked, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "passed"  # 钩子设置的变量真的参与渲染（回显的 query 命中断言）
    # 后置钩子设置的变量并入提取结果：场景的后续步骤可用；预览里也带出来。
    assert extracted == {"mark": "ok-ORD-42"}
    assert [x["variable"] for x in row["extracts"]] == ["mark"]

    consumer = {
        "id": "case-consume",
        "code": "ATC-0002",
        "name": "消费钩子变量",
        "request": executor.normalize_request({"method": "GET", "path": "/echo?m={{mark}}"}),
        "assertions": executor.normalize_assertions(
            [{"source": "json", "property": "$.query.m", "operator": "eq", "value": "ok-ORD-42"}]
        ),
        "extracts": [],
    }
    scenario = {"id": "scn-hook", "code": "SC-0001", "name": "钩子链", "itemIds": []}
    result = executor.run_scenario(
        scenario, _steps_of(hooked, consumer), environment, cancelled=lambda: False, allowed_targets=LOCAL_ALLOWLIST
    )
    assert result["status"] == "passed" and all(step["status"] == "passed" for step in result["steps"])

    # 同名变量按列表顺序后写者胜（WHTEST-1946）：提取并档后排在钩子前面，钩子后写覆盖，
    # 且钩子模板能引用前面刚提取到的值（{{order_id}} 已解析）。
    hooked["extracts"] = executor.normalize_extracts(
        [{"variable": "mark", "source": "json", "property": "$.query.o"}]
    )
    row2, extracted2 = executor.execute_item(hooked, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row2["status"] == "passed"
    assert extracted2 == {"mark": "ok-ORD-42"}


def test_hook_normalization_rejects_bad_shapes(at: SimpleNamespace) -> None:
    executor = at.executor
    hooks = executor.normalize_hooks(
        [{"type": "setVar", "name": "a", "value": "1"}, {"type": "wait", "ms": "500", "enabled": False}],
        "前置钩子",
    )
    assert hooks[0]["id"] and hooks[0]["enabled"] is True
    assert hooks[1]["ms"] == 500 and hooks[1]["enabled"] is False
    for bad in (
        "not-a-list",
        [{"type": "bogus"}],
        [{"type": "wait", "ms": 0}],
        [{"type": "wait", "ms": 60001}],
        [{"type": "wait", "ms": "abc"}],
        [{"type": "setVar", "name": "1x", "value": ""}],
        [{"type": "setVar", "value": ""}],
        [{"type": "setVar", "name": "a"}] * 21,
    ):
        with pytest.raises(executor.InvalidInput):
            executor.normalize_hooks(bad, "前置钩子")


def test_hook_waits_share_one_budget(at: SimpleNamespace, monkeypatch: Any) -> None:
    """等待钩子受总预算约束：预算耗尽后剩余等待按 0 处理，绝不把执行线程拖成分钟级。"""
    executor = at.executor
    slept: list[float] = []
    monkeypatch.setattr(executor.time, "sleep", lambda seconds: slept.append(seconds))
    hooks = executor.normalize_hooks(
        [{"type": "wait", "ms": 60000}] * 3,
        "前置钩子",
    )
    variables: dict[str, str] = {}
    executor.apply_pre_hooks(hooks, variables)
    # 分段睡眠：总消耗正好 120s（前两条花完预算，第三条没有预算可花）
    assert abs(sum(slept) - 120.0) < 1e-6
    variables["x"] = ""
    executor.apply_pre_hooks([{"type": "wait", "ms": 60000}], variables, sleep=False)
    assert abs(sum(slept) - 120.0) < 1e-6  # sleep=False 只算预算不真等（脱敏预览那份）


def test_debug_send_hook_waits_use_the_debug_budget(at: SimpleNamespace, monkeypatch: Any) -> None:
    """debug/send 是同步 RPC（宿主 60s 超时）：那里的等待预算按相位收窄到 20s（WHTEST-1497）。"""
    executor = at.executor
    slept: list[float] = []
    monkeypatch.setattr(executor.time, "sleep", lambda seconds: slept.append(seconds))
    hooks = executor.normalize_hooks([{"type": "wait", "ms": 60000}] * 2, "前置钩子")
    executor.apply_pre_hooks(hooks, {}, budget_ms=executor.DEBUG_HOOK_BUDGET_MS)
    assert abs(sum(slept) - 20.0) < 1e-6  # 两条 60s 只睡掉 20s 预算，第二条直接没有预算


def test_hook_waits_are_interruptible_by_cancel(at: SimpleNamespace, monkeypatch: Any) -> None:
    """批量执行的等待按 200ms 小段睡眠并逐段看取消标记：取消不被等待拖住（WHTEST-1505）。"""
    executor = at.executor
    slept: list[float] = []
    monkeypatch.setattr(executor.time, "sleep", lambda seconds: slept.append(seconds))
    hooks = executor.normalize_hooks([{"type": "wait", "ms": 60000}], "前置钩子")
    calls = {"n": 0}

    def cancelled() -> bool:
        calls["n"] += 1
        return calls["n"] > 1  # 第一段睡完就取消

    variables: dict[str, str] = {}
    executor.apply_pre_hooks(hooks, variables, cancelled=cancelled)
    # 只睡了第一段 200ms；随后的段全部跳过，消耗按实际睡掉的计。
    assert slept == [executor.HOOK_WAIT_SLICE_SECONDS]


def test_script_hook_normalization_and_missing_engine(at: SimpleNamespace, monkeypatch: Any) -> None:
    executor = at.executor
    hooks = executor.normalize_hooks(
        [
            {"type": "script", "code": "pm.variables.set('a', '1')"},
            {"type": "script", "code": "x", "enabled": False},
        ],
        "前置钩子",
    )
    assert [h["type"] for h in hooks] == ["script", "script"]
    assert hooks[0]["code"] == "pm.variables.set('a', '1')" and hooks[0]["enabled"] is True
    assert hooks[1]["enabled"] is False
    with pytest.raises(executor.InvalidInput):
        executor.normalize_hooks([{"type": "script", "code": "x" * 20001}], "前置钩子")
    # 引擎缺失时保存即拒（fail closed），与 regex 断言同一口径。
    monkeypatch.setattr(at.scripts, "load_engine", lambda: None)
    with pytest.raises(executor.InvalidInput) as excinfo:
        executor.normalize_hooks([{"type": "script", "code": "1"}], "前置钩子")
    assert "quickjs" in str(excinfo.value)
    # 去重签名带上脚本代码：只差脚本的两条用例算不同的测试。
    assert at.store._hooks_signature([{"type": "script", "code": "a = 1"}]) == (
        ("script", "", "", 0, "a = 1", "", 0, "", (), ()),
    )
    # SQL 钩子按语句文本 + 超时 + 结果变量 + 列变量表参与签名（脚本同口径）。
    assert at.store._hooks_signature(
        [
            {"type": "sql", "enabled": True, "sql": "SELECT 1", "timeoutMs": 5000,
             "resultVariable": "r", "columnVariables": [{"column": "a", "name": "x"}]},
            {"type": "sql", "enabled": True, "sql": "SELECT 2", "timeoutMs": 5000},
        ]
    ) != at.store._hooks_signature([{"type": "sql", "enabled": True, "sql": "SELECT 1", "timeoutMs": 5000}])


def test_script_hooks_run_around_the_exchange_and_feed_scenarios(
    at: SimpleNamespace, target: str
) -> None:
    executor = at.executor
    environment = {
        "baseUrl": target,
        "variables": [{"key": "prefix", "value": "ORD"}],
        "headers": [],
    }
    hooked = {
        "id": "case-script",
        "code": "ATC-0101",
        "name": "带脚本钩子",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo?o={{order}}&s={{extra}}",
                "pre": [
                    {
                        "type": "script",
                        "code": (
                            "pm.variables.set('order', 'S-' + pm.variables.get('prefix'));\n"
                            "pm.variables.set('extra', pm.variables.replaceIn('{{prefix}}-x'));\n"
                            "console.log('pre', pm.request.method, pm.request.path, pm.variables.has('prefix'));"
                        ),
                    }
                ],
                "post": [
                    {
                        "type": "script",
                        "code": (
                            "var j = pm.response.json();\n"
                            "pm.variables.set('seen', j.query.o + '/' + j.code);\n"
                            "pm.variables.set('token', 'post-secret-value');\n"
                            "console.log('post', pm.response.code, pm.response.headers.get('x-request-id'));"
                        ),
                    }
                ],
            }
        ),
        "assertions": executor.normalize_assertions(
            [
                {"source": "json", "property": "$.query.o", "operator": "eq", "value": "S-ORD"},
                {"source": "json", "property": "$.query.s", "operator": "eq", "value": "ORD-x"},
            ]
        ),
        "extracts": [],
    }
    row, extracted = executor.execute_item(hooked, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "passed"
    assert extracted["seen"] == "S-ORD/0" and extracted["token"] == "post-secret-value"
    previews = {x["variable"]: x["value"] for x in row["extracts"]}
    # 后置钩子（setVar 与脚本）写入的变量在预览里一律掩码（与既有 setVar 钩子同口径）。
    assert previews["seen"] == MASK and previews["token"] == MASK
    logs = row["hookLogs"]
    assert [entry["phase"] for entry in logs] == ["pre", "post"]
    assert logs[0]["message"] == "pre GET /echo?o={{order}}&s={{extra}} true"
    assert logs[1]["message"] == "post 200 req-42"

    consumer = {
        "id": "case-script-consume",
        "code": "ATC-0102",
        "name": "消费脚本变量",
        "request": executor.normalize_request({"method": "GET", "path": "/echo?m={{seen}}"}),
        "assertions": executor.normalize_assertions(
            [{"source": "json", "property": "$.query.m", "operator": "eq", "value": "S-ORD/0"}]
        ),
        "extracts": [],
    }
    scenario = {"id": "scn-script", "code": "SC-0101", "name": "脚本链", "itemIds": []}
    result = executor.run_scenario(
        scenario, _steps_of(hooked, consumer), environment, cancelled=lambda: False, allowed_targets=LOCAL_ALLOWLIST
    )
    assert result["status"] == "passed" and all(step["status"] == "passed" for step in result["steps"])


def test_script_send_request_and_failure_semantics(at: SimpleNamespace, target: str) -> None:
    executor = at.executor
    environment = {"baseUrl": target, "variables": [], "headers": []}
    chained = {
        "id": "case-script-send",
        "code": "ATC-0103",
        "name": "脚本里调接口",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo?created={{createdId}}&cb={{cbId}}",
                "pre": [
                    {
                        "type": "script",
                        "code": (
                            "var a = pm.sendRequest({url: '/echo?tag=created', method: 'POST',"
                            " body: '{\"hi\":1}'});\n"
                            "pm.variables.set('createdId', String(a.json().query.tag));\n"
                            "var b = pm.sendRequest('/echo?tag=cb');\n"
                            "pm.variables.set('cbId', String(b.json().query.tag));\n"
                            "console.log('sent', a.code, b.code);"
                        ),
                    }
                ],
            }
        ),
        "assertions": executor.normalize_assertions(
            [
                {"source": "json", "property": "$.query.created", "operator": "eq", "value": "created"},
                {"source": "json", "property": "$.query.cb", "operator": "eq", "value": "cb"},
            ]
        ),
        "extracts": [],
    }
    row, _ = executor.execute_item(chained, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "passed"
    assert row["hookLogs"][0]["message"] == "sent 200 200"

    # 前置脚本失败：主请求不发，状态 error，并保留出错前的 console 输出。
    boom = {
        "id": "case-boom",
        "code": "ATC-0104",
        "name": "前置脚本失败",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo?should=not-run",
                "pre": [{"type": "script", "code": "console.log('before boom');\nthrow new Error('boom');"}],
            }
        ),
        "assertions": executor.normalize_assertions([{"source": "status", "operator": "eq", "value": "200"}]),
        "extracts": [],
    }
    row, extracted = executor.execute_item(boom, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "error" and extracted == {}
    assert "前置脚本执行失败" in row["error"] and "boom" in row["error"]
    assert row["response"]["statusCode"] is None
    assert row["hookLogs"][0]["message"] == "before boom"

    # 后置脚本失败：响应与断言结果保留，状态记 error。
    post_boom = {
        "id": "case-post-boom",
        "code": "ATC-0105",
        "name": "后置脚本失败",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo?ok=1",
                "post": [{"type": "script", "code": "throw new Error('post boom');"}],
            }
        ),
        "assertions": executor.normalize_assertions([{"source": "status", "operator": "eq", "value": "200"}]),
        "extracts": [],
    }
    row, _ = executor.execute_item(post_boom, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "error" and "后置脚本执行失败" in row["error"]
    assert row["response"]["statusCode"] == 200 and row["assertions"][0]["success"] is True

    # 脚本里的 pm.sendRequest 同样受项目出网白名单约束（受限网段直接拒绝）。
    blocked = {
        "id": "case-blocked",
        "code": "ATC-0106",
        "name": "脚本出网被拦",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo",
                "pre": [
                    {
                        "type": "script",
                        "code": "try { pm.sendRequest('http://10.0.0.1/x'); } catch (e) { console.log('blocked', e.message); }",
                    }
                ],
            }
        ),
        "assertions": [],
        "extracts": [],
    }
    row, _ = executor.execute_item(blocked, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "passed"
    assert row["hookLogs"][0]["message"].startswith("blocked ")


def test_script_hook_logs_are_masked_and_bounded(at: SimpleNamespace, target: str) -> None:
    executor = at.executor
    secret = "script-SECRET-7777"
    environment = {
        "baseUrl": target,
        "variables": [{"key": "token", "value": secret, "secret": True}],
        "headers": [],
    }
    item = {
        "id": "case-mask",
        "code": "ATC-0107",
        "name": "脱敏日志",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo",
                "pre": [
                    {
                        "type": "script",
                        "code": (
                            "console.log('tok', pm.variables.get('token'));\n"
                            "for (var i = 0; i < 80; i++) console.log('line ' + i);"
                        ),
                    }
                ],
            }
        ),
        "assertions": [],
        "extracts": [],
    }
    row, _ = executor.execute_item(item, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "passed"
    assert len(row["hookLogs"]) == executor.MAX_HOOK_LOG_ROWS
    assert secret not in json.dumps(row, ensure_ascii=False)
    assert MASK in row["hookLogs"][0]["message"]

    # 脚本日志与响应预览走同一道脱敏：响应里按字段名像凭证的字段（token / password …）
    # 与请求体里的字面凭证都不能被 console.log 原样带进结果行。
    login = {
        "id": "case-login-log",
        "code": "ATC-0109",
        "name": "日志脱敏",
        "request": executor.normalize_request(
            {
                "method": "POST",
                "path": "/login",
                "bodyType": "json",
                "body": json.dumps({"password": BODY_SECRET}),
                "pre": [{"type": "script", "code": "console.log(pm.request.body.raw);"}],
                "post": [{"type": "script", "code": "console.log(JSON.stringify(pm.response.json()));"}],
            }
        ),
        "assertions": [],
        "extracts": [],
    }
    row, _ = executor.execute_item(login, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "passed"
    dump = json.dumps(row, ensure_ascii=False)
    for forbidden in (BODY_SECRET, SESSION_ID, ACCESS_TOKEN, USER_PASSWORD, *REFRESH_TOKENS):
        assert forbidden not in dump
    pre_log, post_log = row["hookLogs"]
    assert pre_log["phase"] == "pre" and MASK in pre_log["message"]
    assert post_log["phase"] == "post" and post_log["message"].count(MASK) >= 4

    # 输出边界：脚本可写变量数量有上限、超长错误被截断（结果行不能把 RPC 帧撑爆）。
    flood = {
        "id": "case-flood",
        "code": "ATC-0110",
        "name": "变量上限",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo",
                "post": [
                    {
                        "type": "script",
                        "code": "for (var i = 0; i < 80; i++) pm.variables.set('v' + i, 'x');",
                    }
                ],
            }
        ),
        "assertions": [],
        "extracts": [],
    }
    row, _ = executor.execute_item(flood, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "error" and "后置脚本执行失败" in row["error"]
    assert "变量数量超过上限 50" in row["error"]
    assert row["extracts"] == []
    loud = {
        "id": "case-loud",
        "code": "ATC-0111",
        "name": "错误截断",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo",
                "pre": [{"type": "script", "code": "throw new Error('x'.repeat(5000));"}],
            }
        ),
        "assertions": [],
        "extracts": [],
    }
    row, _ = executor.execute_item(loud, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "error" and len(row["error"]) < 600


def test_script_variable_limit_errors_explain_the_reason(at: SimpleNamespace) -> None:
    """写变量超数量 / 总量上限时给出对应原因，不冒充名字或值不合法（WHTEST-1531）。"""
    scripts = at.scripts
    info = {"method": "GET", "path": "/", "headers": [], "query": [], "body": ""}
    with pytest.raises(scripts.ScriptError) as excinfo:
        scripts.run_script(
            "for (var i = 0; i < 80; i++) pm.variables.set('v' + i, 'x');",
            variables={},
            request_info=info,
        )
    assert "变量数量超过上限 50" in str(excinfo.value)
    assert "变量名或变量值不合法" not in str(excinfo.value)
    with pytest.raises(scripts.ScriptError) as excinfo:
        scripts.run_script(
            "for (var i = 0; i < 20; i++) pm.variables.set('b' + i, 'x'.repeat(4096));",
            variables={},
            request_info=info,
        )
    assert "变量总量超过上限 64 KB" in str(excinfo.value)
    with pytest.raises(scripts.ScriptError) as excinfo:
        scripts.run_script("pm.variables.set('1bad', 'x');", variables={}, request_info=info)
    assert "变量名或变量值不合法" in str(excinfo.value)


def test_script_runner_does_not_write_pycache_into_plugin_dir(
    at: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """钩子脚本子进程不得在插件目录写出 __pycache__，否则重启复验的目录指纹会失配。"""
    scripts = at.scripts
    backend_copy = tmp_path / "backend"
    backend_copy.mkdir()
    for source in (PLUGIN_DIR / "backend").glob("*.py"):
        (backend_copy / source.name).write_bytes(source.read_bytes())
    monkeypatch.setattr(scripts, "_RUNNER", backend_copy / "scripts_runner.py")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    info = {"method": "GET", "path": "/", "headers": [], "query": [], "body": ""}
    result = scripts.run_script("pm.variables.set('k', 'v');", variables={}, request_info=info)
    assert result["sets"] == {"k": "v"}
    assert not list(backend_copy.rglob("__pycache__"))
    assert not list(backend_copy.rglob("*.pyc"))


def test_script_hook_times_out(at: SimpleNamespace, target: str, monkeypatch: Any) -> None:
    """死循环脚本由父进程按墙钟上限杀掉，不能把执行线程占死。"""
    executor = at.executor
    monkeypatch.setattr(at.scripts, "SCRIPT_WALL_LIMIT_SECONDS", 0.2)
    monkeypatch.setattr(at.scripts, "SCRIPT_SPAWN_GRACE_SECONDS", 2.0)
    item = {
        "id": "case-loop",
        "code": "ATC-0108",
        "name": "死循环脚本",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo",
                "pre": [{"type": "script", "code": "while (true) {}"}],
            }
        ),
        "assertions": [],
        "extracts": [],
    }
    started = time.monotonic()
    row, _ = executor.execute_item(
        item, {"baseUrl": target, "variables": [], "headers": []}, {}, allowed_targets=LOCAL_ALLOWLIST
    )
    assert row["status"] == "error" and "前置脚本执行失败" in row["error"]
    assert "脚本执行超时" in row["error"]
    assert time.monotonic() - started < 8


def test_hook_script_budget_skips_remaining_scripts_and_logs(
    at: SimpleNamespace, monkeypatch: Any
) -> None:
    """钩子总预算（等待与脚本共用）耗尽后剩余脚本跳过并记一条日志（WHTEST-1525）。"""
    executor = at.executor
    clock = {"now": 0.0}
    monkeypatch.setattr(executor.time, "monotonic", lambda: clock["now"])
    calls: list[tuple[str, float]] = []

    def fake_run_script(hook: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
        calls.append((str(hook.get("code")), timeout_seconds))
        clock["now"] += 0.8
        return {"sets": {"ran": str(len(calls))}, "unsets": []}

    logs: list[tuple[str, str]] = []
    variables: dict[str, str] = {}
    hooks = [
        {"type": "script", "code": "first"},
        {"type": "script", "code": "second"},
        {"type": "setVar", "name": "kept", "value": "yes"},
        {"type": "script", "code": "third"},
    ]
    executor.apply_pre_hooks(
        hooks,
        variables,
        budget_ms=1000,
        run_script=fake_run_script,
        on_log=lambda level, message: logs.append((level, message)),
    )
    # 第一条拿到完整 1s 预算并用掉 0.8s；剩余 0.2s 不够再启一个子进程，后两条脚本跳过。
    assert calls == [("first", 1.0)]
    assert variables["ran"] == "1" and variables["kept"] == "yes"
    assert logs == [("warn", executor.HOOK_SCRIPT_SKIPPED_NOTE)]

    # 等待与脚本共用预算：等待先花完，脚本不再启动、只记一条提示。
    slept: list[float] = []
    monkeypatch.setattr(executor.time, "sleep", lambda seconds: slept.append(seconds))
    calls.clear()
    variables = {}
    executor.apply_pre_hooks(
        [{"type": "wait", "ms": 600}, {"type": "script", "code": "skipped"}],
        variables,
        budget_ms=1000,
        run_script=fake_run_script,
        on_log=lambda level, message: logs.append((level, message)),
    )
    assert abs(sum(slept) - 0.6) < 1e-6
    assert calls == [] and "ran" not in variables
    assert logs.count(("warn", executor.HOOK_SCRIPT_SKIPPED_NOTE)) == 2

    # 取消已置位时不再启动脚本，且立即停止后续钩子。
    cancelled_vars: dict[str, str] = {}
    executor.apply_pre_hooks(
        [
            {"type": "script", "code": "never"},
            {"type": "setVar", "name": "late", "value": "x"},
        ],
        cancelled_vars,
        run_script=fake_run_script,
        cancelled=lambda: True,
    )
    assert calls == [] and cancelled_vars == {}

    # 后置钩子走同一套预算与跳过逻辑。
    calls.clear()
    clock["now"] = 0.0
    post_set = executor.apply_post_hooks(
        [{"type": "script", "code": "p1"}, {"type": "script", "code": "p2"}, {"type": "script", "code": "p3"}],
        {},
        budget_ms=1000,
        run_script=fake_run_script,
        on_log=lambda level, message: logs.append((level, message)),
    )
    assert [code for code, _ in calls] == ["p1"] and post_set == {"ran": "1"}
    assert logs.count(("warn", executor.HOOK_SCRIPT_SKIPPED_NOTE)) == 3


def test_debug_hook_budget_caps_scripts_too(at: SimpleNamespace, monkeypatch: Any) -> None:
    """调试档钩子预算（前后各 20s）同样约束脚本：每条脚本拿剩余预算作超时上限（WHTEST-1525）。"""
    executor = at.executor
    clock = {"now": 0.0}
    monkeypatch.setattr(executor.time, "monotonic", lambda: clock["now"])
    calls: list[tuple[str, float]] = []

    def fake_run_script(hook: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
        calls.append((str(hook.get("code")), timeout_seconds))
        clock["now"] += min(9.0, timeout_seconds)
        return {"sets": {}, "unsets": []}

    logs: list[tuple[str, str]] = []
    hooks = [{"type": "script", "code": name} for name in "abcd"]
    executor.apply_pre_hooks(
        hooks,
        {},
        budget_ms=executor.DEBUG_HOOK_BUDGET_MS,
        run_script=fake_run_script,
        on_log=lambda level, message: logs.append((level, message)),
    )
    # 20s 预算：9s + 9s 后只剩 2s，第三条按 2s 上限跑完，第四条预算耗尽跳过。
    assert calls == [("a", 20.0), ("b", 11.0), ("c", 2.0)]
    assert logs == [("warn", executor.HOOK_SCRIPT_SKIPPED_NOTE)]


def test_script_child_is_killed_when_cancelled(at: SimpleNamespace) -> None:
    """批量取消会终止运行中的脚本子进程，不再占满整条墙钟上限（WHTEST-1525）。"""
    scripts = at.scripts
    calls = {"n": 0}

    def cancelled() -> bool:
        calls["n"] += 1
        return calls["n"] > 1  # 第一次轮询放行，随后取消

    started = time.monotonic()
    result = scripts.run_script(
        "while (true) {}",
        variables={},
        request_info={"method": "GET", "path": "/", "headers": [], "query": [], "body": ""},
        cancelled=cancelled,
    )
    assert result.get("cancelled") is True
    assert time.monotonic() - started < 6


def test_script_unset_removes_variables_beyond_the_old_cap(at: SimpleNamespace) -> None:
    """超过 200 个 unset 时父进程变量表也全部移除，不再截断在应用之前（WHTEST-1532）。"""
    scripts = at.scripts
    variables = {f"v{index}": str(index) for index in range(205)}
    result = scripts.run_script(
        "Object.keys(pm.variables.toObject()).forEach(function (k) { pm.variables.unset(k); });",
        variables=variables,
        request_info={"method": "GET", "path": "/", "headers": [], "query": [], "body": ""},
    )
    assert variables == {}
    assert len(result["unsets"]) == 205
    assert set(result["unsets"]) == {f"v{index}" for index in range(205)}


def test_script_hook_logs_mask_request_credentials(at: SimpleNamespace, target: str) -> None:
    """接口里写死的凭据（请求头 / 查询 / JSON 字段 / 模板渲染出的凭据头）不进脚本日志（WHTEST-1526）。"""
    executor = at.executor
    literal_header = "sk-literal-credential-9999"
    templated_header = "sk-templated-credential-5555"
    literal_query = "query-literal-credential-8888"
    literal_body = "body-literal-credential-7777"
    environment = {
        "baseUrl": target,
        "variables": [{"key": "apiKey", "value": templated_header}],
        "headers": [],
    }
    item = {
        "id": "case-literal-cred",
        "code": "ATC-0112",
        "name": "字面凭据日志",
        "request": executor.normalize_request(
            {
                "method": "POST",
                "path": "/echo",
                "query": [
                    {"key": "token", "value": literal_query},
                    {"key": "api_key", "value": "{{apiKey}}"},
                ],
                "headers": [
                    {"key": "Authorization", "value": f"Bearer {literal_header}"},
                    {"key": "X-Api-Key", "value": "{{apiKey}}"},
                ],
                "bodyType": "json",
                "body": json.dumps({"password": literal_body}),
                "pre": [
                    {
                        "type": "script",
                        "code": (
                            "console.log('hdr', pm.request.headers.get('authorization'));\n"
                            "console.log('hdr2', pm.variables.replaceIn(pm.request.headers.get('x-api-key')));\n"
                            "console.log('qry', pm.request.query.get('token'));\n"
                            "console.log('qry2', pm.variables.replaceIn(pm.request.query.get('api_key')));\n"
                            "console.log('pwd', JSON.parse(pm.request.body.raw).password);"
                        ),
                    }
                ],
                "post": [
                    {
                        "type": "script",
                        "code": "console.log('post-hdr', pm.request.headers.get('authorization'));",
                    }
                ],
            }
        ),
        "assertions": [],
        "extracts": [],
    }
    row, _ = executor.execute_item(item, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "passed"
    dump = json.dumps(row, ensure_ascii=False)
    for forbidden in (literal_header, templated_header, literal_query, literal_body):
        assert forbidden not in dump
    pre_logs, post_logs = row["hookLogs"][:5], row["hookLogs"][5:]
    assert [entry["phase"] for entry in pre_logs] == ["pre"] * 5
    assert all(MASK in entry["message"] for entry in pre_logs)
    assert len(post_logs) == 1 and post_logs[0]["phase"] == "post" and MASK in post_logs[0]["message"]

    # 表单体里的敏感字段值同样并入脱敏集合（a=1&b=2 与 JSON 对象两种存法）。
    form_request = executor.normalize_request(
        {"method": "POST", "path": "/echo", "bodyType": "form", "body": "token=form-literal-3333&x=1"}
    )
    template_secrets = executor.template_request_secrets(None, form_request)
    assert "form-literal-3333" in template_secrets
    form_json_request = executor.normalize_request(
        {
            "method": "POST",
            "path": "/echo",
            "bodyType": "form",
            "body": json.dumps({"token": "form-json-literal-4444"}),
        }
    )
    assert "form-json-literal-4444" in executor.template_request_secrets(None, form_json_request)


def test_post_hook_failure_keeps_variables_from_earlier_hooks(
    at: SimpleNamespace, target: str
) -> None:
    """后置脚本失败仍保留失败前已成功钩子写入的变量（WHTEST-1527）。"""
    executor = at.executor
    environment = {"baseUrl": target, "variables": [], "headers": []}
    item = {
        "id": "case-post-partial",
        "code": "ATC-0113",
        "name": "后置脚本部分成功",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo",
                "post": [
                    {"type": "setVar", "name": "fromSetVar", "value": "sv"},
                    {"type": "script", "code": "pm.variables.set('firstOk', 'v1');"},
                    {"type": "script", "code": "throw new Error('post boom');"},
                    {"type": "script", "code": "pm.variables.set('never', 'no');"},
                ],
            }
        ),
        "assertions": executor.normalize_assertions(
            [{"source": "status", "operator": "eq", "value": "200"}]
        ),
        "extracts": [],
    }
    row, extracted = executor.execute_item(item, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "error" and "后置脚本执行失败" in row["error"]
    assert extracted == {"fromSetVar": "sv", "firstOk": "v1"}
    assert {entry["variable"] for entry in row["extracts"]} == {"fromSetVar", "firstOk"}
    assert row["response"]["statusCode"] == 200

    consumer = {
        "id": "case-post-partial-consume",
        "code": "ATC-0114",
        "name": "消费部分成功变量",
        "request": executor.normalize_request(
            {"method": "GET", "path": "/echo?a={{firstOk}}&b={{fromSetVar}}"}
        ),
        "assertions": executor.normalize_assertions(
            [
                {"source": "json", "property": "$.query.a", "operator": "eq", "value": "v1"},
                {"source": "json", "property": "$.query.b", "operator": "eq", "value": "sv"},
            ]
        ),
        "extracts": [],
    }
    scenario = {"id": "scn-post-partial", "code": "SC-0113", "name": "后置部分成功", "itemIds": []}
    result = executor.run_scenario(
        scenario,
        _steps_of(item, consumer),
        environment,
        cancelled=lambda: False,
        allowed_targets=LOCAL_ALLOWLIST,
    )
    assert result["steps"][0]["status"] == "error"
    assert result["steps"][1]["status"] == "passed"
    assert result["status"] == "error"


# ======================================================================
# importers
# ======================================================================

_OPENAPI: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {"title": "Pet store", "version": "1.0.0"},
    "paths": {
        "/pets": {
            "parameters": [
                {"name": "X-Tenant", "in": "header", "required": True, "schema": {"type": "string"}}
            ],
            "get": {
                "summary": "List pets",
                "tags": ["Pets"],
                "parameters": [
                    {
                        "name": "limit",
                        "in": "query",
                        "schema": {"type": "integer", "default": 20},
                        "description": "Page size",
                    },
                    {
                        "name": "status",
                        "in": "query",
                        "schema": {"type": "string", "enum": ["available", "sold"]},
                        "example": "available",
                    },
                    {"$ref": "#/components/parameters/TraceId"},
                ],
                "responses": {"200": {"description": "OK"}},
            },
            "post": {
                "summary": "Create pet",
                "operationId": "createPet",
                "tags": ["Pets"],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/NewPet"}}},
                },
                "responses": {"201": {"description": "Created"}},
            },
        },
        "/pets/{id}": {
            "get": {
                "summary": "Get pet",
                "parameters": [
                    {"name": "id", "in": "path", "required": True, "schema": {"type": "integer", "example": 7}}
                ],
                "responses": {},
            }
        },
        "/uploads": {
            "post": {
                "summary": "Upload",
                "requestBody": {
                    "content": {
                        "multipart/form-data": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "file": {"type": "string", "format": "binary"},
                                    "note": {"type": "string"},
                                },
                            }
                        }
                    }
                },
                "responses": {},
            }
        },
    },
    "components": {
        "parameters": {
            "TraceId": {"name": "X-Trace-Id", "in": "header", "schema": {"type": "string", "example": "trace-1"}}
        },
        "schemas": {
            "Category": {"type": "object", "properties": {"id": {"type": "integer"}, "name": {"type": "string"}}},
            "NewPet": {
                "allOf": [
                    {
                        "type": "object",
                        "required": ["name"],
                        "properties": {
                            "name": {"type": "string", "example": "Rex"},
                            "tags": {"type": "array", "items": {"type": "string"}},
                            "category": {"$ref": "#/components/schemas/Category"},
                            "born": {"type": "string", "format": "date"},
                        },
                    },
                    {"type": "object", "properties": {"status": {"type": "string", "enum": ["available", "pending"]}}},
                ]
            },
        },
    },
}

_SWAGGER: dict[str, Any] = {
    "swagger": "2.0",
    "info": {"title": "Users", "version": "1"},
    "basePath": "/v2",
    "paths": {
        "/users": {
            "post": {
                "summary": "Create user",
                "consumes": ["application/json"],
                "parameters": [{"name": "body", "in": "body", "schema": {"$ref": "#/definitions/User"}}],
                "responses": {"201": {}},
            },
            "get": {
                "summary": "Search users",
                "parameters": [
                    {"name": "q", "in": "query", "type": "string", "default": "abc"},
                    {"name": "X-Page", "in": "header", "type": "integer", "example": 3},
                ],
                "responses": {"200": {}},
            },
        },
        "/upload": {
            "post": {
                "summary": "Upload",
                "consumes": ["multipart/form-data"],
                "parameters": [
                    {"name": "file", "in": "formData", "type": "string"},
                    {"name": "note", "in": "formData", "type": "string", "default": "hi"},
                    {"name": "avatar", "in": "formData", "type": "file"},
                ],
                "responses": {},
            }
        },
    },
    "definitions": {
        "User": {
            "type": "object",
            "required": ["email"],
            "properties": {"email": {"type": "string", "format": "email"}, "age": {"type": "integer"}},
        }
    },
}

_CURLS = """
# create an order
curl -X POST 'https://api.example.com/v2/orders/42' \\
  -H 'Content-Type: application/json' \\
  -H "X-Trace: abc def" \\
  --data-raw '{"sku": "A-1", "qty": 2}'
curl https://api.example.com/v2/users?page=1 -sS -o out.json --max-time 5
curl --request DELETE 'https://api.example.com/v2/items/9' --header 'Authorization: Bearer x'
/usr/bin/curl -d 'a=1' -d 'b=2' https://api.example.com/v2/form
curl -XPUT https://api.example.com/v2/attach
"""


def test_import_openapi3_json(at: SimpleNamespace) -> None:
    res = at.importers.parse_import("petstore.json", _b64(json.dumps(_OPENAPI).encode()))
    assert res["sourceName"] == "petstore.json" and res["warnings"] == []
    by_key = {(item["method"], item["path"]): item for item in res["items"]}
    assert set(by_key) == {("GET", "/pets"), ("POST", "/pets"), ("GET", "/pets/{id}"), ("POST", "/uploads")}
    assert all(item["selected"] is True and item["source"] == "openapi" for item in res["items"])
    assert all(
        set(item) >= {"name", "method", "path", "summary", "description", "params", "bodyExample", "contentType", "selected"}
        for item in res["items"]
    )

    create = by_key[("POST", "/pets")]
    assert create["name"] == "Create pet" and create["module"] == "Pets"
    assert create["contentType"] == "application/json"
    assert json.loads(create["bodyExample"]) == {
        "name": "Rex",
        "tags": ["string"],
        "category": {"id": 1, "name": "string"},
        "born": "2026-01-01",
        "status": "available",
    }
    # 根引用（body 整体是 NewPet）：字段表一行引用行，字段细节归 NewPet 模型（allOf 合并进模型字段表）
    assert create["bodyFields"] == [
        {"name": "NewPet", "type": "object", "required": True, "description": "", "ref": "NewPet"}
    ]

    upload_oas = by_key[("POST", "/uploads")]
    assert upload_oas["contentType"] == "multipart/form-data"
    assert json.loads(upload_oas["bodyExample"]) == [
        {"key": "file", "type": "file", "filename": ""},
        {"key": "note", "type": "text", "value": "string"},
    ]
    assert {field["name"]: field["type"] for field in upload_oas["bodyFields"]} == {
        "file": "string(binary)",
        "note": "string",
    }

    listing = by_key[("GET", "/pets")]
    assert listing["name"] == "List pets" and listing["bodyExample"] is None
    assert listing["bodyFields"] == []
    params = {(param["name"], param["in"]): param for param in listing["params"]}
    assert set(params) == {
        ("X-Tenant", "header"),
        ("limit", "query"),
        ("status", "query"),
        ("X-Trace-Id", "header"),
    }
    assert params[("limit", "query")]["example"] == "20"
    assert params[("limit", "query")]["required"] is False
    assert params[("limit", "query")]["description"] == "Page size"
    assert params[("limit", "query")]["type"] == "integer"
    assert params[("status", "query")]["example"] == "available"
    assert params[("status", "query")]["type"] == "string"
    assert params[("X-Tenant", "header")]["required"] is True
    assert params[("X-Tenant", "header")]["type"] == "string"
    assert params[("X-Trace-Id", "header")]["example"] == "trace-1"

    detail = by_key[("GET", "/pets/{id}")]
    assert detail["name"] == "Get pet"
    assert detail["params"] == [
        {"name": "id", "in": "path", "required": True, "example": "7", "description": "",
         "type": "integer"}
    ]


def test_import_openapi_name_prefers_summary_over_operation_id(at: SimpleNamespace) -> None:
    """中文工具导出的 operationId 常是自动生成的 add / list，接口名要取 summary 里的中文名；
    summary 缺失时才退回 operationId。"""
    doc = {
        "openapi": "3.0.0",
        "info": {"title": "用户中心", "version": "1"},
        "paths": {
            "/user/add": {"post": {"operationId": "add", "summary": "新增用户", "responses": {}}},
            "/user/list": {"get": {"operationId": "list", "responses": {}}},
        },
    }
    res = at.importers.parse_import(
        "users.json", _b64(json.dumps(doc, ensure_ascii=False).encode())
    )
    by_key = {(item["method"], item["path"]): item for item in res["items"]}
    assert by_key[("POST", "/user/add")]["name"] == "新增用户"
    assert by_key[("POST", "/user/add")]["summary"] == "新增用户"
    assert by_key[("GET", "/user/list")]["name"] == "list"


def test_import_openapi_example_generation_stays_bounded(at: SimpleNamespace) -> None:
    importers = at.importers
    resolver = importers._Resolver({})

    def _nested(depth: int) -> dict[str, Any]:
        node: dict[str, Any] = {"type": "string"}
        for _ in range(depth):
            node = {
                "type": "object",
                "required": ["only"],
                "properties": {"only": node, "extra": {"type": "integer"}},
            }
        return node

    # All fields on the first three levels, required fields only below that, nothing past depth 4.
    assert importers._example_for(_nested(8), resolver) == {
        "only": {
            "only": {
                "only": {"only": {}},
                "extra": 1,
            },
            "extra": 1,
        },
        "extra": 1,
    }
    # Scalars are still built at depth 4; an array that would open depth 5 stays empty.
    arrays = {"type": "array", "items": {"type": "string"}}
    for _ in range(3):
        arrays = {"type": "array", "items": arrays}
    assert importers._example_for(arrays, resolver) == [[[["string"]]]]
    assert importers._example_for({"type": "array", "items": arrays}, resolver) == [[[[]]]]
    # Explicit values win over type defaults; format fills strings; arrays hold one element.
    assert importers._example_for({"type": "object", "properties": {
        "a": {"type": "string", "example": "x"},
        "b": {"type": "integer", "default": 5},
        "c": {"type": "string", "enum": ["p", "q"]},
        "d": {"type": "string", "format": "date-time"},
        "e": {"type": "boolean"},
        "f": {"type": "array", "items": {"type": "number"}},
        "g": {"type": "object", "properties": {"h": {"type": "integer"}}},
    }}, resolver) == {
        "a": "x", "b": 5, "c": "p", "d": "2026-01-01T08:00:00Z", "e": True, "f": [1], "g": {"h": 1},
    }
    assert importers._example_for({"oneOf": [{"type": "string"}, {"type": "integer"}]}, resolver) == "string"
    assert importers._example_for({"anyOf": [{"type": "string"}, {"type": "integer"}]}, resolver) == "string"

    # A schema that references itself must not recurse forever.
    node = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "example": "n"},
            "children": {"type": "array", "items": {"$ref": "#/components/schemas/Node"}},
        },
    }
    doc = {
        "openapi": "3.0.0",
        "paths": {
            "/tree": {
                "post": {"requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Node"}}}}}
            }
        },
        "components": {"schemas": {"Node": node}},
    }
    items = importers.parse_openapi(doc)
    # The self reference unfolds until the depth limit (object → array → object → … → {}) instead of looping.
    assert json.loads(items[0]["bodyExample"]) == {
        "name": "n",
        "children": [{"name": "n", "children": [{}]}],
    }
    loop = {"components": {"schemas": {"A": {"allOf": [{"$ref": "#/components/schemas/B"}]}, "B": {"allOf": [{"$ref": "#/components/schemas/A"}, {"type": "object", "properties": {"x": {"example": 1}}}]}}}}
    assert importers._example_for({"$ref": "#/components/schemas/A"}, importers._Resolver(loop)) == {"x": 1}

    # Field notes are bounded the same way: a self-referential object stops after the depth cap
    # instead of expanding forever (top level + two nested levels).
    cyc = {
        "components": {
            "schemas": {
                "A": {
                    "type": "object",
                    "required": ["child"],
                    "properties": {
                        "child": {"$ref": "#/components/schemas/A"},
                        "n": {"type": "integer", "description": "计数"},
                    },
                }
            }
        }
    }
    fields = importers._schema_fields({"$ref": "#/components/schemas/A"}, importers._Resolver(cyc))
    # 自引用在引用行处断开：child 带 ref、不再内联深链（文档侧展开有沿路径环保护），n 是自己的字段
    assert [(field["name"], field.get("ref")) for field in fields] == [("child", "A"), ("n", None)]


def test_import_swagger2_yaml_and_curl(at: SimpleNamespace) -> None:
    importers = at.importers
    res = importers.parse_import("users.json", _b64(json.dumps(_SWAGGER).encode()))
    by_key = {(item["method"], item["path"]): item for item in res["items"]}
    assert set(by_key) == {("POST", "/users"), ("GET", "/users"), ("POST", "/upload")}
    assert by_key[("POST", "/users")]["contentType"] == "application/json"
    assert json.loads(by_key[("POST", "/users")]["bodyExample"]) == {"email": "user@example.com", "age": 1}
    # 根引用（body 整体是 definitions.User）：字段表一行引用行，email / age 归 User 模型展示
    user_fields = {field["name"]: field for field in by_key[("POST", "/users")]["bodyFields"]}
    assert set(user_fields) == {"User"}
    assert user_fields["User"]["type"] == "object" and user_fields["User"]["ref"] == "User"
    assert user_fields["User"]["required"] is True
    search = {(param["name"], param["in"]): param["example"] for param in by_key[("GET", "/users")]["params"]}
    assert search == {("q", "query"): "abc", ("X-Page", "header"): "3"}
    search_params = {(param["name"], param["in"]): param for param in by_key[("GET", "/users")]["params"]}
    assert search_params[("q", "query")]["type"] == "string"
    assert search_params[("X-Page", "header")]["type"] == "integer"
    assert by_key[("GET", "/users")]["bodyExample"] is None
    upload = by_key[("POST", "/upload")]
    assert upload["contentType"] == "multipart/form-data"
    assert json.loads(upload["bodyExample"]) == [
        {"key": "file", "type": "text", "value": "string"},
        {"key": "note", "type": "text", "value": "hi"},
        {"key": "avatar", "type": "file", "filename": ""},
    ]
    upload_fields = {field["name"]: field for field in upload["bodyFields"]}
    assert upload_fields["file"]["type"] == "string"
    assert upload_fields["avatar"]["type"] == "file"
    assert upload_fields["note"]["required"] is False

    yaml_module = pytest.importorskip("yaml")
    yaml_text = yaml_module.safe_dump(_OPENAPI, allow_unicode=True, sort_keys=False)
    res = importers.parse_import("petstore.yaml", _b64(yaml_text.encode("utf-8")))
    assert {(item["method"], item["path"]) for item in res["items"]} == {
        ("GET", "/pets"),
        ("POST", "/pets"),
        ("GET", "/pets/{id}"),
        ("POST", "/uploads"),
    }

    res = importers.parse_import("commands.txt", _b64(_CURLS.encode("utf-8")))
    items = res["items"]
    assert [(item["method"], item["name"]) for item in items] == [
        ("POST", "42"),
        ("GET", "users"),
        ("DELETE", "9"),
        ("POST", "form"),
        ("PUT", "attach"),
    ]
    assert all(item["source"] == "curl" and item["path"].startswith("https://api.example.com/v2/") for item in items)
    assert items[0]["path"] == "https://api.example.com/v2/orders/42"
    assert items[0]["contentType"] == "application/json"
    assert json.loads(items[0]["bodyExample"]) == {"sku": "A-1", "qty": 2}
    assert items[1]["bodyExample"] is None and items[1]["contentType"] is None
    assert items[3]["bodyExample"] == "a=1&b=2"
    assert items[3]["contentType"] == "application/x-www-form-urlencoded"


def test_preview_budget_is_shared_between_items_and_models(at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """接口与模型共享一份预览总预算：叠加不超帧（WHTEST-1858），模型被裁剪时给 warning。"""
    importers = at.importers
    monkeypatch.setattr(importers, "MAX_PREVIEW_BYTES", 900)
    monkeypatch.setattr(importers, "MAX_MODELS_PREVIEW_BYTES", 400)
    monkeypatch.setattr(importers, "MAX_PREVIEW_TOTAL_BYTES", 1200)
    doc = {
        "openapi": "3.0.0",
        "paths": {f"/p{index}": {"get": {"summary": "x" * 300}} for index in range(6)},
        "components": {"schemas": {f"M{index}": {"type": "object", "description": "d" * 300} for index in range(6)}},
    }
    res = importers.parse_import("big.json", _b64(json.dumps(doc).encode()))
    items_size = sum(len(json.dumps(item, ensure_ascii=False).encode()) for item in res["items"])
    models_size = sum(len(json.dumps(model, ensure_ascii=False).encode()) for model in res["models"])
    assert items_size + models_size <= 1200
    assert res["models"] and res["warnings"]
    # 预算对第一条同样生效（WHTEST-1865）：单条超大模型放不下就不带，不挤掉接口预览行
    giant = {
        "openapi": "3.0.0",
        "paths": {"/a": {"get": {"summary": "s"}}},
        "components": {"schemas": {"Huge": {"type": "object", "description": "z" * 5000}}},
    }
    res_giant = importers.parse_import("giant.json", _b64(json.dumps(giant).encode()))
    assert res_giant["models"] == []
    assert res_giant["items"] and res_giant["warnings"]


def test_import_errors(at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    importers = at.importers
    store_error = at.store.StoreError

    def _fails(name: str, payload: str) -> Any:
        with pytest.raises(store_error) as excinfo:
            importers.parse_import(name, payload)
        return excinfo.value.code

    assert _fails("notes.txt", _b64(b"just some plain notes")) == "unsupported_file"
    assert _fails("binary.bin", _b64(b"\x00\x01\x02PK\x03\x04garbage")) in ("unsupported_file", "parse_failed")
    assert _fails("broken.json", _b64(b'{"openapi": "3.0.0", "paths": ')) == "parse_failed"
    assert _fails("empty.json", _b64(b'{"openapi": "3.0.0", "paths": {}}')) == "parse_failed"
    assert _fails("list.json", _b64(b"[1, 2, 3]")) == "unsupported_file"
    assert _fails("x.json", "") == "invalid_input"
    assert _fails("x.json", "not base64!!") == "parse_failed"
    assert _fails("deep.json", _b64(("[" * 100000 + "]" * 100000).encode())) == "parse_failed"

    many = {"openapi": "3.0.0", "paths": {f"/p{index}": {"get": {"summary": f"p{index}"}} for index in range(501)}}
    res = importers.parse_import("many.json", _b64(json.dumps(many).encode()))
    assert len(res["items"]) == importers.MAX_PREVIEW_ITEMS
    assert len(res["warnings"]) == 1 and "501" in res["warnings"][0]

    monkeypatch.setattr(importers, "MAX_FILE_BASE64_CHARS", 64)
    assert _fails("big.json", "A" * 65) == "file_too_large"


# ======================================================================
# exports
# ======================================================================


def _result(kind: str, status: str, **extra: Any) -> dict[str, Any]:
    if kind == "scenario":
        code = "SC-0001"
    elif kind == "case":
        code = "ATC-0001"  # the kind an older build stored: still rendered as a test item
    else:
        code = "TC-0002"
    base: dict[str, Any] = {
        "kind": kind,
        "id": f"{kind}-1",
        "code": code,
        "name": "<b>订单</b>",
        "status": status,
        "success": status == "passed",
        "durationMs": 12,
        "error": None,
        "request": {"method": "POST", "url": "/orders", "query": "", "headers": {"Authorization": "******"}, "body": "{\"a\": 1}"},
        "response": {"statusCode": 200, "statusText": "OK", "durationMs": 10, "size": 13, "headers": {"Set-Cookie": "******"}, "body": "{\"code\": 0}", "truncated": False},
        "assertions": [
            {"source": "status", "property": "", "operator": "eq", "value": "200", "success": True, "expected": "200", "actual": "200", "error": None},
            {"source": "json", "property": "$.code", "operator": "eq", "value": "1", "success": False, "expected": "1", "actual": 0, "error": None},
        ],
        "extracts": [{"variable": "id", "value": "1"}],
    }
    base.update(extra)
    return base


def test_run_report_is_self_contained_html(at: SimpleNamespace) -> None:
    exports = at.exports
    # A legacy ``kind: "case"`` step and a current ``kind: "item"`` step both read as test items.
    scenario = _result("scenario", "failed", steps=[_result("case", "passed"), _result("item", "failed", error=None)])
    run = {
        "id": "run-1",
        "code": "RUN-0001",
        "name": "回归 <script>alert(1)</script>",
        "status": "done",
        "environmentName": "测试环境",
        "total": 2,
        "passed": 1,
        "failed": 1,
        "error": 0,
        "durationMs": 1234,
        "createdAt": "2026-12-02T01:00:00Z",
        "versionId": "ver-1",
        "results": [_result("item", "passed"), scenario],
    }
    report, exported = exports.build_run_report(
        run, project_name="电商中台", version_name="v1.0.0", generated_at="2026-12-02 09:00:00 UTC"
    )
    assert exported == 2
    lowered = report.lower()
    for forbidden in ("<script", "<link", "<a ", "<img", "src=", "href=", "http://", "https://", "onclick", "@import"):
        assert forbidden not in lowered, forbidden
    assert report.startswith("<!doctype html>") and "<style>" in report
    assert "RUN-0001" in report and "电商中台" in report and "v1.0.0" in report and "测试环境" in report
    assert "&lt;b&gt;订单&lt;/b&gt;" in report and "<b>订单</b>" not in report
    assert "回归 &lt;script&gt;" in report and "<script>alert(1)</script>" not in report
    assert report.count("<details class='step'>") == 2
    assert "<details><summary>断言明细</summary>" in report
    assert "st-passed" in report and "st-failed" in report and "st-scenario" not in report
    # The kind column says 接口用例 for both the new and the legacy result rows.
    assert "<td>接口用例</td>" in report and "<td>用例</td>" not in report
    assert "TC-0002" in report and "ATC-0001" in report

    english, _ = exports.build_run_report(run, project_name="p", version_name="v", language="en")
    assert "API Test Run Report" in english and "Assertion details" in english
    assert "<td>API case</td>" in english

    # The decoded file is bounded by UTF-8 bytes; rows that do not fit are left out and counted.
    fat = {
        **_result("item", "error", error="boom"),
        "response": {**_result("item", "passed")["response"], "body": "回" * 9000},
    }
    huge = {**run, "status": "failed", "errorMessage": "执行失败原因", "results": [fat] * 600}
    limited, exported = exports.build_run_report(huge, project_name="p", version_name="v", body_chars=64)
    assert len(limited.encode("utf-8")) <= exports.MAX_REPORT_BYTES + 5000
    assert 0 < exported < 600 and "明细已省略" in limited and "执行失败原因" in limited
    # Giving up the request / response bodies first lets more result rows into the same budget.
    _, without_bodies = exports.build_run_report(huge, project_name="p", version_name="v", body_chars=0)
    _, with_bodies = exports.build_run_report(huge, project_name="p", version_name="v", body_chars=4096)
    assert with_bodies < without_bodies


# ======================================================================
# runtime: scope, versions, isolation
# ======================================================================


_EMPTY_STATUS: dict[str, Any] = {
    "hasVersion": False,
    "versionScope": "all",
    "counts": {"apis": 0, "tests": 0, "scenarios": 0, "models": 0, "environments": 0, "runs": 0, "suites": 0},
    "lastRun": None,
    "defaultEnvironmentId": None,
    "activeRunId": None,
}


def test_runtime_scope_rules(at: SimpleNamespace, runtime: Any) -> None:
    missing_project = {"ok": False, "code": "project_required", "message": "缺少有效的项目上下文。"}
    assert runtime.handle_invoke("tests/list", {}) == missing_project
    assert runtime.handle_invoke("apis/list", {"_host": {"tenantId": "t-1", "projectId": ""}}) == missing_project
    # status doubles as a liveness probe: no project context still answers, with nothing to count.
    assert runtime.handle_invoke("status", {}) == {"ok": True, **_EMPTY_STATUS}
    assert runtime.handle_invoke("/STATUS/", {"_host": {"tenantId": "t-9", "projectId": ""}}) == {
        "ok": True, **_EMPTY_STATUS
    }
    # Direct invocation (no injected host block) reads the scope from the payload itself.
    direct = runtime.handle_invoke("status", {"projectId": "p-direct", "actor": "agent"})
    assert direct["ok"] is True and direct["versionScope"] == "all"
    with pytest.raises(ValueError):
        runtime.handle_invoke("no/such-action", {"_host": _host()})

    # Only actions that create something need to know which version to put it in.
    version_required = (False, "version_required", "请先在顶栏选择或创建项目版本")
    creates_without_version = [
        ("apis/create", {"name": "x", "method": "GET", "path": "/x"}),
        ("apis/apply-import", {"items": [{"method": "GET", "path": "/x"}]}),
        ("tests/create", {"name": "c", "request": {"path": "/x"}}),
        ("scenarios/create", {"name": "s"}),
        ("runs/start", {"itemIds": ["test-x"]}),
        ("library/clone-from-version", {"fromVersionId": "v0"}),
    ]
    for action, payload in creates_without_version:
        res = _invoke(runtime, action, payload)
        assert (res["ok"], res["code"], res["message"]) == version_required, action

    # Environments, the debug console and everything addressed by id ignore the current version.
    env = _item(runtime, "environments/create", {"name": "e", "baseUrl": "http://127.0.0.1:1"})
    assert _item(runtime, "environments/update", {"id": env["id"], "name": "e2"})["name"] == "e2"
    api = _item(runtime, "apis/create", {"projectVersionId": "v-old", "name": "旧版本接口", "method": "GET", "path": "/x"})
    test_item = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v-old",
            "name": "旧版本测试项",
            "apiId": api["id"],
            "request": {"method": "GET", "path": "/x"},
        },
    )
    scenario = _item(
        runtime, "scenarios/create", {"projectVersionId": "v-old", "name": "s", "itemIds": [test_item["id"]]}
    )
    # ... so they work from the "all versions" view, where no version is selected.
    renamed = _item(runtime, "tests/update", {"id": test_item["id"], "name": "改名"})
    assert renamed["name"] == "改名" and renamed["versionId"] == "v-old"
    assert _item(runtime, "tests/get", {"id": test_item["id"]})["versionId"] == "v-old"
    assert _item(runtime, "scenarios/update", {"id": scenario["id"], "name": "s2"})["name"] == "s2"
    _ok(runtime, "scenarios/delete", {"id": scenario["id"]})
    assert _item(runtime, "apis/update", {"id": api["id"], "summary": "改"})["summary"] == "改"
    # 用例已绑定接口：先按 id 删用例（id 寻址的写不受当前版本影响），再删接口。
    _ok(runtime, "tests/delete", {"id": test_item["id"]})
    _ok(runtime, "apis/delete", {"id": api["id"]})
    _ok(runtime, "environments/delete", {"id": env["id"]})
    # Without an id there is nothing to address (the version is not what is missing).
    for action in ("tests/update", "tests/delete", "tests/unlink", "runs/get", "runs/delete"):
        assert _invoke(runtime, action, {})["code"] == "invalid_input", action
    assert _invoke(runtime, "runs/cancel", {"runId": "run-missing"})["code"] == "not_found"


def test_status_shape_and_version_scope(at: SimpleNamespace, runtime: Any) -> None:
    assert _ok(runtime, "status") == {
        "ok": True,
        "hasVersion": False,
        "versionScope": "all",
        "counts": {"apis": 0, "tests": 0, "scenarios": 0, "models": 0, "environments": 0, "runs": 0, "suites": 0},
        "lastRun": None,
        "defaultEnvironmentId": None,
        "activeRunId": None,
    }
    env = _seed_environment(runtime, "http://127.0.0.1:1")
    api = _item(
        runtime, "apis/create", {"projectVersionId": "v1", "name": "查询", "method": "GET", "path": "/items"}
    )
    _create_item(runtime, "通过", "/items", apiId=api["id"])
    other = _create_item(runtime, "其它版本", "/x", projectVersionId="v2")
    # Standalone test items carry no code of their own (a linked one shows the snapshot's code).
    assert other["versionId"] == "v2" and other["code"] == "" and other["testCase"] is None

    scoped = _ok(runtime, "status", {"projectVersionId": "v1"})
    assert scoped["hasVersion"] is True and scoped["versionScope"] == "version"
    assert scoped["counts"] == {"apis": 1, "tests": 1, "scenarios": 0, "models": 0, "environments": 1, "runs": 0, "suites": 0}
    assert "casesByStatus" not in scoped
    assert scoped["defaultEnvironmentId"] == env["id"]
    everything = _ok(runtime, "status", {"projectVersionId": "v1", "allVersions": "true"})
    assert everything["hasVersion"] is True and everything["versionScope"] == "all"
    assert everything["counts"]["tests"] == 2


def test_overview_metric_apis_total(at: SimpleNamespace, runtime: Any) -> None:
    """worker 动作 ``overview/metric``（docs/前端插件契约.md §9）：接口总数按 number 供数。

    回归：``get_status`` 的各类计数嵌在 ``counts`` 子对象里，按顶层键取 ``counts["apis"]``
    会 KeyError → 宿主收到 Worker internal error，项目概览「接口总数」图表必失败。
    """
    _seed_api(runtime, "查询", "/items")
    assert _invoke(runtime, "overview/metric", {"metric": "apis-total"}) == {
        "ok": True,
        "format": "number",
        "value": 1,
        "total": None,
    }
    # projectVersionId narrows the count like every other read (a version without APIs counts 0).
    other = _invoke(runtime, "overview/metric", {"metric": "apis-total", "projectVersionId": "v-other"})
    assert other == {"ok": True, "format": "number", "value": 0, "total": None}
    # Undeclared ids answer metric_not_found (the host turns it into a 404, not a broken shape).
    missing = _invoke(runtime, "overview/metric", {"metric": "nope"})
    assert missing["ok"] is False and missing["code"] == "metric_not_found"


def test_overview_quality_metrics_count_single_scenario_cases_and_run_results(
    at: SimpleNamespace, runtime: Any
) -> None:
    """概览质量指标（docs/前端插件契约.md §9）的取数口径与载荷形状（《质量指标》§12-§19 的 8 条）。

    - 单接口用例总数 / 场景用例总数按载体分开计数；平均每单接口用例数 = 单接口用例数 ÷ 接口总数（计数均值）。
    - 单接口用例覆盖率 = 已有单接口用例的接口数 ÷ 接口总数（接口必须还活着）。
    - 执行通过率（单接口 / 场景）= 通过 ÷ 已执行（通过 + 失败 + 错误）：排队 / 运行中的没有结论、不计，
      被跳过的条目没有执行、不计——「失败即停」的一次执行不会因为一次失败被算成一片失败；两类按条目类型
      （item / scenario）分开统计。run_results 之前的旧执行（results_json）同样计入。
    - 接口场景用例覆盖率只回分子「接口用例 + 场景用例」（分母在测试用例插件）。
    - 比率类指标回「value = 百分比、total = 100」，分母为 0 时 total 为 null；projectVersionId 收窄范围。
    - 清单声明的指标与 worker 供数表一一对应（漂移即红），每条指标的载荷格式与声明一致。
    """
    import yaml

    manifest = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    declared = {metric["id"]: metric for metric in manifest["overview"]["metrics"]}
    assert set(declared) == set(at.worker._OVERVIEW_METRICS)
    # 「数据来源」分组名对齐《质量指标》的类型列（接口自动化）
    assert manifest["overview"]["name"] == "接口自动化"
    # 逐指标适配图表：计数 / 均值只给数字卡；覆盖率与通过率给仪表盘 / 进度条
    assert {mid: m["charts"] for mid, m in declared.items()} == {
        "apis-total": ["stat"],
        "api-cases-single-total": ["stat"],
        "api-cases-per-api": ["stat"],
        "api-single-case-coverage": ["stat", "gauge", "progress"],
        "api-cases-scenario-total": ["stat"],
        "api-automation-coverage": ["stat", "gauge", "progress"],
        "api-single-run-pass-rate": ["stat", "gauge", "progress"],
        "api-scenario-run-pass-rate": ["stat", "gauge", "progress"],
    }
    store = runtime.store

    def metric(metric_id: str, version: str | None = "v1") -> dict[str, Any]:
        payload: dict[str, Any] = {"metric": metric_id}
        if version:
            payload["projectVersionId"] = version
        return _ok(runtime, "overview/metric", payload)

    # 空库：计数为 0、比率没有分母（total = null → 仪表盘 / 进度条回落数字卡）、均值回落 0
    assert metric("api-cases-single-total") == {"ok": True, "format": "number", "value": 0, "total": None}
    assert metric("api-cases-scenario-total") == {"ok": True, "format": "number", "value": 0, "total": None}
    assert metric("api-cases-per-api") == {"ok": True, "format": "number", "value": 0, "total": None}
    assert metric("api-single-case-coverage") == {"ok": True, "format": "number", "value": 0, "total": None}
    assert metric("api-single-run-pass-rate") == {"ok": True, "format": "number", "value": 0, "total": None}
    assert metric("api-scenario-run-pass-rate") == {"ok": True, "format": "number", "value": 0, "total": None}

    # 接口：本版本两条（其一挂了 3 条单接口用例）、别的版本一条
    tested = _seed_api(runtime, "查询", "/items")
    _seed_api(runtime, "导出", "/export")
    other_api = _seed_api(runtime, "别的版本", "/other", version="v2")
    _create_item(runtime, "查询成功", "/items", apiId=tested["id"])
    _create_item(runtime, "查询失败", "/items", apiId=tested["id"])
    _create_item(runtime, "查询分页", "/items", apiId=tested["id"])
    _item(runtime, "scenarios/create", {"projectVersionId": "v1", "name": "登录后查询"})
    _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v2",
            "name": "别的版本用例",
            "request": {"method": "GET", "path": "/other"},
            "apiId": other_api["id"],
        },
    )
    _item(runtime, "scenarios/create", {"projectVersionId": "v2", "name": "别的版本场景"})

    assert metric("apis-total") == {"ok": True, "format": "number", "value": 2, "total": None}
    assert metric("apis-total", version=None)["value"] == 3
    assert metric("api-cases-single-total") == {"ok": True, "format": "number", "value": 3, "total": None}
    assert metric("api-cases-single-total", version=None)["value"] == 4
    assert metric("api-cases-scenario-total") == {"ok": True, "format": "number", "value": 1, "total": None}
    assert metric("api-cases-scenario-total", version=None)["value"] == 2
    # 平均每单接口用例数：3 条单接口用例 ÷ 2 个接口 = 1.5（计数均值，不是百分比）
    assert metric("api-cases-per-api") == {"ok": True, "format": "number", "value": 1.5, "total": None}
    assert metric("api-cases-per-api", version=None)["value"] == 1.33  # 4 ÷ 3
    # 单接口用例覆盖率：只有「查询」接口挂了用例 → 1 ÷ 2；全部版本 2 ÷ 3
    assert metric("api-single-case-coverage") == {"ok": True, "format": "number", "value": 50, "total": 100}
    assert metric("api-single-case-coverage", version=None)["value"] == 67  # 2 ÷ 3
    # 接口场景用例覆盖率只回分子（接口用例 + 场景用例），分母在测试用例插件、由宿主合成
    assert metric("api-automation-coverage") == {"ok": True, "format": "number", "value": 4, "total": None}
    assert metric("api-automation-coverage", version=None)["value"] == 6

    def run(
        version: str,
        items: tuple[int, int, int] = (0, 0, 0),
        scenarios: tuple[int, int, int] = (0, 0, 0),
        *,
        status: str = "done",
        skipped: int = 0,
    ) -> str:
        """一次执行记录：``items`` / ``scenarios`` 是（通过 / 失败 / 错误）的条数，``skipped`` 是被跳过的接口用例条数。"""
        created = store.create_run(
            "t-1",
            "p-1",
            version,
            name="批量执行",
            environment_id=None,
            item_ids=[],
            scenario_ids=[],
            actor="u-1",
        )
        statuses = [
            *[{"kind": "item", "status": "passed"}] * items[0],
            *[{"kind": "item", "status": "failed"}] * items[1],
            *[{"kind": "item", "status": "error"}] * items[2],
            *[{"kind": "scenario", "status": "passed"}] * scenarios[0],
            *[{"kind": "scenario", "status": "failed"}] * scenarios[1],
            *[{"kind": "scenario", "status": "error"}] * scenarios[2],
            *[{"kind": "item", "status": "skipped"}] * skipped,
        ]
        for seq, result in enumerate(statuses):
            store.append_run_result("t-1", "p-1", created["id"], seq, result)
        if status != "queued":
            store.finish_run("t-1", "p-1", created["id"], status=status)
        return created["id"]

    # 本版本：3 通过 1 失败（item）+ 1 通过（scenario）/ 4 通过（item）/ 1 通过 1 错误 + 3 跳过（item）/
    # 取消的那次 2 通过 2 失败（item）/ 什么都没执行就失败的一次；别的版本 5 通过（scenario）；
    # 最后留一次还在排队的（计数器还没意义）
    run("v1", (3, 1, 0), (1, 0, 0))
    run("v1", (4, 0, 0))
    run("v1", (1, 0, 1), skipped=3)
    run("v1", (2, 2, 0), status="cancelled")
    run("v1", status="failed")
    run("v2", scenarios=(5, 0, 0))
    # run_results 之前的旧执行（条目在 runs.results_json 里）同样按类型计入
    import json as _json

    legacy = store.create_run(
        "t-1", "p-1", "v1", name="旧执行", environment_id=None, item_ids=[], scenario_ids=[], actor="u-1"
    )
    store.finish_run("t-1", "p-1", legacy["id"], status="done")
    with store._session() as conn:  # noqa: SLF001 - 旧库迁移形状只能手工摆出来
        conn.execute(
            "UPDATE runs SET results_json = ? WHERE id = ?",
            (
                _json.dumps(
                    [{"kind": "item", "status": "passed"}, {"kind": "scenario", "status": "failed"}]
                ),
                legacy["id"],
            ),
        )
    # 同一项目同时只允许一次在途的执行，所以排队的那次最后建
    run("v1", (9, 0, 0), status="queued")

    # 单接口：通过 11 ÷（11 + 3 + 1）= 73（3+4+1+2 + legacy 1 通过；失败 3、错误 1）；
    # 跳过（3）与排队中的那次（9）都不进分母
    assert metric("api-single-run-pass-rate") == {"ok": True, "format": "number", "value": 73, "total": 100}
    assert metric("api-single-run-pass-rate", version=None)["value"] == 73
    # 场景：v1 里 1 通过 1 失败（legacy 那次）= 50；加上别的版本 5 次通过 = 6 ÷ 7 = 86
    assert metric("api-scenario-run-pass-rate") == {"ok": True, "format": "number", "value": 50, "total": 100}
    assert metric("api-scenario-run-pass-rate", version=None)["value"] == 86

    # 每条声明指标的载荷格式与清单一致；带分母的比率只回分子（total = null），由宿主合成
    for metric_id, spec in declared.items():
        payload = metric(metric_id)
        assert payload["format"] == spec["format"], metric_id
        if "denominator" in spec:
            assert payload["format"] == "number" and payload["total"] is None, metric_id
            assert spec["denominator"] == {"pluginId": "com.wharttest.test-cases", "metric": "cases-total"}
        elif spec["format"] == "number":
            assert isinstance(payload["value"], (int, float)) and payload["total"] in (None, 100), metric_id
    # 套件没有「冒烟」标记：冒烟测试成功率不在本插件的声明里，取数同样按未声明报错
    missing = _invoke(runtime, "overview/metric", {"metric": "smoke-pass-rate"})
    assert missing["ok"] is False and missing["code"] == "metric_not_found"

def test_scope_isolation_and_project_wide_counters(at: SimpleNamespace, runtime: Any) -> None:
    codes: dict[str, tuple[str, str, str, str]] = {}
    ids: dict[str, dict[str, str]] = {}
    for project in ("p-1", "p-2"):
        env = _seed_environment(runtime, "http://127.0.0.1:1", project=project)
        api = _item(
            runtime,
            "apis/create",
            {"projectVersionId": "v1", "name": "a", "method": "GET", "path": "/a"},
            project=project,
        )
        test_item = _item(
            runtime,
            "tests/create",
            {"projectVersionId": "v1", "name": "c", "apiId": api["id"], "request": {"method": "GET", "path": "/a"}},
            project=project,
        )
        scenario = _item(
            runtime,
            "scenarios/create",
            {"projectVersionId": "v1", "name": "s", "itemIds": [test_item["id"]]},
            project=project,
        )
        run = _item(
            runtime,
            "runs/start",
            {"projectVersionId": "v1", "itemIds": [test_item["id"]], "environmentId": env["id"]},
            project=project,
        )
        ids[project] = {
            "env": env["id"], "api": api["id"], "test": test_item["id"],
            "scenario": scenario["id"], "run": run["id"],
        }
        codes[project] = (api["code"], test_item["code"], scenario["code"], run["code"])
    # API / scenario / run codes advance per project; standalone test items have no code.
    assert codes["p-1"] == codes["p-2"] == ("API-0001", "", "SC-0001", "RUN-0001")

    mine, theirs = ids["p-1"], ids["p-2"]
    assert _ok(runtime, "apis/list", {"allVersions": "true"}, project="p-2")["total"] == 1
    for action, key in (
        ("apis/get", "api"),
        ("tests/get", "test"),
        ("scenarios/get", "scenario"),
        ("runs/get", "run"),
        ("environments/get", "env"),
    ):
        assert _ok(runtime, action, {"id": theirs[key]}, project="p-2")["item"]["id"] == theirs[key]
        assert _invoke(runtime, action, {"id": mine[key]}, project="p-2")["code"] == "not_found", action
        assert _invoke(runtime, action, {"id": mine[key]}, tenant="t-2")["code"] == "not_found", action
    assert _invoke(runtime, "apis/list", {}, project="p-1", tenant="t-2")["items"] == []
    assert [item["id"] for item in _ok(runtime, "environments/list", {}, project="p-2")["items"]] == [theirs["env"]]

    # A write carries the caller's scope: another project cannot touch (or see) the record.
    hijack = _invoke(
        runtime,
        "tests/update",
        {"projectVersionId": "v1", "id": mine["test"], "name": "hijacked"},
        project="p-2",
    )
    assert hijack["code"] == "not_found"
    assert _item(runtime, "tests/get", {"id": mine["test"]})["name"] == "c"
    assert _invoke(runtime, "tests/delete", {"projectVersionId": "v1", "id": mine["test"]}, tenant="t-2")["code"] == "not_found"


def test_version_isolation_for_reads(at: SimpleNamespace, runtime: Any) -> None:
    env = _seed_environment(runtime, "http://127.0.0.1:1")
    _item(runtime, "apis/create", {"projectVersionId": "v1", "name": "v1", "method": "GET", "path": "/v1"})
    _item(runtime, "apis/create", {"projectVersionId": "v2", "name": "v2", "method": "GET", "path": "/v2"})

    def _case(version: str) -> dict[str, Any]:
        bound = _ok(runtime, "apis/list", {"projectVersionId": version})["items"][0]
        case = _create_item(runtime, f"{version} 用例", "/x", projectVersionId=version, apiId=bound["id"])
        return case, bound["id"]

    (v1_case, v1_api_id), (v2_case, _v2_api_id) = _case("v1"), _case("v2")
    v1_scenario = _item(runtime, "scenarios/create", {"projectVersionId": "v1", "name": "v1 场景"})
    _item(runtime, "scenarios/create", {"projectVersionId": "v2", "name": "v2 场景"})
    for version, case in (("v1", v1_case), ("v2", v2_case)):
        started = _item(
            runtime,
            "runs/start",
            {"projectVersionId": version, "itemIds": [case["id"]], "environmentId": env["id"]},
        )
        _wait_run(runtime, started["id"])

    def _version_ids(action: str, payload: dict[str, Any]) -> list[str]:
        return sorted(item["versionId"] for item in _ok(runtime, action, payload)["items"])

    for action in ("apis/list", "tests/list", "scenarios/list", "runs/list"):
        assert _version_ids(action, {"projectVersionId": "v1"}) == ["v1"], action
        assert _version_ids(action, {"projectVersionId": "v2"}) == ["v2"], action
        assert _version_ids(action, {}) == ["v1", "v2"], action
        assert _version_ids(action, {"projectVersionId": "v1", "allVersions": "true"}) == ["v1", "v2"], action

    v2_api = _ok(runtime, "apis/list", {"projectVersionId": "v2"})["items"][0]
    assert _item(runtime, "apis/get", {"id": v2_api["id"]})["versionId"] == "v2"  # get is not version filtered
    assert _item(runtime, "tests/get", {"id": v1_case["id"]})["api"]["id"] == v1_api_id
    assert _item(runtime, "scenarios/get", {"id": v1_scenario["id"]})["versionId"] == "v1"


# ======================================================================
# runtime: environments
# ======================================================================


def test_secret_stays_secret_until_a_new_value_is_typed(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    """An empty value keeps a stored secret exactly as it is, flag included.

    Found on the real instance: un-checking Secret in the environment drawer and saving with the
    input empty used to return the variable as plain — with the stored secret in clear.
    """
    stored_token = "stored-SECRET-0001"
    stored_header = "header-SECRET-0002"
    env_id = _item(
        runtime,
        "environments/create",
        {
            "name": "测试环境",
            "baseUrl": target,
            "variables": [
                {"key": "token", "value": stored_token, "secret": True},
                {"key": "plain", "value": ""},
            ],
            "headers": [{"key": "X-Client", "value": stored_header, "secret": True}],
        },
    )["id"]
    masked_variable = {"key": "token", "value": MASK, "secret": True, "hasValue": True}
    masked_header = {"key": "X-Client", "value": MASK, "secret": True, "hasValue": True}

    def _stored() -> dict[str, Any]:
        return runtime.store.get_environment("t-1", "p-1", env_id, reveal=True)

    def _update(patch: dict[str, Any]) -> dict[str, Any]:
        return _item(runtime, "environments/update", {"id": env_id, **patch})

    # Un-flagging with "nothing typed" — an empty string, the mask the page echoes back, or
    # whitespace — keeps the stored value and the stored flag, for variables and headers alike.
    for nothing in ("", MASK, "   "):
        unflagged = _update(
            {
                "variables": [
                    {"key": "token", "value": nothing, "secret": False},
                    {"key": "plain", "value": "", "secret": False},
                ],
                "headers": [{"key": "X-Client", "value": nothing, "secret": False}],
            }
        )
        assert unflagged["variables"][0] == masked_variable, nothing
        assert unflagged["variables"][1] == {"key": "plain", "value": "", "secret": False}
        assert unflagged["headers"][0] == masked_header, nothing
        assert _stored()["variables"][0] == {"key": "token", "value": stored_token, "secret": True}
        assert _stored()["headers"][0] == {"key": "X-Client", "value": stored_header, "secret": True}
        assert _item(runtime, "environments/get", {"id": env_id})["variables"][0] == masked_variable
        assert _ok(runtime, "environments/list")["items"][0]["variables"][0] == masked_variable
        assert stored_token not in json.dumps(unflagged) and stored_header not in json.dumps(unflagged)

    # Leaving the flag out, or moving the item around, changes nothing either.
    reordered = _update({"variables": [{"key": "plain", "value": "x"}, {"key": "token", "value": ""}]})
    assert reordered["variables"] == [{"key": "plain", "value": "x", "secret": False}, masked_variable]

    # Requests still go out with the stored values (the assertions see the raw response) ...
    case = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "仍用旧密钥",
            "apiId": _seed_api(runtime, "仍用旧密钥", "/echo")["id"],
            "request": {
                "method": "GET",
                "path": "/echo",
                "headers": [{"key": "X-Auth", "value": "Bearer {{token}}"}],
            },
            "assertions": [
                {"source": "json", "property": "$.headers.x-auth", "operator": "eq", "value": f"Bearer {stored_token}"},
                {"source": "json", "property": "$.headers.x-client", "operator": "eq", "value": stored_header},
            ],
        },
    )
    run_id = _item(runtime, "runs/start", {"projectVersionId": "v1", "itemIds": [case["id"]]})["id"]
    result = _wait_run(runtime, run_id)["results"][0]
    assert result["status"] == "passed"
    assert [row["success"] for row in result["assertions"]] == [True, True]
    assert stored_token not in json.dumps(result) and stored_header not in json.dumps(result)

    # Turning it into a plain variable, or changing it, takes a newly typed value — and then
    # the request's flag is what gets stored.
    retyped = _update(
        {
            "variables": [{"key": "token", "value": "now-plain-0003", "secret": False}],
            "headers": [{"key": "X-Client", "value": "new-secret-0004", "secret": True}],
        }
    )
    assert retyped["variables"] == [{"key": "token", "value": "now-plain-0003", "secret": False}]
    assert retyped["headers"] == [{"key": "X-Client", "value": MASK, "secret": True, "hasValue": True}]
    assert _stored()["variables"] == [{"key": "token", "value": "now-plain-0003", "secret": False}]
    assert _stored()["headers"] == [{"key": "X-Client", "value": "new-secret-0004", "secret": True}]
    # The old value is gone; a plain variable simply takes the empty value it is given.
    emptied = _update({"variables": [{"key": "token", "value": "", "secret": False}]})
    assert emptied["variables"] == [{"key": "token", "value": "", "secret": False}]

    # A secret still needs a value the first time round.
    for blank in ("", "   "):
        refused = _invoke(runtime, "environments/update", {"id": env_id, "variables": [{"key": "fresh", "value": blank, "secret": True}]})
        assert refused["code"] == "invalid_input", blank


def test_sealed_secrets_are_encrypted_at_rest_and_round_trip(
    at: SimpleNamespace, runtime: Any, tmp_path: Path, target: str
) -> None:
    """Secret values never sit in the SQLite file in clear; reads and executions see the real value.

    WHTEST-827: the store seals new secret values with the host-injected key
    (``enc:v1:`` + base64(nonce || ciphertext+tag)); list/get keep returning masks, reveal
    keeps returning the plaintext, and the raw database rows carry none of it.
    """
    token = "sealed-SECRET-9001"
    header_value = "sealed-header-SECRET-9002"
    env_id = _item(
        runtime,
        "environments/create",
        {
            "name": "密封环境",
            "baseUrl": target,
            "variables": [
                {"key": "token", "value": token, "secret": True},
                {"key": "plain", "value": "visible-value"},
            ],
            "headers": [{"key": "X-Client", "value": header_value, "secret": True}],
        },
    )["id"]

    # The raw database (plus its WAL/SHM siblings) holds none of the secret values anywhere.
    db_files = [p for p in (tmp_path / "data").iterdir() if p.name.startswith("api_testing.sqlite3")]
    assert db_files, "plugin database not created"
    for path in db_files:
        raw = path.read_bytes()
        assert token.encode() not in raw
        assert header_value.encode() not in raw
    assert b"enc:v1:" in b"".join(path.read_bytes() for path in db_files)
    # Non-secret values stay plaintext on disk.
    assert b"visible-value" in b"".join(path.read_bytes() for path in db_files)

    # Reads: masked without reveal, the real value with reveal — same contract as before.
    masked = _item(runtime, "environments/get", {"id": env_id})
    assert masked["variables"][0] == {"key": "token", "value": MASK, "secret": True, "hasValue": True}
    assert masked["headers"][0] == {"key": "X-Client", "value": MASK, "secret": True, "hasValue": True}
    assert token not in json.dumps(masked) and header_value not in json.dumps(masked)
    revealed = runtime.store.get_environment("t-1", "p-1", env_id, reveal=True)
    assert revealed["variables"][0] == {"key": "token", "value": token, "secret": True}
    assert revealed["headers"][0] == {"key": "X-Client", "value": header_value, "secret": True}

    # Execution uses the real values end to end (the echo target reflects them).
    case = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "密封往返",
            "apiId": _seed_api(runtime, "密封往返", "/echo")["id"],
            "request": {
                "method": "GET",
                "path": "/echo",
                "headers": [{"key": "X-Auth", "value": "Bearer {{token}}"}],
            },
            "assertions": [
                {"source": "json", "property": "$.headers.x-auth", "operator": "eq", "value": f"Bearer {token}"},
                {"source": "json", "property": "$.headers.x-client", "operator": "eq", "value": header_value},
            ],
        },
    )
    run_id = _item(runtime, "runs/start", {"projectVersionId": "v1", "itemIds": [case["id"]]})["id"]
    result = _wait_run(runtime, run_id)["results"][0]
    assert result["status"] == "passed"
    assert [row["success"] for row in result["assertions"]] == [True, True]
    assert token not in json.dumps(result) and header_value not in json.dumps(result)

    # Re-saving with the value untouched (empty = keep) keeps the stored bytes verbatim.
    before = _raw_env_row(runtime.store, env_id)
    _item(runtime, "environments/update", {"id": env_id, "name": "密封环境2"})
    after = _raw_env_row(runtime.store, env_id)
    assert before["variables_json"] == after["variables_json"]
    assert before["headers_json"] == after["headers_json"]
    # ... and a renamed environment still reads fine (masked view, reveal works).
    assert runtime.store.get_environment("t-1", "p-1", env_id, reveal=True)["variables"][0]["value"] == token


def _raw_env_row(store: Any, env_id: str) -> dict[str, Any]:
    """Read one environments row straight from SQLite (bypassing every store view)."""
    with store._session() as conn:
        row = conn.execute(
            "SELECT variables_json, headers_json FROM environments WHERE id = ?", (env_id,)
        ).fetchone()
    assert row is not None
    return {"variables_json": str(row["variables_json"]), "headers_json": str(row["headers_json"])}


def test_sealed_secrets_upgrade_legacy_plaintext_and_isolate_plugins(
    at: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy plaintext rows keep working; retyping seals them; another plugin's key cannot open ours.

    The database is pre-seeded the way a pre-WHTEST-827 deployment left it (plaintext secret
    values); reads hand the value back and the next save of THAT value upgrades it to a sealed
    blob. Cross-plugin isolation: the same master injected for a different plugin derives a
    different key, so plugin B's worker cannot decrypt plugin A's rows.
    """
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from wharttest_services.project_config.plugin_seal import derive_plugin_seal_key
    from wharttest_services.project_config.secretbox import MasterKey, SecretBox, kid_of_key

    store = at.store.ApiTestingStore(tmp_path / "data")
    legacy_token = "legacy-plain-SECRET-9003"
    tenant, project = "t-1", "p-legacy"
    now = "2026-01-01T00:00:00Z"
    with store._session() as conn:
        conn.execute(
            """
            INSERT INTO environments (id, tenant_id, project_id, name, base_url, variables_json,
                headers_json, insecure_skip_verify, is_default, created_at, updated_at)
            VALUES ('env-legacy', ?, ?, '旧数据', 'http://127.0.0.1:1', ?, '[]', 0, 1, ?, ?)
            """,
            (tenant, project, json.dumps([{"key": "token", "value": legacy_token, "secret": True}]), now, now),
        )

    # Reads treat the plaintext row exactly as before (mask without reveal, value with reveal).
    masked = store.get_environment(tenant, project, "env-legacy")
    assert masked["variables"][0] == {"key": "token", "value": MASK, "secret": True, "hasValue": True}
    assert legacy_token not in json.dumps(masked)
    assert store.get_environment(tenant, project, "env-legacy", reveal=True)["variables"][0]["value"] == legacy_token
    # Keeping the value (empty = keep) does not rewrite it: still plaintext on disk.
    assert json.loads(_raw_env_row(store, "env-legacy")["variables_json"])[0]["value"] == legacy_token

    # Retyping the value seals it (one-time upgrade on save — no migration script).
    new_token = "upgraded-SECRET-9004"
    updated = store.update_environment(
        tenant, project, "env-legacy", {"variables": [{"key": "token", "value": new_token, "secret": True}]}
    )
    assert updated["variables"][0] == {"key": "token", "value": MASK, "secret": True, "hasValue": True}
    sealed = json.loads(_raw_env_row(store, "env-legacy")["variables_json"])[0]["value"]
    assert sealed.startswith("enc:v1:") and new_token not in sealed
    assert store.get_environment(tenant, project, "env-legacy", reveal=True)["variables"][0]["value"] == new_token

    # Cross-plugin isolation: the blob only opens with the sealing key it was written under.
    sealing_key = base64.b64decode(os.environ[_SEAL_KEY_ENV])
    raw = base64.b64decode(sealed[len("enc:v1:"):])
    assert AESGCM(sealing_key).decrypt(raw[:12], raw[12:], None) == new_token.encode()

    # One master, two plugin ids -> two different 32-byte data keys (neither equals the blob's).
    master = os.urandom(32)
    box = SecretBox()
    box.bind(lambda: MasterKey(master, kid_of_key(master), "file"))
    key_a = base64.b64decode(derive_plugin_seal_key(box, "com.wharttest.api-testing"))
    key_b = base64.b64decode(derive_plugin_seal_key(box, "com.wharttest.other"))
    assert key_a != key_b and len(key_a) == 32 and key_a != sealing_key
    with pytest.raises(InvalidTag):
        AESGCM(key_b).decrypt(raw[:12], raw[12:], None)
    # The plugin's own unseal path with the wrong key returns the blob untouched (never plaintext).
    monkeypatch.setenv(_SEAL_KEY_ENV, base64.b64encode(key_b).decode("ascii"))
    assert at.seal.unseal_secret(sealed) == sealed
    assert at.seal.is_sealed(sealed) is True


def test_api_list_match_cases_and_tree_full_load(at: SimpleNamespace, tmp_path: Path) -> None:
    """接口页树的取数口径。

    ``apis/list`` 的可选 ``matchCases``：关键词同时命中接口自身或它名下接口用例的名称
    （计数徽标随之只数命中的用例）；不开时维持文档口径（只搜接口的编号 / 名称 / 路径）。
    ``all: true``：树的全量取数——一次拿整棵 / 一个接口名下的全部用例，忽略分页参数；
    ``tests/create`` / ``tests/update``：接口用例必须挂接口，缺 apiId 建不了、清空绑定改不了。
    """
    store = at.store.ApiTestingStore(tmp_path / "data")
    tenant, project, version = "t-1", "p-tree", "v1"
    api = store.create_api(tenant, project, version, {"name": "登录", "method": "POST", "path": "/api/login"})
    bound = store.create_test_item(
        tenant, project, version,
        {
            "name": "密码错误返回 400",
            "apiId": api["id"],
            "request": {"method": "POST", "path": "/api/login"},
            "assertions": [{"source": "status", "operator": "eq", "value": "400"}],
        },
        actor="张三",
    )

    hit = store.list_apis(tenant, project, project_version_id=version, keyword="密码错误", match_cases=True)
    assert [row["id"] for row in hit["items"]] == [api["id"]]
    assert hit["items"][0]["itemCount"] == 1
    miss = store.list_apis(tenant, project, project_version_id=version, keyword="密码错误")
    assert miss["items"] == []
    plain = store.list_apis(tenant, project, project_version_id=version)
    assert [row["id"] for row in plain["items"]] == [api["id"]]
    assert plain["items"][0]["itemCount"] == 1

    # 接口用例必须挂接口：缺 apiId 直接拒绝（树上不再有「独立用例」分组）。
    with pytest.raises(at.store.StoreError) as excinfo:
        store.create_test_item(
            tenant, project, version,
            {
                "name": "内联健康检查",
                "request": {"method": "GET", "path": "/health"},
                "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
            },
            actor="张三",
        )
    assert excinfo.value.code == "invalid_input" and "apiId" in excinfo.value.message

    # AI 工具同口径：save_test_item 新建缺 apiId 拒绝，带 apiId 照常。
    with pytest.raises(at.store.StoreError) as excinfo:
        store.save_test_item(
            tenant, project,
            version_id=version,
            data={"name": "AI 内联用例", "request": {"method": "GET", "path": "/health"},
                  "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
            actor="bot",
        )
    assert excinfo.value.code == "invalid_input" and "apiId" in excinfo.value.message
    saved = store.save_test_item(
        tenant, project,
        version_id=version,
        data={"name": "AI 挂接口", "apiId": api["id"],
              "request": {"method": "POST", "path": "/api/login"},
              "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
        actor="bot",
    )
    assert saved["created"] is True and saved["item"]["apiId"] == api["id"]

    # 编辑不能把绑定清空（apiId 给空串 = 解绑 → 拒绝），换绑到同版本接口照常。
    with pytest.raises(at.store.StoreError) as excinfo:
        store.update_test_item(tenant, project, bound["id"], {"apiId": ""})
    assert excinfo.value.code == "invalid_input" and "不能解除接口绑定" in excinfo.value.message

    by_api = store.list_test_items(tenant, project, project_version_id=version, api_id=api["id"])
    assert {row["id"] for row in by_api["items"]} == {bound["id"], saved["item"]["id"]}

    # unbound 过滤按互通契约保留（只增不改；页面已不再使用）：没有绑定接口定义的行照常可查。
    with store._session() as con:
        now = "2026-01-01T00:00:00Z"
        con.execute(
            "INSERT INTO test_items (id, tenant_id, project_id, project_version_id, name, api_id, "
            "request_json, assertions_json, extracts_json, created_by, created_at, updated_at) "
            "VALUES ('test-orphan', ?, ?, ?, '孤儿用例', NULL, ?, '[]', '[]', 'legacy', ?, ?)",
            (tenant, project, version, '{"method": "GET", "path": "/orphan"}', now, now),
        )
    loose = store.list_test_items(tenant, project, project_version_id=version, unbound=True)
    assert [row["id"] for row in loose["items"]] == ["test-orphan"]
    assert store.list_test_items(tenant, project, project_version_id=version)["total"] == 3  # 绑定两条 + 孤儿
    con_named = store.list_test_items(tenant, project, project_version_id=version, unbound=True, keyword="孤儿")
    assert [row["id"] for row in con_named["items"]] == ["test-orphan"]

    # ``all: true`` 全量取数：接口超过一页也一次拿完，分页参数被忽略；
    # 接口名下的用例同理（默认每页 50，55 条全量一次拿完）。
    for index in range(204):
        store.create_api(tenant, project, version, {"name": f"接口 {index:03d}", "method": "GET", "path": f"/bulk/{index}"})
    everything = store.list_apis(tenant, project, project_version_id=version, list_all=True)
    assert everything["total"] == 205 and len(everything["items"]) == 205
    for index in range(55):
        store.create_test_item(
            tenant, project, version,
            {
                "name": f"接口的用例 {index:02d}",
                "apiId": api["id"],
                "request": {"method": "POST", "path": "/api/login"},
                "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
            },
            actor="张三",
        )
    paged = store.list_test_items(tenant, project, project_version_id=version, api_id=api["id"])
    assert len(paged["items"]) == 50 and paged["total"] == 57  # 页面那条 + AI 那条 + 55 条
    whole = store.list_test_items(tenant, project, project_version_id=version, api_id=api["id"], list_all=True)
    assert len(whole["items"]) == 57 and whole["page"] == 1
    assert store.list_apis(tenant, project, project_version_id=version, list_all=True, page=3)["total"] == 205


def test_api_list_item_count_matches_the_expanded_rows(at: SimpleNamespace, tmp_path: Path) -> None:
    """接口树的计数口径（WHTEST-2510）：目录行与接口行尾的徽标都是接口用例数，取自 ``apis/list``
    每行的 ``itemCount``——必须与展开该接口时 ``tests/list`` 给出的行数一致。

    写入侧已禁跨版本绑定（WHTEST-1788），这里直插一行存量（v2 的用例绑着 v1 的接口）：
    「当前版本」v1 下展开看不到它，所以不计入；全部版本范围两处都是 2。
    """
    store = at.store.ApiTestingStore(tmp_path / "data")
    tenant, project = "t-1", "p-count"
    api = store.create_api(tenant, project, "v1", {"name": "登录", "method": "POST", "path": "/login"})
    store.create_test_item(
        tenant, project, "v1",
        {
            "name": "密码错误返回 400",
            "apiId": api["id"],
            "request": {"method": "POST", "path": "/login"},
            "assertions": [{"source": "status", "operator": "eq", "value": "400"}],
        },
        actor="张三",
    )
    with store._session() as conn:
        stamp = "2026-01-01T00:00:00Z"
        conn.execute(
            "INSERT INTO test_items (id, tenant_id, project_id, project_version_id, name, api_id, "
            "request_json, assertions_json, extracts_json, created_by, created_at, updated_at) "
            "VALUES ('test-legacy-count', ?, ?, 'v2', 'v2 的存量用例', ?, ?, '[]', '[]', 'legacy', ?, ?)",
            (tenant, project, api["id"], '{"method": "GET", "path": "/legacy"}', stamp, stamp),
        )

    def counts(**scope: Any) -> tuple[int, int]:
        """（apis/list 的 itemCount，tests/list 展开该接口的行数）：同一读取口径下必须相等。"""
        row = store.list_apis(tenant, project, **scope)["items"][0]
        expanded = store.list_test_items(tenant, project, api_id=api["id"], **scope)
        return row["itemCount"], expanded["total"]

    assert counts(project_version_id="v1") == (1, 1)
    assert counts() == (2, 2)


def test_unified_post_ops_run_in_list_order(at: SimpleNamespace, runtime: Any, target: str) -> None:
    """统一后置操作（Apifox 形态）：断言 / 变量提取与钩子同列、按列表顺序执行。

    排在前面的提取 / 写入对后面的 variable 断言可见；停用的操作跳过不执行。
    """
    _seed_environment(runtime, target)
    api = _seed_api(runtime, "回显", "/echo")
    case = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "混合后置操作",
            "apiId": api["id"],
            "request": {
                "method": "GET",
                "path": "/echo",
                "post": [
                    {"id": "op-x", "type": "extract", "variable": "st", "source": "status", "property": ""},
                    {"id": "op-v", "type": "assert", "source": "variable", "property": "st", "operator": "eq", "value": "200"},
                    {"id": "op-s", "type": "setVar", "name": "hookVar", "value": "H"},
                    {"id": "op-a", "type": "assert", "source": "status", "operator": "eq", "value": "200"},
                    {"id": "op-off", "type": "assert", "source": "status", "operator": "eq", "value": "500", "enabled": False},
                ],
            },
        },
    )
    run_id = _item(runtime, "runs/start", {"projectVersionId": "v1", "itemIds": [case["id"]]})["id"]
    result = _wait_run(runtime, run_id)["results"][0]
    assert result["status"] == "passed", result
    # 断言行按列表顺序落（停用的那条不进结果）。
    assert [row["source"] for row in result["assertions"]] == ["variable", "status"]
    # 钩子写入的变量在提取列按既有口径掩码（setVar 的名字进 extra_sensitive）。
    assert {row["variable"]: row["value"] for row in result["extracts"]} == {"st": "200", "hookVar": at.executor.MASK}


def test_legacy_rule_arrays_merge_into_unified_post(at: SimpleNamespace, runtime: Any) -> None:
    """旧口径兼容：顶层断言 / 提取数组在写入时并入 request.post（提取 → 断言 → 钩子），
    读取时两数组是派生副本；post 已带规则项（页面新口径）时顶层数组不再重复并档；
    前置操作拒绝断言 / 提取类型（它们只属于后置）。"""
    api = _seed_api(runtime, "合并", "/echo")
    case = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "旧口径",
            "apiId": api["id"],
            "request": {"method": "GET", "path": "/echo", "post": [{"id": "hk", "type": "setVar", "name": "hookVar", "value": "H"}]},
            "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
            "extracts": [{"variable": "st", "source": "status", "property": ""}],
        },
    )
    stored = _item(runtime, "tests/get", {"id": case["id"]})
    assert [op["type"] for op in stored["request"]["post"]] == ["extract", "assert", "setVar"]
    assert stored["assertions"] == [{"id": stored["assertions"][0]["id"], "source": "status", "property": "", "operator": "eq", "value": "200"}]
    assert stored["extracts"] == [{"variable": "st", "source": "status", "property": ""}]

    # 新口径：post 自带规则项，顶层两数组不并档（派生视图以 post 为准）。
    unified = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "新口径",
            "apiId": api["id"],
            "request": {
                "method": "GET",
                "path": "/echo",
                "post": [{"id": "op-a", "type": "assert", "source": "status", "operator": "eq", "value": "200"}],
            },
            "assertions": [{"source": "status", "operator": "eq", "value": "500"}],
        },
    )
    stored2 = _item(runtime, "tests/get", {"id": unified["id"]})
    assert [op["type"] for op in stored2["request"]["post"]] == ["assert"]
    assert stored2["request"]["post"][0]["value"] == "200"
    assert stored2["assertions"][0]["value"] == "200"

    # 前置操作不支持断言 / 提取：保存即拒绝，绝不静默降级。
    bad = _invoke(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "前置带断言",
            "apiId": api["id"],
            "request": {
                "method": "GET",
                "path": "/echo",
                "pre": [{"type": "assert", "source": "status", "operator": "eq", "value": "200"}],
            },
        },
    )
    assert bad["ok"] is False and bad["code"] == "invalid_input" and "后置" in bad["message"]


def test_scenario_api_steps_and_copied_configs(at: SimpleNamespace, runtime: Any, target: str) -> None:
    """场景步骤（Apifox 语义）：可选接口或接口用例，配置为独立副本。

    - api 步骤：保存时按接口定义预填请求（执行永不悬空），名字随接口定义；
    - case 步骤带 request 副本：按副本执行，同一条用例可带不同参数出现多次；
    - 纯引用 case 步骤保持 itemIds 时代契约（去重、实时取源）；
    - 执行按副本跑（改副本不影响源用例）。
    """
    api = _item(
        runtime, "apis/create", {"projectVersionId": "v1", "name": "登录", "method": "POST", "path": "/api/login"}
    )
    source_case = _create_item(runtime, "登录成功", "/api/login", method="POST", apiId=api["id"])

    scenario = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "副本编排",
            "steps": [
                # api 步骤：副本请求改掉路径（不影响接口定义），断言随步骤自带
                {"type": "api", "apiId": api["id"], "request": {"method": "POST", "path": "/echo", "bodyType": "none"},
                 "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
                # case 步骤带副本：同一条用例第二次出现（带不同副本），不再按去重丢弃
                {"type": "case", "itemId": source_case["id"], "request": {"method": "POST", "path": "/echo", "bodyType": "none"},
                 "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
                {"type": "case", "itemId": source_case["id"], "request": {"method": "GET", "path": "/echo"},
                 "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
                # 纯引用步骤：实时取源
                {"type": "case", "itemId": source_case["id"], "enabled": False},
            ],
            "failureStrategy": "continue",
        },
    )
    assert scenario["stepCount"] == 4
    stored = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    steps = stored["steps"]
    assert steps[0]["type"] == "api" and steps[0]["name"] == "登录"
    assert steps[0]["request"]["path"] == "/echo" and steps[0]["request"]["method"] == "POST"
    assert [step["itemId"] for step in steps if step["type"] == "case"] == [source_case["id"]] * 3
    assert [step.get("name") for step in steps if step["type"] == "case"] == ["登录成功", "登录成功", None]  # 纯引用步骤不带名
    # 兼容列只收 case 步骤（重复出现也照收）
    assert stored["itemIds"] == [source_case["id"]] * 3
    # 接口定义未被步骤副本波及
    assert _item(runtime, "apis/get", {"id": api["id"]})["path"] == "/api/login"

    # 执行：api 步骤与两个副本都按各自的请求跑（/echo 按请求方法回显）
    env = _seed_environment(runtime, target)
    run_id = _item(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "scenarioIds": [scenario["id"]], "environmentId": env["id"]},
    )["id"]
    result = _wait_run(runtime, run_id)["results"][0]
    assert result["status"] == "passed", result
    step_rows = [row for row in result["steps"] if row.get("kind") == "item" and row.get("status") != "skipped"]  # 停用的引用步骤不计
    assert len(step_rows) == 3
    assert step_rows[0]["request"]["method"] == "POST" and step_rows[1]["request"]["method"] == "POST"
    assert step_rows[2]["request"]["method"] == "GET"

    # apiId 指向不存在的接口 / 缺 apiId → 拒绝
    for bad in ({"type": "api"}, {"type": "api", "apiId": "api-missing"}):
        payload = {"projectVersionId": "v1", "name": "bad", "steps": [bad]}
        assert _invoke(runtime, "scenarios/create", payload)["code"] in ("invalid_input", "not_found"), bad


def test_scenario_legacy_reference_steps_unchanged(at: SimpleNamespace, runtime: Any) -> None:
    """纯引用步骤的存量语义不变：同一用例重复出现按旧契约去重，读取不带副本字段。"""
    case_a = _create_item(runtime, "A", "/a")
    scenario = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "引用链",
            "steps": [{"type": "case", "itemId": case_a["id"]}, {"type": "case", "itemId": case_a["id"]}],
        },
    )
    assert scenario["stepCount"] == 1  # 纯引用重复按旧契约去重
    stored = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert stored["steps"][0].get("request") is None and stored["steps"][0].get("name") is None


def test_scenario_keeps_legacy_unbound_steps_savable(at: SimpleNamespace, tmp_path: Path) -> None:
    """WHTEST-1905：引用存量未绑定接口用例的步骤原样放行（页面路径）。

    补绑迁移兜不到的行仍被场景引用、照常可执行、照常可保存；树上不再展示它。
    工具保存的步骤是场景内嵌副本：按场景现有步骤 id（st-xxx）对位，不再物化 / 改绑
    接口用例行；接口用例 id 不再是步骤 id（新工具语义），未知 id 拒绝；缺 apiId 拒绝。
    """
    store = at.store.ApiTestingStore(tmp_path / "data")
    tenant, project, version = "t-1", "p-legacy-step", "v1"
    api = store.create_api(tenant, project, version, {"name": "登录", "method": "POST", "path": "/api/login"})
    bound = store.create_test_item(
        tenant, project, version,
        {"name": "登录成功", "apiId": api["id"], "request": {"method": "POST", "path": "/api/login"},
         "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
        actor="张三",
    )
    now = "2026-01-01T00:00:00Z"
    with store._session() as conn:
        conn.execute(
            "INSERT INTO test_items (id, tenant_id, project_id, project_version_id, name, api_id, "
            "request_json, assertions_json, extracts_json, created_by, created_at, updated_at) "
            "VALUES ('test-orphan', ?, ?, ?, '孤儿用例', NULL, ?, '[]', '[]', 'legacy', ?, ?)",
            (tenant, project, version, '{"method": "GET", "path": "/orphan"}', now, now),
        )

    scenario = store.create_scenario(
        tenant, project, version, {"name": "存量编排", "itemIds": [bound["id"], "test-orphan"]}
    )
    step_ids = [step["itemId"] for step in scenario["steps"]]
    assert step_ids == [bound["id"], "test-orphan"]
    step0, step1 = scenario["steps"][0]["id"], scenario["steps"][1]["id"]

    # 页面路径（scenarios/update）：引用未绑定存量行的步骤原样保留、照常可保存（1905）。
    page_saved = store.update_scenario(
        tenant, project, scenario["id"],
        {"steps": [
            {"id": step0, "type": "case", "itemId": bound["id"]},
            {"id": step1, "type": "case", "itemId": "test-orphan"},
        ]},
    )
    assert page_saved["stepCount"] == 2
    assert store.find_test_item(tenant, project, "test-orphan")["apiId"] is None

    # 工具保存：步骤 id 对位（场景现有步骤），内嵌 api 步骤替换引用步骤；接口用例行
    # 不被工具创建 / 改绑（存量行原样，孤儿行仍未绑定）。
    saved = store.save_scenario(
        tenant, project,
        scenario_id=scenario["id"],
        data={"steps": [
            {"id": step0, "name": "登录成功", "apiId": api["id"],
             "request": {"method": "POST", "path": "/api/login"},
             "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
            {"id": step1, "name": "孤儿用例", "apiId": api["id"],
             "request": {"method": "GET", "path": "/orphan"},
             "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
        ]},
        actor="张三",
    )
    assert saved["created"] is False and len(saved["steps"]) == 2
    assert saved["removedStepIds"] == []
    assert store.find_test_item(tenant, project, "test-orphan")["apiId"] is None
    assert store.find_test_item(tenant, project, bound["id"])["apiId"] == api["id"]
    assert _tests_total(store, tenant, project) == 2

    # 工具路径：接口用例 id 不再是步骤 id → 拒绝（步骤是场景内嵌的）。
    with pytest.raises(at.store.StoreError) as excinfo:
        store.save_scenario(
            tenant, project,
            scenario_id=scenario["id"],
            data={"steps": [
                {"id": bound["id"], "name": "登录成功", "apiId": api["id"],
                 "request": {"method": "POST", "path": "/api/login"},
                 "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
            ]},
            actor="张三",
        )
    assert excinfo.value.code == "invalid_step" and "新增的步骤不要带 id" in excinfo.value.message

    # 新步骤缺 apiId 仍然拒绝：不再悄悄造出新的「独立用例」。
    with pytest.raises(at.store.StoreError) as excinfo:
        store.save_scenario(
            tenant, project,
            scenario_id=scenario["id"],
            data={"steps": [
                {"name": "孤儿用例", "request": {"method": "GET", "path": "/orphan"},
                 "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
            ]},
            actor="张三",
        )
    assert excinfo.value.code == "invalid_step" and "apiId" in excinfo.value.message


def _tests_total(store, tenant_id: str, project_id: str) -> int:
    """该测试文件本地的接口用例计数（工具保存不再物化行，直接数表）。"""
    return len(store.list_test_items(tenant_id, project_id, list_all=True)["items"])


def test_explicit_rule_arrays_replace_typed_post_entries(at: SimpleNamespace, runtime: Any) -> None:
    """WHTEST-1918：本次请求显式送顶层断言 / 提取（部分更新）→ 两数组是权威值。

    post 里已带规则项（页面此前保存的统一列表）时，显式数组替换规则项、钩子保留在原位；
    只更新请求不带两数组时，post 原样保留。前端 / AI 的全量保存（post 与数组同源）不受
    替换口径影响。"""
    api = _seed_api(runtime, "回显", "/echo")
    created = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "带钩子的用例",
            "apiId": api["id"],
            "request": {
                "method": "GET",
                "path": "/echo",
                "post": [
                    {"id": "hk", "type": "setVar", "name": "hookVar", "value": "H"},
                    {"id": "op-a", "type": "assert", "source": "status", "operator": "eq", "value": "200"},
                ],
            },
            "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
        },
    )

    # AI / 部分更新：只改断言（不带 request）→ 显式替换规则项，钩子保留。
    updated = _item(
        runtime,
        "tests/update",
        {
            "id": created["id"],
            "assertions": [{"source": "status", "operator": "eq", "value": "404"}],
            "extracts": [{"variable": "sid", "source": "json", "property": "$.id"}],
        },
    )
    post = updated["request"]["post"]
    assert [op["type"] for op in post] == ["setVar", "assert", "extract"]
    assert post[0]["name"] == "hookVar"  # 钩子原位保留
    assert post[1]["value"] == "404"  # 显式断言原位替换旧断言（顺序不变，WHTEST-1944）
    assert post[2]["variable"] == "sid"  # 数组新增的提取追加到末尾
    assert updated["assertions"][0]["value"] == "404" and updated["extracts"][0]["variable"] == "sid"

    # 只更新请求（不带两数组）→ post 原样保留。
    touched = _item(runtime, "tests/update", {"id": created["id"], "request": {"method": "GET", "path": "/echo?x=1"}})
    assert [op["type"] for op in touched["request"]["post"]] == ["setVar", "assert", "extract"]
    assert touched["request"]["path"] == "/echo?x=1"

    # 部分更新带 request 但不带 post → 沿用行里已有的 post（含钩子）。
    partial = _item(runtime, "tests/update", {"id": created["id"], "request": {"method": "GET", "path": "/echo?y=2"}})
    assert [op["type"] for op in partial["request"]["post"]] == ["setVar", "assert", "extract"]
    assert partial["request"]["path"] == "/echo?y=2"


def test_unbound_items_are_auto_bound_once(at: SimpleNamespace, tmp_path: Path) -> None:
    """存量「独立用例」的一次性补绑（接口用例必须挂接口）。

    请求的 method+path 在同版本内唯一命中一个接口 → 自动绑定；命中多个（接口定义重复）
    或命不中 → 保留 NULL（不再展示，也不阻塞升级）；迁移只跑一次（marker），再次打开不再改行。
    """
    tenant, project, version = "t-1", "p-migrate", "v1"
    login_a = at.store.ApiTestingStore(tmp_path / "data").create_api(
        tenant, project, version, {"name": "登录 A", "method": "POST", "path": "/api/login"}
    )
    store = at.store.ApiTestingStore(tmp_path / "data")
    login_b = store.create_api(tenant, project, version, {"name": "登录 B", "method": "POST", "path": "/api/login"})
    health = store.create_api(tenant, project, version, {"name": "健康", "method": "GET", "path": "/health"})

    def _raw_item(name: str, method: str, path: str) -> str:
        now = "2026-01-01T00:00:00Z"
        with store._session() as conn:
            item_id = f"test-{name}"
            conn.execute(
                "INSERT INTO test_items (id, tenant_id, project_id, project_version_id, name, api_id, "
                "request_json, assertions_json, extracts_json, created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, NULL, ?, '[]', '[]', 'legacy', ?, ?)",
                (
                    item_id, tenant, project, version, name,
                    f'{{"method": "{method}", "path": "{path}"}}',
                    now, now,
                ),
            )
            return item_id

    ambiguous = _raw_item("ambig", "POST", "/api/login")  # 同版本内两个接口同 method+path：不绑
    unique = _raw_item("unique", "GET", "/health")  # 唯一命中：补绑
    _ = login_a, login_b

    # 模拟真实升级：老库的 plugin_meta 里还没有 marker——删掉首开时写下的标记再重开，
    # 迁移只对「有行、无 marker」的库生效；再开一次确认 marker 生效、不再重复跑。
    with store._session() as conn:
        conn.execute("DELETE FROM plugin_meta WHERE key = ?", (at.store._UNBOUND_BIND_MARKER,))
    reopened = at.store.ApiTestingStore(tmp_path / "data")
    assert reopened.find_test_item(tenant, project, unique)["apiId"] == health["id"]
    assert reopened.find_test_item(tenant, project, ambiguous)["apiId"] is None
    # 迁移后删除「登录 B」再打开：marker 已写，唯一命中的行也不会被二次改绑。
    reopened.delete_api(tenant, project, login_b["id"])
    again = at.store.ApiTestingStore(tmp_path / "data")
    assert again.find_test_item(tenant, project, ambiguous)["apiId"] is None
    assert again.list_test_items(tenant, project, project_version_id=version)["total"] == 2

def test_sealed_secrets_fail_closed_without_the_primitive(
    at: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No key (or no cryptography) refuses to store NEW secret values; everything else still works.

    WHTEST-827 fail-closed contract: saving a new secret value raises ``seal_unavailable`` and
    nothing falls back to plaintext; keeping stored secrets, editing non-secret fields, and
    reading sealed rows are all unaffected.
    """
    monkeypatch.delenv(_SEAL_KEY_ENV, raising=False)
    store = at.store.ApiTestingStore(tmp_path / "data")

    # Creating an environment with a new secret value is refused outright.
    with pytest.raises(at.store.StoreError) as refused:
        store.create_environment(
            "t-1",
            "p-1",
            {
                "name": "无钥",
                "baseUrl": "http://127.0.0.1:1",
                "variables": [{"key": "token", "value": "no-key-SECRET-9005", "secret": True}],
            },
        )
    assert refused.value.code == "seal_unavailable"
    assert "加密" in refused.value.message

    # Plain values and name-only edits still save without the primitive.
    created = store.create_environment(
        "t-1",
        "p-1",
        {
            "name": "无密钥环境",
            "baseUrl": "http://127.0.0.1:1",
            "variables": [{"key": "host", "value": "local"}],
        },
    )
    updated = store.update_environment("t-1", "p-1", created["id"], {"name": "改名不加密"})
    assert updated["name"] == "改名不加密"

    # A secret stored while the key existed stays readable, and keeping it needs no primitive.
    monkeypatch.setenv(_SEAL_KEY_ENV, base64.b64encode(os.urandom(32)).decode("ascii"))
    with_secret = store.create_environment(
        "t-1",
        "p-1",
        {
            "name": "有钥环境",
            "baseUrl": "http://127.0.0.1:1",
            "headers": [{"key": "X-Auth", "value": "keep-me-SECRET-9006", "secret": True}],
        },
    )
    revealed = store.get_environment("t-1", "p-1", with_secret["id"], reveal=True)
    assert revealed["headers"][0]["value"] == "keep-me-SECRET-9006"
    monkeypatch.delenv(_SEAL_KEY_ENV, raising=False)
    assert with_secret["headers"][0]["value"] == MASK  # masked view works
    # Without the primitive a sealed value reads as the opaque blob it is (never an error,
    # never a fake plaintext) — reads stay usable, execution of THAT value does not.
    gone = store.get_environment("t-1", "p-1", with_secret["id"], reveal=True)
    assert gone["headers"][0]["value"].startswith("enc:v1:")
    kept = store.update_environment(
        "t-1",
        "p-1",
        with_secret["id"],
        {"headers": [{"key": "X-Auth", "value": "", "secret": False}]},
    )
    assert kept["headers"][0] == {"key": "X-Auth", "value": MASK, "secret": True, "hasValue": True}

    # ... but typing a NEW secret value without the primitive is refused again.
    with pytest.raises(at.store.StoreError) as refused2:
        store.update_environment(
            "t-1",
            "p-1",
            with_secret["id"],
            {"headers": [{"key": "X-Auth", "value": "new-SECRET-9007", "secret": True}]},
        )
    assert refused2.value.code == "seal_unavailable"

    # Reads never fail even when the primitive is gone and sealed rows exist.
    assert store.get_environment("t-1", "p-1", with_secret["id"])["headers"][0]["value"] == MASK


def test_seal_module_rejects_malformed_keys(at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-32-byte or non-base64 injected key counts as unavailable (fail-closed on writes)."""
    for bad in ("", "   ", "not-base64!!!", base64.b64encode(b"short").decode("ascii")):
        monkeypatch.setenv(_SEAL_KEY_ENV, bad)
        with pytest.raises(at.seal.SealUnavailable):
            at.seal.seal_secret("x-SECRET-9008")
        assert at.seal.unseal_secret("enc:v1:AAAA") == "enc:v1:AAAA"  # reads stay silent
    monkeypatch.setenv(_SEAL_KEY_ENV, base64.b64encode(os.urandom(32)).decode("ascii"))
    sealed = at.seal.seal_secret("round-SECRET-9009")
    assert sealed.startswith("enc:v1:") and "round-SECRET-9009" not in sealed
    assert at.seal.unseal_secret(sealed) == "round-SECRET-9009"
    assert at.seal.unseal_secret("plain-no-prefix") == "plain-no-prefix"


def test_environments_are_project_level_with_masked_secrets(at: SimpleNamespace, runtime: Any) -> None:
    first = _item(
        runtime,
        "environments/create",
        {
            "name": "测试环境",
            "baseUrl": "http://127.0.0.1:8080/",
            "variables": [
                {"key": "token", "value": "secret-A", "secret": True},
                {"key": "host", "value": "local"},
                {"key": "", "value": "dropped"},
            ],
            "headers": [{"key": "X-Client", "value": "client-secret", "secret": True}],
            "insecureSkipVerify": True,
        },
    )
    assert first["isDefault"] is True and first["insecureSkipVerify"] is True
    assert first["variables"] == [
        {"key": "token", "value": MASK, "secret": True, "hasValue": True},
        {"key": "host", "value": "local", "secret": False},
    ]
    assert first["headers"] == [{"key": "X-Client", "value": MASK, "secret": True, "hasValue": True}]
    second = _item(runtime, "environments/create", {"name": "预发布", "baseUrl": "https://staging.example.test"})
    assert second["isDefault"] is False

    listing = _ok(runtime, "environments/list")["items"]
    assert [item["name"] for item in listing] == ["测试环境", "预发布"]  # the default one first
    assert "secret-A" not in json.dumps(listing) and "client-secret" not in json.dumps(listing)
    assert _item(runtime, "environments/get", {"id": first["id"]})["variables"][0]["value"] == MASK

    # An empty value on a secret keeps what is stored; everything not in the patch is untouched.
    updated = _item(
        runtime,
        "environments/update",
        {
            "id": first["id"],
            "name": "开发环境",
            "variables": [{"key": "token", "value": "", "secret": True}, {"key": "host", "value": "remote"}],
        },
    )
    assert updated["name"] == "开发环境" and updated["baseUrl"] == "http://127.0.0.1:8080/"
    assert updated["insecureSkipVerify"] is True and updated["isDefault"] is True
    assert updated["variables"][0] == {"key": "token", "value": MASK, "secret": True, "hasValue": True}
    assert updated["variables"][1]["value"] == "remote"
    assert updated["headers"][0]["value"] == MASK
    # The mask is never stored as a value — and un-flagging a secret without typing a new value
    # does not turn it into a plain variable either (that would hand the stored secret back).
    kept = _item(
        runtime,
        "environments/update",
        {"id": first["id"], "variables": [{"key": "token", "value": MASK, "secret": False}]},
    )
    assert kept["variables"][0] == {"key": "token", "value": MASK, "secret": True, "hasValue": True}

    assert _item(runtime, "environments/set-default", {"id": second["id"]})["isDefault"] is True
    assert _ok(runtime, "status")["defaultEnvironmentId"] == second["id"]
    assert _item(runtime, "environments/get", {"id": first["id"]})["isDefault"] is False
    _ok(runtime, "environments/delete", {"id": second["id"]})
    assert _ok(runtime, "status")["defaultEnvironmentId"] == first["id"]

    def _error(payload: dict[str, Any]) -> tuple[bool, str]:
        res = _invoke(runtime, "environments/create", payload)
        return res["ok"], res["code"]

    assert _error({"name": "x", "baseUrl": "ftp://example.test"}) == (False, "invalid_url")
    assert _error({"name": "x", "baseUrl": "http://user:pw@example.test"}) == (False, "invalid_url")
    assert _error({"name": "x", "baseUrl": "http://example.test:bad/"}) == (False, "invalid_url")
    assert _error({"name": "", "baseUrl": "http://example.test"}) == (False, "invalid_input")
    assert _error({"name": "x", "baseUrl": "http://e.test", "variables": [{"key": "t", "value": "", "secret": True}]}) == (
        False,
        "invalid_input",
    )
    assert _error({"name": "x", "baseUrl": "http://e.test", "variables": [{"key": "a", "value": "1"}, {"key": "A", "value": "2"}]}) == (
        False,
        "invalid_input",
    )
    assert _error({"name": "x", "baseUrl": "http://e.test", "variables": [{"key": "1 bad", "value": "1"}]}) == (
        False,
        "invalid_input",
    )
    assert _invoke(runtime, "environments/get", {"id": "env-missing"})["code"] == "not_found"
    assert _invoke(runtime, "environments/update", {"id": "env-missing", "name": "x"})["code"] == "not_found"
    assert _invoke(runtime, "environments/delete", {"id": "env-missing"})["code"] == "not_found"


# ======================================================================
# runtime: APIs & test items
# ======================================================================


def test_api_and_test_item_crud(at: SimpleNamespace, runtime: Any) -> None:
    api = _item(
        runtime,
        "apis/create",
        {
            "projectVersionId": "v1",
            "name": "创建订单",
            "method": "post",
            "path": "/orders",
            "module": "订单",
            "summary": "创建",
            "description": "创建订单",
            "params": [{"name": "page", "in": "query", "required": True, "example": "1"}],
            "bodyExample": '{"sku": "A-1"}',
            "contentType": "application/json",
        },
    )
    assert api["code"] == "API-0001" and api["method"] == "POST" and api["source"] == "manual"
    assert api["versionId"] == "v1" and api["createdAt"] and api["updatedAt"]
    assert api["params"] == [
        {"name": "page", "in": "query", "required": True, "example": "1", "description": "",
         "type": ""}
    ]
    assert api["bodyExample"] == '{"sku": "A-1"}'
    assert api["bodyFields"] == []

    # Imported body-field notes are stored/updated like every other API field; an update that does
    # not send them keeps the ones already on the row (the drawer does not edit them).
    body_fields = [
        {"name": "sku", "type": "string", "required": True, "description": "商品编码"},
        {"name": "qty", "type": "integer", "required": False, "description": ""},
    ]
    with_fields = _item(
        runtime,
        "apis/update",
        {"id": api["id"], "bodyFields": body_fields},
    )
    assert with_fields["bodyFields"] == body_fields
    renamed = _item(runtime, "apis/update", {"id": api["id"], "summary": "改过的摘要"})
    assert renamed["summary"] == "改过的摘要" and renamed["bodyFields"] == body_fields

    # A standalone test item bound to the API inherits whatever its own request leaves out.
    test_item = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "正向",
            "apiId": api["id"],
            "request": {"query": [{"key": "page", "value": "1"}]},
        },
    )
    assert test_item["code"] == "" and test_item["linked"] is False and test_item["testCase"] is None
    assert test_item["request"] == {
        "method": "POST",
        "path": "/orders",
        "contentType": "application/json",
        "query": [{"key": "page", "value": "1", "enabled": True}],
        "headers": [],
        "pathParams": [],
        "auth": {"type": "none"},
        "bodyType": "json",
        "body": '{"sku": "A-1"}',
        "pre": [],
        "post": [],
    }
    assert test_item["api"] == {
        "id": api["id"], "code": "API-0001", "name": "创建订单", "method": "POST", "path": "/orders",
    }
    assert test_item["createdBy"] == "Tester"
    assert test_item["assertions"] == [] and test_item["extracts"] == []

    # 接口用例必须挂接口：绑定后请求按接口定义预填——没带 request 与显式空 request 都继承
    # 接口的方法 / 路径 / 示例体（新建用例不再有「存成 {}」的形态）。
    empty = _item(runtime, "tests/create", {"projectVersionId": "v1", "name": "未配置", "apiId": api["id"]})
    blank = _item(runtime, "tests/create", {"projectVersionId": "v1", "name": "空请求", "apiId": api["id"], "request": {}})
    assert empty["request"]["method"] == "POST" and empty["request"]["path"] == "/orders"
    assert blank["request"]["method"] == "POST" and blank["request"]["path"] == "/orders"
    assert empty["code"] == "" and empty["testCase"] is None
    assert blank["code"] == "" and blank["testCase"] is None
    # Content without a path is refused loudly instead of being silently dropped on the floor.
    # 缺路径 / 缺方法的请求形状：绑定了接口后按接口定义补齐（方法 / 路径继承），不再存成残缺请求；
    # 没有接口定义可补的入口（调试台直发）仍在发送前大声拒绝。
    filled = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "缺路径",
            "apiId": api["id"],
            "request": {"method": "GET", "bodyType": "raw", "body": "x"},
        },
    )
    assert filled["request"]["path"] == "/orders" and filled["request"]["bodyType"] == "raw"
    filled2 = _item(
        runtime,
        "tests/create",
        {"projectVersionId": "v1", "name": "没方法", "apiId": api["id"], "request": {"bodyType": "raw", "body": "x"}},
    )
    assert filled2["request"]["method"] == "POST" and filled2["request"]["path"] == "/orders"
    # 这两条只为验证预填形状，删掉以免影响后面的列表计数断言。
    _ok(runtime, "tests/delete", {"id": filled["id"]})
    _ok(runtime, "tests/delete", {"id": filled2["id"]})

    listed = _ok(runtime, "apis/list", {"projectVersionId": "v1"})
    row = listed["items"][0]
    assert set(row) == {
        "id", "code", "name", "method", "path", "module", "summary", "status", "itemCount",
        "versionId", "updatedAt",
    }
    assert (row["itemCount"], row["module"], listed["modules"], listed["total"]) == (3, "订单", ["订单"], 1)
    assert (listed["page"], listed["pageSize"]) == (1, 50)
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1", "method": "get"})["total"] == 0
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1", "keyword": "订单"})["total"] == 1
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1", "keyword": "/orders"})["total"] == 1
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1", "keyword": "zzz%"})["total"] == 0
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1", "pageSize": 999})["pageSize"] == 200

    tests = _ok(runtime, "tests/list", {"projectVersionId": "v1"})
    rows = {item["name"]: item for item in tests["items"]}
    assert set(rows) == {"正向", "未配置", "空请求"}
    row = rows["正向"]
    assert set(row) == {
        "id", "code", "name", "apiId", "apiName", "apiCode", "method", "path", "module",
        "testCase", "linked", "assertionCount", "versionId", "updatedAt",
    }
    assert (row["apiName"], row["apiCode"], row["method"], row["path"], row["assertionCount"]) == (
        "创建订单", "API-0001", "POST", "/orders", 0,
    )
    assert row["module"] == "订单" and row["linked"] is False and row["testCase"] is None
    assert tests["modules"] == ["订单"] and tests["total"] == 3
    for filters, expected in (
        # 未配置 / 空请求绑定接口后按定义预填，请求路径同样带着 /orders：关键词命中 3 条
        ({"keyword": "orders"}, 3),
        ({"keyword": "正向"}, 1),
        ({"apiId": api["id"]}, 3),
        ({"apiId": "api-other"}, 0),
        ({"module": "订单"}, 3),
        ({"module": "认证"}, 0),
        ({"linked": "local"}, 3),
        ({"linked": "linked"}, 0),
    ):
        assert _ok(runtime, "tests/list", {"projectVersionId": "v1", **filters})["total"] == expected, filters

    updated_api = _item(
        runtime, "apis/update", {"projectVersionId": "v1", "id": api["id"], "path": "/v2/orders", "summary": "改"}
    )
    assert (updated_api["path"], updated_api["summary"], updated_api["name"]) == ("/v2/orders", "改", "创建订单")
    assert _item(runtime, "tests/get", {"id": test_item["id"]})["request"]["path"] == "/orders"

    edited = _item(
        runtime,
        "tests/update",
        {
            "id": test_item["id"],
            "name": "正向测试项",
            "request": {"method": "POST", "path": "/orders", "bodyType": "json", "body": "{\"sku\": \"{{sku}}\"}"},
            "assertions": [
                {"id": "a1", "source": "status", "operator": "eq", "value": "200"},
                {"source": "json", "property": "$.data.id", "operator": "exists", "value": ""},
            ],
            "extracts": [{"variable": "order_id", "source": "json", "property": "$.data.id"}],
        },
    )
    assert edited["name"] == "正向测试项" and edited["apiId"] == api["id"]
    assert edited["assertions"][0]["id"] == "a1" and len(edited["assertions"]) == 2
    # 派生行带页面行 id（WHTEST-1944 原位认领依赖 id）；id 由 post 行派生，值不固定。
    assert edited["extracts"] == [
        {"variable": "order_id", "source": "json", "property": "$.data.id", "id": edited["extracts"][0]["id"]}
    ]

    # Re-pointing an item at an API that does not exist is a business error and changes nothing
    # (the same guard create uses; the stored binding stays as it was).
    moved = _invoke(runtime, "tests/update", {"id": test_item["id"], "apiId": "api-missing"})
    assert moved["ok"] is False and moved["code"] == "not_found"
    assert moved["message"] == "关联的接口不存在。"
    assert _item(runtime, "tests/get", {"id": test_item["id"]})["apiId"] == api["id"]

    # A linked item keeps the read-only snapshot: name comes from the title, code from the snapshot.
    snapshot = {
        "id": "tc-1", "code": "TC-0042", "title": "登录成功", "module": "认证",
        "priority": "p0", "status": "approved",
    }
    linked = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "testCase": snapshot,
            "apiId": _seed_api(runtime, "登录接口", "/login", method="POST")["id"],
            "request": {},
        },
    )
    assert linked["name"] == "登录成功" and linked["code"] == "TC-0042" and linked["linked"] is True
    assert linked["testCase"] == {**snapshot, "priority": "P0"}
    # 接口用例必须挂接口：空 request 也按接口定义预填（方法 / 路径继承）。
    assert linked["request"]["method"] == "POST" and linked["request"]["path"] == "/login"
    assert linked["assertions"] == [] and linked["extracts"] == []
    # The snapshot is trusted for its shape only: unknown priority / status fall back, never raise.
    loose = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "testCase": {"id": "tc-2", "title": "宽松快照", "priority": "P9", "status": "weird"},
            "apiId": _seed_api(runtime, "宽松接口", "/loose")["id"],
            "request": {},
        },
    )
    assert loose["testCase"]["priority"] == "P1" and loose["testCase"]["status"] == "draft"
    assert loose["testCase"]["code"] == "" and loose["testCase"]["module"] == ""
    assert loose["name"] == "宽松快照"

    # Filters see the snapshot: its code in the keyword, its module in the module filter.
    assert _ok(runtime, "tests/list", {"projectVersionId": "v1", "keyword": "TC-0042"})["total"] == 1
    assert _ok(runtime, "tests/list", {"projectVersionId": "v1", "module": "认证"})["total"] == 1
    assert _ok(runtime, "tests/list", {"projectVersionId": "v1", "linked": "linked"})["total"] == 2
    assert _ok(runtime, "tests/list", {"projectVersionId": "v1", "linked": "local"})["total"] == 3
    assert set(_ok(runtime, "tests/linked-case-ids")["ids"]) == {"tc-1", "tc-2"}
    assert _ok(runtime, "tests/linked-case-ids", project="p-2")["ids"] == []

    # The same test case links to at most one test item per project.
    duplicate = _invoke(
        runtime,
        "tests/create",
        {"projectVersionId": "v1", "testCase": snapshot, "apiId": _seed_api(runtime, "重复接口", "/dup")["id"], "request": {}},
    )
    assert duplicate["code"] == "test_case_already_linked"

    # The name mirrors the snapshot title; only unlinking frees it. The rest stays editable.
    rename = _invoke(runtime, "tests/update", {"id": linked["id"], "name": "改名"})
    assert rename["code"] == "invalid_input" and "不能单独修改" in rename["message"]
    edited_linked = _item(
        runtime,
        "tests/update",
        {
            "id": linked["id"],
            "request": {"method": "GET", "path": "/orders"},
            "assertions": [{"id": "a1", "source": "status", "operator": "eq", "value": "200"}],
            "extracts": [{"variable": "order_id", "source": "json", "property": "$.data.id"}],
        },
    )
    assert edited_linked["testCase"] == linked["testCase"] and edited_linked["code"] == "TC-0042"
    assert edited_linked["request"]["path"] == "/orders" and len(edited_linked["assertions"]) == 1

    # Unlinking keeps the snapshot title as the standalone name; a second unlink is refused.
    unlinked = _item(runtime, "tests/unlink", {"id": linked["id"]})
    assert unlinked["testCase"] is None and unlinked["linked"] is False and unlinked["code"] == ""
    assert unlinked["name"] == "登录成功"
    assert _invoke(runtime, "tests/unlink", {"id": linked["id"]})["code"] == "invalid_input"
    renamed = _item(runtime, "tests/update", {"id": linked["id"], "name": "独立项"})
    assert renamed["name"] == "独立项"

    for bad_payload, code in (
        ({"projectVersionId": "v1", "name": "c", "request": {"path": "/x"}, "apiId": "api-missing"}, "not_found"),
        (
            {"projectVersionId": "v1", "name": "c", "request": {"path": "/x"}, "assertions": [{"source": "x", "operator": "eq", "value": "1"}]},
            "invalid_input",
        ),
        ({"projectVersionId": "v1", "name": "", "request": {}}, "invalid_input"),
        ({"projectVersionId": "v1", "name": "c", "testCase": "not-an-object"}, "invalid_input"),
        ({"projectVersionId": "v1", "testCase": {"title": "缺 ID"}}, "invalid_input"),
        ({"projectVersionId": "v1", "testCase": {"id": "tc-x"}}, "invalid_input"),
        ({"projectVersionId": "v1", "testCase": {"id": "bad\u0001id", "title": "控制字符"}}, "invalid_input"),
        ({"projectVersionId": "v1", "testCase": {"id": "t" * 129, "title": "超长 ID"}}, "invalid_input"),
        ({"projectVersionId": "v1", "name": "c", "request": "not-an-object"}, "invalid_input"),
    ):
        assert _invoke(runtime, "tests/create", bad_payload)["code"] == code, bad_payload
    assert _invoke(runtime, "tests/get", {})["code"] == "invalid_input"
    assert _invoke(runtime, "tests/get", {"id": "test-missing"})["code"] == "not_found"
    assert _invoke(runtime, "tests/update", {"id": "test-missing", "name": "x"})["code"] == "not_found"
    assert _invoke(runtime, "tests/unlink", {"id": "test-missing"})["code"] == "not_found"

    # 删除接口连带删除它名下的接口用例：用例是针对接口的，接口没了用例没有意义；
    # 场景步骤里的引用一并摘除，并在响应里点名被动的场景。
    scenario = _item(
        runtime,
        "scenarios/create",
        {"projectVersionId": "v1", "name": "引用测试项", "itemIds": [test_item["id"], empty["id"]]},
    )
    removed_api = _ok(runtime, "apis/delete", {"projectVersionId": "v1", "id": api["id"]})
    # 正向 / 未配置 / 空请求都挂在这个接口下：级联一并删除，场景的两步都被摘除。
    assert removed_api["removedCases"] == 3
    assert removed_api["removedFromScenarios"] == [
        {"id": scenario["id"], "code": "SC-0001", "name": "引用测试项"}
    ]
    # 目标接口已删净；剩下的 3 个接口是后面关联夹具自带的（登录接口 / 宽松接口 / 重复接口）。
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1"})["total"] == 3
    assert _invoke(runtime, "tests/get", {"id": test_item["id"]})["code"] == "not_found"
    assert _invoke(runtime, "tests/get", {"id": empty["id"]})["code"] == "not_found"
    assert _invoke(runtime, "apis/get", {"id": api["id"]})["code"] == "not_found"
    assert _item(runtime, "scenarios/get", {"id": scenario["id"]})["itemIds"] == []

    # 直接删除接口用例的路径不受影响：不在任何场景里的独立项删除后点名列表为空。
    untouched = _ok(runtime, "tests/delete", {"projectVersionId": "v1", "id": loose["id"]})
    assert untouched["removedFromScenarios"] == []
    assert _ok(runtime, "tests/list", {"projectVersionId": "v1"})["total"] == 1  # 独立项（原关联，绑着自己的登录接口）


# ======================================================================
# runtime: scenarios & clone
# ======================================================================


def test_api_module_groups_create_rename_move_and_delete(at: SimpleNamespace, runtime: Any) -> None:
    api_a = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "下单", "method": "POST", "path": "/orders", "module": "订单"},
    )
    api_b = _item(
        runtime, "apis/create", {"projectVersionId": "v1", "name": "查用户", "method": "GET", "path": "/me"}
    )
    # 空分组：没有接口时也出现在 modules 里
    created_group = _item(runtime, "modules/create", {"projectVersionId": "v1", "name": "支付"})
    assert created_group["name"] == "支付"
    assert sorted(_ok(runtime, "apis/list", {"projectVersionId": "v1"})["modules"]) == ["支付", "订单"]
    for name in ("订单", "支付"):
        dup = _invoke(runtime, "modules/create", {"projectVersionId": "v1", "name": name})
        assert dup["ok"] is False and dup["code"] == "duplicate_name"
    assert _invoke(runtime, "modules/create", {"name": "缺版本"})["code"] == "version_required"
    assert (
        _invoke(runtime, "modules/create", {"projectVersionId": "v1", "name": "  "})["code"]
        == "invalid_input"
    )

    # 重命名分组：组内接口跟着改模块名
    renamed_group = _ok(runtime, "modules/rename", {"from": "订单", "to": "交易"})
    assert (renamed_group["name"], renamed_group["renamed"]) == ("交易", 1)
    assert _item(runtime, "apis/get", {"id": api_a["id"]})["module"] == "交易"
    renamed_empty = _ok(runtime, "modules/rename", {"from": "支付", "to": "结算"})
    assert (renamed_empty["name"], renamed_empty["renamed"]) == ("结算", 0)
    assert sorted(_ok(runtime, "apis/list", {"projectVersionId": "v1"})["modules"]) == ["交易", "结算"]
    assert _invoke(runtime, "modules/rename", {"from": "交易", "to": "结算"})["code"] == "duplicate_name"
    assert _invoke(runtime, "modules/rename", {"from": "没有", "to": "x"})["code"] == "not_found"
    assert _invoke(runtime, "modules/rename", {"from": "没有", "to": "没有"})["code"] == "not_found"
    assert _invoke(runtime, "modules/rename", {"from": "", "to": "x"})["code"] == "invalid_input"
    # 接口快捷重命名与移动到分组都走 apis/update（只传要改的字段）
    renamed_api = _item(runtime, "apis/update", {"id": api_b["id"], "name": "当前用户"})
    assert renamed_api["name"] == "当前用户" and renamed_api["module"] == ""
    moved_api = _item(runtime, "apis/update", {"id": api_b["id"], "module": "交易"})
    assert moved_api["module"] == "交易" and moved_api["name"] == "当前用户"

    # 删除分组：组内接口与其接口用例一并删除（与单个删接口同一级联语义）
    assert _ok(runtime, "modules/delete", {"name": "交易", "allVersions": "true"})["removedApis"] == 2
    assert _invoke(runtime, "apis/get", {"id": api_a["id"]})["code"] == "not_found"
    assert _invoke(runtime, "apis/get", {"id": api_b["id"]})["code"] == "not_found"
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1"})["modules"] == ["结算"]
    assert _invoke(runtime, "modules/delete", {"name": "交易", "allVersions": "true"})["code"] == "not_found"
    assert _invoke(runtime, "modules/delete", {"name": ""})["code"] == "invalid_input"

    # 全部版本视图里合并各版本的分组；克隆版本连空分组一起复制
    _ok(runtime, "modules/create", {"projectVersionId": "v2", "name": "v2 独有"})
    assert sorted(_ok(runtime, "apis/list", {"allVersions": "true"})["modules"]) == [
        "v2 独有",
        "结算",
    ]
    cloned = _ok(runtime, "library/clone-from-version", {"projectVersionId": "v2", "fromVersionId": "v1"})
    assert cloned["apis"] == 0
    assert sorted(_ok(runtime, "apis/list", {"projectVersionId": "v2"})["modules"]) == [
        "v2 独有",
        "结算",
    ]


def test_api_directories_support_nested_paths(at: SimpleNamespace, runtime: Any) -> None:
    """目录路径按 / 分层：创建保留子路径，重命名连子目录一起改，删除整棵子树连接口一起删。"""
    created = _item(runtime, "modules/create", {"projectVersionId": "v1", "name": " 用户中心 / 登录 "})
    assert created["name"] == "用户中心/登录"
    # 已有子目录时再建父目录：父目录已隐含存在
    assert _invoke(runtime, "modules/create", {"projectVersionId": "v1", "name": "用户中心"})["code"] == "duplicate_name"
    assert _invoke(runtime, "modules/create", {"projectVersionId": "v1", "name": "用户中心/登录"})["code"] == "duplicate_name"

    api_a = _item(
        runtime,
        "apis/create",
        {
            "projectVersionId": "v1",
            "name": "登录",
            "method": "POST",
            "path": "/login",
            "module": "用户中心/登录",
        },
    )
    api_b = _item(
        runtime,
        "apis/create",
        {
            "projectVersionId": "v1",
            "name": "刷新令牌",
            "method": "POST",
            "path": "/refresh",
            "module": "用户中心 / 登录 / 令牌 ",
        },
    )
    api_c = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "健康检查", "method": "GET", "path": "/health"},
    )
    assert api_b["module"] == "用户中心/登录/令牌"
    listed = _ok(runtime, "apis/list", {"projectVersionId": "v1"})
    assert listed["modules"] == ["用户中心/登录", "用户中心/登录/令牌"]
    # 关键词仍按路径 / 名称查；模块筛选按完整路径精确匹配
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1", "keyword": "/refresh"})["total"] == 1
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1", "module": "用户中心/登录"})["total"] == 1

    # 重命名父目录：整棵子树前缀跟着换
    renamed = _ok(runtime, "modules/rename", {"from": "用户中心", "to": "账户中心"})
    assert (renamed["name"], renamed["renamed"]) == ("账户中心", 2)
    assert _item(runtime, "apis/get", {"id": api_a["id"]})["module"] == "账户中心/登录"
    assert _item(runtime, "apis/get", {"id": api_b["id"]})["module"] == "账户中心/登录/令牌"
    assert _item(runtime, "apis/get", {"id": api_c["id"]})["module"] == ""
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1"})["modules"] == [
        "账户中心/登录",
        "账户中心/登录/令牌",
    ]
    assert _invoke(runtime, "modules/rename", {"from": "账户中心", "to": "账户中心/子目录"})["code"] == "invalid_input"
    assert _invoke(runtime, "modules/rename", {"from": "账户中心/登录", "to": "账户中心/登录/更内层"})["code"] == "invalid_input"

    # 重命名子目录只动自己这一层
    child = _ok(runtime, "modules/rename", {"from": "账户中心/登录", "to": "账户中心/认证"})
    assert child["renamed"] == 2
    assert _item(runtime, "apis/get", {"id": api_a["id"]})["module"] == "账户中心/认证"
    assert _item(runtime, "apis/get", {"id": api_b["id"]})["module"] == "账户中心/认证/令牌"
    assert _invoke(runtime, "modules/rename", {"from": "账户中心/认证", "to": "账户中心/认证"})["ok"] is True

    # 删除父目录：子树里的接口一并删除，目录行清掉（用例级联在专项测试里钉）
    deleted = _ok(runtime, "modules/delete", {"name": "账户中心", "allVersions": "true"})
    assert deleted["removedApis"] == 2
    assert _invoke(runtime, "apis/get", {"id": api_a["id"]})["code"] == "not_found"
    assert _invoke(runtime, "apis/get", {"id": api_b["id"]})["code"] == "not_found"
    assert _item(runtime, "apis/get", {"id": api_c["id"]})["module"] == ""
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1"})["modules"] == []
    assert _invoke(runtime, "modules/delete", {"name": "账户中心", "allVersions": "true"})["code"] == "not_found"


def test_module_delete_cascades_apis_cases_and_scenarios(at: SimpleNamespace, runtime: Any) -> None:
    """删目录级联：子树接口与其名下用例一并删除、场景步骤摘除并点名；其它目录与无目录的接口 / 用例不受影响。"""
    api_in = _item(
        runtime,
        "apis/create",
        {
            "projectVersionId": "v1",
            "name": "登录",
            "method": "POST",
            "path": "/login",
            "module": "用户中心/登录",
        },
    )
    api_out = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "健康检查", "method": "GET", "path": "/health", "module": "监控"},
    )
    case_in = _create_item(runtime, "登录成功", "/login", apiId=api_in["id"])
    case_out = _create_item(runtime, "健康", "/health", apiId=api_out["id"])
    standalone = _create_item(runtime, "独立项", "/ping")
    scenario = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "引用级联",
            "itemIds": [case_in["id"], standalone["id"], case_out["id"]],
        },
    )
    removed = _ok(runtime, "modules/delete", {"name": "用户中心", "allVersions": "true"})
    assert removed["removedApis"] == 1
    assert removed["removedCases"] == 1
    assert removed["removedFromScenarios"] == [
        {"id": scenario["id"], "code": "SC-0001", "name": "引用级联"}
    ]
    assert _invoke(runtime, "apis/get", {"id": api_in["id"]})["code"] == "not_found"
    assert _invoke(runtime, "tests/get", {"id": case_in["id"]})["code"] == "not_found"
    # 场景只摘掉被删的那一步，其余步骤保持原顺序
    assert _item(runtime, "scenarios/get", {"id": scenario["id"]})["itemIds"] == [standalone["id"], case_out["id"]]
    # 其它目录的接口 / 用例与无目录（「独立项」）的接口 / 用例都不受波及
    assert _item(runtime, "apis/get", {"id": api_out["id"]})["module"] == "监控"
    assert _ok(runtime, "tests/list", {"projectVersionId": "v1"})["total"] == 2
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1"})["modules"] == ["监控"]


def test_api_export_openapi_and_round_trip(at: SimpleNamespace, runtime: Any) -> None:
    """导出接口走 exports/run 的 kind=apis：产出可再导入的 OpenAPI JSON（含目录 / 参数 / 请求体示例）。"""
    api = _item(
        runtime,
        "apis/create",
        {
            "projectVersionId": "v1",
            "name": "创建订单",
            "method": "POST",
            "path": "/orders",
            "module": "交易/订单",
            "summary": "创建",
            "description": "创建一笔订单",
            "params": [
                {"name": "page", "in": "query", "required": True, "example": "1", "type": "integer", "description": "页码"},
                {"name": "orderId", "in": "path", "required": True, "example": "42", "type": "string"},
                {"name": "X-Trace", "in": "header", "required": False, "example": "abc", "type": "string"},
            ],
            "bodyExample": '{"sku": "A-1", "qty": 2}',
            "contentType": "application/json",
        },
    )
    _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "查询订单", "method": "GET", "path": "/orders", "module": "交易/订单"},
    )
    # 清单里没有新动作：导出接口复用 exports/run（读动作 + kind=apis）
    res = _ok(runtime, "exports/run", {"kind": "apis", "projectVersionId": "v1"})
    assert res["filename"] == "api-definitions.json" and res["mimeType"] == "application/json"
    assert res["count"] == 2
    doc = json.loads(base64.b64decode(res["contentBase64"]).decode("utf-8"))
    assert doc["openapi"].startswith("3.") and set(doc["paths"]) == {"/orders"}
    post = doc["paths"]["/orders"]["post"]
    assert post["operationId"] == api["code"] and post["tags"] == ["交易/订单"]
    assert post["summary"] == "创建" and post["description"] == "创建一笔订单"
    assert {p["name"] for p in post["parameters"]} == {"page", "orderId", "X-Trace"}
    assert post["requestBody"]["content"]["application/json"]["example"] == {"sku": "A-1", "qty": 2}
    assert doc["paths"]["/orders"]["get"]["operationId"].startswith("API-")

    # 导出的文档能直接被本插件的导入解析回同样的定义
    preview = _ok(
        runtime,
        "apis/import-preview",
        {"name": "export.json", "contentBase64": res["contentBase64"], "projectVersionId": "v2"},
    )
    items = {item["method"] + " " + item["path"]: item for item in preview["items"]}
    assert set(items) == {"POST /orders", "GET /orders"}
    imported = items["POST /orders"]
    assert imported["module"] == "交易/订单" and imported["summary"] == "创建"
    assert imported["contentType"] == "application/json"
    assert json.loads(imported["bodyExample"]) == {"sku": "A-1", "qty": 2}
    assert {(p["name"], p["in"], p["required"]) for p in imported["params"]} == {
        ("page", "query", True),
        ("orderId", "path", True),
        ("X-Trace", "header", False),
    }
    applied = _ok(
        runtime,
        "apis/apply-import",
        {"projectVersionId": "v2", "sourceName": "export.json", "items": preview["items"]},
    )
    assert applied["created"] == 2
    listed = _ok(runtime, "apis/list", {"projectVersionId": "v2"})
    assert listed["total"] == 2 and listed["modules"] == ["交易/订单"]
    # 空项目导出的仍是合法 OpenAPI 文档；不存在的 kind 仍按原来的缺 runId 报错
    empty = _ok(runtime, "exports/run", {"kind": "apis", "projectVersionId": "v-empty"})
    assert empty["count"] == 0 and json.loads(base64.b64decode(empty["contentBase64"]))["paths"] == {}
    assert _invoke(runtime, "exports/run", {"runId": "run-missing"})["code"] == "not_found"


def test_batch_delete_apis_and_test_items(at: SimpleNamespace, runtime: Any) -> None:
    """批量删除复用 apis/delete 与 tests/delete 的 ids 形态：接口用例解除绑定、场景步骤一起清理。"""
    a1 = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "登录", "method": "POST", "path": "/login"},
    )
    a2 = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "登出", "method": "POST", "path": "/logout"},
    )
    keep = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "健康检查", "method": "GET", "path": "/health"},
    )
    t1 = _item(
        runtime,
        "tests/create",
        {"projectVersionId": "v1", "name": "正常登录", "apiId": a1["id"], "request": {"path": "/login"}},
    )
    t2 = _item(
        runtime,
        "tests/create",
        {"projectVersionId": "v1", "name": "正常登出", "apiId": a2["id"], "request": {"path": "/logout"}},
    )
    t3 = _item(
        runtime,
        "tests/create",
        {"projectVersionId": "v1", "name": "健康检查用例", "apiId": keep["id"], "request": {"path": "/health"}},
    )
    scenario = _item(
        runtime,
        "scenarios/create",
        {"projectVersionId": "v1", "name": "登录后登出", "itemIds": [t1["id"], t2["id"], t3["id"]]},
    )
    _ok(runtime, "debug/save-draft", {"apiId": a1["id"], "request": {"method": "POST", "path": "/login"}})

    assert _invoke(runtime, "apis/delete", {"ids": []})["code"] == "invalid_input"
    deleted_apis = _ok(runtime, "apis/delete", {"ids": [a1["id"], a2["id"], "missing"]})
    assert deleted_apis["deleted"] == 2
    # 接口删掉后名下接口用例一并删除；调试草稿一并清掉；场景步骤摘除并点名。
    assert deleted_apis["removedCases"] == 2
    assert [row["id"] for row in deleted_apis["removedFromScenarios"]] == [scenario["id"]]
    assert _invoke(runtime, "tests/get", {"id": t1["id"]})["code"] == "not_found"
    assert _invoke(runtime, "tests/get", {"id": t2["id"]})["code"] == "not_found"
    assert _item(runtime, "tests/get", {"id": t3["id"]})["apiId"] == keep["id"]
    assert _item(runtime, "scenarios/get", {"id": scenario["id"]})["itemIds"] == [t3["id"]]
    assert _invoke(runtime, "debug/draft", {"apiId": a1["id"]})["code"] == "not_found"
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1"})["total"] == 1

    assert _invoke(runtime, "tests/delete", {"ids": []})["code"] == "invalid_input"
    deleted_items = _ok(runtime, "tests/delete", {"ids": [t1["id"], t3["id"], "missing"]})
    assert deleted_items["deleted"] == 1  # t1 已随接口删除，只剩 t3
    assert [row["id"] for row in deleted_items["removedFromScenarios"]] == [scenario["id"]]
    after = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert after["itemIds"] == []
    assert _invoke(runtime, "tests/get", {"id": t1["id"]})["code"] == "not_found"
    assert _invoke(runtime, "tests/get", {"id": t3["id"]})["code"] == "not_found"
    # ids 形态优先于单个 id：混用两个键时按 ids 删除生效
    fresh = _create_item(runtime, "混用形态", "/fresh")
    assert _invoke(runtime, "tests/delete", {"id": "never-mind", "ids": [fresh["id"]]})["ok"] is True
    assert _invoke(runtime, "tests/get", {"id": fresh["id"]})["code"] == "not_found"


def test_batch_delete_scenarios(at: SimpleNamespace, runtime: Any) -> None:
    """场景用例批量删除复用 scenarios/delete 的 ids 形态：语义与单条删除一致——
    场景行删掉，步骤引用的接口用例保留（页面删除不连带清理步骤项）。"""
    api = _item(
        runtime, "apis/create", {"projectVersionId": "v1", "name": "登录", "method": "POST", "path": "/login"}
    )
    item = _item(
        runtime,
        "tests/create",
        {"projectVersionId": "v1", "name": "正常登录", "apiId": api["id"], "request": {"path": "/login"}},
    )
    s1 = _item(
        runtime,
        "scenarios/create",
        {"projectVersionId": "v1", "name": "场景一", "itemIds": [item["id"]]},
    )
    s2 = _item(runtime, "scenarios/create", {"projectVersionId": "v1", "name": "场景二"})
    keep = _item(runtime, "scenarios/create", {"projectVersionId": "v1", "name": "保留场景"})

    assert _invoke(runtime, "scenarios/delete", {"ids": []})["code"] == "invalid_input"
    assert _invoke(runtime, "scenarios/delete", {"ids": [f"s{i}" for i in range(501)]})["code"] == "invalid_input"
    deleted = _ok(runtime, "scenarios/delete", {"ids": [s1["id"], s2["id"], "missing"]})
    assert deleted["deleted"] == 2 and sorted(deleted["ids"]) == sorted([s1["id"], s2["id"]])
    # 步骤引用的接口用例不随场景删除（单条删除同一口径）。
    assert _item(runtime, "tests/get", {"id": item["id"]})["name"] == "正常登录"
    assert _item(runtime, "apis/get", {"id": api["id"]})["name"] == "登录"
    assert _invoke(runtime, "scenarios/get", {"id": s1["id"]})["code"] == "not_found"
    assert _invoke(runtime, "scenarios/get", {"id": s2["id"]})["code"] == "not_found"
    assert _item(runtime, "scenarios/get", {"id": keep["id"]})["name"] == "保留场景"
    assert _ok(runtime, "scenarios/list", {"projectVersionId": "v1"})["total"] == 1
    # ids 形态优先于单个 id：混用两个键时按 ids 删除生效。
    assert _invoke(runtime, "scenarios/delete", {"id": "never-mind", "ids": [keep["id"]]})["ok"] is True
    assert _invoke(runtime, "scenarios/get", {"id": keep["id"]})["code"] == "not_found"


def test_deleting_api_deletes_linked_test_items_too(at: SimpleNamespace, runtime: Any) -> None:
    """级联删除不豁免关联测试用例的执行单元：refuse_linked 只封 AI 生成工具的删除路径（WHTEST-1787），
    页面删除（含删接口的级联）可以删关联项，确认框向用户披露；测试用例本身留在测试用例插件里。"""
    api = _item(
        runtime, "apis/create", {"projectVersionId": "v1", "name": "登录", "method": "POST", "path": "/login"}
    )
    snapshot = {
        "id": "tc-9", "code": "TC-0009", "title": "登录成功", "module": "认证",
        "priority": "p1", "status": "approved",
    }
    linked = _item(
        runtime,
        "tests/create",
        {"projectVersionId": "v1", "testCase": snapshot, "request": {}, "apiId": api["id"]},
    )
    assert linked["linked"] is True and linked["apiId"] == api["id"] and linked["code"] == "TC-0009"
    assert _ok(runtime, "tests/linked-case-ids")["ids"] == ["tc-9"]

    removed = _ok(runtime, "apis/delete", {"projectVersionId": "v1", "id": api["id"]})
    assert removed["removedCases"] == 1
    assert _invoke(runtime, "tests/get", {"id": linked["id"]})["code"] == "not_found"
    # 执行单元没了，用例的关联登记随之消失：这条测试用例可以重新关联别的可执行单元。
    assert _ok(runtime, "tests/linked-case-ids")["ids"] == []


def test_test_item_api_binding_is_version_locked(at: SimpleNamespace, runtime: Any) -> None:
    """用例的生命周期跟随接口（版本隔离）：tests/create 与 tests/update 都只能绑定同一版本的
    接口——写入侧禁掉跨版本绑定后，删接口的级联才自然只删本版本用例（存量跨版本行另测）。"""
    api_v1 = _item(
        runtime, "apis/create", {"projectVersionId": "v1", "name": "登录", "method": "POST", "path": "/login"}
    )
    api_v2 = _item(
        runtime, "apis/create", {"projectVersionId": "v2", "name": "v2登录", "method": "POST", "path": "/v2/login"}
    )

    rejected_create = _invoke(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v2",
            "name": "v2 的用例",
            "request": {"method": "GET", "path": "/x"},
            "apiId": api_v1["id"],
        },
    )
    assert rejected_create["ok"] is False and rejected_create["code"] == "invalid_input"
    # 提示带接口名、不回显内部 id（WHTEST-2359 同口径）。
    assert rejected_create["message"] == (
        f"接口「{api_v1['name']}」不属于目标项目版本，接口用例只能绑定同一版本的接口。"
    )
    assert _ok(runtime, "tests/list", {"projectVersionId": "v2"})["total"] == 0

    v2_item = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v2",
            "name": "v2 的用例",
            "request": {"method": "GET", "path": "/x"},
            "apiId": api_v2["id"],
        },
    )
    moved = _invoke(runtime, "tests/update", {"id": v2_item["id"], "apiId": api_v1["id"]})
    assert moved["ok"] is False and moved["code"] == "invalid_input"
    assert moved["message"] == (
        f"接口「{api_v1['name']}」不属于该用例所在的项目版本，接口用例只能绑定同一版本的接口。"
    )
    assert _item(runtime, "tests/get", {"id": v2_item["id"]})["apiId"] == api_v2["id"]
    # 同版本的换绑照常工作
    api_v2b = _item(
        runtime, "apis/create", {"projectVersionId": "v2", "name": "v2登出", "method": "POST", "path": "/v2/logout"}
    )
    rebound = _item(runtime, "tests/update", {"id": v2_item["id"], "apiId": api_v2b["id"]})
    assert rebound["apiId"] == api_v2b["id"] and rebound["versionId"] == "v2"


def test_api_delete_cascades_legacy_cross_version_bindings(at: SimpleNamespace, runtime: Any) -> None:
    """级联仍按绑定走、不按用例行自己的版本（WHTEST-1788）：写入侧已禁跨版本绑定，这里直插一行
    存量数据（v2 的用例绑着 v1 的接口），删接口时它随接口删除——按版本收窄会留下悬挂 api_id。"""
    api = _item(
        runtime, "apis/create", {"projectVersionId": "v1", "name": "登录", "method": "POST", "path": "/login"}
    )
    with runtime.store._session() as conn:
        conn.execute(
            """
            INSERT INTO test_items (id, tenant_id, project_id, project_version_id, name, api_id,
                request_json, assertions_json, extracts_json, test_case_id, test_case_json,
                created_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "test-legacy-x", "t-1", "p-1", "v2", "v2 的存量用例", api["id"],
                '{"method": "GET", "path": "/x"}', "[]", "[]", None, None, "tester",
                "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z",
            ),
        )
    removed = _ok(runtime, "apis/delete", {"projectVersionId": "v1", "id": api["id"]})
    assert removed["removedCases"] == 1
    assert _invoke(runtime, "tests/get", {"id": "test-legacy-x"})["code"] == "not_found"


def test_scenario_tool_steps_embed_and_bind_free_of_versions(at: SimpleNamespace, runtime: Any) -> None:
    """工具保存的步骤是场景内嵌副本（WHTEST-1788/1876 的行级绑定随之退场）：
    接口按项目内存在性校验，跨版本接口可进编排；接口用例行不被工具创建或改绑，
    save_test_item 的同版本硬约束（WHTEST-1788）不变。"""
    api_v1a = _item(
        runtime, "apis/create", {"projectVersionId": "v1", "name": "登录", "method": "POST", "path": "/login"}
    )
    api_v1b = _item(
        runtime, "apis/create", {"projectVersionId": "v1", "name": "登出", "method": "POST", "path": "/logout"}
    )
    api_v2 = _item(
        runtime, "apis/create", {"projectVersionId": "v2", "name": "v2登录", "method": "POST", "path": "/v2/login"}
    )
    v2_item = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v2",
            "name": "v2 的步骤",
            "request": {"method": "GET", "path": "/x"},
            "apiId": api_v2["id"],
        },
    )
    scenario = _item(runtime, "scenarios/create", {"projectVersionId": "v1", "name": "编排", "itemIds": [v2_item["id"]]})
    step_id = _item(runtime, "scenarios/get", {"id": scenario["id"]})["steps"][0]["id"]

    # 工具保存以步骤 id 对位：带场景现有步骤的 id 原地改为内嵌 api 步骤；跨版本接口照进。
    saved = runtime.store.save_scenario(
        "t-1",
        "p-1",
        scenario_id=scenario["id"],
        data={"steps": [
            {"id": step_id, "type": "api", "name": "跨版本调用", "apiId": api_v2["id"],
             "request": {"method": "GET", "path": "/v2/login"},
             "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
        ]},
        actor="tester",
    )
    assert saved["created"] is False and saved["scenario"]["stepCount"] == 1
    stored = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert stored["steps"][0]["type"] == "api" and stored["steps"][0]["apiId"] == api_v2["id"]
    assert stored["steps"][0]["name"] == "跨版本调用"
    # 接口用例行未被工具碰过：绑定 / 内容原样。
    assert _item(runtime, "tests/get", {"id": v2_item["id"]})["apiId"] == api_v2["id"]
    assert _tests_total(runtime.store, "t-1", "p-1") == 1

    # save_test_item 的同版本硬约束不变（WHTEST-1788）：v1 场景版本里建 v2 接口的用例仍拒。
    with pytest.raises(at.store.StoreError) as excinfo:
        runtime.store.save_test_item(
            "t-1",
            "p-1",
            version_id="v1",
            data={"name": "跨版本用例", "apiId": api_v2["id"],
                  "request": {"method": "GET", "path": "/v2/login"},
                  "assertions": [{"source": "status", "operator": "eq", "value": "200"}]},
            actor="tester",
        )
    assert "不属于目标项目版本" in excinfo.value.message
    _ = api_v1a, api_v1b



def test_api_doc_edits_keep_identity_fields(at: SimpleNamespace, runtime: Any) -> None:
    """调试台「文档」页签的回存只带文档字段：接口的身份信息（名称 / 方法 / 路径 / 模块）不受影响。"""
    api = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "创建订单", "method": "post", "path": "/orders", "module": "订单"},
    )
    params = [{"name": "page", "in": "query", "type": "integer", "required": True, "example": "1", "description": "页码"}]
    fields = [{"name": "sku", "type": "string", "required": True, "description": "商品编码"}]
    saved = _item(
        runtime,
        "apis/update",
        {
            "id": api["id"],
            "params": params,
            "bodyFields": fields,
            "bodyExample": '{"sku": "A-1"}',
            "contentType": "application/json",
            "summary": "下单",
            "description": "创建一笔订单",
        },
    )
    assert (saved["name"], saved["method"], saved["path"], saved["module"]) == ("创建订单", "POST", "/orders", "订单")
    assert saved["params"] == params and saved["bodyFields"] == fields
    assert saved["bodyExample"] == '{"sku": "A-1"}' and saved["contentType"] == "application/json"
    assert saved["summary"] == "下单" and saved["description"] == "创建一笔订单"
    # 文档页签把 Content-Type 清空（发空串）后库里也要清掉，不能留下旧值（WHTEST-1504）。
    cleared = _item(runtime, "apis/update", {"id": api["id"], "contentType": "", "bodyExample": None})
    assert cleared["contentType"] == "" and cleared["bodyExample"] is None


def test_hooks_make_items_distinct_for_dedup(at: SimpleNamespace, runtime: Any) -> None:
    """去重签名带上钩子（ai/save-test-item 的保存路径）：只差钩子的两条接口用例都能保存（不是同一条测试）。"""
    base_request = {"method": "GET", "path": "/echo", "query": [], "headers": [], "bodyType": "none", "body": ""}
    assertions = [{"source": "status", "operator": "eq", "value": "200"}]
    echo_api = _seed_api(runtime, "回显", "/echo")
    first = _ok(
        runtime,
        "ai/save-test-item",
        {
            "projectVersionId": "v1",
            "name": "无钩子",
            "apiId": echo_api["id"],
            "request": base_request,
            "assertions": assertions,
        },
    )
    with_hook = _ok(
        runtime,
        "ai/save-test-item",
        {
            "projectVersionId": "v1",
            "name": "带等待钩子",
            "apiId": echo_api["id"],
            "request": {**base_request, "pre": [{"type": "wait", "ms": 5}]},
            "assertions": assertions,
        },
    )
    # 只差一条禁用的等待钩子也不算同一条：保存各自成立（上面两次 create 都没被拒）。
    assert with_hook["created"] is True and first["created"] is True
    full = _item(runtime, "tests/get", {"id": with_hook["item"]["id"]})
    assert full["request"]["pre"][0]["ms"] == 5
    # 完全相同的请求 + 钩子再次保存：签名命中，回 duplicate_item 与已存在条目。
    dup = _invoke(
        runtime,
        "ai/save-test-item",
        {
            "projectVersionId": "v1",
            "name": "带等待钩子 ",
            "apiId": echo_api["id"],
            "request": {**base_request, "pre": [{"type": "wait", "ms": 5}]},
            "assertions": assertions,
        },
    )
    assert dup["ok"] is False and dup["code"] == "duplicate_item"
    assert str(dup.get("existing", {}).get("id") or "") == with_hook["item"]["id"]


def test_scenarios_and_clone_from_version(at: SimpleNamespace, runtime: Any) -> None:
    # 接口用例必须挂接口：A / B / C 都挂到这个接口上（编号与克隆计数才和页面口径一致）。
    api = _item(runtime, "apis/create", {"projectVersionId": "v1", "name": "d", "method": "POST", "path": "/d"})
    first = _create_item(runtime, "A", "/a", apiId=api["id"])
    second = _create_item(runtime, "B", "/b", apiId=api["id"])
    third = _create_item(runtime, "C", "/c", apiId=api["id"])
    bad = _invoke(runtime, "scenarios/create", {"projectVersionId": "v1", "name": "s", "itemIds": ["test-missing"]})
    assert bad["code"] == "not_found"
    # The step cap is checked before the existence probe: 501 fake ids are refused for their
    # count (not looked up one by one), while exactly 500 pass the cap and fail as missing.
    too_many = _invoke(
        runtime,
        "scenarios/create",
        {"projectVersionId": "v1", "name": "s", "itemIds": [f"fake-{index}" for index in range(501)]},
    )
    assert too_many["code"] == "invalid_input" and too_many["message"] == "场景用例最多 500 个步骤。"
    at_cap = _invoke(
        runtime,
        "scenarios/create",
        {"projectVersionId": "v1", "name": "s", "itemIds": [f"fake-{index}" for index in range(500)]},
    )
    assert at_cap["code"] == "not_found" and at_cap["message"] == "场景用例里包含不存在的接口用例。"
    scenario = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "下单链路",
            "description": "登录后下单",
            "itemIds": [first["id"], second["id"], second["id"]],
        },
    )
    assert scenario["code"] == "SC-0001" and scenario["stepCount"] == 2
    assert scenario["itemIds"] == [first["id"], second["id"]]  # de-duplicated, order kept
    assert _item(runtime, "scenarios/get", {"id": scenario["id"]})["items"] == [
        {"id": first["id"], "code": "", "name": "A", "method": "GET", "path": "/a"},
        {"id": second["id"], "code": "", "name": "B", "method": "GET", "path": "/b"},
    ]
    row = _ok(runtime, "scenarios/list", {"projectVersionId": "v1"})["items"][0]
    assert set(row) == {
        "id", "code", "name", "description", "stepCount", "testCase", "linked",
        "datasetName", "datasetRowCount", "versionId", "createdAt", "updatedAt",
    }
    assert (row["name"], row["description"], row["stepCount"]) == ("下单链路", "登录后下单", 2)
    assert _ok(runtime, "scenarios/list", {"projectVersionId": "v1", "keyword": "链路"})["total"] == 1
    assert _ok(runtime, "scenarios/list", {"projectVersionId": "v2"})["total"] == 0

    reordered = _item(
        runtime,
        "scenarios/update",
        {"projectVersionId": "v1", "id": scenario["id"], "name": "链路", "itemIds": [third["id"], first["id"], second["id"]]},
    )
    assert reordered["stepCount"] == 3
    assert [step["name"] for step in _item(runtime, "scenarios/get", {"id": scenario["id"]})["items"]] == ["C", "A", "B"]
    # The deleted test item is dropped from the scenarios that used it (their order is kept), and
    # the reply names those scenarios so the page can tell the user.
    removed = _ok(runtime, "tests/delete", {"projectVersionId": "v1", "id": first["id"]})
    assert removed["removedFromScenarios"] == [{"id": scenario["id"], "code": "SC-0001", "name": "链路"}]
    assert [step["id"] for step in _item(runtime, "scenarios/get", {"id": scenario["id"]})["items"]] == [
        third["id"], second["id"],
    ]

    # D is linked to a test case: the clone must copy it as a standalone item (the case lives in
    # its own plugin and version, and two items of one project may not link the same case).
    linked = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "testCase": {
                "id": "tc-clone", "code": "TC-0001", "title": "D", "module": "链路",
                "priority": "P1", "status": "pending",
            },
            "apiId": api["id"],
            "request": {"body": "{}"},
        },
    )
    assert linked["code"] == "TC-0001" and linked["linked"] is True
    assert _invoke(runtime, "library/clone-from-version", {"fromVersionId": "v0"})["code"] == "version_required"
    assert _invoke(runtime, "library/clone-from-version", {"projectVersionId": "v2"})["code"] == "invalid_input"
    assert _invoke(
        runtime, "library/clone-from-version", {"projectVersionId": "v1", "fromVersionId": "v1"}
    )["code"] == "invalid_input"

    cloned = _ok(
        runtime,
        "library/clone-from-version",
        {"projectVersionId": "v2", "fromVersionId": "v1", "fromVersionName": "v1.0.0"},
    )
    assert cloned == {"ok": True, "apis": 1, "tests": 3, "scenarios": 1, "models": 0}
    v2_tests = {item["name"]: item for item in _ok(runtime, "tests/list", {"projectVersionId": "v2"})["items"]}
    assert set(v2_tests) == {"B", "C", "D"}
    assert [v2_tests[name]["code"] for name in ("B", "C", "D")] == ["", "", ""]
    assert all(v2_tests[name]["linked"] is False and v2_tests[name]["testCase"] is None for name in v2_tests)
    assert v2_tests["D"]["apiId"] != api["id"]
    v2_detail = _item(runtime, "tests/get", {"id": v2_tests["D"]["id"]})
    assert v2_detail["api"]["code"] == "API-0002"
    assert v2_detail["testCase"] is None and v2_detail["linked"] is False
    assert v2_detail["request"]["body"] == "{}"
    v2_scenario = _item(runtime, "scenarios/get", {"id": _ok(runtime, "scenarios/list", {"projectVersionId": "v2"})["items"][0]["id"]})
    assert [step["id"] for step in v2_scenario["items"]] == [v2_tests["C"]["id"], v2_tests["B"]["id"]]
    assert _invoke(
        runtime, "library/clone-from-version", {"projectVersionId": "v2", "fromVersionId": "v1"}
    )["code"] == "version_not_empty"
    assert _ok(runtime, "library/clone-from-version", {"projectVersionId": "v3", "fromVersionId": "v0"}) == {
        "ok": True, "apis": 0, "tests": 0, "scenarios": 0, "models": 0,
    }
    # v1 itself is untouched
    assert _ok(runtime, "tests/list", {"projectVersionId": "v1"})["total"] == 3

    _ok(runtime, "scenarios/delete", {"projectVersionId": "v1", "id": scenario["id"]})
    assert _invoke(runtime, "scenarios/get", {"id": scenario["id"]})["code"] == "not_found"


# ======================================================================
# storage: legacy database migration (old case design -> test items)
# ======================================================================


def _create_legacy_database(path: Path) -> None:
    """Write the pre-refactor schema: a ``cases`` table and scenarios keyed by case ids."""
    import sqlite3

    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE cases (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                project_version_id TEXT NOT NULL DEFAULT '',
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                api_id TEXT,
                category TEXT,
                priority TEXT NOT NULL DEFAULT 'P1',
                status TEXT NOT NULL DEFAULT 'draft',
                origin TEXT NOT NULL DEFAULT 'manual',
                module TEXT NOT NULL DEFAULT '',
                requirement_code TEXT NOT NULL DEFAULT '',
                request_json TEXT NOT NULL DEFAULT '{}',
                assertions_json TEXT NOT NULL DEFAULT '[]',
                extracts_json TEXT NOT NULL DEFAULT '[]',
                history_json TEXT NOT NULL DEFAULT '[]',
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE scenarios (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                project_version_id TEXT NOT NULL DEFAULT '',
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                case_ids_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        requests = [
            (
                "case-legacy-1",
                "ATC-0001",
                "旧用例 1",
                json.dumps(
                    {"method": "GET", "path": "/legacy/1", "contentType": None, "query": [],
                     "headers": [], "bodyType": "none", "body": ""}
                ),
            ),
            (
                "case-legacy-2",
                "ATC-0002",
                "旧用例 2",
                json.dumps(
                    {"method": "POST", "path": "/legacy/2", "contentType": "application/json",
                     "query": [], "headers": [], "bodyType": "json", "body": "{}"}
                ),
            ),
        ]
        conn.executemany(
            """
            INSERT INTO cases (id, tenant_id, project_id, project_version_id, code, name, api_id,
                category, priority, status, origin, module, requirement_code, request_json,
                assertions_json, extracts_json, history_json, created_by, created_at, updated_at)
            VALUES (?, 't-1', 'p-legacy', 'v-old', ?, ?, NULL, NULL, 'P1', 'approved', 'manual', 'mb',
                'REQ-1', ?, '[]', '[]', '[]', '旧人', '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z')
            """,
            [(case_id, code, name, request) for case_id, code, name, request in requests],
        )
        conn.execute(
            """
            INSERT INTO scenarios (id, tenant_id, project_id, project_version_id, code, name,
                description, case_ids_json, created_at, updated_at)
            VALUES ('scn-legacy', 't-1', 'p-legacy', 'v-old', 'SC-0001', '旧场景', '',
                ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """,
            (json.dumps(["case-legacy-1", "case-legacy-2"]),),
        )
        conn.commit()
    finally:
        conn.close()


def test_legacy_cases_migrate_to_test_items(at: SimpleNamespace, tmp_path: Path) -> None:
    """The old case design's data survives the refactor without a manual migration step.

    ``cases`` rows become standalone test items (ids kept so old scenario steps keep pointing at
    something), ``scenarios.case_ids_json`` becomes ``item_ids_json``, and the old table is left
    untouched for a later build to read.
    """
    data = tmp_path / "data"
    data.mkdir()
    _create_legacy_database(data / "api_testing.sqlite3")

    store = at.store.ApiTestingStore(data)

    page = store.list_test_items("t-1", "p-legacy")
    assert page["total"] == 2
    by_id = {item["id"]: item for item in page["items"]}
    assert set(by_id) == {"case-legacy-1", "case-legacy-2"}
    migrated = by_id["case-legacy-1"]
    assert migrated["name"] == "旧用例 1"
    assert migrated["testCase"] is None and migrated["linked"] is False and migrated["code"] == ""
    assert migrated["versionId"] == "v-old" and migrated["method"] == "GET" and migrated["path"] == "/legacy/1"
    detail = store.get_test_item("t-1", "p-legacy", "case-legacy-1")
    assert detail["createdBy"] == "旧人"
    assert detail["request"]["path"] == "/legacy/1"
    assert detail["assertions"] == [] and detail["extracts"] == []
    assert store.get_test_item("t-1", "p-legacy", "case-legacy-2")["request"]["bodyType"] == "json"

    scenario = store.get_scenario("t-1", "p-legacy", "scn-legacy")
    assert scenario["itemIds"] == ["case-legacy-1", "case-legacy-2"]
    assert [step["id"] for step in scenario["items"]] == ["case-legacy-1", "case-legacy-2"]

    with store._session() as conn:
        tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"cases", "test_items", "scenarios"} <= tables
        # The migration is a copy, not a move: the old table keeps its rows.
        assert int(conn.execute("SELECT COUNT(*) AS cnt FROM cases").fetchone()["cnt"]) == 2
        assert int(conn.execute("SELECT COUNT(*) AS cnt FROM test_items").fetchone()["cnt"]) == 2
        # The legacy scenario column stays as it was; the new one carries the copy.
        scenario_columns = {row["name"] for row in conn.execute("PRAGMA table_info(scenarios)")}
        assert {"case_ids_json", "item_ids_json"} <= scenario_columns

    # Opening the same database again is a no-op (the one-time marker is in plugin_meta and the
    # column already exists), so nothing is copied twice.
    again = at.store.ApiTestingStore(data)
    assert again.list_test_items("t-1", "p-legacy")["total"] == 2
    assert again.get_scenario("t-1", "p-legacy", "scn-legacy")["stepCount"] == 2
    assert again.update_test_item("t-1", "p-legacy", "case-legacy-2", {"name": "改名"})["name"] == "改名"


def test_legacy_cases_are_not_reimported_after_every_test_item_is_deleted(
    at: SimpleNamespace, tmp_path: Path
) -> None:
    """The one-time copy is guarded by a marker, not by "test_items is empty".

    Without the ``legacy_cases_migrated`` marker, deleting every test item and restarting the
    worker would re-import the whole legacy ``cases`` table — deleted test items coming back.
    """
    data = tmp_path / "data"
    data.mkdir()
    _create_legacy_database(data / "api_testing.sqlite3")

    store = at.store.ApiTestingStore(data)
    assert store.list_test_items("t-1", "p-legacy")["total"] == 2
    with store._session() as conn:
        marker = conn.execute(
            "SELECT value FROM plugin_meta WHERE key = 'legacy_cases_migrated'"
        ).fetchone()
    assert marker is not None and marker["value"]

    for item_id in ("case-legacy-1", "case-legacy-2"):
        store.delete_test_item("t-1", "p-legacy", item_id)
    assert store.list_test_items("t-1", "p-legacy")["total"] == 0

    # Reopening the same directory must not copy the legacy rows again, even though test_items
    # is now empty (the pre-marker guard was exactly "copy while test_items is empty").
    again = at.store.ApiTestingStore(data)
    assert again.list_test_items("t-1", "p-legacy")["total"] == 0
    with again._session() as conn:
        assert int(conn.execute("SELECT COUNT(*) AS cnt FROM test_items").fetchone()["cnt"]) == 0
        # The old table itself is untouched, so only the marker stands between it and a re-import.
        assert int(conn.execute("SELECT COUNT(*) AS cnt FROM cases").fetchone()["cnt"]) == 2
        assert (
            conn.execute(
                "SELECT 1 FROM plugin_meta WHERE key = 'legacy_cases_migrated'"
            ).fetchone()
            is not None
        )


def test_fresh_database_has_no_legacy_tables(at: SimpleNamespace, tmp_path: Path) -> None:
    store = at.store.ApiTestingStore(tmp_path / "data")
    with store._session() as conn:
        tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "cases" not in tables
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(scenarios)")}
        assert "item_ids_json" in columns and "case_ids_json" not in columns
        # A database that never had legacy data still records that the one-time copy is done,
        # so a ``cases`` table appearing later (e.g. a downgrade) cannot be imported either.
        assert (
            conn.execute(
                "SELECT 1 FROM plugin_meta WHERE key = 'legacy_cases_migrated'"
            ).fetchone()
            is not None
        )


def test_old_api_table_gains_body_fields_column(at: SimpleNamespace, tmp_path: Path) -> None:
    """A database created before request-body field notes existed gains the column on open."""
    import sqlite3

    data = tmp_path / "data"
    data.mkdir()
    conn = sqlite3.connect(str(data / at.store.DB_FILENAME))
    try:
        conn.executescript(
            """
            CREATE TABLE apis (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                project_version_id TEXT NOT NULL DEFAULT '',
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                module TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                params_json TEXT NOT NULL DEFAULT '[]',
                body_example TEXT,
                content_type TEXT,
                source TEXT NOT NULL DEFAULT 'manual',
                requirement_code TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (tenant_id, project_id, code)
            );
            INSERT INTO apis (id, tenant_id, project_id, project_version_id, code, name, method,
                path, params_json, created_at, updated_at)
            VALUES ('api-old', 't-1', 'p-1', 'v1', 'API-0001', '旧接口', 'GET', '/old',
                '[{"name": "page", "in": "query", "required": true, "example": "1"}]',
                '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
            """
        )
        conn.commit()
    finally:
        conn.close()
    store = at.store.ApiTestingStore(data)
    row = store.get_api("t-1", "p-1", "api-old")
    assert row["bodyFields"] == [] and row["versionId"] == "v1"
    # Historic parameter rows have no type yet; the page treats a missing type as empty.
    assert row["params"] == [{"name": "page", "in": "query", "required": True, "example": "1"}]
    # And the migrated row updates/saves normally (a write goes through the new column).
    updated = store.update_api(
        "t-1", "p-1", "api-old",
        {"bodyFields": [{"name": "id", "type": "integer", "required": True, "description": "编号"}]},
    )
    assert updated["bodyFields"][0]["name"] == "id"


# ======================================================================
# runtime: debug console
# ======================================================================


def test_debug_draft_persists_per_api(at: SimpleNamespace, runtime: Any) -> None:
    api = _item(
        runtime, "apis/create", {"projectVersionId": "v1", "name": "查询", "method": "GET", "path": "/items"}
    )
    other = _item(
        runtime, "apis/create", {"projectVersionId": "v1", "name": "其它", "method": "POST", "path": "/other"}
    )

    # Never saved yet: an explicit null, not an empty draft.
    assert _ok(runtime, "debug/draft", {"apiId": api["id"]})["item"] is None
    assert _invoke(runtime, "debug/draft", {"apiId": "api-missing"})["code"] == "not_found"

    request = {
        "method": "post",
        "path": "/items?x=1",
        "contentType": "application/json",
        "query": [{"key": " page ", "value": " 2 ", "enabled": True}, {"key": "", "value": "dropped"}],
        "headers": [{"key": "X-Trace", "value": "abc", "enabled": False}],
        "bodyType": "json",
        "body": '{"name": "n"}',
    }
    saved = _ok(runtime, "debug/save-draft", {"apiId": api["id"], "request": request})
    assert saved["apiId"] == api["id"] and saved["updatedAt"]

    draft = _ok(runtime, "debug/draft", {"apiId": api["id"]})["item"]
    assert draft == {
        "method": "POST",
        "path": "/items?x=1",
        "contentType": "application/json",
        "query": [{"key": "page", "value": " 2 ", "enabled": True}],
        "headers": [{"key": "X-Trace", "value": "abc", "enabled": False}],
        "pathParams": [],
        "auth": {"type": "none"},
        "bodyType": "json",
        "body": '{"name": "n"}',
        "pre": [],
        "post": [],
    }
    # Drafts are per API: the second API still has none.
    assert _ok(runtime, "debug/draft", {"apiId": other["id"]})["item"] is None

    # Saving again replaces the draft; an unfinished draft may still have no path.
    _ok(
        runtime,
        "debug/save-draft",
        {"apiId": other["id"], "request": {"method": "PUT", "path": "", "query": [{"key": "a", "value": "1"}]}},
    )
    empty_path = _ok(runtime, "debug/draft", {"apiId": other["id"]})["item"]
    assert empty_path["method"] == "PUT" and empty_path["path"] == ""
    assert empty_path["query"] == [{"key": "a", "value": "1", "enabled": True}]

    # 路径与发送同口径截到 4096：草稿里不能显示得比实际发出去的更长。
    _ok(
        runtime,
        "debug/save-draft",
        {"apiId": other["id"], "request": {"method": "GET", "path": "/" + "a" * 5000}},
    )
    assert len(_ok(runtime, "debug/draft", {"apiId": other["id"]})["item"]["path"]) == 4096

    # Client scope applies: the same API id is not addressable from another project or tenant.
    assert _invoke(runtime, "debug/draft", {"apiId": api["id"]}, project="p-2")["code"] == "not_found"
    assert (
        _invoke(
            runtime,
            "debug/save-draft",
            {"apiId": api["id"], "request": {"method": "GET", "path": "/x"}},
            project="p-2",
        )["code"]
        == "not_found"
    )
    assert _invoke(runtime, "debug/draft", {"apiId": api["id"]}, tenant="t-2")["code"] == "not_found"

    # The payload is validated and bounded (the draft is replayed into an editor, not sent as-is).
    assert (
        _invoke(runtime, "debug/save-draft", {"apiId": api["id"], "request": "x"})["code"]
        == "invalid_input"
    )
    assert (
        _invoke(
            runtime,
            "debug/save-draft",
            {"apiId": api["id"], "request": {"method": "GET", "path": "/x", "headers": 123}},
        )["code"]
        == "invalid_input"
    )
    too_big = _invoke(
        runtime,
        "debug/save-draft",
        {
            "apiId": api["id"],
            "request": {"method": "POST", "path": "/x", "bodyType": "raw", "body": "z" * (257 * 1024)},
        },
    )
    assert too_big["code"] == "invalid_input" and "上限" in too_big["message"]

    # Deleting the API drops its draft with it.
    _ok(runtime, "apis/delete", {"id": api["id"]})
    assert _invoke(runtime, "debug/draft", {"apiId": api["id"]})["code"] == "not_found"
    with at.store.ApiTestingStore(runtime.store.data_dir)._session() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM api_debug_drafts WHERE api_id = ?", (api["id"],)
            ).fetchone()["cnt"]
            == 0
        )


def test_request_path_params_and_auth_are_rendered(at: SimpleNamespace) -> None:
    executor = at.executor
    env = {
        "baseUrl": "https://api.test",
        "variables": [{"key": "tok", "value": "secret-token"}],
        "headers": [],
    }
    variables = executor.environment_variables(env)
    request = executor.normalize_request(
        {
            "method": "POST",
            "path": "/users/{user}/items/{missing}",
            "pathParams": [
                {"key": "user", "value": "a b/c"},
                {"key": "missing", "value": ""},
            ],
            "auth": {"type": "bearer", "token": "{{tok}}"},
        }
    )
    assert request["pathParams"][0] == {"key": "user", "value": "a b/c", "enabled": True}
    assert request["auth"] == {"type": "bearer", "token": "{{tok}}"}
    rendered = executor.build_request(request, env, variables)
    assert rendered.url == "https://api.test/users/a%20b%2Fc/items/%7Bmissing%7D"
    assert dict(rendered.headers)["Authorization"] == "Bearer secret-token"
    preview = executor.preview_request(rendered, executor.request_secrets(env, rendered.headers))
    assert preview["headers"]["Authorization"] == MASK
    assert "secret-token" not in json.dumps(preview)

    basic = executor.build_request(
        executor.normalize_request(
            {"method": "GET", "path": "/b", "auth": {"type": "basic", "username": "u", "password": "p:w"}}
        ),
        {"baseUrl": "https://api.test"},
        {},
    )
    encoded = base64.b64encode(b"u:p:w").decode("ascii")
    assert dict(basic.headers)["Authorization"] == f"Basic {encoded}"

    key_header = executor.build_request(
        executor.normalize_request({"method": "GET", "path": "/k", "auth": {"type": "apikey", "value": "kv"}}),
        {"baseUrl": "https://api.test"},
        {},
    )
    assert dict(key_header.headers)["X-API-Key"] == "kv"
    key_query = executor.build_request(
        executor.normalize_request(
            {
                "method": "GET",
                "path": "/k?x=1",
                "query": [{"key": "a", "value": "b"}],
                "auth": {"type": "apikey", "key": "api_key", "value": "kv 2", "in": "query"},
            }
        ),
        {"baseUrl": "https://api.test"},
        {},
    )
    assert key_query.url == "https://api.test/k?x=1&a=b&api_key=kv+2"

    # Auth overrides a same-name header instead of sending both.
    override = executor.build_request(
        executor.normalize_request(
            {
                "method": "GET",
                "path": "/o",
                "headers": [{"key": "authorization", "value": "old"}],
                "auth": {"type": "bearer", "token": "new"},
            }
        ),
        {"baseUrl": "https://api.test"},
        {},
    )
    auth_headers = [value for name, value in override.headers if name.lower() == "authorization"]
    assert auth_headers == ["Bearer new"]

    none = executor.build_request(
        executor.normalize_request({"method": "GET", "path": "/n"}), {"baseUrl": "https://api.test"}, {}
    )
    assert "Authorization" not in dict(none.headers)
    with pytest.raises(executor.InvalidInput):
        executor.normalize_request({"method": "GET", "path": "/n", "auth": {"type": "weird"}})


def test_debug_preview_renders_request_without_sending(
    at: SimpleNamespace, runtime: Any, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_environment(
        runtime,
        target,
        variables=[{"key": "token", "value": "preview-secret-value", "secret": True}],
        headers=[{"key": "X-Env", "value": "env-v"}],
    )

    def no_send(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("debug/preview must not send a request")

    monkeypatch.setattr(runtime, "_sender", no_send)
    res = _ok(
        runtime,
        "debug/preview",
        {
            "request": {
                "method": "GET",
                "path": "/users/{userId}?fixed=1",
                "query": [{"key": "q", "value": "{{token}}"}],
                "headers": [{"key": "X-Req", "value": "r"}],
                "pathParams": [{"key": "userId", "value": "a b/c"}],
                "auth": {"type": "bearer", "token": "{{token}}"},
            }
        },
    )
    assert res["hasScripts"] is False
    preview = res["request"]
    assert preview["method"] == "GET"
    assert preview["url"].startswith(f"{target}/users/a%20b%2Fc?fixed=1&q=")
    assert MASK in preview["url"]
    assert preview["headers"]["Authorization"] == MASK
    assert preview["headers"]["X-Env"] == "env-v"
    assert preview["headers"]["X-Req"] == "r"
    assert "preview-secret-value" not in json.dumps(res)

    # setVar pre-hooks apply; scripts are only flagged, never executed by the preview.
    hooked = _ok(
        runtime,
        "debug/preview",
        {
            "noEnvironment": True,
            "request": {
                "method": "GET",
                "path": "https://example.test/{{who}}",
                "pre": [
                    {"type": "setVar", "name": "who", "value": "world"},
                    {"type": "script", "code": "throw new Error('preview must not run scripts')"},
                ],
            },
        },
    )
    assert hooked["request"]["url"] == "https://example.test/world"
    assert hooked["hasScripts"] is True
    assert (
        _invoke(
            runtime,
            "debug/preview",
            {"noEnvironment": True, "request": {"method": "GET", "path": "/relative"}},
        )["code"]
        == "invalid_url"
    )


def test_debug_send_evaluates_assertions_and_extracts(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    _seed_environment(runtime, target)
    res = _ok(
        runtime,
        "debug/send",
        {
            "request": {"method": "GET", "path": "/echo"},
            "assertions": [
                {"source": "status", "operator": "eq", "value": "200"},
                {"source": "json", "property": "$.method", "operator": "eq", "value": "GET"},
                {"source": "json", "property": "$.code", "operator": "eq", "value": "9"},
                {"source": "header", "property": "X-Request-Id", "operator": "eq", "value": "req-42"},
            ],
            "extracts": [
                {"variable": "token", "source": "json", "property": "$.token"},
                {"variable": "nested", "source": "json", "property": "$.nested.a.b"},
            ],
        },
    )
    rows = res["assertions"]
    assert [row["success"] for row in rows] == [True, True, False, True]
    assert rows[2]["actual"] == 0 and rows[2]["expected"] == "9"
    assert {row["variable"]: row["value"] for row in res["extracts"]} == {
        "token": MASK,
        "nested": "deep",
    }

    # Post-hook variables join the extracted rows (list order decides same-name writes).
    hooked = _ok(
        runtime,
        "debug/send",
        {
            "request": {
                "method": "GET",
                "path": "/echo",
                "post": [{"type": "setVar", "name": "after", "value": "ok"}],
            },
            "extracts": [{"variable": "nested", "source": "json", "property": "$.nested.a.b"}],
        },
    )
    assert {row["variable"]: row["value"] for row in hooked["extracts"]} == {
        "after": MASK,
        "nested": "deep",
    }

    # 只送统一 post（不带顶层数组）：post 里提取项的敏感名同样按名掩码（WHTEST-1947）。
    post_only = _ok(
        runtime,
        "debug/send",
        {
            "request": {
                "method": "GET",
                "path": "/echo",
                "post": [{"id": "op-t", "type": "extract", "variable": "token", "source": "json", "property": "$.token"}],
            },
        },
    )
    assert {row["variable"]: row["value"] for row in post_only["extracts"]} == {"token": MASK}

    # Invalid assertion rules fail before anything goes out.
    bad = _invoke(
        runtime,
        "debug/send",
        {
            "request": {"method": "GET", "path": "/echo"},
            "assertions": [{"source": "header", "operator": "eq", "value": "x"}],
        },
    )
    assert bad["ok"] is False and bad["code"] == "invalid_input"

    # A failed exchange still reports every assertion as not executed.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    failed = _ok(
        runtime,
        "debug/send",
        {
            "request": {"method": "GET", "path": f"http://127.0.0.1:{closed_port}/x"},
            "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
        },
    )
    assert failed["assertions"][0]["success"] is False
    assert failed["assertions"][0]["error"] == "请求未成功，断言未执行"


def test_debug_draft_persists_assertions_and_extracts(at: SimpleNamespace, runtime: Any) -> None:
    api = _item(
        runtime, "apis/create", {"projectVersionId": "v1", "name": "查询", "method": "GET", "path": "/items/{id}"}
    )
    request = {
        "method": "GET",
        "path": "/items/{id}",
        "pathParams": [{"key": "id", "value": "7"}],
        "auth": {"type": "bearer", "token": "t"},
    }
    assertions = [
        {"id": "a1", "source": "status", "property": "", "operator": "eq", "value": "200"},
        {"id": "a2", "source": "header", "property": "", "operator": "exists", "value": ""},
    ]
    extracts = [{"variable": "", "source": "json", "property": ""}]
    _ok(
        runtime,
        "debug/save-draft",
        {"apiId": api["id"], "request": request, "assertions": assertions, "extracts": extracts},
    )
    state = _ok(runtime, "debug/draft", {"apiId": api["id"]})
    assert state["item"]["pathParams"] == [{"key": "id", "value": "7", "enabled": True}]
    assert state["item"]["auth"] == {"type": "bearer", "token": "t"}
    assert state["assertions"] == assertions
    assert state["extracts"] == extracts
    assert (
        _invoke(
            runtime,
            "debug/save-draft",
            {"apiId": api["id"], "request": request, "assertions": "x"},
        )["code"]
        == "invalid_input"
    )


def test_debug_draft_migration_adds_rule_columns(at: SimpleNamespace, tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    store = at.store.ApiTestingStore(data)
    api = store.create_api("t-1", "p-1", "v1", {"name": "查询", "method": "GET", "path": "/items"})
    conn = sqlite3.connect(data / "api_testing.sqlite3")
    try:
        conn.execute("ALTER TABLE api_debug_drafts DROP COLUMN assertions_json")
        conn.execute("ALTER TABLE api_debug_drafts DROP COLUMN extracts_json")
        conn.commit()
    finally:
        conn.close()
    reopened = at.store.ApiTestingStore(data)
    reopened.save_api_debug_draft(
        "t-1",
        "p-1",
        api["id"],
        at.executor.normalize_request({"method": "GET", "path": "/items"}),
        assertions=[{"id": "a1", "source": "status", "property": "", "operator": "eq", "value": "200"}],
        extracts=[{"variable": "x", "source": "json", "property": "$.x"}],
    )
    state = reopened.get_api_debug_draft_state("t-1", "p-1", api["id"])
    assert state["assertions"][0]["id"] == "a1"
    assert state["extracts"][0]["variable"] == "x"


def test_auth_and_path_params_are_part_of_item_dedupe(at: SimpleNamespace, runtime: Any) -> None:
    pets_api = _seed_api(runtime, "宠物详情", "/pets/{id}", method="GET")
    base = {
        "method": "GET",
        "path": "/pets/{id}",
        "pathParams": [{"key": "id", "value": "1"}],
    }
    assertions = [{"source": "status", "operator": "eq", "value": "200"}]
    first = _ok(
        runtime,
        "ai/save-test-item",
        {
            "projectVersionId": "v1",
            "name": "一",
            "apiId": pets_api["id"],
            "request": {**base, "auth": {"type": "bearer", "token": "a"}},
            "assertions": assertions,
        },
    )
    assert first["created"] is True
    # A different auth token is a different test; so is a different path parameter value.
    second = _ok(
        runtime,
        "ai/save-test-item",
        {
            "projectVersionId": "v1",
            "name": "二",
            "apiId": pets_api["id"],
            "request": {**base, "auth": {"type": "bearer", "token": "b"}},
            "assertions": assertions,
        },
    )
    assert second["created"] is True and second["item"]["id"] != first["item"]["id"]
    third = _ok(
        runtime,
        "ai/save-test-item",
        {
            "projectVersionId": "v1",
            "name": "三",
            "apiId": pets_api["id"],
            "request": {
                "method": "GET",
                "path": "/pets/{id}",
                "pathParams": [{"key": "id", "value": "2"}],
                "auth": {"type": "bearer", "token": "a"},
            },
            "assertions": assertions,
        },
    )
    assert third["created"] is True and third["item"]["id"] != first["item"]["id"]
    dup = _invoke(
        runtime,
        "ai/save-test-item",
        {
            "projectVersionId": "v1",
            "name": "重复",
            "apiId": pets_api["id"],
            "request": {**base, "auth": {"type": "bearer", "token": "a"}},
            "assertions": assertions,
        },
    )
    assert dup["ok"] is False and dup["code"] == "duplicate_item"
    assert str(dup.get("existing", {}).get("id") or "") == first["item"]["id"]


def test_api_status_lifecycle(at: SimpleNamespace, runtime: Any, target: str) -> None:
    """接口状态（待测试 / 已测试）：默认待测试；调试拿到 HTTP 响应自动转已测试（连接失败、
    不带 apiId 的发送都不算）；手动标记走 apis/set-status，改状态不动 updated_at（树不跳位）。"""
    api = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "登录", "method": "POST", "path": "/login"},
    )
    assert api["status"] == "pending"
    listed = _ok(runtime, "apis/list", {"projectVersionId": "v1"})["items"][0]
    assert listed["status"] == "pending"

    # 手动标记：双向 + 非法值 + 不存在的接口
    assert _ok(runtime, "apis/set-status", {"id": api["id"], "status": "tested"})["item"]["status"] == "tested"
    assert _ok(runtime, "apis/set-status", {"id": api["id"], "status": "pending"})["item"]["status"] == "pending"
    assert _invoke(runtime, "apis/set-status", {"id": api["id"], "status": "published"})["code"] == "invalid_input"
    assert _invoke(runtime, "apis/set-status", {"id": "api-missing", "status": "tested"})["code"] == "not_found"

    # 改状态只写状态列：updated_at 不动，按 updated_at 排序的树不会因标记跳位
    updated_at = _ok(runtime, "apis/get", {"id": api["id"]})["item"]["updatedAt"]
    _ok(runtime, "apis/set-status", {"id": api["id"], "status": "tested"})
    assert _ok(runtime, "apis/get", {"id": api["id"]})["item"]["updatedAt"] == updated_at

    # 调试拿到 HTTP 响应：自动已测试；不带 apiId 的发送不碰状态
    _seed_environment(runtime, target)
    res = _ok(runtime, "debug/send", {"apiId": api["id"], "request": {"method": "POST", "path": "/echo"}})
    assert res["error"] is None
    assert _ok(runtime, "apis/get", {"id": api["id"]})["item"]["status"] == "tested"
    _ok(runtime, "apis/set-status", {"id": api["id"], "status": "pending"})
    _ok(runtime, "debug/send", {"request": {"method": "GET", "path": "/echo"}})
    assert _ok(runtime, "apis/get", {"id": api["id"]})["item"]["status"] == "pending"

    # 连不上（无响应）不算已测试；apiId 指向不存在的接口也不影响发送本身
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    failed = _ok(
        runtime,
        "debug/send",
        {"apiId": api["id"], "request": {"method": "GET", "path": f"http://127.0.0.1:{closed_port}/x"}},
    )
    assert failed["statusCode"] is None and failed["error"]
    assert _ok(runtime, "apis/get", {"id": api["id"]})["item"]["status"] == "pending"
    ghost = _ok(runtime, "debug/send", {"apiId": "api-missing", "request": {"method": "GET", "path": "/echo"}})
    assert ghost["error"] is None


def test_debug_send(at: SimpleNamespace, runtime: Any, target: str) -> None:
    _seed_environment(
        runtime,
        target,
        variables=[{"key": "token", "value": "debug-secret-value", "secret": True}],
        headers=[{"key": "Authorization", "value": "Bearer {{token}}"}],
    )
    res = _ok(
        runtime,
        "debug/send",
        {
            "request": {
                "method": "POST",
                "path": "/echo?x=1",
                "headers": [{"key": "X-A", "value": "b"}],
                "bodyType": "json",
                "body": '{"k": "v"}',
            }
        },
    )
    assert set(res) == {
        "ok", "statusCode", "statusText", "durationMs", "size", "headers", "body", "truncated", "error", "request",
    }
    assert res["statusCode"] == 200 and res["statusText"] == "OK"
    assert res["error"] is None and res["truncated"] is False and res["durationMs"] >= 0
    assert res["headers"]["X-Request-Id"] == "req-42"
    assert res["headers"]["Set-Cookie"] == MASK
    echoed = json.loads(res["body"])
    assert echoed["method"] == "POST" and echoed["body"] == '{"k": "v"}'
    assert echoed["headers"]["authorization"] == MASK  # the target echoes the credential: masked
    assert res["request"] == {
        "method": "POST",
        "url": f"{target}/echo?x=1",
        "query": "x=1",
        "headers": {"Authorization": MASK, "X-A": "b", "Content-Type": "application/json"},
        "body": '{"k": "v"}',
    }
    assert "debug-secret-value" not in json.dumps(res)

    big = _ok(runtime, "debug/send", {"request": {"method": "GET", "path": "/big"}})
    assert big["statusCode"] == 200 and big["truncated"] is True and len(big["body"]) == 65536

    # The outbound guard answers as a business error for the page to map.
    blocked = _invoke(
        runtime, "debug/send", {"request": {"method": "GET", "path": "http://169.254.169.254/latest/meta-data/"}}
    )
    assert blocked["ok"] is False and blocked["code"] == "target_blocked"
    assert _invoke(runtime, "debug/send", {"request": {"method": "GET", "path": "ftp://example.test/x"}})["code"] == "invalid_url"
    assert _invoke(runtime, "debug/send", {"request": {"method": "GET", "path": "/relative"}}, project="p-empty")["code"] == "invalid_url"
    # 「不使用环境」不回退插件旧库里的默认环境：没有 Base URL 时相对路径拼不出来。
    assert (
        _invoke(
            runtime,
            "debug/send",
            {"noEnvironment": True, "request": {"method": "GET", "path": "/relative"}},
        )["code"]
        == "invalid_url"
    )

    # Anything that simply fails on the wire is a normal response with ``error`` set.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    failed = _ok(runtime, "debug/send", {"request": {"method": "GET", "path": f"http://127.0.0.1:{closed_port}/x"}})
    assert failed["statusCode"] is None and failed["body"] == "" and "无法连接" in failed["error"]

    other = _item(runtime, "environments/create", {"name": "其它", "baseUrl": f"{target}/other"})
    chosen = _ok(runtime, "debug/send", {"environmentId": other["id"], "request": {"method": "GET", "path": "/echo"}})
    assert json.loads(chosen["body"])["path"] == "/other/echo"
    assert _invoke(
        runtime, "debug/send", {"environmentId": "env-missing", "request": {"method": "GET", "path": "/echo"}}
    )["code"] == "not_found"
    assert _invoke(runtime, "debug/send", {"request": {"method": "BAD METHOD", "path": "/x"}})["code"] == "invalid_input"
    assert _invoke(runtime, "debug/send", {})["code"] == "invalid_input"
    # A request that cannot be built at all is the caller's mistake: a business error with the reason,
    # so the page can show it (the same code the outbound layer uses).
    injected = _invoke(
        runtime, "debug/send", {"request": {"method": "GET", "path": "/echo", "headers": [{"key": "X-A", "value": "a\r\nb"}]}}
    )
    assert injected["ok"] is False and injected["code"] == "request_error" and "X-A" in injected["message"]
    bad_form = _invoke(
        runtime, "debug/send", {"request": {"method": "POST", "path": "/echo", "bodyType": "form", "body": "{not json"}}
    )
    assert bad_form["code"] == "request_error"
    too_big = _invoke(
        runtime,
        "debug/send",
        {"request": {"method": "POST", "path": "/echo", "bodyType": "raw", "body": "x" * (5 * 1024 * 1024 + 1)}},
    )
    assert too_big["code"] == "request_error"
    # The debug console is not bounded like a stored case (128 KB): a body of several hundred KB goes out.
    large = _ok(
        runtime,
        "debug/send",
        {"request": {"method": "POST", "path": "/echo", "bodyType": "raw", "body": "y" * 300_000}},
    )
    assert large["statusCode"] == 200 and large["size"] > 300_000 and len(large["request"]["body"]) == 4096


def test_debug_send_tls_skip_follows_environment(
    at: SimpleNamespace, runtime: Any, https_target: tuple[str, str], target: str
) -> None:
    """跳过 TLS 证书校验只看所选环境的项目配置：注入环境带 insecureSkipVerify 才跳过。

    页面顶栏的会话级开关已删（挪到项目配置 › 环境统一管理），payload 里的 insecureSkipVerify
    不再是 debug/send 的入参——「不使用环境」的自定义完整地址恒按开启校验处理。
    """
    by_name, by_ip = https_target
    host_env = {
        "id": "env-host",
        "name": "测试环境",
        "baseUrl": by_ip,
        "variables": [],
        "headers": [],
        "functions": [],
        "database": {},
    }
    payload = {"environmentId": "env-host", "request": {"method": "GET", "path": "/echo"}}
    # 环境未开跳过：自签证书先失败，payload 里的旧开关字段也不再放行。
    strict = runtime.handle_invoke(
        "debug/send", {**payload, "insecureSkipVerify": True, "_host": {**_host(), "environment": host_env}}
    )
    assert strict["ok"] is True and strict["statusCode"] is None
    assert "TLS 证书校验失败" in strict["error"]
    # 环境开了跳过（项目配置 › 环境）：同一条请求放行。
    skipped = runtime.handle_invoke(
        "debug/send",
        {**payload, "_host": {**_host(), "environment": {**host_env, "insecureSkipVerify": True}}},
    )
    assert skipped["ok"] is True and skipped["statusCode"] == 200

    # 「不使用环境」的自定义完整地址恒按开启校验处理（自签证书连不上）。
    direct_strict = _ok(
        runtime,
        "debug/send",
        {
            "noEnvironment": True,
            "insecureSkipVerify": True,
            "request": {"method": "GET", "path": f"{by_ip}/echo"},
        },
    )
    assert direct_strict["statusCode"] is None and "TLS 证书校验失败" in direct_strict["error"]
    # 普通地址照常可达（守卫与发送路径没有回归）。
    plain = _ok(
        runtime,
        "debug/send",
        {"noEnvironment": True, "request": {"method": "GET", "path": f"{target}/echo"}},
    )
    assert plain["statusCode"] == 200


def test_runs_start_tls_skip_follows_environment(
    at: SimpleNamespace, runtime: Any, https_target: tuple[str, str]
) -> None:
    """批量执行按所选环境的 insecureSkipVerify 取用：环境开了才跳过，payload 不再有开关通道。"""
    by_name, by_ip = https_target
    case = _create_item(runtime, "自签证书", "/echo")
    # 旧库兜底环境（插件自己的 environments 表）未开跳过：自签证书失败。
    env = _seed_environment(runtime, by_ip)
    strict = _wait_run(
        runtime,
        _item(runtime, "runs/start", {"projectVersionId": "v1", "itemIds": [case["id"]]})["id"],
    )
    assert strict["status"] == "done"
    strict_row = strict["results"][0]
    assert strict_row["status"] == "error" and "TLS 证书校验失败" in str(strict_row.get("error") or "")
    # 环境开了跳过（项目配置 › 环境）：同一条用例放行（payload 里旧开关字段已无效果，不再传）。
    _item(runtime, "environments/update", {"id": env["id"], "insecureSkipVerify": True})
    skipped = _wait_run(
        runtime,
        _item(runtime, "runs/start", {"projectVersionId": "v1", "itemIds": [case["id"]]})["id"],
    )
    assert skipped["status"] == "done" and skipped["results"][0]["status"] == "passed"


def test_debug_send_runs_script_hooks(at: SimpleNamespace, runtime: Any, target: str) -> None:
    _seed_environment(runtime, target)
    res = _ok(
        runtime,
        "debug/send",
        {
            "request": {
                "method": "GET",
                "path": "/echo?o={{order}}",
                "pre": [
                    {
                        "type": "script",
                        "code": "pm.variables.set('order', 'A-' + pm.request.method); console.log('pre-ok');",
                    }
                ],
                "post": [
                    {
                        "type": "script",
                        "code": (
                            "var j = pm.response.json();\n"
                            "pm.variables.set('seen', j.query.o);\n"
                            "console.log('post', pm.response.code, j.query.o);"
                        ),
                    }
                ],
            }
        },
    )
    assert res["statusCode"] == 200
    assert json.loads(res["body"])["query"]["o"] == "A-GET"
    assert [entry["phase"] for entry in res["hookLogs"]] == ["pre", "post"]
    assert [entry["message"] for entry in res["hookLogs"]] == ["pre-ok", "post 200 A-GET"]

    # 后置脚本失败：响应照常回给调试台，错误写在 error 上，日志保留。
    failed = _ok(
        runtime,
        "debug/send",
        {
            "request": {
                "method": "GET",
                "path": "/echo",
                "post": [
                    {"type": "script", "code": "console.log('before'); throw new Error('post boom');"}
                ],
            }
        },
    )
    assert failed["statusCode"] == 200
    assert "后置脚本执行失败" in failed["error"] and "post boom" in failed["error"]
    assert failed["hookLogs"][0]["message"] == "before"

    # 前置脚本失败：业务错误 hook_failed，主请求不发。
    pre_failed = _invoke(
        runtime,
        "debug/send",
        {
            "request": {
                "method": "GET",
                "path": "/echo",
                "pre": [{"type": "script", "code": "throw new Error('pre boom')"}],
            }
        },
    )
    assert pre_failed["ok"] is False and pre_failed["code"] == "hook_failed"
    assert "pre boom" in pre_failed["message"]


def test_debug_send_hook_logs_mask_literal_request_credentials(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    """调试发送的前置脚本日志同样不暴露接口里写死的凭据（WHTEST-1526）。"""
    _seed_environment(runtime, target)
    literal = "sk-debug-literal-9999"
    res = _ok(
        runtime,
        "debug/send",
        {
            "request": {
                "method": "GET",
                "path": "/echo",
                "headers": [{"key": "Authorization", "value": f"Bearer {literal}"}],
                "pre": [
                    {
                        "type": "script",
                        "code": "console.log(pm.request.headers.get('authorization'));",
                    }
                ],
            }
        },
    )
    assert res["statusCode"] == 200
    assert res["hookLogs"][0]["phase"] == "pre"
    assert MASK in res["hookLogs"][0]["message"]
    assert literal not in json.dumps(res, ensure_ascii=False)


def test_debug_send_scripts_share_the_debug_budget(
    at: SimpleNamespace, runtime: Any, target: str, monkeypatch: Any
) -> None:
    """debug/send 的脚本钩子也按调试档预算截断，超预算的剩余脚本跳过并记日志（WHTEST-1525）。"""
    _seed_environment(runtime, target)
    clock = {"now": 0.0}
    monkeypatch.setattr(
        at.executor,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock["now"], perf_counter=time.perf_counter, sleep=time.sleep
        ),
    )
    calls: list[float] = []

    def fake_run_script(code: str, **kwargs: Any) -> dict[str, Any]:
        timeout_seconds = float(kwargs["timeout_seconds"])
        calls.append(timeout_seconds)
        clock["now"] += min(12.0, timeout_seconds)
        return {"sets": {}, "unsets": [], "logs": []}

    monkeypatch.setattr(at.scripts, "run_script", fake_run_script)
    hooks = [{"type": "script", "code": "x"} for _ in range(4)]
    res = _ok(
        runtime,
        "debug/send",
        {"request": {"method": "GET", "path": "/echo", "pre": hooks}},
    )
    assert res["statusCode"] == 200
    # 20s 预算：第一条拿 20s 用 12s，第二条拿剩余 8s 用完，后两条跳过。
    assert calls == [20.0, 8.0]
    warns = [entry for entry in res["hookLogs"] if entry["level"] == "warn"]
    assert len(warns) == 1 and warns[0]["message"] == at.executor.HOOK_SCRIPT_SKIPPED_NOTE
    assert "hookLogs" in res and len(res["hookLogs"]) == 1


def test_debug_console_keeps_the_full_text_while_runs_store_a_redacted_copy(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    _seed_environment(runtime, target)
    request = {
        "method": "POST",
        "path": "/login",
        "bodyType": "json",
        "body": json.dumps({"username": "tester", "password": BODY_SECRET}),
    }

    # The debug console is interactive: the user is looking at the request they just typed.
    live = _ok(runtime, "debug/send", {"request": request})
    assert json.loads(live["body"])["session"]["sessionId"] == SESSION_ID
    assert json.loads(live["body"])["user"]["password"] == USER_PASSWORD
    assert json.loads(live["request"]["body"])["password"] == BODY_SECRET

    # The same exchange run by a batch is stored for the whole project: nothing survives in clear.
    case = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "登录",
            "apiId": _seed_api(runtime, "登录", "/login", method="POST")["id"],
            "request": request,
            "assertions": [{"source": "json", "property": "$.session.role", "operator": "eq", "value": "admin"}],
            "extracts": [{"variable": "sid", "source": "json", "property": "$.session.sessionId"}],
        },
    )
    run_id = _item(runtime, "runs/start", {"projectVersionId": "v1", "itemIds": [case["id"]]})["id"]
    stored = _wait_run(runtime, run_id)  # read straight back from SQLite
    for secret in (*LOGIN_SECRETS, BODY_SECRET):
        assert secret not in json.dumps(stored, ensure_ascii=False), secret
    result = stored["results"][0]
    assert result["status"] == "passed"
    assert result["assertions"][0]["actual"] == "admin"  # evaluated on the raw response
    assert result["extracts"] == [{"variable": "sid", "value": MASK}]
    assert json.loads(result["response"]["body"])["session"] == {"sessionId": MASK, "role": "admin"}
    # The report is rendered from the stored copy, so it is clean as well.
    report = _ok(runtime, "exports/run", {"runId": run_id})
    report_html = base64.b64decode(report["contentBase64"]).decode("utf-8")
    assert SESSION_ID not in report_html and BODY_SECRET not in report_html and MASK in report_html


# ======================================================================
# runtime: import, AI and exports
# ======================================================================


def test_import_preview_and_apply(at: SimpleNamespace, runtime: Any) -> None:
    upload = {"name": "petstore.json", "contentBase64": _b64(json.dumps(_OPENAPI).encode())}
    preview = _ok(runtime, "apis/import-preview", {**upload, "projectVersionId": "v1"})
    assert set(preview) == {
        "ok", "sourceName", "sourceRef", "items", "models", "itemsTruncated", "truncated", "returned", "itemsTotal",
        "warnings",
    }
    assert preview["sourceName"] == "petstore.json" and preview["warnings"] == []
    assert preview["sourceRef"].startswith("upload-") and preview["itemsTruncated"] is False
    assert preview["truncated"] is False and preview["returned"] == preview["itemsTotal"] == 4
    assert len(preview["items"]) == 4
    assert all(item["selected"] is True and not item.get("duplicate") for item in preview["items"])
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1"})["total"] == 0  # a preview stores nothing

    selected = [dict(item) for item in preview["items"]]
    selected[0]["selected"] = False
    applied = _ok(
        runtime,
        "apis/apply-import",
        {"projectVersionId": "v1", "sourceName": "petstore.json", "sourceRef": preview["sourceRef"], "items": selected},
    )
    assert applied["created"] == 3 and applied["skipped"] == 0
    assert [item["code"] for item in applied["items"]] == ["API-0001", "API-0002", "API-0003"]
    assert all(item["source"] == "openapi" and item["versionId"] == "v1" for item in applied["items"])
    create = next(item for item in applied["items"] if item["method"] == "POST" and item["path"] == "/pets")
    assert create["module"] == "Pets" and create["contentType"] == "application/json"
    stored = _item(runtime, "apis/get", {"id": create["id"]})
    assert [param["name"] for param in stored["params"]] == ["X-Tenant"]  # inherited from the path item
    assert json.loads(stored["bodyExample"])["name"] == "Rex"
    # The request-body field notes imported with the document survive the preview → apply roundtrip.
    # 根引用落库：一行引用行；本次 apply 未带模型映射，引用不落库、仅类型文本保留（可读兜底）。
    stored_fields = stored["bodyFields"]
    assert [field["name"] for field in stored_fields] == ["NewPet"]
    assert stored_fields[0]["type"] == "object" and not stored_fields[0].get("modelId")

    # Previewing again against the same version pre-unchecks what is already there; another
    # version knows nothing about it, and the same file always yields the same sourceRef.
    again_preview = _ok(runtime, "apis/import-preview", {**upload, "projectVersionId": "v1"})
    assert again_preview["sourceRef"] == preview["sourceRef"]
    flagged = {(item["method"], item["path"]): item for item in again_preview["items"]}
    assert flagged[("GET", "/pets")]["selected"] is True and "duplicate" not in flagged[("GET", "/pets")]
    for key in (("POST", "/pets"), ("GET", "/pets/{id}"), ("POST", "/uploads")):
        assert flagged[key]["duplicate"] is True and flagged[key]["selected"] is False, key
    unversioned = _ok(runtime, "apis/import-preview", upload)
    assert not any(item.get("duplicate") for item in unversioned["items"])
    assert not any(
        item.get("duplicate")
        for item in _ok(runtime, "apis/import-preview", {**upload, "projectVersionId": "v9"})["items"]
    )

    # Whatever the page sends is what gets stored: an unticked row is not a request at all ...
    lazy = _ok(
        runtime,
        "apis/apply-import",
        {"projectVersionId": "v1", "sourceName": "petstore.json", "items": again_preview["items"]},
    )
    assert (lazy["created"], lazy["skipped"]) == (1, 0) and lazy["items"][0]["method"] == "GET"
    # ... while a ticked duplicate is skipped and counted, never stored twice.
    forced = _ok(
        runtime,
        "apis/apply-import",
        {
            "projectVersionId": "v1",
            "sourceName": "petstore.json",
            "items": [{**item, "selected": True} for item in again_preview["items"]],
        },
    )
    assert (forced["created"], forced["skipped"], forced["items"]) == (0, 4, [])
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1"})["total"] == 4

    curl = _ok(runtime, "apis/import-preview", {"name": "cmd.txt", "contentBase64": _b64(_CURLS.encode())})
    assert all(item["source"] == "curl" for item in curl["items"])
    applied_curl = _ok(
        runtime, "apis/apply-import", {"projectVersionId": "v2", "sourceName": "cmd.txt", "items": curl["items"]}
    )
    assert {item["source"] for item in applied_curl["items"]} == {"curl"}
    assert _ok(runtime, "apis/list", {"projectVersionId": "v2"})["total"] == len(curl["items"])

    assert _invoke(runtime, "apis/import-preview", {"name": "x.bin", "contentBase64": _b64(b"\x00\x01garbage")})["code"] in (
        "unsupported_file", "parse_failed",
    )
    assert _invoke(runtime, "apis/apply-import", {"projectVersionId": "v1", "sourceName": "x", "items": []})["code"] == "invalid_input"
    assert _invoke(runtime, "apis/apply-import", {"projectVersionId": "v1", "sourceRef": "r" * 201, "items": []})["code"] == "invalid_input"


def test_openapi_import_multilevel_modules_and_data_models(at: SimpleNamespace, runtime: Any) -> None:
    """Swagger 式 JSON：标签带 / 拆成多级目录；definitions / components.schemas 导入为数据模型。"""
    doc = {
        "openapi": "3.0.0",
        "info": {"title": "商城", "version": "1.0"},
        "paths": {
            "/login": {"post": {"tags": [" 用户中心 / 登录 "], "summary": "登录", "operationId": "login"}},
            "/users": {"get": {"tags": ["用户中心"], "summary": "查用户", "operationId": "listUsers"}},
        },
        "components": {
            "schemas": {
                "User": {
                    "type": "object",
                    "description": "用户资料",
                    "required": ["id"],
                    "properties": {
                        "id": {"type": "integer", "description": "用户 ID"},
                        "profile": {"$ref": "#/components/schemas/Profile"},
                        "tags": {"type": "array", "items": {"$ref": "#/components/schemas/Tag"}},
                    },
                },
                "Profile": {
                    "type": "object",
                    "properties": {"nickname": {"type": "string"}, "age": {"type": "integer"}},
                },
                "Tag": {"type": "string", "description": "标签"},
            }
        },
    }
    upload = {"name": "mall.json", "contentBase64": _b64(json.dumps(doc).encode())}
    preview = _ok(runtime, "apis/import-preview", {**upload, "projectVersionId": "v1"})
    assert {item["module"] for item in preview["items"]} == {"用户中心/登录", "用户中心"}
    # cURL / Postman 没有数据模型：models 恒为空数组
    assert _ok(runtime, "apis/import-preview", {"name": "cmd.txt", "contentBase64": _b64(_CURLS.encode())})["models"] == []
    # Swagger 2 走 definitions；非对象 schema 也是可浏览的模型（字段表为空）
    swagger_doc = {
        "swagger": "2.0",
        "paths": {
            "/u": {
                "post": {
                    "tags": ["a/b/c"],
                    "parameters": [{"name": "body", "in": "body", "schema": {"type": "string"}}],
                }
            }
        },
        "definitions": {"Str": {"type": "string"}},
    }
    sw = _ok(
        runtime,
        "apis/import-preview",
        {"name": "s.json", "contentBase64": _b64(json.dumps(swagger_doc).encode()), "projectVersionId": "v1"},
    )
    assert [item["module"] for item in sw["items"]] == ["a/b/c"]
    assert [model["name"] for model in sw["models"]] == ["Str"]
    assert sw["models"][0]["fields"] == []

    # OpenAPI 3 的模型：$ref 字段行带 ref（定义名）、嵌套展示归模型管（闭环引用，不再内联子字段）
    assert [model["name"] for model in preview["models"]] == ["User", "Profile", "Tag"]
    user = preview["models"][0]
    assert user["description"] == "用户资料"
    fields = {field["name"]: field for field in user["fields"]}
    assert set(fields) == {"id", "profile", "tags"}
    assert fields["id"]["required"] is True and fields["id"]["type"] == "integer"
    assert fields["profile"]["type"] == "object" and fields["profile"]["ref"] == "Profile"
    assert fields["tags"]["type"] == "array<string>" and fields["tags"]["ref"] == "Tag"

    # 模型与接口分别落库；接口的 apply-import 不受模型影响
    applied = _ok(
        runtime, "models/apply-import", {"projectVersionId": "v1", "sourceName": "mall.json", "models": preview["models"]}
    )
    assert (applied["created"], applied["updated"], applied["skipped"]) == (3, 0, 0)
    assert applied["items"][0]["versionId"] == "v1"
    _ok(runtime, "apis/apply-import", {"projectVersionId": "v1", "sourceName": "mall.json", "items": preview["items"]})
    assert _ok(runtime, "status", {"projectVersionId": "v1"})["counts"]["models"] == 3

    # 列表是短行（不带字段表、带 fieldCount）；详情按需带字段表；关键词按名称 / 描述搜
    listed = _ok(runtime, "models/list", {"projectVersionId": "v1"})
    assert listed["total"] == 3
    assert [row["name"] for row in listed["items"]] == ["Profile", "Tag", "User"]
    assert "fields" not in listed["items"][0] and listed["items"][0]["fieldCount"] == 2
    hits = _ok(runtime, "models/list", {"projectVersionId": "v1", "keyword": "用户资料"})
    assert hits["total"] == 1 and hits["items"][0]["name"] == "User"
    detail = _item(runtime, "models/get", {"id": hits["items"][0]["id"]})
    # User 的 profile 是引用行（嵌套归 Profile 模型展示），不再内联子字段
    assert detail["versionId"] == "v1" and len(detail["fields"]) == 3

    # 再预览同名模型标 duplicate 默认不勾；开更新才改写，不开就跳过
    again = _ok(runtime, "apis/import-preview", {**upload, "projectVersionId": "v1"})
    assert all(model["duplicate"] is True and model["selected"] is False for model in again["models"])
    forced = _ok(
        runtime,
        "models/apply-import",
        {
            "projectVersionId": "v1",
            "sourceName": "mall.json",
            "updateExisting": True,
            "models": [{**model, "selected": True} for model in again["models"]],
        },
    )
    assert (forced["created"], forced["updated"], forced["skipped"]) == (0, 3, 0)
    # 不开更新：同名模型一律跳过，绝不静默改写
    lazy = _ok(
        runtime,
        "models/apply-import",
        {
            "projectVersionId": "v1",
            "sourceName": "mall.json",
            "models": [{**model, "selected": True} for model in preview["models"]],
        },
    )
    assert (lazy["created"], lazy["updated"], lazy["skipped"]) == (0, 0, 3)
    assert _invoke(runtime, "models/apply-import", {"projectVersionId": "v1", "models": []})["code"] == "invalid_input"

    # 同名模型在一次导入里出现两次：第二条按重复跳过
    dup_in_file = _ok(
        runtime,
        "models/apply-import",
        {"projectVersionId": "v2", "sourceName": "mall.json", "models": [preview["models"][0], dict(preview["models"][0])]},
    )
    assert (dup_in_file["created"], dup_in_file["skipped"]) == (1, 1)

    # 删除单条；克隆连数据模型一起复制
    assert _invoke(runtime, "models/get", {"id": "mdl-missing"})["code"] == "not_found"
    _ok(runtime, "models/delete", {"id": hits["items"][0]["id"]})
    assert _ok(runtime, "models/list", {"projectVersionId": "v1"})["total"] == 2
    assert _invoke(runtime, "models/delete", {"id": hits["items"][0]["id"]})["code"] == "not_found"
    cloned = _ok(runtime, "library/clone-from-version", {"projectVersionId": "v3", "fromVersionId": "v1"})
    assert cloned["models"] == 2
    assert _ok(runtime, "models/list", {"projectVersionId": "v3"})["total"] == 2

    # 纯 schema 文档（只有 components.schemas、没有 paths）也能导入数据模型（WHTEST-1837）
    models_only = {
        "openapi": "3.0.0",
        "info": {"title": "模型包", "version": "1.0"},
        "components": {"schemas": {"Solo": {"type": "object", "properties": {"a": {"type": "string"}}}}},
    }
    solo = _ok(
        runtime,
        "apis/import-preview",
        {"name": "solo.json", "contentBase64": _b64(json.dumps(models_only).encode()), "projectVersionId": "v4"},
    )
    assert solo["items"] == []
    assert [model["name"] for model in solo["models"]] == ["Solo"]
    applied_solo = _ok(
        runtime,
        "models/apply-import",
        {"projectVersionId": "v4", "sourceName": "solo.json", "models": solo["models"]},
    )
    assert applied_solo["created"] == 1
    assert _ok(runtime, "models/list", {"projectVersionId": "v4"})["total"] == 1
    # Swagger 2 的 definitions-only 文档同样放行；真垃圾文档仍按原样拒绝
    sw2_only = importers_ok(runtime, {"swagger": "2.0", "definitions": {"Old": {"type": "object"}}})
    assert [model["name"] for model in sw2_only["models"]] == ["Old"]
    garbage = _invoke(
        runtime, "apis/import-preview", {"name": "x.json", "contentBase64": _b64(b'{"openapi": "3.0.0"}')}
    )
    assert garbage["code"] == "unsupported_file"


def test_data_model_update(at: SimpleNamespace, runtime: Any) -> None:
    """页面编辑数据模型（WHTEST-2402）：改名称 / 说明、整体替换字段表、重名拒绝、部分字段合并。"""
    applied = _ok(
        runtime,
        "models/apply-import",
        {
            "projectVersionId": "v1",
            "sourceName": "m.json",
            "models": [
                {
                    "name": "User",
                    "description": "用户",
                    "fields": [
                        {"name": "id", "type": "integer", "required": True, "description": "主键"},
                        {"name": "name", "type": "string", "required": False, "description": ""},
                    ],
                },
                {"name": "Tag", "description": "", "fields": [{"name": "label", "type": "string"}]},
            ],
        },
    )
    user_id = applied["idByName"]["User"]
    tag_id = applied["idByName"]["Tag"]

    # 改名称与说明：按 id 寻址、版本不变（接口侧 modelId 引用跟着走）
    updated = _item(runtime, "models/update", {"id": user_id, "name": "UserVO", "description": "用户视图"})
    assert updated["name"] == "UserVO" and updated["description"] == "用户视图"
    assert updated["versionId"] == "v1" and len(updated["fields"]) == 2

    # 整体替换字段表：形状与导入同一归一（空名丢弃、required 布尔化、名字去空白）
    re_fields = _item(
        runtime,
        "models/update",
        {
            "id": user_id,
            "fields": [
                {"name": "  id  ", "type": "integer", "required": "yes"},
                {"name": "", "type": "string"},
                {"name": "email", "type": "string", "required": True, "description": "邮箱"},
            ],
        },
    )
    assert [(f["name"], f["required"]) for f in re_fields["fields"]] == [("id", True), ("email", True)]

    # 部分字段合并：只传说明不动名称与字段表
    touched = _item(runtime, "models/update", {"id": user_id, "description": "只改说明"})
    assert touched["name"] == "UserVO" and [f["name"] for f in touched["fields"]] == ["id", "email"]
    assert touched["description"] == "只改说明"

    # 改名撞版本内同名 → duplicate_name；名称未变（含显式传同名）不查重、放行
    assert _invoke(runtime, "models/update", {"id": user_id, "name": "Tag"})["code"] == "duplicate_name"
    assert _item(runtime, "models/update", {"id": user_id, "name": "UserVO"})["name"] == "UserVO"

    # 名称必填、模型不存在
    assert _invoke(runtime, "models/update", {"id": user_id, "name": "   "})["code"] == "invalid_input"
    assert _invoke(runtime, "models/update", {"id": "mdl-missing", "name": "X"})["code"] == "not_found"

    # 同名约束只在版本内：v2 可以有自己的 Tag；列表按编辑后的名称 / 说明可搜到
    assert _ok(
        runtime,
        "models/apply-import",
        {"projectVersionId": "v2", "sourceName": "m.json", "models": [{"name": "Tag", "fields": []}]},
    )["created"] == 1
    hits = _ok(runtime, "models/list", {"projectVersionId": "v1", "keyword": "只改说明"})
    assert hits["total"] == 1 and hits["items"][0]["name"] == "UserVO"
    assert _item(runtime, "models/get", {"id": tag_id})["name"] == "Tag"


def test_api_model_reference_loop(at: SimpleNamespace, runtime: Any) -> None:
    """数据模型闭环引用：导入建引用（ref→modelId）、写入校验、删除保护、展开取数、克隆重映射。"""
    doc = {
        "openapi": "3.0.0",
        "info": {"title": "引用闭环", "version": "1.0"},
        "paths": {
            "/users": {
                "post": {
                    "summary": "建用户",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "user": {"$ref": "#/components/schemas/User"},
                                        "tags": {"type": "array", "items": {"$ref": "#/components/schemas/Tag"}},
                                    },
                                }
                            }
                        }
                    },
                }
            },
            "/pets": {
                "post": {
                    "summary": "建宠物",
                    "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/User"}}}},
                }
            },
        },
        "components": {
            "schemas": {
                "User": {
                    "type": "object",
                    "required": ["id"],
                    "properties": {"id": {"type": "integer"}, "nickname": {"type": "string"}},
                },
                "Tag": {"type": "string"},
                "Ghost": {"type": "object", "properties": {"x": {"type": "string"}}},
            }
        },
    }
    preview = _ok(
        runtime,
        "apis/import-preview",
        {"name": "loop.json", "contentBase64": _b64(json.dumps(doc).encode()), "projectVersionId": "v1"},
    )
    users_api, pets_api = preview["items"][0], preview["items"][1]
    fields = {field["name"]: field for field in users_api["bodyFields"]}
    assert fields["user"]["ref"] == "User" and fields["user"]["type"] == "object"
    assert fields["tags"]["ref"] == "Tag" and fields["tags"]["type"] == "array<string>"
    # 根引用（body 整体是一个定义）：一行以定义命名的引用行
    assert pets_api["bodyFields"] == [
        {"name": "User", "type": "object", "required": True, "description": "", "ref": "User"}
    ]

    applied_models = _ok(
        runtime,
        "models/apply-import",
        {"projectVersionId": "v1", "sourceName": "loop.json", "models": preview["models"]},
    )
    assert applied_models["created"] == 3
    id_by_name = applied_models["idByName"]
    user_id, tag_id = id_by_name["User"], id_by_name["Tag"]
    # 模型落库后字段行不带 ref（模型域不收引用，ref 只是导入侧的币种）
    assert all(field.get("ref") is None for field in applied_models["items"][0]["fields"])

    # 不带映射落库接口：引用就地丢弃、保留内联类型（模型没导时行为与旧版一致）
    no_map = _ok(runtime, "apis/apply-import", {"projectVersionId": "v1", "sourceName": "loop.json", "items": [users_api]})
    row = _item(runtime, "apis/get", {"id": no_map["items"][0]["id"]})
    assert all(not field.get("modelId") for field in row["bodyFields"])

    # 带映射落库：ref 换成 modelId；映射里没有的名字丢弃引用（部分映射同理）
    with_map = _ok(
        runtime,
        "apis/apply-import",
        {
            "projectVersionId": "v1",
            "sourceName": "loop.json",
            "items": [pets_api],
            "modelIdByName": id_by_name,
        },
    )
    pets_row = _item(runtime, "apis/get", {"id": with_map["items"][0]["id"]})
    assert pets_row["bodyFields"][0]["modelId"] == user_id
    partial = _ok(
        runtime,
        "apis/apply-import",
        {
            "projectVersionId": "v1",
            "sourceName": "loop.json",
            "items": [{**users_api, "path": "/users2"}],
            "modelIdByName": {"Tag": tag_id},
        },
    )
    partial_fields = {f["name"]: f for f in _item(runtime, "apis/get", {"id": partial["items"][0]["id"]})["bodyFields"]}
    assert not partial_fields["user"].get("modelId")
    assert partial_fields["tags"]["modelId"] == tag_id

    # 写入校验：引用不存在 / 跨版本的模型 fail-closed（create 与显式给 bodyFields 的 update 同审）
    assert (
        _invoke(
            runtime,
            "apis/create",
            {"projectVersionId": "v1", "name": "x", "method": "POST", "path": "/x", "bodyFields": [{"name": "a", "modelId": "mdl-none"}]},
        )["code"]
        == "model_not_found"
    )
    ok_ref = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "x", "method": "POST", "path": "/x", "bodyFields": [{"name": "a", "modelId": user_id}]},
    )
    assert (
        _invoke(runtime, "apis/update", {"id": ok_ref["id"], "bodyFields": [{"name": "a", "modelId": "mdl-none"}]})["code"]
        == "model_not_found"
    )

    # 展开取数：同版本命中、缺失 id 缺席、跨版本不命中、缺版本拒绝
    expanded = _ok(runtime, "models/expand", {"projectVersionId": "v1", "ids": [user_id, "mdl-missing"]})
    assert set(expanded["models"]) == {user_id}
    assert [field["name"] for field in expanded["models"][user_id]["fields"]] == ["id", "nickname"]
    assert _ok(runtime, "models/expand", {"projectVersionId": "v2", "ids": [user_id]})["models"] == {}
    assert _invoke(runtime, "models/expand", {"ids": [user_id]})["code"] == "version_required"

    # 删除保护：仍被引用时拒删；解除全部引用后放行
    assert _invoke(runtime, "models/delete", {"id": user_id})["code"] == "model_in_use"
    _ok(runtime, "apis/update", {"id": pets_row["id"], "bodyFields": [{"name": "user", "type": "object"}]})
    assert _invoke(runtime, "models/delete", {"id": user_id})["code"] == "model_in_use"
    _ok(runtime, "apis/update", {"id": ok_ref["id"], "bodyFields": [{"name": "a"}]})
    _ok(runtime, "models/delete", {"id": user_id})
    # 没被引用的模型照常删
    _ok(runtime, "models/delete", {"id": id_by_name["Ghost"]})

    # 克隆重映射：v2 建模型 + 引用它的接口，克隆到 v3 后引用换到 v3 的新模型 id
    m2_applied = _ok(
        runtime,
        "models/apply-import",
        {"projectVersionId": "v2", "sourceName": "loop.json", "models": preview["models"]},
    )
    m2_user = m2_applied["idByName"]["User"]
    _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v2", "name": "引用", "method": "POST", "path": "/ref", "bodyFields": [{"name": "user", "modelId": m2_user}]},
    )
    cloned = _ok(runtime, "library/clone-from-version", {"projectVersionId": "v3", "fromVersionId": "v2"})
    assert cloned["models"] == 3
    v3_models = {item["name"]: item["id"] for item in _ok(runtime, "models/list", {"projectVersionId": "v3"})["items"]}
    v3_api = next(a for a in _ok(runtime, "apis/list", {"projectVersionId": "v3"})["items"] if a["path"] == "/ref")
    v3_detail = _item(runtime, "apis/get", {"id": v3_api["id"]})
    assert v3_detail["bodyFields"][0]["modelId"] == v3_models["User"]
    assert v3_detail["bodyFields"][0]["modelId"] != m2_user


def importers_ok(runtime: Any, doc: dict[str, Any]) -> dict[str, Any]:
    """一次文件导入预览的便捷封装（models-only 文档断言用）。"""
    return _ok(runtime, "apis/import-preview", {
        "name": "doc.json",
        "contentBase64": _b64(json.dumps(doc).encode()),
    })


def test_schema_type_ref_follow_is_bounded(at: SimpleNamespace) -> None:
    """_schema_type 跟随 $ref 有跳数预算：自引用 / 互指数组 schema 退化成裸 array，不再递归崩溃（WHTEST-1827）。"""
    importers = at.importers
    loop = {"components": {"schemas": {"List": {"type": "array", "items": {"$ref": "#/components/schemas/List"}}}}}
    assert importers._schema_type({"$ref": "#/components/schemas/List"}, importers._Resolver(loop)) == "array"
    mutual = {
        "components": {
            "schemas": {
                "A": {"type": "array", "items": {"$ref": "#/components/schemas/B"}},
                "B": {"type": "array", "items": {"$ref": "#/components/schemas/A"}},
            }
        }
    }
    assert importers._schema_type({"$ref": "#/components/schemas/A"}, importers._Resolver(mutual)) == "array<array>"
    # 正常引用照旧显示内层类型；越界前的有限链（2 层）仍解析
    tag = {"components": {"schemas": {"Tag": {"type": "string"}}}}
    assert (
        importers._schema_type(
            {"type": "array", "items": {"$ref": "#/components/schemas/Tag"}}, importers._Resolver(tag)
        )
        == "array<string>"
    )
    pair = {
        "components": {
            "schemas": {
                "Tag": {"type": "string"},
                "Pair": {"type": "array", "items": {"$ref": "#/components/schemas/Tag"}},
                "List": {"type": "array", "items": {"$ref": "#/components/schemas/Pair"}},
            }
        }
    }
    assert importers._schema_type({"$ref": "#/components/schemas/List"}, importers._Resolver(pair)) == "array<array<string>>"
    # 全文档复现：query 参数的 schema 是自引用数组，导入预览必须正常完成而不是 RecursionError
    crash_doc = {
        "openapi": "3.0.0",
        "paths": {
            "/tree": {
                "get": {
                    "parameters": [
                        {"name": "tree", "in": "query", "schema": {"type": "array", "items": {"$ref": "#/components/schemas/Tree"}}},
                        {"name": "q", "in": "query", "schema": {"type": "string"}},
                    ]
                }
            }
        },
        "components": {"schemas": {"Tree": {"type": "array", "items": {"$ref": "#/components/schemas/Tree"}}}},
    }
    res = importers.parse_import("loop.json", _b64(json.dumps(crash_doc).encode()))
    tree_param = next(param for param in res["items"][0]["params"] if param["name"] == "tree")
    # 内联参数本身是一层数组，items 指到 Tree 后环被断开：显示 array<array> 而不是无限递归
    assert tree_param["type"] == "array<array>"


def test_module_delete_is_scoped_to_the_version_in_view(at: SimpleNamespace, runtime: Any) -> None:
    """删目录按读取口径收口（WHTEST-1828）：带版本只删该版本的同名子树；allVersions 才删全项目。"""
    api_v1 = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "v1登录", "method": "POST", "path": "/v1/login", "module": "用户中心/登录"},
    )
    api_v2 = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v2", "name": "v2登录", "method": "POST", "path": "/v2/login", "module": "用户中心/登录"},
    )
    case_v1 = _create_item(runtime, "v1登录成功", "/v1/login", apiId=api_v1["id"])
    _create_item(runtime, "v2登录成功", "/v2/login", apiId=api_v2["id"], projectVersionId="v2")
    # 当前版本视图：只删 v1 的子树；v2 的同名目录、接口与用例不动
    removed = _ok(runtime, "modules/delete", {"name": "用户中心", "projectVersionId": "v1"})
    assert removed["removedApis"] == 1
    assert _invoke(runtime, "apis/get", {"id": api_v1["id"]})["code"] == "not_found"
    assert _invoke(runtime, "tests/get", {"id": case_v1["id"]})["code"] == "not_found"
    assert _item(runtime, "apis/get", {"id": api_v2["id"]})["module"] == "用户中心/登录"
    assert _ok(runtime, "tests/list", {"projectVersionId": "v2"})["total"] == 1
    # 范围必须显式声明（WHTEST-1843）：版本与 allVersions 都不带直接拒绝，不静默按全项目删
    assert _invoke(runtime, "modules/delete", {"name": "用户中心"})["code"] == "invalid_input"
    # v2 的注册表行还在：再删 v2 同名目录成功；删过之后 404
    assert _ok(runtime, "modules/delete", {"name": "用户中心", "projectVersionId": "v2"})["removedApis"] == 1
    assert _invoke(runtime, "modules/delete", {"name": "用户中心", "projectVersionId": "v2"})["code"] == "not_found"
    # 全部版本视图（allVersions）：两个版本的同名目录一起删
    _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "v1下单", "method": "POST", "path": "/v1/orders", "module": "交易"},
    )
    _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v2", "name": "v2下单", "method": "POST", "path": "/v2/orders", "module": "交易"},
    )
    removed_all = _ok(runtime, "modules/delete", {"name": "交易", "allVersions": "true"})
    assert removed_all["removedApis"] == 2
    assert _ok(runtime, "apis/list", {"allVersions": "true"})["total"] == 0


_POSTMAN = {
    "info": {"name": "Demo API", "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
    "item": [
        {
            "name": "用户",
            "item": [
                {
                    "name": "查用户",
                    "request": {
                        "method": "GET",
                        "url": {
                            "raw": "https://api.example.com/users/:id?verbose=true",
                            "path": ["users", ":id"],
                            "query": [
                                {"key": "verbose", "value": "true", "description": "打印调试信息"},
                                {"key": "hidden", "value": "x", "disabled": True},
                            ],
                            "variable": [{"id": "id", "description": "用户 ID"}],
                        },
                        "header": [
                            {"key": "Content-Type", "value": "application/json; charset=utf-8"},
                            {"key": "X-Trace", "value": "1", "description": "链路标记"},
                        ],
                        "description": "按 ID 查询用户。",
                    },
                },
                {
                    "name": "建用户",
                    "request": {
                        "method": "POST",
                        "url": {"raw": "https://api.example.com/users", "path": ["users"]},
                        "body": {"mode": "raw", "raw": "{\"name\": \"Rex\"}", "options": {"raw": {"language": "json"}}},
                    },
                },
            ],
        },
        {
            "name": "表单",
            "item": [
                {
                    "name": "登录",
                    "request": {
                        "method": "POST",
                        "url": "https://api.example.com/login",
                        "body": {
                            "mode": "urlencoded",
                            "urlencoded": [
                                {"key": "user", "value": "a", "description": "账号"},
                                {"key": "remember", "value": "1", "disabled": True},
                            ],
                        },
                    },
                },
                {
                    "name": "上传",
                    "request": {
                        "method": "POST",
                        "url": "https://api.example.com/upload",
                        "body": {
                            "mode": "formdata",
                            "formdata": [
                                {"key": "file", "type": "file", "description": "二进制文件"},
                                {"key": "note", "value": "hi"},
                            ],
                        },
                    },
                },
                {
                    "name": "GraphQL",
                    "request": {
                        "method": "POST",
                        "url": "https://api.example.com/graphql",
                        "body": {"mode": "graphql", "graphql": {"query": "query { me { id } }", "variables": {"x": 1}}},
                    },
                },
            ],
        },
    ],
}


def test_import_postman_collection(at: SimpleNamespace, runtime: Any) -> None:
    """Postman Collection v2：文件夹 → 模块路径、``:id`` → ``{id}``、raw/urlencoded/formdata/graphql。"""
    upload = {"name": "demo.postman_collection.json", "contentBase64": _b64(json.dumps(_POSTMAN).encode())}
    preview = _ok(runtime, "apis/import-preview", {**upload, "projectVersionId": "v1"})
    assert preview["itemsTotal"] == 5
    assert all(item["source"] == "postman" for item in preview["items"])
    rows = {(item["method"], item["path"]): item for item in preview["items"]}

    get_user = rows[("GET", "/users/{id}")]
    assert get_user["name"] == "查用户" and get_user["module"] == "用户"
    assert get_user["description"] == "按 ID 查询用户。"
    # 无 body 的请求：Content-Type 只是普通请求头，留在参数表里；contentType 留空。
    assert get_user["contentType"] is None
    params = {(p["in"], p["name"]): p for p in get_user["params"]}
    assert params[("header", "Content-Type")]["example"] == "application/json; charset=utf-8"
    assert params[("path", "id")]["required"] is True and params[("path", "id")]["description"] == "用户 ID"
    assert params[("query", "verbose")]["example"] == "true"
    assert params[("query", "verbose")]["description"] == "打印调试信息"
    assert params[("query", "hidden")]["required"] is False
    assert params[("header", "X-Trace")]["description"] == "链路标记"

    create_user = rows[("POST", "/users")]
    assert create_user["module"] == "用户" and create_user["contentType"] == "application/json"
    assert json.loads(create_user["bodyExample"])["name"] == "Rex"

    login = rows[("POST", "/login")]
    assert login["contentType"] == "application/x-www-form-urlencoded"
    assert login["bodyExample"] == "user=a"  # 停用的字段不进示例，但留在字段说明里
    assert [(f["name"], f["required"]) for f in login["bodyFields"]] == [("user", True), ("remember", False)]

    upload_req = rows[("POST", "/upload")]
    assert upload_req["contentType"] == "multipart/form-data"
    assert json.loads(upload_req["bodyExample"]) == [
        {"key": "file", "type": "file", "filename": ""},
        {"key": "note", "type": "text", "value": "hi"},
    ]
    assert [(f["name"], f["type"]) for f in upload_req["bodyFields"]] == [("file", "file"), ("note", "string")]

    gql = rows[("POST", "/graphql")]
    assert json.loads(gql["bodyExample"])["query"] == "query { me { id } }"
    assert json.loads(gql["bodyExample"])["variables"] == {"x": 1}

    applied = _ok(
        runtime, "apis/apply-import", {"projectVersionId": "v1", "sourceName": "demo.json", "items": preview["items"]}
    )
    assert applied["created"] == 5 and applied["updated"] == 0
    assert {item["source"] for item in applied["items"]} == {"postman"}
    stored = _item(
        runtime, "apis/get", {"id": next(i["id"] for i in applied["items"] if i["path"] == "/users/{id}")}
    )
    assert stored["module"] == "用户"
    assert {param["in"] for param in stored["params"]} == {"query", "path", "header"}


def test_apply_import_updates_existing(at: SimpleNamespace, runtime: Any) -> None:
    """与 MeterSphere coverData 同语义：默认跳过重复；updateExisting=true 按导入内容改写同方法同路径。"""
    upload = {"name": "petstore.json", "contentBase64": _b64(json.dumps(_OPENAPI).encode())}
    preview = _ok(runtime, "apis/import-preview", {**upload, "projectVersionId": "v1"})
    applied = _ok(
        runtime, "apis/apply-import", {"projectVersionId": "v1", "sourceName": "petstore.json", "items": preview["items"]}
    )
    assert applied["created"] == 4
    target = next(item for item in applied["items"] if item["method"] == "POST" and item["path"] == "/pets")

    # 默认不带 updateExisting：勾上的重复项跳过，不新建也不改写。
    forced = _ok(
        runtime,
        "apis/apply-import",
        {"projectVersionId": "v1", "sourceName": "petstore.json", "items": [{**item, "selected": True} for item in preview["items"]]},
    )
    assert (forced["created"], forced["updated"], forced["skipped"]) == (0, 0, 4)
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1"})["total"] == 4

    # updateExisting=true：按导入内容改写存量行，总数不变、不产生新编号。
    renamed = [
        {**item, "selected": True, "summary": "改名后的摘要", "bodyExample": '{"count": 9}'}
        for item in preview["items"]
    ]
    updated_applied = _ok(
        runtime,
        "apis/apply-import",
        {"projectVersionId": "v1", "sourceName": "petstore.json", "updateExisting": True, "items": renamed},
    )
    assert (updated_applied["created"], updated_applied["updated"], updated_applied["skipped"]) == (0, 4, 0)
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1"})["total"] == 4
    stored = _item(runtime, "apis/get", {"id": target["id"]})
    assert stored["summary"] == "改名后的摘要"
    assert stored["bodyExample"] == '{"count": 9}'
    assert stored["code"] == target["code"]  # 编号沿用，不是删了重建


def test_import_preview_from_url(at: SimpleNamespace, runtime: Any, target: str) -> None:
    """URL import downloads through the outbound guard and reuses the file-import preview."""
    url = f"{target}/openapi.json"
    preview = _ok(runtime, "apis/import-preview-url", {"url": url, "projectVersionId": "v1"})
    assert set(preview) == {
        "ok", "sourceName", "sourceRef", "items", "models", "itemsTruncated", "truncated", "returned", "itemsTotal",
        "warnings",
    }
    assert preview["sourceName"] == "openapi.json"
    assert preview["sourceRef"].startswith("url-")
    assert preview["itemsTotal"] == 4 and preview["warnings"] == []
    assert {(item["method"], item["path"]) for item in preview["items"]} == {
        ("GET", "/pets"), ("POST", "/pets"), ("GET", "/pets/{id}"), ("POST", "/uploads"),
    }

    # A redirect is followed; the final URL names the document, not the first hop.
    redirected = _ok(runtime, "apis/import-preview-url", {"url": f"{target}/redirect-openapi"})
    assert redirected["itemsTotal"] == 4 and redirected["sourceName"] == "openapi.json"

    # YAML over a URL parses too: the body is sniffed, the response's Content-Type is not trusted.
    yaml_preview = _ok(runtime, "apis/import-preview-url", {"url": f"{target}/openapi.yaml"})
    assert yaml_preview["sourceName"] == "openapi.yaml" and yaml_preview["itemsTotal"] == 4

    # Applying is the same action the file flow uses, with the URL preview's items.
    applied = _ok(
        runtime,
        "apis/apply-import",
        {
            "projectVersionId": "v1",
            "sourceName": preview["sourceName"],
            "sourceRef": preview["sourceRef"],
            "items": preview["items"],
        },
    )
    assert applied["created"] == 4
    again = _ok(runtime, "apis/import-preview-url", {"url": url, "projectVersionId": "v1"})
    assert all(item.get("duplicate") is True and item["selected"] is False for item in again["items"])

    # Guard and transport failures keep their typed codes (the page maps them bilingually).
    assert _invoke(runtime, "apis/import-preview-url", {"url": ""})["code"] == "invalid_input"
    assert _invoke(runtime, "apis/import-preview-url", {"url": "ftp://example.com/api.yaml"})["code"] == "invalid_url"
    assert _invoke(runtime, "apis/import-preview-url", {"url": f"{target}/status/404"})["code"] == "fetch_failed"
    looped = _invoke(runtime, "apis/import-preview-url", {"url": f"{target}/redirect-loop"})
    assert looped["code"] == "fetch_failed" and "重定向" in looped["message"]
    assert _invoke(runtime, "apis/import-preview-url", {"url": f"{target}/text"})["code"] in (
        "unsupported_file", "parse_failed",
    )
    denied = _invoke(runtime, "apis/import-preview-url", {"url": url}, outbound=[])
    assert denied["code"] == "target_not_allowed" and "白名单" in denied["message"]


def test_import_preview_from_url_refuses_a_truncated_download(
    at: SimpleNamespace, runtime: Any, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A cut-off body must never be parsed as half a document.
    monkeypatch.setattr(at.worker, "MAX_IMPORT_BYTES", 64)
    res = _invoke(runtime, "apis/import-preview-url", {"url": f"{target}/openapi.json"})
    assert res["ok"] is False and res["code"] == "fetch_failed"


def test_import_preview_from_url_refuses_a_body_cut_short(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    # The peer announces a Content-Length, sends half of it and closes. read1() reports that cut
    # as a plain EOF, so the download must still be refused as incomplete — a half YAML document
    # used to preview (and import) as if it were complete, and a half JSON one as a parse error.
    for name in ("cut-short.json", "cut-short.yaml"):
        res = _invoke(runtime, "apis/import-preview-url", {"url": f"{target}/{name}"})
        assert res["ok"] is False and res["code"] == "fetch_failed", (name, res)
        assert "不完整" in res["message"], (name, res)


def test_import_preview_url_tls_skip_payload(
    at: SimpleNamespace, runtime: Any, https_target: tuple[str, str]
) -> None:
    """URL 导入仍认 payload 里的 insecureSkipVerify（前端按页头所选环境带，契约不变）。"""
    by_name, by_ip = https_target
    denied = _invoke(runtime, "apis/import-preview-url", {"url": f"{by_ip}/openapi.json"})
    assert denied["ok"] is False and denied["code"] == "tls_error"
    preview = _ok(
        runtime,
        "apis/import-preview-url",
        {"url": f"{by_ip}/openapi.json", "insecureSkipVerify": True},
    )
    assert preview["itemsTotal"] == 4 and preview["sourceName"] == "openapi.json"


def test_import_preview_never_outgrows_one_frame(at: SimpleNamespace) -> None:
    importers = at.importers
    # 500 APIs whose descriptions alone would be several MiB: the preview hands out what fits.
    document = {
        "openapi": "3.0.0",
        "paths": {
            f"/p{index}": {"get": {"summary": f"p{index}", "description": "说明文字" * 900}} for index in range(500)
        },
    }
    res = importers.parse_import("big.json", _b64(json.dumps(document, ensure_ascii=False).encode("utf-8")))
    assert res["itemsTruncated"] is True and res["truncated"] is True
    assert 0 < len(res["items"]) < 500
    assert res["returned"] == len(res["items"]) and res["itemsTotal"] == 500
    assert len(res["warnings"]) == 1 and f"前 {len(res['items'])} 个" in res["warnings"][0]
    assert len(json.dumps(res, ensure_ascii=False).encode("utf-8")) <= importers.MAX_PREVIEW_BYTES + 20_000


def test_run_report_through_the_runtime(
    at: SimpleNamespace, runtime: Any, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _seed_environment(runtime, target)
    test_item = _create_item(
        runtime, "导出测试项", "/echo", assertions=[{"source": "status", "operator": "eq", "value": "200"}]
    )
    export_keys = {"ok", "filename", "mimeType", "contentBase64", "truncated", "exported", "total"}

    run = _item(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "name": "回归", "itemIds": [test_item["id"]], "environmentId": env["id"]},
    )
    _wait_run(runtime, run["id"])
    report = _ok(runtime, "exports/run", {"runId": run["id"], "versionName": "v1.0.0", "language": "en", "projectName": "商店"})
    assert set(report) == export_keys
    assert report["mimeType"] == "text/html" and report["filename"] == f"api-test-report-{run['code']}.html"
    assert report["truncated"] is False and report["exported"] == report["total"] == 1
    html_text = base64.b64decode(report["contentBase64"]).decode("utf-8")
    assert "API Test Run Report" in html_text and "v1.0.0" in html_text and "商店" in html_text
    assert "<details" in html_text and "<script" not in html_text.lower()
    assert _invoke(runtime, "exports/run", {"runId": "run-missing"})["code"] == "not_found"

    # Over the byte budget the file is cut down and the page is told how much is missing.
    monkeypatch.setattr(at.exports, "MAX_REPORT_BYTES", 3000)
    many = [_create_item(runtime, f"批量 {index:03d}", "/echo") for index in range(40)]
    busy = _item(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "itemIds": [item["id"] for item in many], "environmentId": env["id"]},
    )
    _wait_run(runtime, busy["id"])
    trimmed = _ok(runtime, "exports/run", {"runId": busy["id"]})
    assert trimmed["truncated"] is True and trimmed["total"] == 40 and 0 < trimmed["exported"] < 40
    assert len(base64.b64decode(trimmed["contentBase64"])) <= 600 * 1024


# ======================================================================
# runtime: runs
# ======================================================================


def test_runs_start_returns_immediately_and_rejects_concurrent_run(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    env = _seed_environment(runtime, target)
    passing = [{"source": "status", "operator": "eq", "value": "200"}]
    slow = [_create_item(runtime, f"慢用例 {n}", "/slow?sec=0.6", assertions=passing) for n in range(3)]

    started = time.perf_counter()
    res = _ok(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "name": "回归", "itemIds": [case["id"] for case in slow], "environmentId": env["id"]},
    )
    assert time.perf_counter() - started < 1.0  # long before the ~1.8 s of work is done
    summary = res["item"]
    assert {"id", "code", "status", "total"} <= set(summary)
    assert summary["status"] in ("queued", "running") and summary["total"] == 3 and summary["code"] == "RUN-0001"
    run_id = summary["id"]
    item = _item(runtime, "runs/get", {"id": run_id})
    assert item["status"] in ("queued", "running") and len(item["results"]) < 3
    assert item["scope"] == {"itemIds": [case["id"] for case in slow], "scenarioIds": []}  # scope 结构不变（无套件字段）

    busy = _invoke(runtime, "runs/start", {"projectVersionId": "v1", "itemIds": [slow[0]["id"]]})
    assert busy["ok"] is False and busy["code"] == "run_in_progress"
    assert _ok(runtime, "status", {"projectVersionId": "v1"})["activeRunId"] == run_id
    assert _invoke(runtime, "runs/delete", {"projectVersionId": "v1", "runId": run_id})["code"] == "invalid_state"
    row = _ok(runtime, "runs/list", {"projectVersionId": "v1"})["items"][0]
    assert set(row) == {
        "id", "code", "name", "status", "environmentId", "environmentName", "total", "passed", "failed",
        "error", "durationMs", "versionId", "createdAt", "finishedAt", "itemCount", "scenarioCount",
        "suiteId", "suiteName",  # 套件执行来源（MR-D）；普通执行两字段为空串
    }
    # 组成随行带回：这次执行收了几个接口用例、几个场景用例（页面拿它显示批次构成）。
    assert (row["itemCount"], row["scenarioCount"]) == (3, 0)
    assert (row["environmentName"], row["name"], row["total"]) == ("测试环境", "回归", 3)

    done = _wait_run(runtime, run_id)
    assert done["status"] == "done"
    assert (done["total"], done["passed"], done["failed"], done["error"]) == (3, 3, 0, 0)
    assert len(done["results"]) == 3 and all(result["status"] == "passed" for result in done["results"])
    assert [result["id"] for result in done["results"]] == [item["id"] for item in slow]
    assert done["finishedAt"] and done["durationMs"] >= 1000 and done["errorMessage"] is None
    assert done["createdBy"] == "Tester" and done["startedAt"]

    status = _ok(runtime, "status", {"projectVersionId": "v1"})
    assert status["activeRunId"] is None and status["counts"]["runs"] == 1
    assert status["lastRun"] == {
        "id": run_id, "code": "RUN-0001", "name": "回归", "status": "done", "total": 3, "passed": 3,
        "failed": 0, "error": 0, "passRate": 100, "finishedAt": done["finishedAt"],
    }
    final = _ok(runtime, "runs/list", {"projectVersionId": "v1"})["items"][0]
    assert final["status"] == "done" and final["finishedAt"] == done["finishedAt"] and final["durationMs"] >= 1000

    second = _ok(runtime, "runs/start", {"projectVersionId": "v1", "itemIds": [slow[0]["id"]]})["item"]
    assert second["name"] == "批量执行 RUN-0002"
    assert _wait_run(runtime, second["id"])["status"] == "done"
    assert _invoke(runtime, "runs/cancel", {"projectVersionId": "v1", "runId": second["id"]})["code"] == "invalid_state"
    _ok(runtime, "runs/delete", {"projectVersionId": "v1", "runId": second["id"]})
    assert _invoke(runtime, "runs/get", {"id": second["id"]})["code"] == "not_found"

    for payload, code in (
        ({"projectVersionId": "v1", "itemIds": [], "scenarioIds": []}, "invalid_input"),
        ({"projectVersionId": "v1", "itemIds": ["test-missing"]}, "not_found"),
        ({"projectVersionId": "v1", "scenarioIds": ["scn-missing"]}, "not_found"),
        ({"projectVersionId": "v1", "itemIds": [slow[0]["id"]], "environmentId": "env-missing"}, "not_found"),
    ):
        assert _invoke(runtime, "runs/start", payload)["code"] == code, payload
    assert _invoke(runtime, "runs/get", {"id": "run-missing"})["code"] == "not_found"


def test_run_cancel_marks_the_remaining_items(at: SimpleNamespace, runtime: Any, target: str) -> None:
    env = _seed_environment(runtime, target)
    passing = [{"source": "status", "operator": "eq", "value": "200"}]
    slow = [_create_item(runtime, f"慢用例 {n}", "/slow?sec=0.5", assertions=passing) for n in range(6)]
    run_id = _item(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "itemIds": [case["id"] for case in slow], "environmentId": env["id"]},
    )["id"]
    _wait_until(lambda: _item(runtime, "runs/get", {"id": run_id})["status"] == "running")

    cancelled = _ok(runtime, "runs/cancel", {"projectVersionId": "v1", "runId": run_id})
    assert cancelled["item"]["id"] == run_id
    item = _wait_run(runtime, run_id)
    assert item["status"] == "cancelled" and item["errorMessage"] is None
    assert len(item["results"]) == 6  # what finished stays, the rest is marked
    statuses = [result["status"] for result in item["results"]]
    assert statuses[-1] == "cancelled" and "passed" not in statuses[2:]
    assert all(result["error"] == "已取消" for result in item["results"] if result["status"] == "cancelled")
    assert _invoke(runtime, "runs/cancel", {"projectVersionId": "v1", "runId": run_id})["code"] == "invalid_state"
    _ok(runtime, "runs/delete", {"projectVersionId": "v1", "runId": run_id})


def test_run_marks_timeouts_and_blocked_targets_as_errors(
    at: SimpleNamespace, tmp_path: Path, target: str
) -> None:
    store = at.store.ApiTestingStore(tmp_path / "data")
    runtime = at.worker.ApiTestingRuntime(
        store, sender=lambda request, **options: at.outbound.send(request, timeout=0.3, **options)
    )
    try:
        env = _seed_environment(runtime, target)
        passing = [{"source": "status", "operator": "eq", "value": "200"}]
        slow = _create_item(runtime, "超时", "/slow?sec=1.2", assertions=passing)
        blocked = _create_item(runtime, "被拦截", "http://169.254.169.254/latest/meta-data/", assertions=passing)
        failing = _create_item(runtime, "失败", "/status/500", assertions=passing)
        passing_case = _create_item(runtime, "通过", "/echo", assertions=passing)
        scenario = _item(
            runtime,
            "scenarios/create",
            {"projectVersionId": "v1", "name": "混合场景", "itemIds": [passing_case["id"], failing["id"]]},
        )
        run_id = _item(
            runtime,
            "runs/start",
            {
                "projectVersionId": "v1",
                "itemIds": [slow["id"], blocked["id"], failing["id"]],
                "scenarioIds": [scenario["id"]],
                "environmentId": env["id"],
            },
        )["id"]
        item = _wait_run(runtime, run_id)
    finally:
        for active in list(runtime._active.values()):
            active.thread.join(20)

    assert item["status"] == "done"
    # failing case + the scenario (one failed step) count as failed; timeout + blocked as error
    assert (item["total"], item["passed"], item["failed"], item["error"]) == (4, 0, 2, 2)
    timeout, blocked_row, failed, mixed = item["results"]
    assert timeout["status"] == "error" and "超时" in timeout["error"]
    assert timeout["response"]["statusCode"] is None
    assert blocked_row["status"] == "error" and blocked_row["error"].startswith("target_blocked")
    assert failed["status"] == "failed" and failed["response"]["statusCode"] == 500
    assert mixed["kind"] == "scenario" and mixed["status"] == "failed"
    assert [step["status"] for step in mixed["steps"]] == ["passed", "failed"]
    assert len(mixed["assertions"]) == 2 and mixed["extracts"] == []


def test_stale_runs_are_reaped(at: SimpleNamespace, tmp_path: Path) -> None:
    store = at.store.ApiTestingStore(tmp_path / "data")
    env = store.create_environment("t-1", "p-1", {"name": "e", "baseUrl": "http://127.0.0.1:1"})
    orphan = store.create_run(
        "t-1", "p-1", "v1", name="中断的执行", environment_id=env["id"], item_ids=[], scenario_ids=[], actor="a"
    )
    store.mark_run_running("t-1", "p-1", orphan["id"])

    # A run that is still "active" when a worker starts cannot have a thread: it is closed as failed.
    runtime = at.worker.ApiTestingRuntime(store)
    try:
        orphan_view = _item(runtime, "runs/get", {"id": orphan["id"]})
        assert orphan_view["status"] == "failed" and "重启" in orphan_view["errorMessage"]
        assert _ok(runtime, "status", {"projectVersionId": "v1"})["activeRunId"] is None

        # The same holds for a run left behind later: the next start reaps it instead of refusing.
        leftover = store.create_run(
            "t-1", "p-1", "v1", name="", environment_id=env["id"], item_ids=[], scenario_ids=[], actor="a"
        )
        store.mark_run_running("t-1", "p-1", leftover["id"])
        assert store.active_run_id("t-1", "p-1") == leftover["id"]
        _seed_environment(runtime, "http://127.0.0.1:1")
        case = _create_item(runtime, "新用例", "http://127.0.0.1:1/x")
        started = _ok(runtime, "runs/start", {"projectVersionId": "v1", "itemIds": [case["id"]]})
        _wait_run(runtime, started["item"]["id"])
        leftover_view = _item(runtime, "runs/get", {"id": leftover["id"]})
        assert leftover_view["status"] == "failed" and "执行线程已不存在" in leftover_view["errorMessage"]
        assert _invoke(
            runtime, "runs/cancel", {"projectVersionId": "v1", "runId": started["item"]["id"]}
        )["code"] == "invalid_state"
    finally:
        for active in list(runtime._active.values()):
            active.thread.join(20)


def test_runs_get_pages_its_results(at: SimpleNamespace, runtime: Any, target: str) -> None:
    env = _seed_environment(runtime, target)
    items = [_create_item(runtime, f"用例 {n}", "/echo") for n in range(7)]
    ids = [test_item["id"] for test_item in items]
    run_id = _item(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "itemIds": [test_item["id"] for test_item in items], "environmentId": env["id"]},
    )["id"]
    _wait_run(runtime, run_id)

    def _page(**params: Any) -> dict[str, Any]:
        return _ok(runtime, "runs/get", {"id": run_id, **params})

    def _ids(page: dict[str, Any]) -> list[str]:
        return [result["id"] for result in page["item"]["results"]]

    # Default: the first 100 results plus the markers that say whether there is more.
    whole = _page()
    assert _ids(whole) == ids and whole["item"]["total"] == 7
    assert (whole["resultsTotal"], whole["resultsTruncated"], whole["nextResultOffset"]) == (7, False, None)
    assert set(whole) == {"ok", "item", "resultsTotal", "resultsTruncated", "nextResultOffset"}
    first = _page(resultLimit=3)
    assert _ids(first) == ids[:3] and (first["resultsTotal"], first["nextResultOffset"]) == (7, 3)
    assert first["resultsTruncated"] is True
    second = _page(resultOffset=3, resultLimit=3)
    assert _ids(second) == ids[3:6] and second["nextResultOffset"] == 6
    last = _page(resultOffset=6, resultLimit=3)
    assert _ids(last) == ids[6:] and last["resultsTruncated"] is True and last["nextResultOffset"] is None
    beyond = _page(resultOffset=100)
    assert beyond["item"]["results"] == [] and beyond["resultsTruncated"] is True
    # The item itself is complete on every page: only ``results`` is the slice.
    assert first["item"]["passed"] == 7 and first["item"]["status"] == "done"
    assert _page(resultLimit=0)["item"]["results"] == whole["item"]["results"][:1]
    assert _page(resultLimit="abc", resultOffset="x")["item"]["results"] == whole["item"]["results"]
    assert _page(resultLimit=100000)["item"]["results"] == whole["item"]["results"]
    assert _invoke(runtime, "runs/get", {})["code"] == "invalid_input"

    # runs/cancel answers with the same shape.
    again = _item(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "itemIds": [items[0]["id"]], "environmentId": env["id"]},
    )["id"]
    _wait_run(runtime, again)
    assert _invoke(runtime, "runs/cancel", {"runId": again})["code"] == "invalid_state"
    stored = runtime.store.create_run(
        "t-1", "p-1", "v1", name="", environment_id=env["id"], item_ids=[], scenario_ids=[], actor="Tester"
    )
    runtime.store.mark_run_running("t-1", "p-1", stored["id"])
    cancelled = _ok(runtime, "runs/cancel", {"runId": stored["id"], "resultLimit": 2})
    assert cancelled["item"]["status"] == "cancelled" and cancelled["resultsTotal"] == 0


def test_runs_get_stays_inside_one_rpc_frame(at: SimpleNamespace, runtime: Any, target: str) -> None:
    env = _seed_environment(runtime, target)
    passing = [{"source": "status", "operator": "eq", "value": "200"}]
    # 120 results of a 9 KB body: a preview is 8 KB each, so a full default page would not fit.
    big = [_create_item(runtime, f"大响应 {n}", "/blob?kb=9", assertions=passing) for n in range(120)]
    run_id = _item(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "itemIds": [case["id"] for case in big], "environmentId": env["id"]},
    )["id"]
    _wait_run(runtime, run_id)

    frame = _ok(runtime, "runs/get", {"id": run_id})
    assert len(json.dumps(frame, ensure_ascii=False).encode("utf-8")) < 1_000_000
    assert frame["resultsTotal"] == 120 and frame["resultsTruncated"] is True
    # Instead of mangling previews the worker hands out a shorter page and says where to continue.
    page = frame["item"]["results"]
    assert 0 < len(page) < at.worker.RESULT_PAGE_SIZE
    assert frame["nextResultOffset"] == len(page)
    assert all(len(result["response"]["body"]) <= 8192 for result in page)
    assert all(result["response"]["truncated"] for result in page)
    assert all(len(result["request"]["body"]) <= 4096 for result in page)
    rest = _ok(runtime, "runs/get", {"id": run_id, "resultOffset": frame["nextResultOffset"]})
    assert len(rest["item"]["results"]) == 120 - len(page) and rest["nextResultOffset"] is None

    # A page that was asked for explicitly is honoured when it fits, cut when it would not.
    tight = _ok(runtime, "runs/get", {"id": run_id, "resultOffset": 0, "resultLimit": 1})
    assert len(tight["item"]["results"]) == 1 and tight["item"]["results"][0]["response"]["statusCode"] == 200

    report = _ok(runtime, "exports/run", {"runId": run_id})
    assert len(base64.b64decode(report["contentBase64"])) < 1_000_000
    listing = _ok(runtime, "runs/list", {"projectVersionId": "v1"})["items"]
    assert (listing[0]["passed"], listing[0]["total"]) == (120, 120)


def test_fit_frame_keeps_every_reply_inside_the_limit(at: SimpleNamespace) -> None:
    """The last line of defence against the 1 MiB stdout frame (an oversized one kills the worker)."""
    worker = at.worker
    limit = worker.MAX_FRAME_BYTES
    big_body = "x" * 20_000

    def _result(index: int) -> dict[str, Any]:
        return {
            "kind": "case",
            "id": f"c{index}",
            "request": {"method": "POST", "body": "r" * 4096},
            "response": {"statusCode": 200, "body": big_body, "truncated": False},
        }

    def _fits(res: dict[str, Any]) -> bool:
        return res["ok"] is True and worker._frame_size(res) <= limit

    # What fits is returned untouched, without any degradation marker.
    whole = worker._fit_frame({"item": {"id": "run", "results": [_result(0)]}})
    assert whole["item"]["results"][0]["response"]["body"] == big_body and "truncated" not in whole

    heavy = {"item": {"id": "run", "results": [_result(index) for index in range(60)]}}
    shrunk = worker._fit_frame(heavy)
    assert _fits(shrunk) and shrunk["truncated"] is True
    bodies = [row["response"]["body"] for row in shrunk["item"]["results"]]
    assert len(shrunk["item"]["results"]) == 60 and 0 < max(len(body) for body in bodies) < 20_000
    assert all(row["response"]["truncated"] for row in shrunk["item"]["results"])
    assert heavy["item"]["results"][0]["response"]["body"] == big_body  # the stored data is not touched

    # Long texts are cut first; only when that is not enough do rows go, and the reply says how many.
    rows = {"items": [{"name": "n" * 500, "description": "d" * 3000} for _ in range(300)]}
    clipped = worker._fit_frame(rows)
    assert _fits(clipped) and len(clipped["items"]) == 300 and clipped["truncated"] is True
    assert all(len(row["description"]) == 2000 for row in clipped["items"]) and "returned" not in clipped

    wide = {"items": [{"name": "n" * 900} for _ in range(3000)]}  # nothing to clip: rows have to go
    cut = worker._fit_frame(wide)
    assert _fits(cut) and 0 < len(cut["items"]) < 3000
    assert cut["truncated"] is True and cut["returned"] == len(cut["items"]) and cut["itemsTotal"] == 3000

    # removedFromScenarios degrades in-frame too (WHTEST-1786): the delete has already committed
    # when the reply is framed, so the name list must never fail the whole call.
    flood_removed = {
        "deleted": 1,
        "ids": ["a1"],
        "removedFromScenarios": [
            {"id": f"s{n}", "code": f"SC-{n:04d}", "name": "场景" * 200} for n in range(3000)
        ],
    }
    cut_removed = worker._fit_frame(flood_removed)
    assert _fits(cut_removed) and 0 < len(cut_removed["removedFromScenarios"]) < 3000
    assert cut_removed["truncated"] is True
    assert cut_removed["returned"] == len(cut_removed["removedFromScenarios"])
    assert cut_removed["removedFromScenariosTotal"] == 3000

    # Created rows are already persisted: they are thinned, never dropped, while that is enough.
    flood = {
        "created": [
            {"id": f"c{n}", "code": f"ATC-{n:04d}", "name": f"用例 {n}", "request": {"body": "b" * 3000}}
            for n in range(400)
        ],
        "skipped": [],
    }
    slim = worker._fit_frame(flood)
    assert _fits(slim) and len(slim["created"]) == 400 and slim["slim"] is True
    assert "truncated" not in slim and slim["created"][0] == {"id": "c0", "code": "ATC-0000", "name": "用例 0"}
    # ... and when even thinned rows cannot all fit, the reply still says how many were created.
    flood["created"] = [{"id": f"c{n}", "name": "名" * 900} for n in range(3000)]
    cut = worker._fit_frame(flood)
    assert _fits(cut) and cut["truncated"] is True and cut["createdTotal"] == 3000
    assert cut["returned"] == len(cut["created"]) and 0 < len(cut["created"]) < 3000
    # A failed reply here would invite a retry that saves the same drafts twice: report the count.
    counted = worker._fit_frame({"created": [{"id": "c1", "name": "x" * (limit + 10)}], "skipped": []})
    assert _fits(counted) and counted["created"] == [] and counted["slim"] is True
    assert counted["truncated"] is True and counted["returned"] == 0 and counted["createdTotal"] == 1

    # Too big with nothing to cut down: a clean business error, never a dead worker.
    for hopeless in ({"item": {"id": "run", "results": []}, "blob": "x" * (limit + 10)}, {"items": [{"name": "x" * (limit + 10)}]}):
        with pytest.raises(at.store.StoreError) as excinfo:
            worker._fit_frame(hopeless)
        assert excinfo.value.code == "result_too_large"


def test_result_previews_are_small_and_headers_bounded(
    at: SimpleNamespace, runtime: Any, target: str
) -> None:
    env = _seed_environment(runtime, target)
    case = _create_item(runtime, "大响应", "/blob?kb=300")
    run_id = _item(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "itemIds": [case["id"]], "environmentId": env["id"]},
    )["id"]
    result = _wait_run(runtime, run_id)["results"][0]
    assert result["status"] == "passed"
    assert result["response"]["truncated"] is True and len(result["response"]["body"]) == 8192
    assert result["response"]["size"] > 300 * 1024  # the real size, not the preview's

    # The debug console shows a single exchange: it may still return up to 64 KB of body.
    debug = _ok(runtime, "debug/send", {"request": {"method": "GET", "path": "/blob?kb=300"}})
    assert debug["truncated"] is True and len(debug["body"]) == 65536
    assert debug["size"] == result["response"]["size"]

    # A result keeps the first 30 response headers; the debug console returns all of them.
    wide = _create_item(runtime, "响应头很多", "/headers?n=40")
    run_id = _item(
        runtime,
        "runs/start",
        {"projectVersionId": "v1", "itemIds": [wide["id"]], "environmentId": env["id"]},
    )["id"]
    row = _wait_run(runtime, run_id)["results"][0]
    assert len(row["response"]["headers"]) == 30
    # Six headers come from the server itself (Server, Date, Content-Type, …), then the extras.
    assert "X-R-000" in row["response"]["headers"] and "X-R-023" in row["response"]["headers"]
    assert "X-R-024" not in row["response"]["headers"]
    debug = _ok(runtime, "debug/send", {"request": {"method": "GET", "path": "/headers?n=40"}})
    assert len(debug["headers"]) > 30 and "X-R-039" in debug["headers"]

# ======================================================================
# the worker as the host runs it
# ======================================================================


def test_worker_protocol_loop_speaks_json_rpc_over_utf8(tmp_path: Path) -> None:
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if key in os.environ}
    env.update(
        {
            "WHARTTEST_PLUGIN_DATA_DIR": str(tmp_path / "data"),
            "PYTHONPATH": str(PLUGIN_DIR),
            "PYTHONDONTWRITEBYTECODE": "1",
            # The host injects the per-plugin seal key into every T1 worker (WHTEST-827); this
            # direct spawn mirrors that, otherwise new secret writes would fail closed.
            "WHARTTEST_PLUGIN_SEAL_KEY": base64.b64encode(os.urandom(32)).decode("ascii"),
        }
    )
    process = subprocess.Popen(
        [sys.executable, "-u", "backend/worker.py"],
        cwd=str(PLUGIN_DIR),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    counter = iter(range(1, 100))

    def rpc(method: str, params: dict[str, Any] | None = None, *, raw: str | None = None) -> dict[str, Any]:
        assert process.stdin is not None and process.stdout is not None
        line = raw if raw is not None else json.dumps(
            {"jsonrpc": "2.0", "id": next(counter), "method": method, "params": params or {}},
            ensure_ascii=False,
        )
        process.stdin.write(line + "\n")
        process.stdin.flush()
        return json.loads(process.stdout.readline())

    try:
        hello = rpc("hello", {"protocolVersion": "wharttest.rpc/1", "capabilityToken": "tok-1"})
        assert hello["result"]["status"] == "accept"
        assert hello["result"]["pluginVersion"] == "0.6.0"
        assert hello["result"]["methods"] == ["hello", "health", "invoke", "renew", "shutdown", "notifications/drain"]
        assert rpc("hello", {"protocolVersion": "wharttest.rpc/9"})["result"]["status"] == "deny"
        health = rpc("health")
        assert health["result"]["ok"] is True and health["result"]["hasToken"] is True
        assert rpc("renew", {"capabilityToken": "tok-2"})["result"] == {"ok": True, "renewed": True}
        assert rpc("", raw="{not json")["error"]["code"] == -32700
        assert rpc("no/such/method")["error"]["code"] == -32601

        empty_status = {
            "ok": True, "hasVersion": False, "versionScope": "all",
            "counts": {"apis": 0, "tests": 0, "scenarios": 0, "models": 0, "environments": 0, "runs": 0, "suites": 0},
            "lastRun": None, "defaultEnvironmentId": None, "activeRunId": None,
        }
        status = rpc("invoke", {"action": "/STATUS/", "payload": {}, "tenant": "t-1"})
        assert status["result"] == empty_status  # a liveness probe; the action is normalised
        host = {"tenantId": "t-1", "projectId": "p-sub", "userId": "u-1", "userDisplayName": "张三"}
        unknown = rpc("invoke", {"action": "does-not/exist", "payload": {"_host": host}})
        assert unknown["error"]["code"] == -32601
        no_project = rpc("invoke", {"action": "tests/list", "payload": {}})
        assert no_project["result"] == {
            "ok": False, "code": "project_required", "message": "缺少有效的项目上下文。",
        }

        created = rpc(
            "invoke",
            {
                "action": "environments/create",
                "payload": {
                    "_host": host,
                    "name": "测试环境 · 本机",
                    "baseUrl": "http://127.0.0.1:8080",
                    "variables": [{"key": "token", "value": "s3cret-value", "secret": True}],
                },
            },
        )["result"]
        item = created["item"]
        assert created["ok"] is True
        assert item["name"] == "测试环境 · 本机"  # non-ASCII text survives both pipes
        assert item["variables"] == [{"key": "token", "value": MASK, "secret": True, "hasValue": True}]
        listed = rpc("invoke", {"action": "environments/list", "payload": {"_host": host}})["result"]
        assert [entry["id"] for entry in listed["items"]] == [item["id"]]
        other = rpc("invoke", {"action": "environments/list", "payload": {"_host": {**host, "projectId": "p-other"}}})
        assert other["result"]["items"] == []

        assert rpc("shutdown")["result"] == {"ok": True}
        assert process.wait(timeout=15) == 0
        assert (tmp_path / "data" / "api_testing.sqlite3").is_file()
        # stdout carried nothing but JSON-RPC frames and a clean run writes no log lines.
        assert process.stderr is not None and process.stderr.read() == ""
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def test_scenario_case_link_cross_table_and_clone(
    at: SimpleNamespace, runtime: Any
) -> None:
    """A test case is one executable unit: scenario OR test item, and versions never share it."""
    api = _item(
        runtime,
        "apis/create",
        {
            "projectVersionId": "v1",
            "name": "登录",
            "method": "POST",
            "path": "/api/login",
            "params": [{"name": "username", "in": "body", "required": True}],
        },
    )
    first = _create_item(runtime, "登录成功", "/api/login", method="POST", apiId=api["id"])
    second = _create_item(runtime, "当前用户", "/api/me", apiId=api["id"])
    snapshot = {
        "id": "tc-scn-1",
        "code": "TC-1000",
        "title": "登录并查询当前用户",
        "module": "认证",
        "priority": "p0",
        "status": "approved",
    }
    scenario = _item(
        runtime,
        "scenarios/create",
        {"projectVersionId": "v1", "testCase": snapshot, "itemIds": [first["id"], second["id"]]},
    )
    assert scenario["linked"] is True and scenario["code"].startswith("SC-")
    assert scenario["name"] == "登录并查询当前用户"
    assert scenario["testCase"] == {**snapshot, "priority": "P0"}
    assert scenario["stepCount"] == 2
    listed = _ok(runtime, "scenarios/list", {"projectVersionId": "v1"})["items"][0]
    assert listed["linked"] is True and listed["testCase"]["code"] == "TC-1000"

    # The same case cannot also link to a test item, nor to a second scenario.
    assert _invoke(
        runtime,
        "tests/create",
        {"projectVersionId": "v1", "testCase": snapshot, "apiId": api["id"], "request": {}},
    )["code"] == "test_case_already_linked"
    assert _invoke(
        runtime,
        "scenarios/create",
        {"projectVersionId": "v1", "testCase": snapshot, "itemIds": [first["id"]]},
    )["code"] == "test_case_already_linked"
    # And an item-linked case cannot be linked to a scenario either.
    other = {"id": "tc-scn-2", "code": "TC-1001", "title": "单步用例", "priority": "P1", "status": "pending"}
    _item(runtime, "tests/create", {"projectVersionId": "v1", "testCase": other, "apiId": api["id"], "request": {}})
    assert _invoke(
        runtime,
        "scenarios/create",
        {"projectVersionId": "v1", "testCase": other, "itemIds": [first["id"]]},
    )["code"] == "test_case_already_linked"

    # A linked scenario follows the snapshot title; steps stay editable, the link does not.
    assert _invoke(
        runtime, "scenarios/update", {"id": scenario["id"], "name": "改名"}
    )["code"] == "invalid_input"
    edited = _item(
        runtime, "scenarios/update", {"id": scenario["id"], "itemIds": [first["id"]]}
    )
    assert edited["testCase"]["id"] == "tc-scn-1" and edited["stepCount"] == 1
    assert set(_ok(runtime, "tests/linked-case-ids")["ids"]) == {"tc-scn-1", "tc-scn-2"}

    # Unlinking keeps the snapshot title as a standalone name; a second unlink is refused.
    unlinked = _item(runtime, "scenarios/unlink", {"id": scenario["id"]})
    assert unlinked["linked"] is False and unlinked["testCase"] is None
    assert unlinked["name"] == "登录并查询当前用户"
    assert _invoke(runtime, "scenarios/unlink", {"id": scenario["id"]})["code"] == "invalid_input"
    renamed = _item(runtime, "scenarios/update", {"id": scenario["id"], "name": "独立场景"})
    assert renamed["name"] == "独立场景"

    # Copying a version carries scenarios but never the case snapshot.
    _item(runtime, "scenarios/update", {"id": scenario["id"], "testCase": snapshot})
    cloned = _ok(
        runtime,
        "library/clone-from-version",
        {"fromVersionId": "v1", "projectVersionId": "v2"},
    )
    assert cloned["scenarios"] == 1
    clone = _ok(runtime, "scenarios/list", {"projectVersionId": "v2"})["items"][0]
    assert clone["linked"] is False and clone["testCase"] is None
    assert clone["name"] == "登录并查询当前用户"


def _notify_case_changes(runtime: Any, changes: Any, **scope: str) -> dict[str, Any]:
    return _invoke(runtime, "links/notify-case-change", {"changes": changes}, **scope)


def _linked_scenario(
    runtime: Any, version: str, case: dict[str, Any], item_ids: list[str] | None = None, **scope: str
) -> dict[str, Any]:
    return _item(
        runtime,
        "scenarios/create",
        {"projectVersionId": version, "testCase": case, "itemIds": item_ids or []},
        **scope,
    )


def _case_change(runtime: Any, action: str, row_id: str, **scope: str) -> Any:
    return _item(runtime, action, {"id": row_id}, **scope)["testCase"].get("change")


_CASE_A = {
    "id": "tc-a",
    "code": "TC-0001",
    "title": "登录成功",
    "module": "认证",
    "priority": "P1",
    "status": "approved",
}
_CASE_B = {"id": "tc-b", "code": "TC-0002", "title": "查询当前用户", "priority": "P2", "status": "pending"}


def test_case_change_notification_marks_every_link_of_the_project(
    at: SimpleNamespace, runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """links/notify-case-change: the Test Cases plugin reports deleted / changed cases.

    A case is linked by at most one row per project (a scenario OR a test item, in any version):
    that row is marked, the same case id in another project is not touched. A change to what the
    row was built from raises the `changed` mark; a new module or priority alone only refreshes
    the snapshot; `deleted` wins over a later `changed`.
    """
    clock = ["2026-12-11T10:00:00Z"]
    monkeypatch.setattr(at.store, "_utc_now", lambda: clock[0])

    def tick(second: int) -> str:
        clock[0] = f"2026-12-11T10:00:{second:02d}Z"
        return clock[0]

    scenario = _linked_scenario(runtime, "v1", _CASE_A)
    foreign = _linked_scenario(runtime, "v1", _CASE_A, project="p-2")
    created_at = scenario["updatedAt"]

    # Only the module moved: the snapshot follows and the row counts as edited, nothing is marked.
    tick(5)
    res = _ok(
        runtime,
        "links/notify-case-change",
        {
            "changes": [
                {"id": "tc-a", "change": "changed", "fields": ["module"], "module": "账户"}
            ]
        },
        user="Zhang",
    )
    assert res["changes"] == [{"id": "tc-a", "change": "changed", "linked": False}]
    refreshed = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert refreshed["name"] == "登录成功"
    assert refreshed["updatedAt"] != created_at
    assert refreshed["testCase"] == {**_CASE_A, "module": "账户"}
    # The same case id in another project is not this project's link.
    assert _item(runtime, "scenarios/get", {"id": foreign["id"]}, project="p-2")["testCase"] == _CASE_A

    # Title + steps moved: the mark lands on the link, the name follows the title, and only
    # the provider's known field names are kept (duplicates and unknowns drop).
    tick(9)
    changed_at = clock[0]
    res = _ok(
        runtime,
        "links/notify-case-change",
        {
            "changes": [
                {
                    "id": "tc-a",
                    "change": "changed",
                    "fields": ["title", "steps", "not-a-field", "title"],
                    "title": "登录成功（改）",
                    "status": "pending",
                    "priority": "P9",  # not a priority: ignored, the stored one stays
                }
            ]
        },
        user="Zhang",
    )
    assert res["changes"] == [{"id": "tc-a", "change": "changed", "linked": True}]
    marked = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert marked["name"] == "登录成功（改）"
    assert marked["testCase"] == {
        **_CASE_A,
        "module": "账户",
        "title": "登录成功（改）",
        "status": "pending",
        "change": {"state": "changed", "at": changed_at, "fields": ["title", "steps"], "by": "Zhang"},
    }
    assert _item(runtime, "scenarios/get", {"id": foreign["id"]}, project="p-2")["testCase"] == _CASE_A

    # A later metadata-only change refreshes the snapshot but leaves the mark exactly as it was.
    tick(13)
    _ok(
        runtime,
        "links/notify-case-change",
        {"changes": [{"id": "tc-a", "change": "changed", "fields": ["priority"], "priority": "P0"}]},
    )
    kept = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert kept["testCase"]["priority"] == "P0"
    assert kept["testCase"]["change"] == {
        "state": "changed",
        "at": changed_at,
        "fields": ["title", "steps"],
        "by": "Zhang",
    }

    # Deleted: the last known name and snapshot are kept; the mark says who did it and when.
    tick(17)
    deleted_at = clock[0]
    res = _ok(
        runtime,
        "links/notify-case-change",
        {"changes": [{"id": "tc-a", "change": "deleted", "title": "ignored"}]},
        user="Li",
    )
    assert res["changes"] == [{"id": "tc-a", "change": "deleted", "linked": True}]
    gone = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert gone["name"] == "登录成功（改）"
    assert gone["testCase"] == {
        **marked["testCase"],
        "priority": "P0",
        "change": {"state": "deleted", "at": deleted_at, "fields": [], "by": "Li"},
    }
    # A deleted case does not come back: a `changed` that arrives afterwards is stale.
    tick(21)
    _ok(
        runtime,
        "links/notify-case-change",
        {"changes": [{"id": "tc-a", "change": "changed", "fields": ["steps"], "title": "迟到的通知"}]},
    )
    assert _item(runtime, "scenarios/get", {"id": scenario["id"]}) == gone
    assert _item(runtime, "scenarios/get", {"id": foreign["id"]}, project="p-2")["testCase"] == _CASE_A

    # The list views carry the mark next to the snapshot, and a test item link is marked the
    # same way. A notification that names no field is still a change (unknown is not "nothing
    # moved").
    _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "testCase": _CASE_B,
            "apiId": _seed_api(runtime, "单步接口", "/solo")["id"],
            "request": {},
        },
    )
    tick(25)
    res = _ok(runtime, "links/notify-case-change", {"changes": [{"id": "tc-b", "change": "changed"}]})
    assert res["changes"] == [{"id": "tc-b", "change": "changed", "linked": True}]
    listed = _ok(runtime, "tests/list", {"projectVersionId": "v1"})["items"][0]
    assert listed["testCase"]["change"] == {
        "state": "changed",
        "at": clock[0],
        "fields": [],
        "by": "Tester",
    }
    listed = _ok(runtime, "scenarios/list", {"projectVersionId": "v1"})["items"][0]
    assert listed["testCase"]["change"]["state"] == "deleted"
    assert listed["name"] == "登录成功（改）"


def test_saving_confirms_a_changed_mark_and_unlink_clears_every_mark(
    at: SimpleNamespace, runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving is the user's confirmation against the current case: a `changed` mark goes away.

    A `deleted` mark states a fact saving does not alter, so it survives every save of the same
    link and only goes away with the link itself (unlink, or a link to a different case).
    """
    clock = ["2026-12-11T11:00:00Z"]
    monkeypatch.setattr(at.store, "_utc_now", lambda: clock[0])
    step = _create_item(runtime, "登录", "/api/login", method="POST")
    scenario = _linked_scenario(runtime, "v1", _CASE_A, [step["id"]])
    item = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "testCase": _CASE_B,
            "apiId": _seed_api(runtime, "单步接口", "/solo")["id"],
            "request": {},
        },
    )
    _ok(
        runtime,
        "links/notify-case-change",
        {
            "changes": [
                {"id": "tc-a", "change": "changed", "fields": ["title"], "title": "登录成功（改）"},
                {"id": "tc-b", "change": "changed", "fields": ["preconditions", "steps"]},
            ]
        },
    )
    assert _case_change(runtime, "scenarios/get", scenario["id"])["state"] == "changed"
    assert _case_change(runtime, "tests/get", item["id"])["state"] == "changed"

    # 1. Saving the test item (its link is not even part of the edit) confirms its mark.
    clock[0] = "2026-12-11T11:00:05Z"
    saved = _item(
        runtime,
        "tests/update",
        {
            "id": item["id"],
            "assertions": [{"source": "status", "property": "", "operator": "eq", "value": "200"}],
        },
    )
    assert "change" not in saved["testCase"]
    assert saved["testCase"]["id"] == "tc-b" and saved["assertionCount"] == 1

    # 2. The page posts the linked case again whenever it saves the scenario. Whether it holds
    #    the marked snapshot or a stale pre-change one, the same case id confirms the mark.
    marked = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    clock[0] = "2026-12-11T11:00:09Z"
    saved = _item(
        runtime,
        "scenarios/update",
        {"id": scenario["id"], "testCase": marked["testCase"], "itemIds": [step["id"]]},
    )
    assert "change" not in saved["testCase"]
    assert saved["name"] == "登录成功（改）"
    _ok(
        runtime,
        "links/notify-case-change",
        {"changes": [{"id": "tc-a", "change": "changed", "fields": ["steps"]}]},
    )
    clock[0] = "2026-12-11T11:00:13Z"
    saved = _item(
        runtime,
        "scenarios/update",
        {"id": scenario["id"], "testCase": _CASE_A, "itemIds": [step["id"]]},
    )
    assert "change" not in saved["testCase"]
    assert saved["name"] == "登录成功"

    # 3. A test-item save that only acknowledges (no field of the row moved) does not bump its
    #    timestamp: the mark alone must not reorder the list.
    _ok(
        runtime,
        "links/notify-case-change",
        {"changes": [{"id": "tc-b", "change": "changed", "fields": ["steps"]}]},
    )
    marked_item = _item(runtime, "tests/get", {"id": item["id"]})
    assert marked_item["testCase"]["change"]["state"] == "changed"
    clock[0] = "2026-12-11T11:00:59Z"
    saved = _item(runtime, "tests/update", {"id": item["id"]})
    assert "change" not in saved["testCase"]
    assert saved["updatedAt"] == marked_item["updatedAt"]

    # 4. `deleted` survives the same saves that clear `changed`.
    _ok(
        runtime,
        "links/notify-case-change",
        {"changes": [{"id": "tc-a", "change": "deleted"}, {"id": "tc-b", "change": "deleted"}]},
    )
    saved = _item(
        runtime,
        "scenarios/update",
        {"id": scenario["id"], "testCase": _CASE_A, "itemIds": [step["id"]]},
    )
    assert saved["testCase"]["change"]["state"] == "deleted"
    saved = _item(runtime, "scenarios/update", {"id": scenario["id"], "description": "说明"})
    assert saved["testCase"]["change"]["state"] == "deleted"
    saved = _item(runtime, "tests/update", {"id": item["id"], "extracts": []})
    assert saved["testCase"]["change"]["state"] == "deleted"

    # 5. Linking a different case is a fresh link; unlinking drops the link and its mark.
    case_c = {"id": "tc-c", "code": "TC-0003", "title": "退出登录", "priority": "P0", "status": "approved"}
    saved = _item(
        runtime,
        "scenarios/update",
        {"id": scenario["id"], "testCase": case_c, "itemIds": [step["id"]]},
    )
    assert saved["testCase"] == {**case_c, "module": ""} and saved["name"] == "退出登录"
    unlinked = _item(runtime, "scenarios/unlink", {"id": scenario["id"]})
    assert unlinked["linked"] is False and unlinked["testCase"] is None
    assert unlinked["name"] == "退出登录"
    unlinked = _item(runtime, "tests/unlink", {"id": item["id"]})
    assert unlinked["linked"] is False and unlinked["testCase"] is None

    # A change reported after the link is gone has nothing to mark, and nothing resurrects.
    res = _ok(
        runtime,
        "links/notify-case-change",
        {"changes": [{"id": "tc-a", "change": "deleted"}]},
    )
    assert res["changes"] == [{"id": "tc-a", "change": "deleted", "linked": False}]
    assert _item(runtime, "scenarios/get", {"id": scenario["id"]})["testCase"] is None
    assert set(_ok(runtime, "tests/linked-case-ids")["ids"]) == set()


def test_case_change_notification_is_validated_before_anything_is_marked(
    at: SimpleNamespace, runtime: Any
) -> None:
    """The whole batch is validated first: a malformed entry never marks the entries before it."""
    scenario = _linked_scenario(runtime, "v1", _CASE_A)
    bad_batches = [
        None,
        [],
        "tc-a",
        ["tc-a"],
        [{"id": "tc-a"}],
        [{"change": "deleted"}],
        [{"id": "", "change": "deleted"}],
        [{"id": "tc-a\x01x", "change": "deleted"}],
        [{"id": "x" * 129, "change": "deleted"}],
        [{"id": "tc-a", "change": "renamed"}],
        # One good entry followed by a bad one: the good one must not be applied.
        [{"id": "tc-a", "change": "deleted"}, {"id": "tc-b", "change": "renamed"}],
        [{"id": f"tc-{index}", "change": "deleted"} for index in range(201)],
    ]
    for batch in bad_batches:
        assert _notify_case_changes(runtime, batch)["code"] == "invalid_input", batch
    assert _item(runtime, "scenarios/get", {"id": scenario["id"]})["testCase"] == _CASE_A

    # A repeated id keeps its last entry: the latest notification wins.
    res = _ok(
        runtime,
        "links/notify-case-change",
        {
            "changes": [
                {"id": "tc-a", "change": "changed", "fields": ["steps"]},
                {"id": "tc-a", "change": "deleted"},
            ]
        },
    )
    assert res["changes"] == [{"id": "tc-a", "change": "deleted", "linked": True}]
    assert _case_change(runtime, "scenarios/get", scenario["id"])["state"] == "deleted"

    # Every field name the provider may send is kept (the mark shows them to the user).
    unlinked = _item(runtime, "scenarios/unlink", {"id": scenario["id"]})
    assert unlinked["testCase"] is None
    _linked_scenario(runtime, "v2", _CASE_A)
    _ok(
        runtime,
        "links/notify-case-change",
        {
            "changes": [
                {
                    "id": "tc-a",
                    "change": "changed",
                    "fields": [
                        "title",
                        "module",
                        "priority",
                        "preconditions",
                        "steps",
                        "requirementIds",
                        "tags",
                        "remark",
                    ],
                }
            ]
        },
    )
    listed = _ok(runtime, "scenarios/list", {"projectVersionId": "v2"})["items"][0]
    assert listed["testCase"]["change"]["fields"] == [
        "title",
        "module",
        "priority",
        "preconditions",
        "steps",
        "requirementIds",
        "tags",
        "remark",
    ]


def test_case_change_mark_survives_a_damaged_snapshot_row_and_stays_out_of_version_copies(
    at: SimpleNamespace, runtime: Any
) -> None:
    """The mark lives in the snapshot column: reading never fails on a damaged one, a snapshot
    that does not describe its own link is left alone, and a version copy starts unmarked."""
    scenario = _linked_scenario(runtime, "v1", _CASE_A)

    # A row whose snapshot names another case is not this case's link: repairing it is not the
    # notification's job (guessing a title could overwrite a real one).
    with runtime.store._session() as conn:
        conn.execute(
            "UPDATE scenarios SET test_case_json = ? WHERE id = ?",
            (json.dumps({**_CASE_B, "id": "tc-someone-else"}), scenario["id"]),
        )
    res = _ok(runtime, "links/notify-case-change", {"changes": [{"id": "tc-a", "change": "deleted"}]})
    assert res["changes"] == [{"id": "tc-a", "change": "deleted", "linked": False}]
    damaged = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert damaged["testCase"]["id"] == "tc-someone-else" and "change" not in damaged["testCase"]

    # A corrupt mark member is dropped on read instead of making the row unreadable.
    with runtime.store._session() as conn:
        conn.execute(
            "UPDATE scenarios SET test_case_json = ? WHERE id = ?",
            (json.dumps({**_CASE_A, "change": {"state": "vanished"}}), scenario["id"]),
        )
    assert _item(runtime, "scenarios/get", {"id": scenario["id"]})["testCase"] == _CASE_A

    # A marked scenario copies as a standalone one: no snapshot, no mark.
    case_d = {"id": "tc-d", "code": "TC-0004", "title": "刷新令牌", "priority": "P1", "status": "approved"}
    marked = _linked_scenario(runtime, "v3", case_d)
    _ok(runtime, "links/notify-case-change", {"changes": [{"id": "tc-d", "change": "changed"}]})
    assert _case_change(runtime, "scenarios/get", marked["id"])["state"] == "changed"
    _ok(
        runtime,
        "library/clone-from-version",
        {"fromVersionId": "v3", "projectVersionId": "v9"},
    )
    clone = _ok(runtime, "scenarios/list", {"projectVersionId": "v9"})["items"][0]
    assert clone["linked"] is False and clone["testCase"] is None


# React 重写后，链接用例变更标记的行为钉子（deleted/changed 的配色与删除线、tooltip 的
# 变更字段 / 时间 / 操作人、未知状态不渲染、操作人按数据展示）迁到了前端 vitest：
# frontend/src/pages/api-testing/pins.test.tsx（对着 frontend/src/components/badges.tsx 的
# caseChangeOf / caseRefClass / caseChangeText / CaseChangeMark）。原用例里读 ui/ 源码文本的
# 结构钉子（tipRegion、bindTips 绑定顺序、style.css 选择器、scenarios.js/app.js 的调用点）
# 不再适用——这些结构由 React 组件与 antd 承担，不在 python 侧重钉。


def _ai_case(case_id: str = "tc-ai-1", code: str = "TC-2000") -> dict[str, Any]:
    return {
        "id": case_id,
        "code": code,
        "title": "登录并查询当前用户",
        "module": "认证",
        "priority": "P0",
        "status": "pending",
        "preconditions": "账号已注册",
        "steps": [
            {"action": "用正确账号密码登录", "expected": "返回 200 与 token"},
            {"action": "用 token 查询当前用户", "expected": "返回 200 与用户名"},
        ],
        "versionId": "v1",
    }


def _ai_api() -> dict[str, Any]:
    return {
        "id": "api-ai-1",
        "code": "API-1000",
        "name": "登录",
        "method": "POST",
        "path": "/api/login",
        "module": "认证",
        "summary": "账号密码登录",
        "description": "成功返回 token",
        "params": [
            {"name": "username", "in": "body", "required": True},
            {"name": "password", "in": "body", "required": True},
            {"name": "Authorization", "in": "header", "required": False, "example": "Bearer real"},
        ],
        "bodyExample": '{"username": "admin", "password": "plain"}',
        "contentType": "application/json",
    }


# The generation itself moved to tool mode: the model saves through the plugin's `aiTools`
# (manifest) instead of printing JSON to parse. Prompts, the tools, de-duplication, job
# bookkeeping and the runner driving a real batch live in tests/test_api_testing_ai_tools.py.


def test_ai_job_create_validates_versions_and_caps(
    at: SimpleNamespace, runtime: Any
) -> None:
    v1_api = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "v1", "method": "GET", "path": "/v1"},
    )
    v2_api = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v2", "name": "v2", "method": "GET", "path": "/v2"},
    )
    assert _invoke(
        runtime,
        "ai/job-create",
        {"mode": "apis", "apiIds": [v2_api["id"]], "projectVersionId": "v1"},
    )["code"] == "invalid_input"
    assert _invoke(
        runtime,
        "ai/job-create",
        {"mode": "cases", "apiIds": [v1_api["id"]], "cases": [], "projectVersionId": "v1"},
    )["code"] == "invalid_input"
    bad_version_case = {**_ai_case(), "versionId": "v2"}
    assert _invoke(
        runtime,
        "ai/job-create",
        {
            "mode": "cases",
            "apiIds": [v1_api["id"]],
            "cases": [bad_version_case],
            "projectVersionId": "v1",
        },
    )["code"] == "invalid_input"
    # 选择条数已不设上限：11 条照常建任务（由 store 分批、runner 按模型并发消化）。
    many = [_ai_case(case_id=f"tc-cap-{i}", code=f"TC-{i}") for i in range(11)]
    assert _invoke(
        runtime,
        "ai/job-create",
        {
            "mode": "cases",
            "apiIds": [v1_api["id"]],
            "cases": many,
            "projectVersionId": "v1",
        },
    ).get("ok") is True
    assert _invoke(
        runtime,
        "ai/job-create",
        {"mode": "nope", "apiIds": [v1_api["id"]], "projectVersionId": "v1"},
    )["code"] == "invalid_input"


def test_ai_batch_size_follows_the_host_prompt_budget(
    at: SimpleNamespace, runtime: Any
) -> None:
    """One case/API per batch (own model turn / AI chat session); prompts honour the host budget."""
    api = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "登录", "method": "POST", "path": "/api/login"},
    )
    cases = [_ai_case(case_id=f"tc-budget-{i}", code=f"TC-B{i}") for i in range(4)]
    host = {
        **_host(),
        "aiLimits": {
            "contextWindowTokens": 8192,
            "maxPromptChars": 9000,
            "maxSystemChars": 2000,
            "maxOutputTokens": 1024,
            "concurrency": 3,
        },
    }
    created = runtime.handle_invoke(
        "ai/job-create",
        {
            "mode": "cases",
            "apiIds": [api["id"]],
            "cases": cases,
            "projectVersionId": "v1",
            "language": "zh",
            "_host": host,
        },
    )
    assert created["ok"] is True, created
    job = created["job"]
    # One case per batch: four cases = four batches even when the prompt budget is small.
    assert job["progress"]["batchCount"] == 4
    assert job["concurrency"] == 3
    prep = runtime.handle_invoke(
        "ai/prepare-generate",
        {"jobId": job["id"], "batchIndex": 0, "projectVersionId": "v1", "_host": host},
    )
    assert prep["ok"] is True and len(prep["prompt"]) <= 9000

    # A large prompt budget does not re-group items into one session either.
    big_host = {
        **_host(),
        "aiLimits": {
            "contextWindowTokens": 128000,
            "maxPromptChars": 120000,
            "maxSystemChars": 8000,
            "maxOutputTokens": 8192,
            "concurrency": 3,
        },
    }
    regrouped = runtime.handle_invoke(
        "ai/job-create",
        {
            "mode": "cases",
            "apiIds": [api["id"]],
            "cases": cases,
            "projectVersionId": "v1",
            "language": "zh",
            "_host": big_host,
        },
    )
    assert regrouped["ok"] is True, regrouped
    assert regrouped["job"]["progress"]["batchCount"] == 4


# The job view under load (many units / refusals inside one RPC frame) and the tools the
# generation writes with are covered by tests/test_api_testing_ai_tools.py.


def test_manifest_and_handlers_match_the_contract(at: SimpleNamespace) -> None:
    manifest = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["id"] == PLUGIN_ID and manifest["tier"] == "T1"
    assert manifest["entry"]["transport"] == "jsonrpc" and manifest["entry"]["command"][-1] == "backend/worker.py"
    permissions = manifest["entry"]["actionPermissions"]
    assert set(permissions) == _CONTRACT_ACTIONS  # an undeclared action would need plugin.manage
    # 宿主工具（provider: host）的 action 只登记权限、没有 worker handler，不在 _HANDLERS 里
    assert set(at.worker._HANDLERS) == (_CONTRACT_ACTIONS | _INTERNAL_ACTIONS) - {
        "environment.set-variables"
    }
    for action in _CONTRACT_ACTIONS:
        if action == "environment.set-variables":
            # 宿主工具挂项目配置域的环境管理点（与项目配置页环境写路由同一点），在
            # 下面的 aiTools 段单独断言
            assert permissions[action] == "project.environment.manage"
            continue
        expected = "plugin.data.write" if action in _CONTRACT_WRITE_ACTIONS else "project.view"
        assert permissions[action] == expected, action
    assert permissions["debug/send"] == "plugin.data.write"
    # The runner drives the job through its own internal actions; the page never calls them.
    # Tool mode: the manifest names the plugin's own tools the job turn may call, and the
    # per-turn step budget; there is no parse / apply action any more.
    jobs = manifest["aiJobs"]
    assert jobs["driver"] == "server"
    # 覆盖要求不设条数上限，一批可能写出几十条接口用例：预算按契约上限给足。
    assert jobs["maxToolIters"] == 200
    assert set(jobs["tools"]) == {
        "list_apis", "get_api", "list_scenarios", "get_scenario",
        "list_test_items", "get_test_item", "get_environment",
        "run_cases", "get_run",
        "save_scenario", "save_test_item",
        "delete_scenario", "delete_test_item",
    }
    tools = {tool["name"]: tool for tool in manifest["aiTools"]}
    # Every parameter the worker reads is declared: list_test_items filters by module.
    assert "module" in tools["list_test_items"]["inputSchema"]["properties"]
    assert set(tools) == {
        "list_apis",
        "get_api",
        "list_scenarios",
        "get_scenario",
        "list_test_items",
        "get_test_item",
        "get_environment",
        "run_cases",
        "get_run",
        "set_environment_variables",
        "save_scenario",
        "save_test_item",
        "save_api",
        "list_runs",
        "delete_api",
        "delete_scenario",
        "delete_test_item",
    }
    for name, tool in tools.items():
        assert tool["description"] and tool["inputSchema"]["type"] == "object", name
        if name == "set_environment_variables":
            # 宿主工具（provider: host）：写路径在宿主（不在 worker._HANDLERS），权限挂项目
            # 配置域的环境管理点；由 resolve_bridge_job_tools 按发起人权限逐个附加，
            # 不进 aiJobs.tools 的全有全无预检。
            assert tool["provider"] == "host"
            assert tool["mode"] == "write"
            assert tool["action"] == "environment.set-variables"
            assert tool["action"] not in at.worker._HANDLERS
            assert permissions[tool["action"]] == "project.environment.manage"
            continue
        write = name.startswith(("save_", "delete_", "run_"))
        assert tool["mode"] == ("write" if write else "read"), name
        assert tool["action"] == f"ai/{name.replace('_', '-')}", name
        assert tool["action"] in at.worker._HANDLERS, name
        expected = "plugin.data.write" if write else "project.view"
        assert permissions[tool["action"]] == expected, name
    assert set(manifest["permissions"]) == {"project.view", "plugin.data.write"}
    # PyYAML is a declared dependency (WHTEST-838): the host provisions it into the shared
    # plugin venv on setup, instead of the import silently riding on the host venv.
    # regex is declared too (WHTEST-895): the assertion engine needs it, and when the
    # running interpreter lacks it the assertions fail closed instead of degrading.
    # cryptography is declared for the seal primitive (WHTEST-827): AES-256-GCM sealing
    # of secret values fails closed when the plugin venv lacks it.
    # quickjs-ng is declared for hook scripts: the sandbox engine is a plugin dependency, not
    # something the script hooks may assume rides on the host interpreter.
    assert manifest["requires"]["packages"] == [
        "PyYAML>=6.0",
        "regex>=2024.11.6",
        "cryptography>=44",
        "quickjs-ng>=0.18",
        "psycopg[binary]>=3.2",
        "PyMySQL>=1.1",
    ]


# React 重写后，接口树工具条（导入 / 导出 / 新建接口 / 新建目录 / 批量删除的图标按钮与
# i18n 提示）的 DOM 结构钉子不再适用——它们由 React 组件与 antd 承担。原页头「跳过 TLS 校验」
# 会话级开关已删（2026-12-17 挪到项目配置 › 环境统一管理）：调试与批量执行按宿主注入的环境字段
# 取用（上面两个 *_tls_skip_follows_environment 用例），URL 导入由页面带所选环境的字段（HTTP
# 契约不变：apis/import-preview-url 仍认 payload 里的 insecureSkipVerify）。


# WHTEST-1103（URL 导入失败的具体原因要能到达页面：zh 原样展示 worker 的消息、en 按已知原因
# 映射、通用兜底不再怪出网白名单）已随 React 重写迁到前端 vitest：
# frontend/src/i18n/parity.test.ts（对照 frontend/src/i18n/{zh,en}.ts 的 fetchFailedDetail 与
# errorCodes.fetch_failed）。原用例 require ui/i18n.js 的 node 脚本随之删除。


def test_ai_reject_reason_copy_covers_every_code(at: SimpleNamespace) -> None:
    """Every reason a save can be refused for is a code the store really raises (WHTEST-1337,
    tool mode).

    The zh / en labels for ``aiRejectReasons`` (and the absence of one-shot pipeline leftovers)
    are pinned against the same literal set in the frontend vitest suite
    (frontend/src/i18n/parity.test.ts) after the React rewrite replaced the vanilla ui/i18n.js.
    """
    reasons = set(at.worker._REFUSAL_REASONS)
    assert reasons == {
        "duplicate_scenario",
        "duplicate_item",
        "duplicate_name",
        "test_case_already_linked",
    }
    raised = set()
    for node in ast.walk(ast.parse((PLUGIN_DIR / "backend" / "store.py").read_text(encoding="utf-8"))):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "StoreError"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            raised.add(node.args[0].value)
    assert reasons <= raised, sorted(reasons - raised)


def test_human_facing_errors_do_not_echo_internal_ids() -> None:
    """面向人的错误消息不得内插内部 id（WHTEST-2359 同类病灶的防回归扫描）。

    测试套件跨版本执行（WHTEST-2359）与接口用例跨版本绑定先后都把 ``api-xxxx`` 这样的
    内部 id 原样吐给过用户：此扫描钉住「面向人的 StoreError / bad() 消息不内插 id 形变量」。
    AI 工具 save_item / save_scenario 的校验错误回给模型自纠错、回显 id 反而有用，按函数名豁免。
    """
    allowed_functions = {"save_test_item", "save_scenario"}
    id_like = re.compile(r"^(id|[a-z][a-z0-9_]*_id_?)$", re.IGNORECASE)

    def echoed_ids(node: ast.AST) -> list[str]:
        found: list[str] = []
        for sub in ast.walk(node):
            if not isinstance(sub, ast.FormattedValue):
                continue
            target = sub.value
            if isinstance(target, ast.Subscript):
                target = target.value
            if isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute):
                target = target.func.value
                if isinstance(target, ast.Subscript):
                    target = target.value
            if isinstance(target, ast.Name) and id_like.match(target.id):
                found.append(target.id)
        return found

    offenders: list[str] = []
    for path in sorted((PLUGIN_DIR / "backend").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = (
            n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        )
        for fn in functions:
            if fn.name in allowed_functions:
                continue
            for node in ast.walk(fn):
                exc = node.exc if isinstance(node, ast.Raise) else None
                if isinstance(exc, ast.Call):
                    name = getattr(exc.func, "id", getattr(exc.func, "attr", ""))
                    if name.endswith(("Error", "Exception")) and any(
                        isinstance(arg, ast.JoinedStr) and echoed_ids(arg) for arg in exc.args
                    ):
                        offenders.append(f"{path.name}:{node.lineno} raise {name}")
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "bad"
                    and any(
                        isinstance(arg, ast.JoinedStr) and echoed_ids(arg) for arg in node.args
                    )
                ):
                    offenders.append(f"{path.name}:{node.lineno} bad()")
    assert offenders == [], offenders


def test_missing_suite_refs_and_run_items_name_based_errors(at: SimpleNamespace, runtime: Any) -> None:
    """套件引用与执行入口的存在性校验提示带名字 / 不回显内部 id（WHTEST-2359 同口径）。"""
    v1_case = _create_item(runtime, "登录用例", "/x")
    # 套件引用其他版本的接口用例：提示带用例名。
    res = _invoke(
        runtime,
        "suites/create",
        {"projectVersionId": "v2", "name": "v2 套件", "itemIds": [v1_case["id"]]},
    )
    assert res["ok"] is False and res["code"] == "not_found"
    assert res["message"] == "接口用例「登录用例」属于其他项目版本，套件只能引用同一版本的接口用例。"
    # 引用彻底不存在的行：通用提示，同样不带 id。
    res = _invoke(
        runtime, "suites/create", {"projectVersionId": "v1", "name": "v1 套件", "scenarioIds": ["scn-x"]}
    )
    assert res["code"] == "not_found"
    assert res["message"] == "套件引用的场景用例不存在或已被删除，请重新选择。"
    # 执行入口引用不存在的行：提示刷新，不带 id（场景在环境选择之前判，无需环境）。
    res = _invoke(runtime, "runs/start", {"projectVersionId": "v1", "scenarioIds": ["scn-x"]})
    assert res["code"] == "not_found"
    assert res["message"] == "场景用例不存在或已被删除，请刷新后重试。"
    env = _seed_environment(runtime, "http://127.0.0.1:1")
    res = _invoke(
        runtime, "runs/start", {"projectVersionId": "v1", "itemIds": ["test-x"], "environmentId": env["id"]}
    )
    assert res["code"] == "not_found"
    assert res["message"] == "接口用例不存在或已被删除，请刷新后重试。"


def test_manifest_interop_declarations() -> None:
    """Exports must parse under the real contract model and map onto registered view actions
    (docs/PLUGIN-INTEROP-CONTRACT.md). The plugin exports its own domain and optionally consumes
    the Test Cases plugin's ``cases.list@1`` to link a case snapshot to an API test item."""
    from wharttest_contracts.manifest import PluginManifest

    manifest = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    model = PluginManifest.model_validate(manifest)

    # The Test Cases link is optional: no hard dependency, four declared weak consumers (the
    # picker list, the case detail used by AI generation, requirements.coords@1 for grouping
    # candidates by document / module when snapshots lack coordinates or the requirement moved,
    # and documents.list@1 as the name source of truth for those group names — id-only snapshots
    # resolve through the catalog's current document / module names).
    assert not model.consumes
    assert len(model.optional_consumes) == 4
    consumes = {
        (c.plugin_id, c.export, c.mode): c for c in model.optional_consumes
    }
    assert set(consumes) == {
        ("com.wharttest.test-cases", "cases.list@1", "read"),
        ("com.wharttest.test-cases", "cases.get@1", "read"),
        ("com.wharttest.requirements", "requirements.coords@1", "read"),
        ("com.wharttest.requirements", "documents.list@1", "read"),
    }
    for consume in consumes.values():
        assert consume.reason and consume.reason_en
        # The generation turn and the conversation it is recorded in may call the Test Cases
        # plugin's read-only `aiTools` (find a case by code, read it in full); the coords lookup
        # is a plain page-side read and exposes no AI tools.
        expected_ai_tools = consume.plugin_id == "com.wharttest.test-cases"
        assert consume.ai_tools is expected_ai_tools

    exports = {exp.name: exp for exp in model.exports}
    assert set(exports) == {
        "apis.list@1",
        "tests.list@1",
        "scenarios.list@1",
        "runs.list@1",
        "suites.list@1",
        "links.notify_change@1",
    }
    permissions = manifest["entry"]["actionPermissions"]
    for name in ("apis.list@1", "tests.list@1", "scenarios.list@1", "runs.list@1", "suites.list@1"):
        exp = exports[name]
        assert exp.kind == "data" and exp.mode == "read"
        assert exp.permission == "project.view" and exp.scope == "project"
        assert permissions[exp.action] == "project.view"
        assert exp.title_en and exp.description_en, f"{name} is missing English copy"
        assert exp.input_schema.get("type") == "object" and exp.output_schema.get("type") == "object"

    # links.notify_change@1 is the one write action: the Test Cases plugin reports deleted /
    # changed cases and this plugin marks the test items / scenarios that link them.
    notify = exports["links.notify_change@1"]
    assert notify.kind == "action" and notify.mode == "write"
    assert notify.action == "links/notify-case-change" and notify.scope == "project"
    assert notify.permission == "plugin.data.write"
    assert permissions[notify.action] == "plugin.data.write"
    assert notify.title_en and notify.description_en
    entry_fields = notify.input_schema["properties"]["changes"]["items"]
    assert notify.input_schema["required"] == ["changes"]
    assert entry_fields["required"] == ["id", "change"]
    assert entry_fields["additionalProperties"] is False
    assert {"id", "change", "fields", "code", "title", "module", "priority", "status"} == set(
        entry_fields["properties"]
    )
    assert notify.output_schema["required"] == ["ok", "changes"]

    # tests.list@1 mirrors the tests/list contract: the filters the page and consumers rely on.
    tests_export = exports["tests.list@1"]
    assert tests_export.action == "tests/list" and tests_export.permission == "project.view"
    properties = tests_export.input_schema["properties"]
    assert {"projectVersionId", "keyword", "module", "linked", "apiId", "page", "pageSize"} <= set(properties)
    assert properties["linked"]["enum"] == ["linked", "local"]
    assert tests_export.output_schema["required"] == ["ok", "items", "total", "page", "pageSize"]
    assert "modules" in tests_export.output_schema["properties"]

    # The bridge client ships the interop helpers, so the allowlist declares both methods even
    # though the page only calls them when the provider is available; the gateway's
    # consume-declaration gate rejects anything not declared in consumes/optionalConsumes.
    allowlist = manifest["client"]["apiAllowlist"]
    assert "host.plugin.listAvailable" in allowlist and "host.plugin.call" in allowlist
    # AI 生成由页面直接创建服务端任务（系统执行会话），不再经 host.openChat 转交宿主对话。
    assert "host.openChat" not in allowlist


# ======================================================================
# end-to-end through the real host
# ======================================================================


def _bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[PlatformRuntime, TestClient, str, str, str]:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime(plugins_dir=tmp_path / "plugins", bundled_plugins_dir=REPO_ROOT / "bundled-plugins")
    assert PLUGIN_ID in rt.bundled_plugin_ids
    client = TestClient(create_app(rt, require_auth=True))
    client.__enter__()
    login = client.post("/api/v1/auth/login", json=_ADMIN_LOGIN)
    assert login.status_code == 200, login.text

    market = client.get("/api/v1/market/plugins?view=market")
    assert market.status_code == 200, market.text
    card = {item["pluginId"]: item for item in market.json()["items"]}[PLUGIN_ID]
    assert card["bundled"] is True and card["installed"] is True and card["enabled"] is True
    assert card["canUninstall"] is False
    refused = client.post(f"/api/v1/plugins/{PLUGIN_ID}/uninstall", json={"retention": "keep"})
    assert refused.status_code == 400 and refused.json()["code"] == "bundled_uninstall_forbidden"

    # This is the real proof that the manifest validates and the worker starts and handshakes.
    enabled = client.post(f"/api/v1/plugins/{PLUGIN_ID}/enable")
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["state"] == "active"

    project = client.post("/api/v1/projects", json={"name": "接口测试项目", "key": "api-e2e"})
    assert project.status_code == 200, project.text
    proj_id = project.json()["id"]
    assert client.post(f"/api/v1/projects/{proj_id}/select").status_code == 200
    # Fail-closed: until the project opts in, the host keeps a project-level plugin unreachable —
    # not even the liveness probe or a write gets through to the worker.
    base = f"/api/v1/x/{PLUGIN_ID}"
    locked = client.get(f"{base}/status")
    assert locked.status_code == 403 and locked.json()["code"] == "plugin_denied_by_project", locked.text
    locked_write = client.post(f"{base}/environments/create", json={"name": "x", "baseUrl": "http://127.0.0.1:1"})
    assert locked_write.status_code == 403 and locked_write.json()["code"] == "plugin_denied_by_project"
    # The opt-in itself. (The per-plugin endpoint only flips ``enabled``; ``access`` — full or
    # readonly — is set through the whole policy, as the requirements plugin test does.)
    # The outbound whitelist ships the loopback range too (WHTEST-826): debug/send and batch
    # runs talk to the local target server through the exact same injected policy path.
    policy = client.put(
        f"/api/v1/projects/{proj_id}/policy",
        json={
            "plugins": {"mode": "all", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}}},
            "outbound": {"allowedTargets": ["127.0.0.0/8", "::1", "localhost"]},
        },
    )
    assert policy.status_code == 200, policy.text
    opened = client.get(f"{base}/status")
    assert opened.status_code == 200 and opened.json()["ok"] is True, opened.text
    versions: list[str] = []
    for name in ("v1.0.0", "v2.0.0"):
        created = client.post(f"/api/v1/projects/{proj_id}/versions", json={"name": name})
        assert created.status_code == 201, created.text
        versions.append((created.json().get("item") or created.json())["id"])
    return rt, client, proj_id, versions[0], versions[1]


def _poll_run(client: TestClient, run_id: str, version_id: str) -> dict[str, Any]:
    state: dict[str, Any] = {}

    def _done() -> bool:
        resp = client.get(f"/api/v1/x/{PLUGIN_ID}/runs/get", params={"id": run_id, "projectVersionId": version_id})
        assert resp.status_code == 200, resp.text
        state["item"] = resp.json()["item"]
        return state["item"]["status"] in RUN_FINAL

    _wait_until(_done, timeout=30.0, interval=0.1)
    return state["item"]


def test_api_testing_plugin_e2e_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    rt, client, proj_id, v1, v2 = _bootstrap(tmp_path, monkeypatch)
    base = f"/api/v1/x/{PLUGIN_ID}"
    try:
        # The manifest's slots reach the composition (nav item, page route); the overview card
        # slot is retired — the overview draws metric charts in the base (前端插件契约 §4.2 / §9).
        composition = client.get("/api/ui/composition", params={"projectId": proj_id})
        assert composition.status_code == 200, composition.text
        slots = composition.json()["slots"]
        assert f"{PLUGIN_ID}.nav" in [slot["id"] for slot in slots.get("project.nav.item", [])]
        assert f"{PLUGIN_ID}.page" in [slot["id"] for slot in slots.get("project.page.route", [])]
        assert "project.overview.card" not in slots

        status = client.get(f"{base}/status", params={"projectVersionId": v1})
        assert status.status_code == 200, status.text
        body = status.json()
        assert body["ok"] is True and body["hasVersion"] is True and body["versionScope"] == "version"
        assert body["counts"] == {"apis": 0, "tests": 0, "scenarios": 0, "models": 0, "environments": 0, "runs": 0, "suites": 0}
        assert "casesByStatus" not in body
        assert body["lastRun"] is None and body["defaultEnvironmentId"] is None and body["activeRunId"] is None

        # ---- version-bound writes refuse to run without a version (HTTP 200, business error)
        for action, payload in (
            ("apis/create", {"name": "x", "method": "GET", "path": "/x"}),
            ("tests/create", {"name": "x", "request": {"method": "GET", "path": "/x"}}),
        ):
            no_version = client.post(f"{base}/{action}", json=payload)
            assert no_version.status_code == 200
            assert no_version.json() == {
                "ok": False, "code": "version_required", "message": "请先在顶栏选择或创建项目版本",
            }

        # ---- environments are project level
        created = client.post(
            f"{base}/environments/create",
            json={
                "name": "本机",
                "baseUrl": target,
                "variables": [{"key": "token", "value": "e2e-secret-token", "secret": True}, {"key": "page", "value": "1"}],
                "headers": [{"key": "Authorization", "value": "Bearer {{token}}"}],
            },
        ).json()
        env = created["item"]
        assert created["ok"] is True and env["isDefault"] is True
        assert env["variables"][0] == {"key": "token", "value": MASK, "secret": True, "hasValue": True}
        updated = client.post(
            f"{base}/environments/update",
            json={
                "id": env["id"],
                "name": "本机环境",
                "variables": [{"key": "token", "value": "", "secret": True}, {"key": "page", "value": "2"}],
            },
        ).json()["item"]
        assert updated["name"] == "本机环境"
        assert updated["variables"] == [
            {"key": "token", "value": MASK, "secret": True, "hasValue": True},
            {"key": "page", "value": "2", "secret": False},
        ]
        # The smoke finding, through the real worker: un-checking Secret in the environment
        # drawer and saving with the input empty must not hand the stored secret back in clear.
        unflagged = client.post(
            f"{base}/environments/update",
            json={
                "id": env["id"],
                "variables": [{"key": "token", "value": "", "secret": False}, {"key": "page", "value": "2"}],
            },
        ).json()["item"]
        assert unflagged["variables"] == [
            {"key": "token", "value": MASK, "secret": True, "hasValue": True},
            {"key": "page", "value": "2", "secret": False},
        ]
        assert "e2e-secret-token" not in json.dumps(unflagged)
        listed = client.get(f"{base}/environments/list")
        assert listed.status_code == 200 and [item["name"] for item in listed.json()["items"]] == ["本机环境"]
        fetched = client.get(f"{base}/environments/get", params={"id": env["id"]})
        assert fetched.status_code == 200 and "e2e-secret-token" not in fetched.text
        # WHTEST-827, end to end: the value the REAL worker stored (its seal key came from the
        # host's spawn injection) is ciphertext in the plugin's SQLite files, not plaintext.
        plugin_dbs = sorted((tmp_path / "plugin-data" / PLUGIN_ID).glob("api_testing.sqlite3*"))
        assert plugin_dbs, "plugin database not created"
        combined_db = b"".join(path.read_bytes() for path in plugin_dbs)
        assert b"e2e-secret-token" not in combined_db
        assert b"enc:v1:" in combined_db

        # ---- APIs: manual, imported, listed per version
        api = client.post(
            f"{base}/apis/create",
            json={"projectVersionId": v1, "name": "回显", "method": "GET", "path": "/echo", "module": "基础", "summary": "回显请求"},
        ).json()["item"]
        assert api["code"] == "API-0001" and api["versionId"] == v1
        preview = client.post(
            f"{base}/apis/import-preview",
            json={"name": "petstore.json", "contentBase64": _b64(json.dumps(_OPENAPI).encode())},
        ).json()
        assert preview["ok"] is True and len(preview["items"]) == 4
        applied = client.post(
            f"{base}/apis/apply-import",
            json={"projectVersionId": v1, "sourceName": "petstore.json", "items": preview["items"][:2]},
        ).json()
        assert applied["created"] == 2 and [item["code"] for item in applied["items"]] == ["API-0002", "API-0003"]
        listed = client.get(f"{base}/apis/list", params={"projectVersionId": v1}).json()
        assert listed["total"] == 3 and set(listed["modules"]) == {"基础", "Pets"}
        assert client.get(f"{base}/apis/list", params={"projectVersionId": v2}).json()["total"] == 0
        assert client.get(f"{base}/apis/get", params={"id": api["id"]}).json()["item"]["name"] == "回显"

        # ---- test items: standalone (bound to an API) and one linked to a test-case snapshot
        test_item = client.post(
            f"{base}/tests/create",
            json={
                "projectVersionId": v1,
                "name": "回显成功",
                "apiId": api["id"],
                "request": {
                    "method": "GET",
                    "path": "/echo",
                    "query": [{"key": "page", "value": "{{page}}"}],
                    "headers": [{"key": "Authorization", "value": "Bearer {{token}}"}],
                },
                "assertions": [
                    {"source": "status", "operator": "eq", "value": "200"},
                    {"source": "json", "property": "$.query.page", "operator": "eq", "value": "2"},
                    {"source": "header", "property": "X-Request-Id", "operator": "exists", "value": ""},
                    # Passes only if the request still went out with the stored secret above.
                    {"source": "json", "property": "$.headers.authorization", "operator": "eq", "value": "Bearer e2e-secret-token"},
                ],
                "extracts": [{"variable": "tok", "source": "json", "property": "$.token"}],
            },
        ).json()["item"]
        assert test_item["code"] == "" and test_item["linked"] is False and test_item["testCase"] is None
        assert test_item["api"]["code"] == "API-0001"

        def _test_item(name: str, path: str) -> dict[str, Any]:
            # 接口用例必须挂接口：夹具项统一挂到已有的「回显」接口（不新增接口，接口计数不变）。
            return client.post(
                f"{base}/tests/create",
                json={
                    "projectVersionId": v1,
                    "name": name,
                    "apiId": api["id"],
                    "request": {"method": "GET", "path": path},
                    "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
                },
            ).json()["item"]

        failing, slow = _test_item("必然失败", "/status/500"), _test_item("慢接口", "/slow?sec=0.8")
        # A login item: the target answers with a session, tokens and a password, and the item
        # itself sends a token in the query and a password in the body.
        login = client.post(
            f"{base}/tests/create",
            json={
                "projectVersionId": v1,
                "name": "登录",
                "apiId": api["id"],
                "request": {
                    "method": "POST",
                    "path": "/login",
                    "bodyType": "json",
                    "query": [{"key": "access_token", "value": QUERY_SECRET}],
                    "body": json.dumps({"username": "tester", "password": BODY_SECRET}),
                },
                "assertions": [
                    {"source": "json", "property": "$.session.role", "operator": "eq", "value": "admin"},
                    {"source": "json", "property": "$.session.sessionId", "operator": "exists", "value": ""},
                ],
                "extracts": [{"variable": "sid", "source": "json", "property": "$.session.sessionId"}],
            },
        ).json()["item"]
        assert login["code"] == "" and login["testCase"] is None

        # The page hands over the test case the user picked in the Test Cases plugin (same trust
        # model as that plugin's own requirement snapshots): the worker checks only the shape.
        snapshot = {
            "id": "tc-e2e-1", "code": "TC-0001", "title": "关联用例",
            "module": "认证", "priority": "P0", "status": "approved",
        }
        linked_response = client.post(
            f"{base}/tests/create",
            json={
                "projectVersionId": v1,
                "testCase": snapshot,
                "apiId": api["id"],
                "request": {"method": "GET", "path": "/echo"},
                "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
            },
        ).json()
        assert linked_response["ok"] is True, linked_response
        linked_item = linked_response["item"]
        assert linked_item["name"] == "关联用例" and linked_item["code"] == "TC-0001" and linked_item["linked"] is True
        assert linked_item["testCase"] == snapshot
        assert client.get(f"{base}/tests/linked-case-ids").json() == {"ok": True, "ids": ["tc-e2e-1"]}
        duplicate = client.post(
            f"{base}/tests/create",
            json={"projectVersionId": v1, "testCase": snapshot, "apiId": api["id"], "request": {}},
        ).json()
        assert duplicate["code"] == "test_case_already_linked"
        rename = client.post(f"{base}/tests/update", json={"id": linked_item["id"], "name": "改名"}).json()
        assert rename["code"] == "invalid_input" and "不能单独修改" in rename["message"]

        tests = client.get(f"{base}/tests/list", params={"projectVersionId": v1, "page": "1", "pageSize": "50"})
        assert tests.status_code == 200 and tests.json()["total"] == 5
        assert {(item["name"], item["assertionCount"]) for item in tests.json()["items"]} == {
            ("回显成功", 4), ("必然失败", 1), ("慢接口", 1), ("登录", 2), ("关联用例", 1),
        }
        assert client.get(f"{base}/tests/list", params={"projectVersionId": v2}).json()["total"] == 0
        assert client.get(f"{base}/tests/list").json()["total"] == 5  # all versions
        assert client.get(f"{base}/tests/list", params={"projectVersionId": v1, "linked": "linked"}).json()["total"] == 1
        assert client.get(f"{base}/tests/get", params={"id": test_item["id"]}).json()["item"]["request"]["headers"] == [
            {"key": "Authorization", "value": "Bearer {{token}}", "enabled": True}
        ]

        # ---- scenarios: steps are test items, in order
        scenario = client.post(
            f"{base}/scenarios/create",
            json={"projectVersionId": v1, "name": "冒烟", "itemIds": [test_item["id"], failing["id"]]},
        ).json()["item"]
        assert scenario["code"] == "SC-0001" and scenario["stepCount"] == 2
        detail = client.get(f"{base}/scenarios/get", params={"id": scenario["id"]}).json()["item"]
        assert [step["id"] for step in detail["items"]] == [test_item["id"], failing["id"]]
        assert [step["code"] for step in detail["items"]] == ["", ""]
        assert client.get(f"{base}/scenarios/list", params={"projectVersionId": v1}).json()["total"] == 1

        # ---- debug console really sends (and really redacts / blocks)
        debug = client.post(
            f"{base}/debug/send",
            json={"request": {"method": "POST", "path": "/echo", "bodyType": "json", "body": '{"a": 1}'}},
        ).json()
        assert debug["ok"] is True and debug["statusCode"] == 200
        assert json.loads(debug["body"])["body"] == '{"a": 1}'
        assert debug["request"]["headers"]["Authorization"] == MASK
        assert "e2e-secret-token" not in json.dumps(debug)
        blocked = client.post(
            f"{base}/debug/send",
            json={"request": {"method": "GET", "path": "http://169.254.169.254/latest/meta-data/"}},
        ).json()
        assert blocked["ok"] is False and blocked["code"] == "target_blocked"

        # ---- runs: start returns at once, the page polls runs/get until done
        started_at = time.perf_counter()
        started = client.post(
            f"{base}/runs/start",
            json={
                "projectVersionId": v1,
                "name": "冒烟执行",
                "itemIds": [test_item["id"], failing["id"], slow["id"], login["id"], linked_item["id"]],
                "scenarioIds": [scenario["id"]],
                "environmentId": env["id"],
            },
        ).json()
        assert started["ok"] is True, started
        assert started["item"]["status"] in ("queued", "running") and started["item"]["total"] == 6
        assert time.perf_counter() - started_at < 5  # the 0.8 s request is not awaited here
        run_id = started["item"]["id"]
        busy = client.post(f"{base}/runs/start", json={"projectVersionId": v1, "itemIds": [test_item["id"]]})
        assert busy.status_code == 200 and busy.json()["code"] == "run_in_progress"

        item = _poll_run(client, run_id, v1)
        assert item["status"] == "done"
        assert (item["total"], item["passed"], item["failed"], item["error"]) == (6, 4, 2, 0)
        results = {result["id"]: result for result in item["results"]}
        assert set(results) == {
            test_item["id"], failing["id"], slow["id"], login["id"], linked_item["id"], scenario["id"],
        }
        passed = results[test_item["id"]]
        assert passed["status"] == "passed" and passed["response"]["statusCode"] == 200
        assert passed["request"]["headers"]["Authorization"] == MASK
        echoed = json.loads(passed["response"]["body"])
        assert echoed["headers"]["authorization"] == MASK and echoed["query"]["page"] == "2"
        assert passed["extracts"] == [{"variable": "tok", "value": MASK}]  # path $.token: masked
        assert [row["success"] for row in passed["assertions"]] == [True] * 4
        # The login item went through the real worker: its verdicts come from the raw response,
        # while everything it received and sent is stored redacted.
        logged = results[login["id"]]
        assert logged["status"] == "passed"
        assert [row["success"] for row in logged["assertions"]] == [True, True]
        assert logged["assertions"][0]["actual"] == "admin" and logged["assertions"][1]["actual"] == MASK
        assert logged["extracts"] == [{"variable": "sid", "value": MASK}]
        assert json.loads(logged["response"]["body"])["session"] == {"sessionId": MASK, "role": "admin"}
        assert logged["request"]["query"] == f"access_token={MASK}"
        assert json.loads(logged["request"]["body"]) == {"username": "tester", "password": MASK}
        for secret in (*LOGIN_SECRETS, QUERY_SECRET, BODY_SECRET):
            assert secret not in json.dumps(item, ensure_ascii=False), secret
        assert results[failing["id"]]["status"] == "failed" and results[slow["id"]]["status"] == "passed"
        # A linked item executes like any other and reports the snapshot's code.
        linked_result = results[linked_item["id"]]
        assert linked_result["kind"] == "item" and linked_result["status"] == "passed"
        assert linked_result["code"] == "TC-0001" and linked_result["name"] == "关联用例"
        assert results[scenario["id"]]["kind"] == "scenario" and results[scenario["id"]]["status"] == "failed"
        assert [step["status"] for step in results[scenario["id"]]["steps"]] == ["passed", "failed"]
        assert all(step["kind"] == "item" for step in results[scenario["id"]]["steps"])
        assert "e2e-secret-token" not in json.dumps(item)

        runs = client.get(f"{base}/runs/list", params={"projectVersionId": v1}).json()
        assert runs["total"] == 1 and runs["items"][0]["environmentName"] == "本机环境"
        assert client.get(f"{base}/runs/list", params={"projectVersionId": v2}).json()["total"] == 0
        status = client.get(f"{base}/status", params={"projectVersionId": v1}).json()
        assert status["counts"] == {"apis": 3, "tests": 5, "scenarios": 1, "models": 0, "environments": 1, "runs": 1, "suites": 0}
        assert status["lastRun"]["id"] == run_id and status["lastRun"]["passRate"] == 67
        assert status["activeRunId"] is None and status["defaultEnvironmentId"] == env["id"]
        report = client.get(f"{base}/exports/run", params={"runId": run_id, "versionName": "v1.0.0"}).json()
        assert report["ok"] is True and report["mimeType"] == "text/html"
        report_html = base64.b64decode(report["contentBase64"]).decode("utf-8")
        assert "RUN-0001" in report_html and "v1.0.0" in report_html and "<script" not in report_html.lower()
        assert SESSION_ID not in report_html and BODY_SECRET not in report_html
        # The linked item shows its snapshot code; standalone items carry none.
        assert "TC-0001" in report_html
        # Every column of the result table carries its own heading (no stray "#" placeholder) ...
        assert (
            "<th>#</th><th>类型</th><th>方法</th><th>名称</th><th>结果</th><th>状态码</th><th>耗时</th>"
            "<th>断言</th>"
        ) in report_html
        # ... and the generation time is the local time with its offset, as the test-cases
        # plugin writes it (not a UTC stamp).
        generated = re.search(r"<dt>生成时间</dt><dd>(.*?)</dd>", report_html).group(1)
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \([+-]\d{4}\)", generated), generated
        local_now = datetime.now().astimezone()
        stamped = datetime.strptime(generated, "%Y-%m-%d %H:%M:%S (%z)")
        assert stamped.utcoffset() == local_now.utcoffset()
        assert abs((local_now - stamped).total_seconds()) < 600

        # ---- version isolation and carrying the library into a new version
        cloned = client.post(f"{base}/library/clone-from-version", json={"projectVersionId": v2, "fromVersionId": v1})
        assert cloned.status_code == 200 and cloned.json() == {"ok": True, "apis": 3, "tests": 5, "scenarios": 1, "models": 0}
        v2_tests = client.get(f"{base}/tests/list", params={"projectVersionId": v2}).json()
        assert v2_tests["total"] == 5
        # The linked item is copied as a standalone test item: the test case lives in its own
        # plugin and version, so the copy carries no snapshot and no code.
        v2_linked = next(entry for entry in v2_tests["items"] if entry["name"] == "关联用例")
        assert v2_linked["testCase"] is None and v2_linked["linked"] is False and v2_linked["code"] == ""
        again = client.post(f"{base}/library/clone-from-version", json={"projectVersionId": v2, "fromVersionId": v1})
        assert again.json()["code"] == "version_not_empty"

        # ---- a forged _host cannot move a call out of the current project
        forged_host = {"_host": {"tenantId": "t-1", "projectId": "other-project-999"}}
        forged_read = client.post(f"{base}/apis/list", json=forged_host).json()
        assert forged_read["ok"] is True and forged_read["total"] == 6  # 3 per version, all in THIS project
        forged_write = client.post(
            f"{base}/tests/create",
            json={
                **forged_host,
                "projectVersionId": v1,
                "name": "伪造来源",
                "apiId": api["id"],
                "request": {"method": "GET", "path": "/x"},
            },
        ).json()
        assert forged_write["ok"] is True
        assert client.get(f"{base}/tests/list", params={"projectVersionId": v1}).json()["total"] == 6

        # ---- an unknown action is a JSON-RPC -32601; the host surfaces it as a 502
        unknown = client.get(f"{base}/no/such-action")
        assert unknown.status_code == 502 and unknown.json()["code"] == "rpc_-32601"

        # ---- disabling stops the plugin for this deployment only
        disabled = client.post(f"/api/v1/plugins/{PLUGIN_ID}/disable")
        assert disabled.status_code == 200 and disabled.json()["state"] == "disabled"
        assert client.get(f"{base}/status").status_code == 404
    finally:
        client.__exit__(None, None, None)
    assert rt is not None


def test_api_testing_plugin_e2e_outbound_whitelist_gates_the_send_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """WHTEST-826：出网默认拒绝，白名单只来自服务端项目策略，伪造 _host 不起作用。"""
    _rt, client, proj_id, v1, _v2 = _bootstrap(tmp_path, monkeypatch)
    base = f"/api/v1/x/{PLUGIN_ID}"

    def _debug() -> dict[str, Any]:
        return client.post(f"{base}/debug/send", json={"request": {"method": "GET", "path": "/echo"}}).json()

    def _put_policy(outbound: dict[str, Any]):
        # PUT /policy replaces the whole document (the drawer always sends the full policy),
        # so every write here carries the plugin opt-in alongside the outbound section.
        return client.put(
            f"/api/v1/projects/{proj_id}/policy",
            json={
                "plugins": {"mode": "all", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": "full"}}},
                "outbound": outbound,
            },
        )

    try:
        client.post(f"{base}/environments/create", json={"name": "本机", "baseUrl": target}).json()["item"]

        # The bootstrap whitelist covers the loopback range: the send goes through, which is the
        # end-to-end proof that the host injected the policy into _host and the guard used it.
        through = _debug()
        assert through["ok"] is True and through["statusCode"] == 200, through

        # URL import takes the same guarded path as a send — through the real host and worker.
        def _import_url() -> dict[str, Any]:
            return client.post(
                f"{base}/apis/import-preview-url",
                json={"url": f"{target}/openapi.json", "projectVersionId": v1},
            ).json()

        imported = _import_url()
        assert imported["ok"] is True and imported["itemsTotal"] == 4, imported

        # Shrink the whitelist to an unrelated CIDR: the same request is now refused, and the
        # message tells the admin what to do.
        shrunk = _put_policy({"allowedTargets": ["10.0.0.0/8"]})
        assert shrunk.status_code == 200, shrunk.text
        refused = _debug()
        assert refused["ok"] is False and refused["code"] == "target_not_allowed", refused
        assert "白名单" in refused["message"]
        refused_import = _import_url()
        assert refused_import["ok"] is False and refused_import["code"] == "target_not_allowed", refused_import

        # A forged _host with a permissive outboundTargets must NOT open the net: the host strips
        # the whole _host key and re-injects the policy's (non-covering) whitelist.
        forged = client.post(
            f"{base}/debug/send",
            json={
                "_host": {
                    "tenantId": "t-1",
                    "projectId": proj_id,
                    "userId": "u-admin",
                    "userDisplayName": "admin",
                    "outboundTargets": ["0.0.0.0/0", "::/0"],
                },
                "request": {"method": "GET", "path": "/echo"},
            },
        ).json()
        assert forged["ok"] is False and forged["code"] == "target_not_allowed", forged

        # Empty whitelist denies everything, even the addresses the plugin itself runs on.
        emptied = _put_policy({"allowedTargets": []})
        assert emptied.status_code == 200, emptied.text
        denied = _debug()
        assert denied["ok"] is False and denied["code"] == "target_not_allowed", denied
        assert "尚未配置" in denied["message"]

        # Malformed entries are refused at write time with a typed error the UI maps bilingually.
        bad = _put_policy({"allowedTargets": ["10.0.0.0/8 open"]})
        assert bad.status_code == 400 and bad.json()["code"] == "outbound_target_invalid", bad.text
    finally:
        client.__exit__(None, None, None)


def test_api_testing_plugin_e2e_readonly_policy_and_readonly_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    _rt, client, proj_id, v1, _v2 = _bootstrap(tmp_path, monkeypatch)
    base = f"/api/v1/x/{PLUGIN_ID}"
    try:
        env = client.post(f"{base}/environments/create", json={"name": "本机", "baseUrl": target}).json()["item"]
        api = client.post(
            f"{base}/apis/create", json={"projectVersionId": v1, "name": "回显", "method": "GET", "path": "/echo"}
        ).json()["item"]
        test_item = client.post(
            f"{base}/tests/create",
            json={
                "projectVersionId": v1,
                "name": "回显成功",
                "apiId": api["id"],
                "request": {"method": "GET", "path": "/echo"},
                "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
            },
        ).json()["item"]

        def _policy(access: str) -> None:
            resp = client.put(
                f"/api/v1/projects/{proj_id}/policy",
                json={
                    "plugins": {"mode": "all", "pluginRules": {PLUGIN_ID: {"enabled": True, "access": access}}},
                    "outbound": {"allowedTargets": list(LOCAL_ALLOWLIST)},
                },
            )
            assert resp.status_code == 200, resp.text

        # The project grants read-only use of the plugin (WHTEST-1470：读写档位下线——legacy
        # readonly 收敛为 full)：非 GET 调用不再被策略拦成 403，而是真正执行（业务校验错误
        # 如实返回，例如缺项目版本的 version_required）。
        _policy("readonly")
        assert client.get(f"{base}/apis/list", params={"projectVersionId": v1}).status_code == 200
        assert client.get(f"{base}/status", params={"projectVersionId": v1}).json()["ok"] is True
        for action, payload in (
            ("tests/create", {}),
            ("debug/send", {"request": {"method": "GET", "path": "/echo"}}),
            ("apis/import-preview", {"name": "x.json", "contentBase64": _b64(b"{}")}),
            ("apis/import-preview-url", {"url": f"{target}/openapi.json"}),
        ):
            refused = client.post(f"{base}/{action}", json=payload)
            assert not (
                refused.status_code == 403 and refused.json()["code"] == "plugin_readonly_in_project"
            ), (action, refused.text)
        version_required = client.post(f"{base}/tests/create", json={})
        # worker 的业务校验错误经桥以 200 + ok:false 形态透传（不是 403 readonly）。
        assert version_required.json()["code"] == "version_required", version_required.text
        assert client.get(f"{base}/tests/list", params={"projectVersionId": v1}).json()["total"] == 1
        _policy("full")

        # A member whose role only has project.view can read everything and write nothing.
        role = client.post("/api/v1/roles", json={"name": "接口只读", "code": "at_viewer", "permissions": ["project.view"]})
        assert role.status_code == 200, role.text
        invited = client.post(
            "/api/v1/users/invite",
            json={
                "displayName": "Viewer",
                "email": "at-viewer@example.com",
                "role": "at_viewer",
                "initialPassword": "ViewerPassword@2026",
            },
        )
        assert invited.status_code == 200, invited.text
        member = client.post(
            f"/api/v1/projects/{proj_id}/members",
            json={
                "userId": invited.json()["id"],
                "name": "Viewer",
                "email": "at-viewer@example.com",
                "role": "at_viewer",
            },
        )
        assert member.status_code == 200, member.text
        viewer_login = client.post(
            "/api/v1/auth/login", json={"email": "at-viewer@example.com", "password": "ViewerPassword@2026"}
        )
        assert viewer_login.status_code == 200, viewer_login.text
        assert client.post(f"/api/v1/projects/{proj_id}/select").status_code == 200

        status = client.get(f"{base}/status", params={"projectVersionId": v1})
        assert status.status_code == 200 and status.json()["ok"] is True
        assert client.get(f"{base}/tests/list", params={"projectVersionId": v1}).status_code == 200
        assert client.get(f"{base}/apis/get", params={"id": api["id"]}).status_code == 200
        assert client.get(f"{base}/environments/list").status_code == 200

        versioned = {"projectVersionId": v1}
        writes = [
            ("environments/create", {"name": "x", "baseUrl": "http://127.0.0.1:1"}),
            ("environments/update", {"id": env["id"], "name": "x"}),
            ("environments/delete", {"id": env["id"]}),
            ("environments/set-default", {"id": env["id"]}),
            ("apis/create", {**versioned, "name": "x", "method": "GET", "path": "/x"}),
            ("apis/update", {**versioned, "id": api["id"], "name": "x"}),
            ("apis/delete", {**versioned, "id": api["id"]}),
            ("apis/apply-import", {**versioned, "items": [{"method": "GET", "path": "/x"}]}),
            ("apis/import-preview-url", {**versioned, "url": f"{target}/openapi.json"}),
            ("tests/create", {**versioned, "name": "x", "request": {"method": "GET", "path": "/x"}}),
            ("tests/update", {**versioned, "id": test_item["id"], "name": "x"}),
            ("tests/delete", {**versioned, "id": test_item["id"]}),
            ("tests/unlink", {**versioned, "id": test_item["id"]}),
            ("scenarios/create", {**versioned, "name": "x"}),
            ("scenarios/update", {**versioned, "id": "scn-x", "name": "x"}),
            ("scenarios/delete", {**versioned, "id": "scn-x"}),
            ("runs/start", {**versioned, "itemIds": [test_item["id"]]}),
            ("runs/cancel", {**versioned, "runId": "run-x"}),
            ("runs/delete", {**versioned, "runId": "run-x"}),
            ("library/clone-from-version", {**versioned, "fromVersionId": "v0"}),
            # debug/send sends a real request to the target: it is registered as project.write
            ("debug/send", {"request": {"method": "GET", "path": "/echo"}}),
        ]
        for action, payload in writes:
            denied = client.post(f"{base}/{action}", json=payload)
            assert denied.status_code == 403 and denied.json()["code"] == "permission_denied", (
                action, denied.text
            )
        denied_get = client.get(f"{base}/debug/send")
        assert denied_get.status_code == 403 and denied_get.json()["code"] == "permission_denied"

        # Back as the admin: the refused calls changed nothing.
        assert client.post("/api/v1/auth/login", json=_ADMIN_LOGIN).status_code == 200
        assert client.post(f"/api/v1/projects/{proj_id}/select").status_code == 200
        assert client.get(f"{base}/tests/list", params={"projectVersionId": v1}).json()["total"] == 1
        assert client.get(f"{base}/runs/list", params={"projectVersionId": v1}).json()["total"] == 0
        assert len(client.get(f"{base}/environments/list").json()["items"]) == 1
        sent = client.post(f"{base}/debug/send", json={"request": {"method": "GET", "path": "/echo"}})
        assert sent.status_code == 200 and sent.json()["statusCode"] == 200
    finally:
        client.__exit__(None, None, None)


def test_import_postman_url_shapes(at: SimpleNamespace, runtime: Any) -> None:
    """守护 1685/1686/1688：raw-only 结构化 URL、无 scheme 字符串 URL、坏节点不打断遍历。"""
    collection = {
        "info": {"name": "Shapes", "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
        "item": [
            "not-a-request",  # 坏节点：不能让它截断后面的请求（WHTEST-1688）
            {
                "name": "raw-only",
                "request": {
                    "method": "GET",
                    "url": {"raw": "https://api.example.com/orders/42?expand=items"},
                },
            },
            {"name": "no-scheme", "request": {"method": "GET", "url": "api.example.com:8080/users"}},
            {"name": "structured-with-raw", "request": {
                "method": "POST",
                "url": {"raw": "https://api.example.com/search?q=x", "path": ["search"]},
            }},
        ],
    }
    upload = {"name": "shapes.json", "contentBase64": _b64(json.dumps(collection).encode())}
    preview = _ok(runtime, "apis/import-preview", {**upload, "projectVersionId": "v1"})
    assert preview["itemsTotal"] == 3  # 坏节点被跳过，后面的请求照常解析
    rows = {item["name"]: item for item in preview["items"]}
    # raw-only：路径与 query 都从 raw 解析，不再全部落成 "/"（WHTEST-1685）。
    assert rows["raw-only"]["path"] == "/orders/42"
    assert rows["raw-only"]["params"][0]["name"] == "expand"
    # 无 scheme 且首段像主机：域名不吞进路径，补上前导斜杠（WHTEST-1686）。
    assert rows["no-scheme"]["path"] == "/users"
    # 版本号形态的首段是路径不是主机（低风险报告的提示级边缘形态）。
    collection["item"].append({"name": "versioned", "request": {"method": "GET", "url": "v1.2/users"}})
    collection["item"].append({
        "name": "file-upload",
        "request": {
            "method": "POST",
            "url": "https://api.example.com/files",
            "header": [{"key": "Content-Type", "value": "application/octet-stream"}],
            "body": {"mode": "file", "file": {"src": "/tmp/a.bin"}},
        },
    })
    preview = _ok(runtime, "apis/import-preview", {**upload, "contentBase64": _b64(json.dumps(collection).encode()), "projectVersionId": "v1"})
    rows = {item["name"]: item for item in preview["items"]}
    assert rows["versioned"]["path"] == "/v1.2/users"
    # file 模式无法表达：Content-Type 头留在参数表里，contentType 不冒充（低风险报告提示级）。
    assert rows["file-upload"]["contentType"] is None
    file_params = {(p["in"], p["name"]): p for p in rows["file-upload"]["params"]}
    assert ("header", "Content-Type") in file_params
    # 结构化 path 优先；query 列表缺失时用 raw 的 query 兜底。
    assert rows["structured-with-raw"]["path"] == "/search"
    assert rows["structured-with-raw"]["params"][0]["name"] == "q"


def test_apply_import_update_mode_file_internal_duplicate(at: SimpleNamespace, runtime: Any) -> None:
    """守护 1689：更新模式下文件内重复项计为跳过，不把刚插入的行算成「已更新」。"""
    items = [
        {"method": "GET", "path": "/dup", "name": "first", "source": "postman", "selected": True},
        {"method": "GET", "path": "/dup", "name": "second", "source": "postman", "selected": True},
    ]
    applied = _ok(
        runtime,
        "apis/apply-import",
        {"projectVersionId": "v1", "sourceName": "dup.json", "updateExisting": True, "items": items},
    )
    assert (applied["created"], applied["updated"], applied["skipped"]) == (1, 0, 1)
    assert _ok(runtime, "apis/list", {"projectVersionId": "v1"})["total"] == 1


def test_apply_import_update_rewrites_every_same_key_row(at: SimpleNamespace, runtime: Any) -> None:
    """守护 1690：库里同方法+同路径有多行时，更新模式把每一行都改写，不留旧定义。"""
    for name in ("copy-a", "copy-b"):
        _ok(runtime, "apis/create", {
            "projectVersionId": "v1",
            "name": name,
            "method": "GET",
            "path": "/same",
            "summary": "旧定义",
        })
    preview = _ok(
        runtime,
        "apis/import-preview",
        {
            "name": "same.json",
            "projectVersionId": "v1",
            "contentBase64": _b64(json.dumps({
                "openapi": "3.0.0",
                "paths": {"/same": {"get": {"summary": "新定义", "operationId": "same"}}},
            }).encode()),
        },
    )
    applied = _ok(
        runtime,
        "apis/apply-import",
        {
            "projectVersionId": "v1",
            "sourceName": "same.json",
            "updateExisting": True,
            "items": [{**item, "selected": True} for item in preview["items"]],
        },
    )
    assert (applied["created"], applied["updated"], applied["skipped"]) == (0, 1, 0)
    listed = _ok(runtime, "apis/list", {"projectVersionId": "v1"})
    assert listed["total"] == 2  # 不新建行
    summaries = sorted(item["summary"] for item in listed["items"])
    assert summaries == ["新定义", "新定义"]  # 两行都被改写，没有残留的「旧定义」



def test_sql_hook_normalization_boundaries(at: SimpleNamespace) -> None:
    """SQL 钩子归一化：字段收口、坏超时 / 坏变量名 / 超量列变量在保存时就拒绝。"""
    executor = at.executor
    request = executor.normalize_request(
        {
            "method": "GET",
            "path": "/echo",
            "pre": [
                {
                    "type": "sql",
                    "sql": "SELECT status FROM users WHERE id = {{userId}}",
                    "timeoutMs": 5000,
                    "resultVariable": "dbResult",
                    "columnVariables": [{"column": "status", "name": "userStatus"}],
                }
            ],
        }
    )
    hook = request["pre"][0]
    assert hook["type"] == "sql" and hook["sql"].startswith("SELECT status")
    assert hook["timeoutMs"] == 5000 and hook["resultVariable"] == "dbResult"
    assert hook["columnVariables"] == [{"column": "status", "name": "userStatus"}]

    bad_cases = [
        {"type": "sql", "sql": "   "},
        {"type": "sql"},
        {"type": "sql", "sql": "SELECT 1", "timeoutMs": 100},
        {"type": "sql", "sql": "SELECT 1", "timeoutMs": "abc"},
        {"type": "sql", "sql": "SELECT 1", "resultVariable": "9bad"},
        {"type": "sql", "sql": "SELECT 1", "columnVariables": [{"column": "a"}]},
        {"type": "sql", "sql": "SELECT 1", "columnVariables": [{"column": "a", "name": "9bad"}]},
        {"type": "sql", "sql": "SELECT 1", "columnVariables": [{"column": f"c{i}", "name": f"v{i}"} for i in range(11)]},
        {"type": "sql", "sql": "SELECT ? WHERE x = 1", "params": ["a", "b"]},
        {"type": "sql", "sql": "SELECT ?", "params": [str(i) for i in range(21)]},
    ]
    for bad in bad_cases:
        with pytest.raises(executor.InvalidInput):
            executor.normalize_request({"method": "GET", "path": "/echo", "pre": [bad]})

    # 断言的 variable 来源：变量名必填且合法；算子集按 variable 白名单校验。
    with pytest.raises(executor.InvalidInput):
        executor.normalize_assertions([{"source": "variable", "property": "9bad", "operator": "eq", "value": "1"}])
    with pytest.raises(executor.InvalidInput):
        executor.normalize_assertions([{"source": "variable", "property": "ok", "operator": "type", "value": "string"}])
    ok = executor.normalize_assertions(
        [
            {"source": "variable", "property": "userStatus", "operator": "eq", "value": "active"},
            {"source": "variable", "property": "dbResult", "operator": "exists"},
        ]
    )
    assert [row["source"] for row in ok] == ["variable", "variable"]
    # 字面 %（DATE_FORMAT / LIKE 通配）不参与占位符计数（WHTEST-1705/1706）：合法语句照常保存。
    literal_pct = executor.normalize_request(
        {
            "method": "GET",
            "path": "/echo",
            "pre": [
                {
                    "type": "sql",
                    "sql": "SELECT DATE_FORMAT(d, '%Y-%m') FROM t WHERE name LIKE ?",
                    "params": ["%search%"],
                }
            ],
        }
    )["pre"][0]
    assert literal_pct["sql"].count("?") == 1 and literal_pct["params"] == ["%search%"]


def test_sql_hook_missing_database_fails_the_item(at: SimpleNamespace) -> None:
    """环境没有数据库配置时，SQL 钩子把条目置为失败——被跳过的前置条件不允许伪装成通过。"""
    executor = at.executor
    case = {
        "id": "case-sql",
        "code": "ATC-sql",
        "name": "sql-hook",
        "request": executor.normalize_request(
            {"method": "GET", "path": "/echo", "pre": [{"type": "sql", "sql": "SELECT 1"}]},
        ),
        "assertions": executor.normalize_assertions([{"source": "status", "operator": "eq", "value": "200"}]),
        "extracts": [],
    }
    row, extracted = executor.execute_item(case, {"baseUrl": "http://127.0.0.1:1"}, {})
    assert row["status"] == "error"
    assert row["error"].startswith("前置数据库查询失败")
    assert "数据库" in row["error"] and row["assertions"][0]["success"] is False
    assert extracted == {}
    assert row["hookLogs"][-1]["level"] == "error"

    # 不支持的数据库类型同样明确报错，不发起连接。
    oracle_env = {
        "baseUrl": "http://127.0.0.1:1",
        "database": {"type": "oracle", "host": "db", "database": "orcl"},
    }
    row2, _ = executor.execute_item(case, oracle_env, {})
    assert row2["status"] == "error" and "暂不支持" in row2["error"]


def test_sql_hook_sets_variables_and_feeds_variable_assertions(
    at: SimpleNamespace, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQL 前置查询的结果写进变量：参与请求渲染，也能被 variable 断言断言。"""
    executor = at.executor
    calls: list[dict[str, Any]] = []

    def fake_run_query(db: Any, sql: str, timeout_ms: int, params: list[str] | None = None) -> dict[str, Any]:
        calls.append({"db": dict(db), "sql": sql, "timeoutMs": timeout_ms, "params": list(params or [])})
        assert db["type"] == "postgresql" and db["password"] == "pw"  # 凭据只在驱动层
        # 参数绑定（WHTEST-1700）：语句文本不含渲染值，参数以值进入。
        assert sql == "SELECT status FROM users WHERE id = ?" and params == ["u-1"]
        return {
            "columns": ["status", "id"],
            "rows": [{"status": "active", "id": "u-1"}, {"status": "second", "id": "u-2"}],
            "rowCount": 2,
            "affected": 0,
            "truncated": False,
        }

    monkeypatch.setattr(at.dbquery, "run_query", fake_run_query)
    case = {
        "id": "case-sql2",
        "code": "ATC-sql2",
        "name": "sql-hook-vars",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo",
                "headers": [{"key": "Xstatus", "value": "{{userStatus}}"}],
                "pre": [
                    {"type": "setVar", "name": "userId", "value": "u-1"},
                    {
                        "type": "sql",
                        "sql": "SELECT status FROM users WHERE id = ?",
                        "params": ["{{userId}}"],
                        "timeoutMs": 5000,
                        "resultVariable": "dbResult",
                        "columnVariables": [{"column": "status", "name": "userStatus"}],
                    },
                ],
            }
        ),
        "assertions": executor.normalize_assertions(
            [
                {"source": "variable", "property": "userStatus", "operator": "eq", "value": "active"},
                {"source": "variable", "property": "missingVar", "operator": "notExists"},
                {"source": "variable", "property": "dbResult", "operator": "contains", "value": '"rowCount": 2'},
                {"source": "json", "property": "$.headers.xstatus", "operator": "eq", "value": "active"},
            ]
        ),
        "extracts": [],
    }
    environment = {
        "baseUrl": target,
        "variables": [],
        "headers": [],
        "database": {
            "type": "postgresql", "host": "db.example", "port": 5432, "database": "app",
            "username": "tester", "password": "pw",
        },
    }
    row, extracted = executor.execute_item(case, environment, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert calls and calls[0]["timeoutMs"] == 5000
    assert extracted["userStatus"] == "active"
    header_row = next(a for a in row["assertions"] if a["source"] == "json")
    assert header_row["success"] is True  # 请求头渲染用上了钩子写入的变量
    variable_rows = [a for a in row["assertions"] if a["source"] == "variable"]
    assert [r["success"] for r in variable_rows] == [True, True, True]
    assert variable_rows[0]["actual"] == "active"
    assert row["status"] == "passed"
    assert any("SQL 完成" in entry["message"] for entry in row["hookLogs"])


def test_sql_hook_post_failure_marks_the_row(
    at: SimpleNamespace, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """后置 SQL 失败：请求成功也把条目标为失败，且前置 SQL 已写入的变量不丢。"""
    executor = at.executor
    phase: list[str] = []

    def scripted_run_query(db: Any, sql: str, timeout_ms: int, params: list[str] | None = None) -> dict[str, Any]:
        phase.append(sql)
        if sql.startswith("SELECT"):
            return {"columns": ["v"], "rows": [{"v": "yes"}], "rowCount": 1, "affected": 0, "truncated": False}
        raise at.dbquery.SqlHookError("connection refused")

    monkeypatch.setattr(at.dbquery, "run_query", scripted_run_query)
    case = {
        "id": "case-sql3",
        "code": "ATC-sql3",
        "name": "sql-post-fail",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo",
                "pre": [
                    {
                        "type": "sql",
                        "sql": "SELECT v FROM t",
                        "columnVariables": [{"column": "v", "name": "okVar"}],
                    }
                ],
                "post": [{"type": "sql", "sql": "UPDATE t SET x = 1"}],
            }
        ),
        "assertions": executor.normalize_assertions([{"source": "status", "operator": "eq", "value": "200"}]),
        "extracts": [],
    }
    row, extracted = executor.execute_item(case, {"baseUrl": target}, {}, allowed_targets=LOCAL_ALLOWLIST)
    assert row["status"] == "error" and row["error"].startswith("后置数据库查询失败")
    assert row["success"] is False
    assert extracted.get("okVar") == "yes"  # 前置 SQL 的变量随条目返回，失败也不丢
    assert "connection refused" in row["error"]


def test_dbquery_guards(at: SimpleNamespace) -> None:
    """dbquery 的入参守卫：配置缺失 / 类型不支持 / 空与超长 SQL 都明确报错，不发起连接。"""
    with pytest.raises(at.dbquery.SqlHookError):
        at.dbquery.run_query(None, "SELECT 1", 5000)
    with pytest.raises(at.dbquery.SqlHookError):
        at.dbquery.run_query({"type": "postgresql", "host": "", "database": "x"}, "SELECT 1", 5000)
    with pytest.raises(at.dbquery.SqlHookError) as excinfo:
        at.dbquery.run_query({"type": "sqlserver", "host": "h", "database": "x"}, "SELECT 1", 5000)
    assert "暂不支持" in excinfo.value.message
    db = {"type": "postgresql", "host": "h", "database": "x"}
    with pytest.raises(at.dbquery.SqlHookError):
        at.dbquery.run_query(db, "   ", 5000)
    with pytest.raises(at.dbquery.SqlHookError):
        at.dbquery.run_query(db, "SELECT " + "1" * 30000, 5000)
    # 单元格归一化：None / bool / 时间 / 二进制 / JSON 的字符串化规则。
    assert at.dbquery._cell(None) == ""
    assert at.dbquery._cell(True) == "true"
    assert at.dbquery._cell(False) == "false"
    assert at.dbquery._cell(datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02T03:04:05"
    assert at.dbquery._cell(b"ab") == "<binary 2 bytes>"
    assert at.dbquery._cell({"a": 1}) == '{"a": 1}'


def test_sql_hook_guardian_followups(at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """守护 1692–1697/1699：autocommit、schema、预算钳制、空结果集、JSON 裁剪、渲染护栏。"""
    executor = at.executor
    real_run_query = at.dbquery.run_query
    environment = {
        "baseUrl": "http://127.0.0.1:1",
        "database": {"type": "postgresql", "host": "db", "database": "app", "schema": "app", "password": "pw"},
    }

    # 1693：timeoutMs 被调用方余量钳制；余量不足 1000ms 明确失败。
    seen: list[dict[str, Any]] = []

    def fake_run_query(db: Any, sql: str, timeout_ms: int, params: list[str] | None = None) -> dict[str, Any]:
        seen.append({"sql": sql, "timeoutMs": timeout_ms, "params": list(params or [])})
        return {"columns": ["v"], "rows": [], "rowCount": 0, "affected": 0, "truncated": False}

    monkeypatch.setattr(at.dbquery, "run_query", fake_run_query)
    hook = {"type": "sql", "sql": "SELECT 1", "timeoutMs": 60000, "resultVariable": "r", "columnVariables": [{"column": "v", "name": "x"}]}
    executor.run_sql_hook(environment, hook, {}, timeout_cap_ms=5000)
    assert seen[-1]["timeoutMs"] == 5000
    with pytest.raises(at.dbquery.SqlHookError) as excinfo:
        executor.run_sql_hook(environment, hook, {}, timeout_cap_ms=500)
    assert "预算" in excinfo.value.message
    # 1696：空结果集的列变量写空串，不再误判为列配置错误。
    sets, _summary = executor.run_sql_hook(environment, hook, {})
    assert sets["x"] == ""
    # 1700：语句文本不做变量替换，参数值渲染后经绑定进入；超长参数值截到上限但不进语句。
    sets, _summary = executor.run_sql_hook(
        environment, {"type": "sql", "sql": "SELECT ?", "params": ["{{big}}"]}, {"big": "x" * 25000}
    )
    assert seen[-1]["sql"] == "SELECT ?" and len(seen[-1]["params"][0]) == 4096
    # 1697：整条结果超预算时按行裁剪，落库的永远是合法 JSON 且带 truncated。
    big_rows = [{"v": "y" * 100} for _ in range(200)]
    big_result = {"columns": ["v"], "rows": big_rows, "rowCount": 200, "affected": 0, "truncated": False}
    monkeypatch.setattr(at.dbquery, "run_query", lambda db, sql, timeout_ms, params=None: dict(big_result))
    sets, summary = executor.run_sql_hook(environment, {"type": "sql", "sql": "SELECT 1", "resultVariable": "r"}, {})
    parsed = json.loads(sets["r"])
    assert parsed["rowCount"] == 200 and parsed["truncated"] is True and len(parsed["rows"]) < 200
    assert "其余已省略" in summary
    # 1704：列元数据本身就超预算时兜底裁列，仍然装得进单值预算。
    wide_result = {
        "columns": [f"col_{i}{'x' * 100}" for i in range(50)],
        "rows": [],
        "rowCount": 0,
        "affected": 0,
        "truncated": False,
    }
    monkeypatch.setattr(at.dbquery, "run_query", lambda db, sql, timeout_ms, params=None: dict(wide_result))
    sets, _summary = executor.run_sql_hook(environment, {"type": "sql", "sql": "SELECT 1", "resultVariable": "r"}, {})
    parsed = json.loads(sets["r"])
    assert len(sets["r"]) <= 4096 and parsed["truncated"] is True

    # 1695：PG 按环境 schema 设 search_path；1692：MySQL 连接带 autocommit=True。
    executed: list[Any] = []

    class _FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def execute(self, statement: Any, *args: Any) -> None:
            executed.append(statement)

        def fetchmany(self, _n: int) -> list[Any]:
            return []

        @property
        def description(self) -> list[Any]:
            return [("v",)]

    # 驱动桩：只实现 dbquery 实际触碰的表面积（connect / sql.SQL / sql.Identifier / 游标）。
    class _FakeSqlNode:
        def __init__(self, text: str) -> None:
            self.text = text

        def format(self, *idents: Any) -> str:
            return self.text.format(*[ident.name for ident in idents])

    class _FakeSqlNS:
        SQL = staticmethod(_FakeSqlNode)

        @staticmethod
        def Identifier(name: str) -> Any:
            return types.SimpleNamespace(name=name)

    class _FakeConn:
        def cursor(self, *args: Any) -> Any:
            return _FakeCursor()

        def commit(self) -> None:
            return None

        def close(self) -> None:
            return None

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    captured_connect: dict[str, Any] = {}

    fake_psycopg = types.SimpleNamespace(sql=_FakeSqlNS(), connect=lambda **kwargs: _FakeConn())

    class _FakePymysqlConstantsClient:  # noqa: N801 - 模拟 pymysql.constants.CLIENT
        MULTI_STATEMENTS = 1

    fake_pymysql = types.ModuleType("pymysql")
    fake_pymysql_constants = types.ModuleType("pymysql.constants")
    fake_pymysql_constants.CLIENT = types.SimpleNamespace(MULTI_STATEMENTS=1)
    fake_pymysql.constants = fake_pymysql_constants
    fake_pymysql_cursors = types.ModuleType("pymysql.cursors")
    fake_pymysql_cursors.SSCursor = type("SSCursor", (), {})
    fake_pymysql.cursors = fake_pymysql_cursors
    fake_pymysql.connect = lambda **kwargs: (captured_connect.update(kwargs), _FakeConn())[1]

    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    monkeypatch.setitem(sys.modules, "pymysql", fake_pymysql)
    monkeypatch.setitem(sys.modules, "pymysql.constants", fake_pymysql_constants)
    monkeypatch.setitem(sys.modules, "pymysql.cursors", fake_pymysql_cursors)
    monkeypatch.setattr(at.dbquery, "run_query", real_run_query)  # 恢复真实现，驱动桩才能被执行到
    at.dbquery.run_query({**environment["database"], "type": "postgresql"}, "SELECT 1", 5000)
    assert any("search_path" in str(statement) for statement in executed)
    executed.clear()
    at.dbquery.run_query({**environment["database"], "type": "mysql"}, "UPDATE t SET x = 1", 5000)
    assert captured_connect.get("autocommit") is True
    executed.clear()
    # 字面 % 在带参数时转义成 %%，? 转成驱动占位符（WHTEST-1705）。
    at.dbquery.run_query(
        {**environment["database"], "type": "mysql"},
        "SELECT DATE_FORMAT(d, '%Y') FROM t WHERE name LIKE ? AND pct > ?",
        5000,
        ["%search%", 30],
    )
    mysql_statement = str(executed[-1])
    assert "%%" in mysql_statement and mysql_statement.count("%s") == 2 and "?" not in mysql_statement


def test_execute_item_keeps_pre_sql_variables_on_send_failure(
    at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """守护 1694：请求构造 / 发送失败也保留前置 SQL 已写入的变量。"""
    executor = at.executor
    monkeypatch.setattr(
        at.dbquery,
        "run_query",
        lambda db, sql, timeout_ms, params=None: {"columns": ["v"], "rows": [{"v": "yes"}], "rowCount": 1, "affected": 0, "truncated": False},
    )
    case = {
        "id": "case-sql4",
        "code": "ATC-sql4",
        "name": "sql-keep-vars",
        "request": executor.normalize_request(
            {
                "method": "GET",
                "path": "/echo",
                "pre": [{"type": "sql", "sql": "SELECT v FROM t", "columnVariables": [{"column": "v", "name": "okVar"}]}],
            }
        ),
        "assertions": executor.normalize_assertions([{"source": "status", "operator": "eq", "value": "200"}]),
        "extracts": [],
    }

    def blocked_sender(request: Any, **options: Any) -> dict[str, Any]:
        raise at.outbound.OutboundError("target_blocked", "blocked by allowlist")

    row, extracted = executor.execute_item(
        case,
        {"baseUrl": "http://10.255.255.1", "database": {"type": "postgresql", "host": "db", "database": "app"}},
        {},
        allowed_targets=LOCAL_ALLOWLIST,
        sender=blocked_sender,
    )
    assert row["status"] == "error"
    assert extracted.get("okVar") == "yes"


def test_sql_hook_fourth_round_followups(at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """守护 1708~1712：IP:port 主机判定、PG 字面 % 转义、签名带 params、二分裁剪、引号内 ?。"""
    executor = at.executor
    # 1712：字符串字面量里的 ? 不计占位符；1712/1706：保存与执行用同一套计数。
    request = executor.normalize_request(
        {
            "method": "GET",
            "path": "/echo",
            "pre": [
                {
                    "type": "sql",
                    "sql": "SELECT * FROM t WHERE url LIKE '%?a=1%' AND id = ?",
                    "params": ["x"],
                }
            ],
        }
    )
    assert request["pre"][0]["params"] == ["x"]
    with pytest.raises(executor.InvalidInput):
        executor.normalize_request(
            {"method": "GET", "path": "/echo", "pre": [{"type": "sql", "sql": "SELECT ? WHERE u = '%?x%'", "params": ["a", "b"]}]}
        )

    # 1709/1705：PG 与 MySQL 带参数时字面 % 都由执行层转义；无参数语句原样执行。
    captured: list[Any] = []

    class _RecordingCursor:
        rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def execute(self, statement: Any, *args: Any) -> None:
            captured.append(str(statement))

        def fetchmany(self, _n: int) -> list[Any]:
            return []

        @property
        def description(self) -> list[Any]:
            return None

    class _RecordingConn:
        def cursor(self) -> Any:
            return _RecordingCursor()

        def commit(self) -> None:
            return None

        def close(self) -> None:
            return None

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    fake_psycopg = types.SimpleNamespace(connect=lambda **kw: _RecordingConn())
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    db = {"type": "postgresql", "host": "h", "database": "d"}
    at.dbquery.run_query(db, "SELECT '%' - ? WHERE u LIKE '%?x%'", 5000, ["1"])
    pg_statement = captured[-1]
    # 字面 % 转义成 %%；字面量外的 ? 换成 %s（占位符只 1 个）；字面量里的 ? 保留。
    assert "%%" in pg_statement and pg_statement.count("%s") == 1 and "'%%?x%%'" in pg_statement
    captured.clear()
    # 无参数原样执行：? 只出现在字面量里时计数为 0，语句一个字符都不动。
    at.dbquery.run_query(db, "SELECT jsonb '?' - jsonb '?'", 5000, [])
    assert captured[-1] == "SELECT jsonb '?' - jsonb '?'"

    # 1710：去重签名带上 params（只差参数值的两条用例是两条测试）。
    base = {"type": "sql", "enabled": True, "sql": "SELECT ? FROM t", "timeoutMs": 5000, "params": ["a"]}
    other = {"type": "sql", "enabled": True, "sql": "SELECT ? FROM t", "timeoutMs": 5000, "params": ["b"]}
    assert at.store._hooks_signature([base]) != at.store._hooks_signature([other])

    # 1711：裁剪按二分定位（500 行也只在常数次序列化内完成）——行为上仍是合法 JSON。
    rows = [{"v": "y" * 80} for _ in range(500)]
    text, dropped = executor._fit_sql_result_json(
        {"columns": ["v"], "rows": rows, "rowCount": 500, "affected": 0, "truncated": False}
    )
    parsed = json.loads(text)
    assert parsed["truncated"] is True and dropped == 500 - len(parsed["rows"]) and len(text) <= 4096


def test_sql_hook_fifth_round_followups(at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """守护 1713~1716：PG 显式提交、扫描器语法面、取消语义、宽松草稿。"""
    executor = at.executor
    # 1713：PG 带参数执行后显式 commit。
    commits: list[bool] = []

    class _CommitCursor:
        rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def execute(self, statement: Any, *args: Any) -> None:
            return None

        def fetchmany(self, _n: int) -> list[Any]:
            return []

        @property
        def description(self) -> list[Any]:
            return None

    class _CommitConn:
        def cursor(self) -> Any:
            return _CommitCursor()

        def commit(self) -> None:
            commits.append(True)

        def close(self) -> None:
            return None

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=lambda **kw: _CommitConn()))
    at.dbquery.run_query({"type": "postgresql", "host": "h", "database": "d"}, "UPDATE t SET x = ?", 5000, ["1"])
    assert commits == [True]

    # 1714：双引号字符串、MySQL 反斜杠转义、?? 转义（jsonb ?）都不算占位符。
    assert at.dbquery.count_placeholders('SELECT * FROM "t?" WHERE a = ? AND b = "x?y"') == 1
    assert at.dbquery.count_placeholders(r"SELECT 'it\'s?' AND a = ?") == 1
    assert at.dbquery.count_placeholders("SELECT data ?? 'k' FROM t") == 0
    assert at.dbquery.to_paramstyle("SELECT data ?? 'k' WHERE a = ? AND x = '%'") == (
        "SELECT data ? 'k' WHERE a = %s AND x = '%%'"
    )
    with pytest.raises(at.dbquery.SqlHookError):
        at.dbquery.run_query({"type": "mysql", "host": "h", "database": "d"}, "SELECT data ?? 'k' FROM t", 5000, [])

    # 1715：取消打断了前置 SQL 钩子——条目记 cancelled 而不是 error。
    def cancelled_run_query(db: Any, sql: str, timeout_ms: int, params: Any = None) -> dict[str, Any]:
        raise at.dbquery.SqlHookError("执行已取消。")

    monkeypatch.setattr(at.dbquery, "run_query", cancelled_run_query)
    case = {
        "id": "case-cancel",
        "code": "ATC-cancel",
        "name": "cancel-sql",
        "request": executor.normalize_request(
            {"method": "GET", "path": "/echo", "pre": [{"type": "sql", "sql": "SELECT 1"}]}
        ),
        "assertions": executor.normalize_assertions([{"source": "status", "operator": "eq", "value": "200"}]),
        "extracts": [],
    }
    row, _extracted = executor.execute_item(
        case, {"baseUrl": "http://127.0.0.1:1"}, {}, cancelled=lambda: True
    )
    assert row["status"] == "cancelled" and row["error"] == "已取消"

    # 1716：调试草稿通道宽松——占位符打到一半也能存草稿；执行路径仍然严格。
    draft = at.worker._debug_draft_request(
        {
            "method": "GET",
            "path": "/echo",
            "pre": [{"type": "sql", "sql": "SELECT ? WHERE x = ?", "params": ["a"]}],
        }
    )
    assert draft["pre"][0]["sql"] == "SELECT ? WHERE x = ?" and draft["pre"][0]["params"] == ["a"]
    with pytest.raises(executor.InvalidInput):
        executor.normalize_request({"method": "GET", "path": "/echo", "pre": [{"type": "sql", "sql": "SELECT ? WHERE x = ?", "params": ["a"]}]})


# ---------- 场景步骤（case / wait / 启停 / 失败策略，切片三） ----------


def test_scenario_steps_model(at: SimpleNamespace, runtime: Any) -> None:
    """步骤表：steps 创建 / 读取、case 去重、失败策略校验、旧 itemIds 兼容与去重签名。"""
    case_a = _create_item(runtime, "A", "/a")
    case_b = _create_item(runtime, "B", "/b")
    steps = [
        {"type": "case", "itemId": case_a["id"]},
        {"type": "wait", "ms": 1200},
        {"type": "case", "itemId": case_b["id"], "enabled": False},
        # 同一接口用例重复出现：按 itemIds 时代契约去重，不再新增
        {"type": "case", "itemId": case_a["id"]},
    ]
    scenario = _item(
        runtime,
        "scenarios/create",
        {"projectVersionId": "v1", "name": "步骤链", "steps": steps, "failureStrategy": "stop"},
    )
    assert scenario["stepCount"] == 3  # 重复的 case 被去重
    stored = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert stored["failureStrategy"] == "stop"
    assert [step["type"] for step in stored["steps"]] == ["case", "wait", "case"]
    assert stored["steps"][1]["ms"] == 1200 and stored["steps"][1]["enabled"] is True
    assert stored["steps"][2]["enabled"] is False
    assert stored["itemIds"] == [case_a["id"], case_b["id"]]  # item_ids 兼容列只剩 case

    for bad in (
        {"type": "case"},
        {"type": "case", "itemId": "test-missing"},
        {"type": "wait", "ms": "abc"},
        {"type": "bogus"},
        {},
    ):
        payload = {"projectVersionId": "v1", "name": "bad", "steps": [bad]}
        assert _invoke(runtime, "scenarios/create", payload)["code"] in ("invalid_input", "not_found"), bad
    # 边界毫秒走钳制而不是拒绝：0 → 1，60001 → 60000。
    clamped = _item(
        runtime,
        "scenarios/create",
        {"projectVersionId": "v1", "name": "钳制", "steps": [{"type": "wait", "ms": 0}, {"type": "wait", "ms": 60001}]},
    )
    stored_clamped = _item(runtime, "scenarios/get", {"id": clamped["id"]})
    assert [step["ms"] for step in stored_clamped["steps"]] == [1, 60000]
    assert _invoke(runtime, "scenarios/create", {
        "projectVersionId": "v1", "name": "bad2",
        "steps": [{"type": "case", "itemId": case_a["id"]} for _ in range(501)],
    })["code"] == "invalid_input"
    assert _invoke(runtime, "scenarios/create", {
        "projectVersionId": "v1", "name": "bad3", "failureStrategy": "fast",
    })["code"] == "invalid_input"

    # 旧 itemIds 通道兼容：纯用例序列保存后重建为全启用的 case 步骤。
    legacy = _item(
        runtime,
        "scenarios/create",
        {"projectVersionId": "v1", "name": "旧通道", "itemIds": [case_b["id"], case_a["id"]]},
    )
    legacy_stored = _item(runtime, "scenarios/get", {"id": legacy["id"]})
    assert legacy_stored["failureStrategy"] == "continue"
    assert [step["itemId"] for step in legacy_stored["steps"]] == [case_b["id"], case_a["id"]]

    # 部分更新（不带 steps/itemIds）沿用存量步骤：wait 与启停状态不被回退重建（WHTEST-1725）。
    renamed = _item(runtime, "scenarios/update", {"id": scenario["id"], "name": "步骤链·改名", "description": "只改名字"})
    assert renamed["stepCount"] == 3
    renamed_stored = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert [step["type"] for step in renamed_stored["steps"]] == ["case", "wait", "case"]
    assert renamed_stored["steps"][1]["ms"] == 1200 and renamed_stored["steps"][2]["enabled"] is False
    assert renamed_stored["failureStrategy"] == "stop"  # 失败策略也原样保留

    # 步骤粒度去重签名（AI 保存路径的判重入口是 store 层）：同 case 序列（含启停与等待
    # 毫秒）判重；等待毫秒不同不判重。直接压 _find_duplicate_scenario + _scenario_signature。
    same = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "步骤链2",
            "steps": [
                {"type": "case", "itemId": case_a["id"]},
                {"type": "wait", "ms": 1200},
                {"type": "case", "itemId": case_b["id"], "enabled": False},
            ],
            "failureStrategy": "continue",
        },
    )
    with runtime.store._session() as conn:
        signature = runtime.store._scenario_signature(conn, "t-1", "p-1", stored["steps"])
        dup_found = runtime.store._find_duplicate_scenario(
            conn, "t-1", "p-1", "v1", name="", signature=signature, exclude_id=scenario["id"]
        )
        assert dup_found is not None and dup_found.get("reason") == "content"
        other_signature = runtime.store._scenario_signature(
            conn, "t-1", "p-1",
            [stored["steps"][0], {**stored["steps"][1], "ms": 3200}, stored["steps"][2]],
        )
        assert runtime.store._find_duplicate_scenario(
            conn, "t-1", "p-1", "v1", name="", signature=other_signature, exclude_id=same["id"]
        ) is None


def test_scenario_steps_execution_semantics(at: SimpleNamespace, target: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """等待步骤 / 停用跳过（不污染聚合）/ 失败即停 / 等待里的取消。"""
    executor = at.executor
    ok_case = {
        "id": "case-ok",
        "code": "ATC-ok",
        "name": "ok",
        "request": executor.normalize_request({"method": "GET", "path": "/echo"}),
        "assertions": executor.normalize_assertions([{"source": "status", "operator": "eq", "value": "200"}]),
        "extracts": [],
    }
    failing = {
        "id": "case-fail",
        "code": "ATC-fail",
        "name": "fail",
        "request": executor.normalize_request({"method": "GET", "path": "/status/500"}),
        "assertions": executor.normalize_assertions([{"source": "status", "operator": "eq", "value": "200"}]),
        "extracts": [],
    }
    scenario = {"id": "scn-1", "code": "SC-1", "name": "步骤链", "failureStrategy": "continue"}

    def wait_step(ms: int) -> dict[str, Any]:
        return {"id": f"w-{ms}", "type": "wait", "enabled": True, "ms": ms}

    def wait_entry(ms: int) -> dict[str, Any]:
        return {"step": wait_step(ms), "item": None}

    def disabled(item: dict[str, Any]) -> dict[str, Any]:
        return {"step": {"id": "st-off", "type": "case", "enabled": False, "itemId": item["id"]}, "item": item}

    def case_entry(item: dict[str, Any]) -> dict[str, Any]:
        return {"step": {"id": f"st-{item['id']}", "type": "case", "enabled": True, "itemId": item["id"]}, "item": item}

    # 等待步骤：passed 行、时长计入；停用的 case：skipped 但带 disabled 标记，聚合不算 error。
    monkeypatch.setattr(executor.time, "sleep", lambda seconds: None)
    result = executor.run_scenario(
        scenario,
        [case_entry(ok_case), wait_entry(500), disabled(failing)],
        {"baseUrl": target},
        cancelled=lambda: False,
        allowed_targets=LOCAL_ALLOWLIST,
    )
    statuses = [step["status"] for step in result["steps"]]
    assert statuses == ["passed", "passed", "skipped"]
    assert result["steps"][1]["name"] == "等待 500 毫秒" and result["steps"][1]["durationMs"] == 500
    assert result["steps"][2].get("stoppedReason") == "disabled"
    assert result["status"] == "passed"  # 停用不把场景拖成 error

    # 失败即停：一步 failed，剩余步骤 skipped（stoppedReason=stop），聚合 failed 而非 error。
    stop_scenario = {**scenario, "failureStrategy": "stop"}
    result = executor.run_scenario(
        stop_scenario,
        [case_entry(failing), case_entry(ok_case), wait_entry(500)],
        {"baseUrl": target},
        cancelled=lambda: False,
        allowed_targets=LOCAL_ALLOWLIST,
    )
    statuses = [step["status"] for step in result["steps"]]
    assert statuses == ["failed", "skipped", "skipped"]
    assert all(step.get("stoppedReason") == "stop" for step in result["steps"][1:])
    assert result["status"] == "failed"

    # 空场景不是通过（WHTEST-1726）：failed 而不是 passed，批跑不会静默计绿。
    result = executor.run_scenario(
        scenario, [], {"baseUrl": target}, cancelled=lambda: False, allowed_targets=LOCAL_ALLOWLIST
    )
    assert result["status"] == "failed" and result["error"] == "场景没有任何步骤"

    # 取消打断等待：cancelled 行，聚合 cancelled。
    flags = iter([False, True])
    result = executor.run_scenario(
        scenario,
        [case_entry(ok_case), wait_entry(5000)],
        {"baseUrl": target},
        cancelled=lambda: next(flags),
        allowed_targets=LOCAL_ALLOWLIST,
    )
    assert [step["status"] for step in result["steps"]] == ["passed", "cancelled"]
    assert result["status"] == "cancelled"


def test_non_2xx_without_status_assertion_fails_and_stops(at: SimpleNamespace, target: str) -> None:
    """WHTEST-2124/2151 统一判定口径：非 2xx 且未启用状态码断言判 failed，「失败即停」随之生效。

    覆盖五条边界：无断言非 2xx（2151 主诉求）/ 无断言 2xx（不变）/ 仅 body 断言且通过
    （状态码未被覆盖仍判 failed）/ 显式断言 500 的错误路径用例（以断言为准照常通过）/
    停用的状态码断言视同未启用。"""
    executor = at.executor

    def case(name: str, path: str, assertions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        return {
            "id": f"case-{name}",
            "code": f"ATC-{name}",
            "name": name,
            "request": executor.normalize_request({"method": "GET", "path": path}),
            "assertions": executor.normalize_assertions(assertions or []),
            "extracts": [],
        }

    def run(item: dict[str, Any]) -> dict[str, Any]:
        row, _ = executor.execute_item(
            item, {"baseUrl": target}, {}, allowed_targets=LOCAL_ALLOWLIST
        )
        return row

    # 无断言打 500：failed 且带原因（旧口径恒 passed，「失败即停」因此永不触发）。
    row = run(case("bare500", "/status/500"))
    assert row["status"] == "failed" and row["response"]["statusCode"] == 500
    assert "非 2xx" in str(row["error"]) and row["success"] is False

    # 无断言打 200：仍 passed（2xx 无断言 = 通过但「未校验」，口径不变）。
    row = run(case("bare200", "/echo"))
    assert row["status"] == "passed" and row["error"] is None

    # 仅 body 断言且通过：状态码未被任何启用断言覆盖，仍判 failed。
    body_only = [{"source": "json", "property": "$.code", "operator": "eq", "value": "500"}]
    row = run(case("bodyonly", "/status/500", body_only))
    assert row["status"] == "failed" and row["assertions"][0]["success"] is True

    # 错误路径用例显式断言 500：以断言为准，照常通过。
    row = run(case("expect500", "/status/500", [{"source": "status", "operator": "eq", "value": "500"}]))
    assert row["status"] == "passed" and row["assertions"][0]["success"] is True

    # 停用的状态码断言视同未启用（与执行侧跳过停用行同一口径）：非 2xx 判 failed。
    disabled_status = [{"source": "status", "operator": "eq", "value": "500", "enabled": False}]
    row = run(case("offstatus", "/status/500", disabled_status))
    assert row["status"] == "failed" and "非 2xx" in str(row["error"])

    # 场景端到端（2151 主诉求）：stop 策略 + 无断言 500 步骤 → 后续步骤整段跳过。
    def case_entry(item: dict[str, Any]) -> dict[str, Any]:
        return {"step": {"id": f"st-{item['id']}", "type": "case", "enabled": True, "itemId": item["id"]}, "item": item}

    stop_scenario = {
        "id": "scn-stop",
        "code": "SC-stop",
        "name": "失败即停",
        "failureStrategy": "stop",
    }
    result = executor.run_scenario(
        stop_scenario,
        [case_entry(case("s500", "/status/500")), case_entry(case("sok", "/echo"))],
        {"baseUrl": target},
        cancelled=lambda: False,
        allowed_targets=LOCAL_ALLOWLIST,
    )
    assert [step["status"] for step in result["steps"]] == ["failed", "skipped"]
    assert result["steps"][1].get("stoppedReason") == "stop"
    assert result["status"] == "failed"

    # continue 策略：失败行照记，后续步骤照跑，场景聚合 failed。
    result = executor.run_scenario(
        {**stop_scenario, "failureStrategy": "continue"},
        [case_entry(case("c500", "/status/500")), case_entry(case("cok", "/echo"))],
        {"baseUrl": target},
        cancelled=lambda: False,
        allowed_targets=LOCAL_ALLOWLIST,
    )
    assert [step["status"] for step in result["steps"]] == ["failed", "passed"]
    assert result["status"] == "failed"


def test_explicit_replacement_preserves_post_order(at: SimpleNamespace, runtime: Any) -> None:
    """WHTEST-1944：显式替换按同一性原位认领，用户编排的执行顺序不被重排。

    post 混排（断言、钩子、提取、断言）时只改断言值：顺序与位置不变；数组新增的项追加
    到末尾；数组里没有的规则项从 post 删除。"""
    api = _seed_api(runtime, "回显", "/echo")
    created = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "混排后置",
            "apiId": api["id"],
            "request": {
                "method": "GET",
                "path": "/echo",
                "post": [
                    {"id": "a1", "type": "assert", "source": "status", "operator": "eq", "value": "200"},
                    {"id": "h1", "type": "setVar", "name": "flag", "value": "H"},
                    {"id": "e1", "type": "extract", "variable": "sid", "source": "json", "property": "$.id"},
                    {"id": "a2", "type": "assert", "source": "json", "property": "$.method", "operator": "eq", "value": "GET"},
                ],
            },
        },
    )
    post = created["request"]["post"]
    assert [op["id"] for op in post] == ["a1", "h1", "e1", "a2"]

    updated = _item(
        runtime,
        "tests/update",
        {
            "id": created["id"],
            "assertions": [
                {"id": "a1", "source": "status", "operator": "eq", "value": "404"},
                {"id": "a2", "source": "json", "property": "$.method", "operator": "eq", "value": "POST"},
            ],
            "extracts": [{"id": "e1", "variable": "sid", "source": "json", "property": "$.id"}],
        },
    )
    post = updated["request"]["post"]
    assert [op["id"] for op in post] == ["a1", "h1", "e1", "a2"]  # 顺序与 id 不变
    assert post[0]["value"] == "404" and post[3]["value"] == "POST"  # 原位换值
    assert post[1]["name"] == "flag" and post[2]["variable"] == "sid"  # 钩子 / 提取不动

    # 数组里删掉的项从 post 移除、新增的项追加到末尾。
    updated2 = _item(
        runtime,
        "tests/update",
        {
            "id": created["id"],
            "assertions": [{"id": "a1", "source": "status", "operator": "eq", "value": "200"}],
            "extracts": [
                {"id": "e1", "variable": "sid", "source": "json", "property": "$.id"},
                {"variable": "extra", "source": "status", "property": ""},
            ],
        },
    )
    post = updated2["request"]["post"]
    assert [op["id"] for op in post] == ["a1", "h1", "e1", post[-1]["id"]]  # a2 已删
    assert post[-1]["variable"] == "extra"  # 新增提取在末尾


def test_disabled_rules_survive_save_and_roundtrip(at: SimpleNamespace, runtime: Any, target: str) -> None:
    """WHTEST-1945/1956：停用的规则行保留内容——半填可存、不执行、读改写回程不丢。"""
    _seed_environment(runtime, target)
    api = _seed_api(runtime, "回显", "/echo")
    created = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "停用规则",
            "apiId": api["id"],
            "request": {
                "method": "GET",
                "path": "/echo",
                "post": [
                    {"id": "on", "type": "assert", "source": "status", "operator": "eq", "value": "200"},
                    {"id": "off", "type": "assert", "source": "status", "operator": "eq", "value": "500", "enabled": False},
                    {"id": "half", "type": "extract", "variable": "h", "source": "header", "property": "", "enabled": False},
                ],
            },
        },
    )
    post = {op["id"]: op for op in created["request"]["post"]}
    assert post["off"]["enabled"] is False and post["off"]["value"] == "500"  # 停用行内容保留
    assert post["half"]["enabled"] is False  # 半填停用行不阻塞保存
    # 派生视图带停用行与 enabled 标记（AI / 旧客户端读得到）。
    derived_off = [row for row in created["assertions"] if row.get("id") == "off"]
    assert derived_off and derived_off[0]["enabled"] is False and derived_off[0]["value"] == "500"

    # 回程：把派生数组原样送回（AI 读改写的最小动作）→ 停用行不丢、不被改启用、不换位。
    roundtrip = _item(
        runtime,
        "tests/update",
        {"id": created["id"], "assertions": created["assertions"], "extracts": created["extracts"]},
    )
    post = {op["id"]: op for op in roundtrip["request"]["post"]}
    assert post["off"]["enabled"] is False and post["off"]["value"] == "500"
    assert post["half"]["enabled"] is False
    assert post["on"]["enabled"] is not False

    # 执行：停用断言不进结果、停用提取不产值。
    run_id = _item(runtime, "runs/start", {"projectVersionId": "v1", "itemIds": [created["id"]]})["id"]
    result = _wait_run(runtime, run_id)["results"][0]
    assert result["status"] == "passed", result
    assert [row["source"] for row in result["assertions"]] == ["status"]  # 只有启用那条


def test_extract_hook_write_order_follows_list(at: SimpleNamespace) -> None:
    """WHTEST-1946：post 列表里同名变量的写入按顺序决胜，提取不再恒压过钩子。"""
    executor = at.executor
    outcome = executor.build_outcome(200, {}, "{}", 5)

    def run(ops: list[dict[str, Any]]):
        variables: dict[str, str] = {}
        out = executor.apply_post_hooks(ops, variables, outcome=outcome, extracted_out={})
        return variables, out

    # 提取在前、钩子在后 → 后写的钩子胜。
    variables, out = run([
        {"id": "e", "type": "extract", "variable": "who", "source": "status", "property": ""},
        {"id": "s", "type": "setVar", "name": "who", "value": "hook"},
    ])
    assert variables["who"] == "hook" and out["who"] == "hook"

    # 钩子在前、提取在后 → 后写的提取胜。
    variables, out = run([
        {"id": "s", "type": "setVar", "name": "who", "value": "hook"},
        {"id": "e", "type": "extract", "variable": "who", "source": "status", "property": ""},
    ])
    assert variables["who"] == "200" and out["who"] == "200"

    # 脚本取消写入（unset）连累加表一起撤销：下游不再看到旧值。
    variables, out = run([
        {"id": "s1", "type": "setVar", "name": "who", "value": "hook"},
    ])
    out2 = executor.apply_post_hooks(
        [{"id": "p1", "type": "script", "code": "pm.unset('who')"}],
        variables,
        outcome=None,
        extracted_out=None,
        run_script=lambda hook, cap: {"sets": {}, "unsets": ["who"]},
    )
    assert "who" not in variables and "who" not in out2

def test_unified_post_merge_enforces_total_cap(at: SimpleNamespace, runtime: Any) -> None:
    """WHTEST-1966：合并 / 替换之后的总量仍受上限约束（各路单独合法、相加超限拒落库）。"""
    api = _seed_api(runtime, "回显", "/echo")
    post = [
        {"id": f"hk-{i}", "type": "setVar", "name": f"v{i}", "value": str(i)} for i in range(80)
    ]
    created = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "钩子堆",
            "apiId": api["id"],
            "request": {"method": "GET", "path": "/echo", "post": post},
        },
    )
    assert len(created["request"]["post"]) == 80
    asserts = [{"source": "status", "operator": "eq", "value": str(i)} for i in range(50)]
    res = _invoke(runtime, "tests/update", {"id": created["id"], "assertions": asserts})
    assert res["ok"] is False and res["code"] == "invalid_input"
    assert "后置操作最多" in res["message"]

    # 贴着上限的组合放行：钩子 60 + 显式断言 30 = 90。
    asserts = [{"source": "status", "operator": "eq", "value": str(i)} for i in range(30)]
    res = _invoke(runtime, "tests/update", {"id": created["id"], "assertions": asserts})
    assert res["ok"] is False  # 80+30=110 仍超限

    hooks = [
        {"id": f"hk-{i}", "type": "setVar", "name": f"v{i}", "value": str(i)} for i in range(60)
    ]
    res = _invoke(
        runtime,
        "tests/update",
        {"id": created["id"], "request": {"method": "GET", "path": "/echo", "post": hooks}, "assertions": asserts},
    )
    assert res["ok"] is True, res
    post = res["item"]["request"]["post"]
    assert len(post) == 90

def test_deleted_source_keeps_scenario_step_copies(at: SimpleNamespace, runtime: Any, target: str) -> None:
    """WHTEST-1950/1951：删接口 / 删接口用例后，场景里带副本的步骤保留——执行与保存都不被卡死。

    纯引用步骤随删（跟随源）；api 步骤与用例副本是场景自己的内容。"""
    api = _seed_api(runtime, "回显", "/echo")
    source_case = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "登录成功",
            "apiId": api["id"],
            "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
        },
    )
    scenario = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "删源保副本",
            "steps": [
                {"type": "api", "apiId": api["id"], "name": "接口步"},
                {"type": "case", "itemId": source_case["id"], "request": {"method": "POST", "path": "/echo"}},
                {"type": "case", "itemId": source_case["id"]},
            ],
        },
    )
    assert scenario["stepCount"] == 3

    # 删接口用例：纯引用步骤随删，带副本的步骤保留（itemId 成为失效引用）。
    _ok(runtime, "tests/delete", {"id": source_case["id"]})
    stored = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert stored["stepCount"] == 2
    kept = stored["steps"]
    assert kept[0]["type"] == "api" and kept[0]["request"]["path"] == "/echo"
    assert kept[1]["type"] == "case" and kept[1]["request"]["path"] == "/echo"
    # 部分更新（改名）不再被失效引用卡死。
    renamed = _item(runtime, "scenarios/update", {"id": scenario["id"], "name": "删源保副本 2"})
    assert renamed["name"] == "删源保副本 2" and renamed["stepCount"] == 2

    # 删接口：api 步骤（自带请求副本）同样保留、保存照常。
    _ok(runtime, "apis/delete", {"id": api["id"]})
    stored = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert stored["stepCount"] == 2
    renamed = _item(runtime, "scenarios/update", {"id": scenario["id"], "name": "删源保副本 3"})
    assert renamed["name"] == "删源保副本 3" and renamed["stepCount"] == 2


def test_ai_save_scenario_keeps_wait_and_enabled(at: SimpleNamespace, runtime: Any) -> None:
    """WHTEST-1952/1932：save_scenario 更新不再强制启用全部步骤、wait 步骤可表达且随更新保留。"""
    api = _seed_api(runtime, "回显", "/echo")
    scenario = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "等待与停用",
            "steps": [
                {"type": "api", "apiId": api["id"], "name": "接口步"},
                {"type": "wait", "ms": 800},
            ],
        },
    )
    # 先造一个停用步骤：页面路径把 api 步骤停用。
    stored = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    step_id = stored["steps"][0]["id"]
    wait_id = stored["steps"][1]["id"]
    updated = _item(
        runtime,
        "scenarios/update",
        {
            "id": scenario["id"],
            "steps": [
                {"id": step_id, "type": "api", "apiId": api["id"], "enabled": False, "name": "接口步"},
                {"id": wait_id, "type": "wait", "ms": 900},
                {"type": "wait", "ms": 100},
            ],
        },
    )
    steps = updated["steps"]
    assert [step["type"] for step in steps] == ["api", "wait", "wait"]
    assert steps[0]["enabled"] is False  # 载荷明说的停用被保留
    assert steps[1]["ms"] == 900 and steps[1]["enabled"] is True  # wait 更新原位生效
    assert steps[2]["ms"] == 100  # 新增 wait

    # 工具保存（save_scenario）：省略 enabled 时沿用既有值；wait 可表达；停用不被改回启用。
    saved = _ok(
        runtime,
        "ai/save-scenario",
        {
            "id": scenario["id"],
            "steps": [
                {"id": steps[0]["id"], "apiId": api["id"], "request": {"method": "GET", "path": "/echo"}},
                {"id": steps[1]["id"], "type": "wait", "ms": 700},
            ],
        },
    )
    assert saved["ok"] is True
    after = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    after_steps = after["steps"]
    assert [step["type"] for step in after_steps] == ["api", "wait"]
    assert after_steps[0]["enabled"] is False  # 省略 enabled → 沿用停用
    assert after_steps[1]["ms"] == 700


def test_clone_rebinds_api_steps(at: SimpleNamespace, runtime: Any) -> None:
    """WHTEST-1958：版本克隆把场景 api 步骤的 apiId 换绑到新版本接口。"""
    api = _seed_api(runtime, "回显", "/echo")
    _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "克隆换绑",
            "steps": [
                {"type": "api", "apiId": api["id"], "name": "接口步"},
                {"type": "wait", "ms": 500},
            ],
        },
    )
    _ok(runtime, "library/clone-from-version", {"projectVersionId": "v2", "fromVersionId": "v1"})
    cloned_scenarios = _ok(runtime, "scenarios/list", {"projectVersionId": "v2"})["items"]
    assert [row["name"] for row in cloned_scenarios] == ["克隆换绑"]
    cloned = _item(runtime, "scenarios/get", {"id": cloned_scenarios[0]["id"]})
    steps = cloned["steps"]
    assert steps[0]["type"] == "api" and steps[0]["apiId"] != api["id"]  # 换绑到 v2 的接口
    cloned_api = _item(runtime, "apis/get", {"id": steps[0]["apiId"]})
    assert cloned_api["path"] == "/echo" and cloned_api["versionId"] == "v2"
    assert steps[1]["type"] == "wait" and steps[1]["ms"] == 500  # wait 与启停随克隆走

def test_suites_crud_and_run(at: SimpleNamespace, runtime: Any, target: str) -> None:
    """MR-D 测试套件：CRUD、版本内引用校验、suites/run 复用 runs 管道（scope 记套件）。"""
    _seed_environment(runtime, target)
    api = _seed_api(runtime, "回显", "/echo")
    case = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "冒烟用例",
            "apiId": api["id"],
            "request": {"method": "GET", "path": "/echo"},
            "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
        },
    )
    scenario = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "编排",
            "steps": [
                {"type": "case", "itemId": case["id"], "request": {"method": "POST", "path": "/echo"}},
            ],
        },
    )
    env = _seed_environment(runtime, target)

    # 校验：空选择 / 未知用例 / 未知场景。
    assert _invoke(runtime, "suites/create", {"projectVersionId": "v1", "name": "空", "itemIds": [], "scenarioIds": []})["code"] == "invalid_input"
    assert _invoke(runtime, "suites/create", {"projectVersionId": "v1", "name": "坏用例", "itemIds": ["test-x"]})["code"] == "not_found"
    assert _invoke(runtime, "suites/create", {"projectVersionId": "v1", "name": "坏场景", "scenarioIds": ["scn-x"]})["code"] == "not_found"

    created = _item(
        runtime,
        "suites/create",
        {
            "projectVersionId": "v1",
            "name": "冒烟批次",
            "description": "登录冒烟",
            "itemIds": [case["id"]],
            "scenarioIds": [scenario["id"]],
            "environmentId": env["id"],
        },
    )
    assert created["code"].startswith("SU-") and created["itemCount"] == 1 and created["scenarioCount"] == 1
    assert created["environmentId"] == env["id"]

    listed = _ok(runtime, "suites/list", {"projectVersionId": "v1"})
    assert listed["total"] == 1 and listed["items"][0]["name"] == "冒烟批次"
    assert _item(runtime, "suites/get", {"id": created["id"]})["id"] == created["id"]

    # 部分更新：改名 + 换场景（用例保留）。
    updated = _item(runtime, "suites/update", {"id": created["id"], "name": "冒烟批次 2", "scenarioIds": [scenario["id"]]})
    assert updated["name"] == "冒烟批次 2" and updated["itemCount"] == 1 and updated["scenarioCount"] == 1

    # status 计数包含套件。
    status = _ok(runtime, "status", {"projectVersionId": "v1"})
    assert status["counts"]["suites"] == 1

    # 运行：scope 记套件，报告复用执行记录。
    run = _ok(runtime, "suites/run", {"id": created["id"]})
    run_id = run["item"]["id"]
    assert run["item"]["suiteId"] == created["id"] and run["item"]["suiteName"] == "冒烟批次 2"
    result = _wait_run(runtime, run_id)
    assert result["status"] == "done", result
    assert result["total"] == 2 and result["passed"] == 2, result
    assert result["suiteId"] == created["id"] and result["suiteName"] == "冒烟批次 2"

    # 删除 + 单跑互斥期间 suites/run 同样被拒。
    _ok(runtime, "suites/delete", {"id": created["id"]})
    assert _invoke(runtime, "suites/get", {"id": created["id"]})["code"] == "not_found"


def test_suites_stop_on_fail(at: SimpleNamespace, runtime: Any, target: str) -> None:
    """套件级「失败即停」（WHTEST-2358，与 UI 自动化套件同款）：stopOnFail 往返；开启后任一
    用例未通过即停止后续用例（剩余整段 skipped），关闭后剩余用例照常执行。"""
    env = _seed_environment(runtime, target)
    passing = [{"source": "status", "operator": "eq", "value": "200"}]
    ok_case = _create_item(runtime, "通过", "/echo", assertions=passing)
    bad_case = _create_item(runtime, "失败", "/status/500", assertions=passing)

    # 默认关闭：不带 stopOnFail 创建，视图回 false。
    default_suite = _item(
        runtime, "suites/create",
        {"projectVersionId": "v1", "name": "默认", "itemIds": [ok_case["id"]]},
    )
    assert default_suite["stopOnFail"] is False

    suite = _item(
        runtime,
        "suites/create",
        {
            "projectVersionId": "v1",
            "name": "失败即停",
            "itemIds": [bad_case["id"], ok_case["id"]],
            "environmentId": env["id"],
            "stopOnFail": True,
        },
    )
    assert suite["stopOnFail"] is True
    updated = _item(runtime, "suites/update", {"id": suite["id"], "stopOnFail": False})
    assert updated["stopOnFail"] is False
    updated = _item(runtime, "suites/update", {"id": suite["id"], "stopOnFail": True})
    assert updated["stopOnFail"] is True

    def _join_runs() -> None:
        # _wait_run 看到终态时执行线程可能还在 finally 收尾：并发互斥按线程退出对齐。
        for active in list(runtime._active.values()):
            active.thread.join(20)

    # 开启失败即停：失败用例之后剩余用例整段跳过，run 照常落 done。
    run = _ok(runtime, "suites/run", {"id": suite["id"]})
    result = _wait_run(runtime, run["item"]["id"])
    assert result["status"] == "done", result
    assert result["scope"]["stopOnFail"] is True
    assert [row["status"] for row in result["results"]] == ["failed", "skipped"], result["results"]
    assert result["results"][0]["id"] == bad_case["id"]
    assert result["results"][1]["error"] == "失败即停：前一用例未通过"
    assert (result["passed"], result["failed"]) == (0, 1)
    _join_runs()

    # 关闭失败即停：失败用例之后剩余用例照常执行。
    _item(runtime, "suites/update", {"id": suite["id"], "stopOnFail": False})
    run2 = _ok(runtime, "suites/run", {"id": suite["id"]})
    result2 = _wait_run(runtime, run2["item"]["id"])
    assert result2["status"] == "done", result2
    assert result2["scope"].get("stopOnFail") is None
    assert [row["status"] for row in result2["results"]] == ["failed", "passed"], result2["results"]
    assert (result2["passed"], result2["failed"]) == (1, 1)
    _join_runs()


def test_suites_run_rejects_version_mismatch(at: SimpleNamespace, runtime: Any) -> None:
    """套件绑定版本：跨版本执行直接拒绝；提示只带套件编号，不回显内部版本 id（WHTEST-2359）。"""
    api_v2 = _item(runtime, "apis/create", {"projectVersionId": "v2", "name": "v2接口", "method": "GET", "path": "/v2"})
    case_v2 = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v2",
            "name": "v2 用例",
            "apiId": api_v2["id"],
            "request": {"method": "GET", "path": "/v2"},
            "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
        },
    )
    suite_v2 = _item(
        runtime,
        "suites/create",
        {"projectVersionId": "v2", "name": "v2 套件", "itemIds": [case_v2["id"]]},
    )
    res = _invoke(runtime, "suites/run", {"id": suite_v2["id"], "projectVersionId": "v1"})
    assert res["code"] == "invalid_input"
    assert "绑定在其他项目版本" in res["message"]
    assert "v2" not in res["message"] and suite_v2["versionId"] not in res["message"]


# ---------- suite launch cost (WHTEST-2555) ----------


def _count_store_sessions(store: Any) -> Callable[[], int]:
    """Swap the store's session factory for a counting one; returns the running count.

    Every store call that touches SQLite goes through ``_session`` — one connection opened and
    closed per call — so the count is the number of those round trips, from any thread."""
    original = store._session
    seen = [0]

    @contextlib.contextmanager
    def counting() -> Iterator[sqlite3.Connection]:
        seen[0] += 1
        with original() as conn:
            yield conn

    store._session = counting
    return lambda: seen[0]


def test_store_batch_lookups_match_the_single_lookups_in_one_session(
    at: SimpleNamespace, runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``find_test_items`` / ``find_scenarios`` 是 ``find_test_item`` / ``find_scenario`` 的批量版：
    行内容一致、同样按租户 / 项目隔离、查不到的 id 不出现；问多少个 id 都只开一次 SQLite 会话。
    WHTEST-2555：每个 id 开一次会话，让 94 条用例的套件在测试环境的网络盘上 11 秒才响应。"""
    store = runtime.store
    api = _seed_api(runtime, "回显", "/echo")
    items = [_create_item(runtime, f"用例 {n}", "/echo", apiId=api["id"]) for n in range(3)]
    # 一条接口行已经不在的存量用例：单条读取按「没有接口」给，批量读取必须一样。
    now = "2026-01-01T00:00:00Z"
    with store._session() as conn:
        conn.execute(
            "INSERT INTO test_items (id, tenant_id, project_id, project_version_id, name, api_id, "
            "request_json, assertions_json, extracts_json, created_by, created_at, updated_at) "
            "VALUES ('test-orphan', 't-1', 'p-1', 'v1', '孤儿用例', 'api-gone', ?, '[]', '[]', "
            "'legacy', ?, ?)",
            ('{"method": "GET", "path": "/orphan"}', now, now),
        )
    foreign_api = _item(
        runtime,
        "apis/create",
        {"projectVersionId": "v1", "name": "别处接口", "method": "GET", "path": "/echo"},
        project="p-2",
    )
    foreign = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "别处用例",
            "apiId": foreign_api["id"],
            "request": {"method": "GET", "path": "/echo"},
        },
        project="p-2",
    )
    scenario = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "编排",
            "itemIds": [items[0]["id"], items[1]["id"]],
        },
    )

    ids = [item["id"] for item in items]
    count = _count_store_sessions(store)

    before = count()
    found = store.find_test_items(
        "t-1", "p-1", [*ids, "test-missing", "test-orphan", *ids, foreign["id"]]
    )
    assert count() - before == 1
    assert set(found) == {*ids, "test-orphan"}
    for item_id in [*ids, "test-orphan"]:
        assert found[item_id] == store.find_test_item("t-1", "p-1", item_id)
    assert found[ids[0]]["api"]["id"] == api["id"]  # 多条用例共用一个接口：接口行只补一次
    assert found["test-orphan"]["api"] is None

    before = count()
    assert store.find_test_items("t-1", "p-2", ids) == {}  # 别的项目看不到
    assert count() - before == 1
    assert store.find_test_items("t-1", "p-1", []) == {} and count() == before + 1  # 没有 id：不开会话

    # 超过单条 IN 语句的上限就分块，但仍是同一次会话、同一批结果。
    monkeypatch.setattr(at.store, "MAX_ID_LOOKUP", 2)
    before = count()
    chunked = store.find_test_items("t-1", "p-1", [*ids, "test-orphan", "test-missing"])
    assert count() - before == 1 and chunked == found

    before = count()
    scenarios = store.find_scenarios(
        "t-1", "p-1", [scenario["id"], "scn-missing", scenario["id"]]
    )
    assert count() - before == 1 and set(scenarios) == {scenario["id"]}
    assert scenarios[scenario["id"]] == store.find_scenario("t-1", "p-1", scenario["id"])
    assert store.find_scenarios("t-1", "p-2", [scenario["id"]]) == {}  # 别的项目看不到
    assert store.find_scenarios("t-1", "p-1", []) == {} and count() - before == 3  # 没有 id：不开会话


def _launch_suite_and_count(
    runtime: Any, suite: dict[str, Any], count: Callable[[], int]
) -> tuple[int, int, str]:
    """``suites/run`` one suite the way the host calls it (a files client is present).

    Returns how many store sessions were opened before the call answered, how many more before
    the engine marked the run running (i.e. before the first request goes out), and the run id.
    The engine is held back until the launch was measured so the two numbers cannot blur.
    """
    gate = threading.Event()
    marks: list[int] = []
    engine, store = runtime._engine, runtime.store
    original_execute, original_mark = engine.execute, store.mark_run_running

    def gated_execute(*args: Any, **kwargs: Any) -> None:
        gate.wait(20)
        original_execute(*args, **kwargs)

    def marking(*args: Any, **kwargs: Any) -> None:
        marks.append(count())
        original_mark(*args, **kwargs)

    engine.execute, store.mark_run_running = gated_execute, marking
    try:
        before = count()
        res = runtime.handle_invoke(
            "suites/run", {"id": suite["id"], "_host": _host()}, host_files=object()
        )
        assert res.get("ok") is True, res
        launch = count() - before
        gate.set()
        for active in list(runtime._active.values()):
            active.thread.join(20)
        return launch, marks[0] - before - launch, str(res["item"]["id"])
    finally:
        engine.execute, store.mark_run_running = original_execute, original_mark


def test_suite_launch_opens_a_constant_number_of_store_sessions(
    runtime: Any, target: str
) -> None:
    """WHTEST-2555：套件从点「运行」到接口返回、再到首条用例开始执行，两段各自只开固定次数的
    SQLite 会话，不随套件里接口用例 / 场景用例的条数增长。每次会话都要开关一次连接，测试环境的
    插件库在网络盘上：逐条查询让 94 条用例的套件 11 秒才响应，返回后还要再等几秒才开跑。"""
    env = _seed_environment(runtime, target)
    passing = [{"source": "status", "operator": "eq", "value": "200"}]

    def build(label: str, item_count: int, scenario_count: int) -> dict[str, Any]:
        cases = [
            _create_item(runtime, f"{label}用例 {n}", "/echo", assertions=passing)
            for n in range(item_count)
        ]
        scenarios = [
            _item(
                runtime,
                "scenarios/create",
                {
                    "projectVersionId": "v1",
                    "name": f"{label}场景 {n}",
                    "steps": [
                        {
                            "type": "case",
                            "itemId": cases[n % item_count]["id"],
                            "request": {"method": "GET", "path": "/echo"},
                        },
                        {"type": "case", "itemId": cases[(n + 1) % item_count]["id"]},
                    ],
                },
            )
            for n in range(scenario_count)
        ]
        return _item(
            runtime,
            "suites/create",
            {
                "projectVersionId": "v1",
                "name": f"{label}套件",
                "itemIds": [case["id"] for case in cases],
                "scenarioIds": [scenario["id"] for scenario in scenarios],
                "environmentId": env["id"],
            },
        )

    count = _count_store_sessions(runtime.store)
    small = build("小", 2, 1)
    large = build("大", 12, 3)
    small_launch, small_plan, small_run = _launch_suite_and_count(runtime, small, count)
    large_launch, large_plan, large_run = _launch_suite_and_count(runtime, large, count)
    # 读套件、查活跃执行、场景一批、环境、接口用例一批、建执行：与条数无关。
    assert small_launch == large_launch <= 8, (small_launch, large_launch)
    # 读执行、接口用例一批、场景一批、标记开始：与条数无关。
    assert small_plan == large_plan <= 4, (small_plan, large_plan)
    for run_id, passed in ((small_run, 3), (large_run, 15)):
        done = _wait_run(runtime, run_id)
        assert done["status"] == "done" and done["passed"] == passed, done


def test_run_file_prefetch_walks_every_source_and_looks_up_only_outside_items(
    at: SimpleNamespace, runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启动执行时的文件预取（线上形态：带宿主文件客户端）。入参是启动管道已经读到的接口用例与
    场景：套件里接口用例的请求、场景步骤自带的请求直接扫；只有场景 case 步骤指向的套件外接口用例
    才回库查，并且只查一次批量；每个文件向宿主取一次。没有文件客户端时既不扫也不查。

    文件 id 的识别（``_collect_file_ids``）不在这里测：用打桩的收集器把请求上的 ``tag`` 当文件 id。"""
    inside = _create_item(runtime, "套件内用例", "/echo")
    outside = _create_item(runtime, "套件外用例", "/echo")

    def collect(value: Any, out: set[str]) -> None:
        if isinstance(value, dict) and value.get("tag"):
            out.add(str(value["tag"]))

    lookups: list[list[str]] = []
    real_find = runtime.store.find_test_items

    def recording_find(tenant: str, project: str, ids: list[str]) -> dict[str, Any]:
        lookups.append(list(ids))
        found = real_find(tenant, project, ids)
        for row in found.values():
            row["request"] = {"tag": f"file-{row['name']}"}
        return found

    monkeypatch.setattr(at.worker.ApiTestingRuntime, "_collect_file_ids", staticmethod(collect))
    monkeypatch.setattr(runtime.store, "find_test_items", recording_find)

    class HostFiles:
        def __init__(self) -> None:
            self.fetched: list[str] = []

        def get_bytes(self, file_id: str) -> tuple[dict[str, str], bytes]:
            self.fetched.append(file_id)
            return {"filename": "a.txt", "contentType": "text/plain"}, file_id.encode()

    def scope_with(files: Any) -> Any:
        host = at.worker.HostContext.from_payload({"_host": _host()}, default_tenant="t-1")
        return runtime._scope_for({}, host, files)

    items = {inside["id"]: {"id": inside["id"], "request": {"tag": "file-in"}}}
    scenarios = {
        "scn-1": {
            "id": "scn-1",
            "steps": [
                {"type": "api", "request": {"tag": "file-step"}},
                {"type": "case", "itemId": inside["id"]},  # 套件里已有：不再回库
                {"type": "case", "itemId": outside["id"]},  # 套件外：回库查
                {"type": "case", "itemId": f"  {outside['id']} "},  # 去空白后同一个：只算一次
                {"type": "case", "itemId": "   "},
                "wait 步骤不是对象",
            ],
        }
    }

    files = HostFiles()
    prefetched = runtime._prefetch_run_files(scope_with(files), items, scenarios)
    assert lookups == [[outside["id"]]]
    assert sorted(files.fetched) == ["file-in", "file-step", "file-套件外用例"]
    assert set(prefetched) == set(files.fetched)

    # 没有文件客户端（旧宿主 / 直接调用）：不扫、不查。
    assert runtime._prefetch_run_files(scope_with(None), items, scenarios) == {}
    assert lookups == [[outside["id"]]]


# ---------- multipart/form-data file uploads ----------


def _upload_file(
    runtime: Any, content: bytes, name: str = "a.txt", mime: str = "text/plain", **scope: str
) -> dict[str, Any]:
    return _item(
        runtime,
        "files/upload",
        {"filename": name, "contentType": mime, "contentBase64": _b64(content)},
        **scope,
    )


def _multipart_body(
    file_id: str = "", note: str = "alice", password: str = "", filename: str = "a.txt"
) -> str:
    parts: list[dict[str, Any]] = [
        {"key": "file", "type": "file", "fileId": file_id, "filename": filename, "enabled": True},
        {"key": "note", "type": "text", "value": note, "enabled": True},
    ]
    if password:
        parts.append({"key": "password", "type": "text", "value": password, "enabled": True})
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def test_files_upload_stores_metadata_and_bytes(
    at: SimpleNamespace, runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploaded = _upload_file(runtime, b"hello multipart", name="C:\\tmp\\a.txt")
    assert uploaded["filename"] == "a.txt"
    assert uploaded["contentType"] == "text/plain" and uploaded["size"] == 15
    assert "content" not in uploaded and "contentBase64" not in uploaded
    stored = runtime.store.load_file("t-1", "p-1", uploaded["id"])
    assert stored is not None and stored.content == b"hello multipart" and stored.filename == "a.txt"
    # Files are project-scoped: another project cannot read the same id.
    assert runtime.store.load_file("t-1", "p-2", uploaded["id"]) is None

    bad = _invoke(runtime, "files/upload", {"filename": "x.txt", "contentBase64": "???"})
    assert bad["code"] == "invalid_input"
    empty = _invoke(runtime, "files/upload", {"filename": "x.txt", "contentBase64": ""})
    assert empty["code"] == "invalid_input"

    monkeypatch.setattr(at.worker, "MAX_UPLOAD_FILE_BYTES", 4)
    too_big = _invoke(
        runtime, "files/upload", {"filename": "x.txt", "contentBase64": _b64(b"12345")}
    )
    assert too_big["code"] == "file_too_large"


def test_multipart_debug_send_builds_request_and_renders_variables(
    runtime: Any, target: str
) -> None:
    env = _seed_environment(
        runtime,
        target,
        variables=[{"key": "who", "value": "tester", "secret": False}],
    )
    uploaded = _upload_file(runtime, b"PDF-BYTES", name="doc.pdf", mime="application/pdf")
    body = _multipart_body(uploaded["id"], note="hello {{who}}", filename="doc.pdf")
    res = _ok(
        runtime,
        "debug/send",
        {
            "environmentId": env["id"],
            "request": {
                "method": "POST",
                "path": "/upload",
                "bodyType": "multipart",
                "body": body,
            },
        },
    )
    echo = json.loads(res["body"])
    assert echo["headers"]["content-type"].startswith("multipart/form-data; boundary=")
    assert 'Content-Disposition: form-data; name="file"; filename="doc.pdf"' in echo["body"]
    assert "Content-Type: application/pdf" in echo["body"]
    assert "PDF-BYTES" in echo["body"]
    assert "hello tester" in echo["body"]
    # The echo preview shows the readable block, not file bytes.
    preview = res["request"]["body"]
    assert 'name="file"; filename="doc.pdf"' in preview
    assert "PDF-BYTES" not in preview and "<文件 doc.pdf" in preview

    # Preview works before a file is picked (no bytes are loaded for preview).
    preview_res = _ok(
        runtime,
        "debug/preview",
        {
            "environmentId": env["id"],
            "request": {
                "method": "POST",
                "path": "/upload",
                "bodyType": "multipart",
                "body": _multipart_body("", note="hello {{who}}"),
            },
        },
    )
    assert 'name="file"' in preview_res["request"]["body"]
    assert "hello tester" in preview_res["request"]["body"]
    assert "{{who}}" not in preview_res["request"]["body"]


def test_multipart_missing_or_foreign_file_is_rejected(runtime: Any, target: str) -> None:
    env = _seed_environment(runtime, target)
    missing = _invoke(
        runtime,
        "debug/send",
        {
            "environmentId": env["id"],
            "request": {
                "method": "POST",
                "path": "/upload",
                "bodyType": "multipart",
                "body": _multipart_body("", "x"),
            },
        },
    )
    assert missing["ok"] is False and missing["code"] == "request_error"
    assert "还没有选择文件" in missing["message"]

    uploaded = _upload_file(runtime, b"secret")
    foreign = _invoke(
        runtime,
        "debug/send",
        {
            "noEnvironment": True,
            "request": {
                "method": "POST",
                "path": f"{target}/upload",
                "bodyType": "multipart",
                "body": _multipart_body(uploaded["id"], "x"),
            },
        },
        project="p-2",
    )
    assert foreign["ok"] is False and foreign["code"] == "request_error"
    assert "不存在或已被删除" in foreign["message"]


def test_multipart_run_preview_redacts_sensitive_fields(runtime: Any, target: str) -> None:
    env = _seed_environment(runtime, target)
    uploaded = _upload_file(runtime, b"RUN-FILE-CONTENT", name="report.txt")
    case = _create_item(
        runtime,
        "上传文件",
        "/upload",
        method="POST",
        request={
            "method": "POST",
            "path": "/upload",
            "bodyType": "multipart",
            "body": _multipart_body(
                uploaded["id"], note="alice", password="supersecret", filename="report.txt"
            ),
        },
        assertions=[{"source": "status", "operator": "eq", "value": "200"}],
    )
    run_id = _ok(
        runtime,
        "runs/start",
        {
            "projectVersionId": "v1",
            "name": "上传",
            "itemIds": [case["id"]],
            "environmentId": env["id"],
        },
    )["item"]["id"]
    result = _wait_run(runtime, run_id)
    assert result["status"] == "done" and result["passed"] == 1, result
    row = result["results"][0]
    assert row["status"] == "passed"
    echo = json.loads(row["response"]["body"])
    assert "RUN-FILE-CONTENT" in echo["body"]
    assert 'filename="report.txt"' in echo["body"]
    assert echo["headers"]["content-type"].startswith("multipart/form-data; boundary=")
    preview = row["request"]["body"]
    assert 'name="file"; filename="report.txt"' in preview
    assert 'name="note"' in preview and "alice" in preview
    assert "supersecret" not in preview and MASK in preview
    assert "RUN-FILE-CONTENT" not in preview


def test_collect_file_ids_reads_multipart_bodies(at: SimpleNamespace) -> None:
    """启动执行时的文件预取靠 ``_collect_file_ids`` 找文件 id。multipart 请求体落库是 JSON 字符串，
    只遍历字典 / 列表时一个文件 id 都看不到：页面上传到基座文件服务的文件在套件 / 批量执行 / 场景里
    一律报「文件不存在或已被删除」。其它类型的字符串请求体里同名字段不算文件引用。"""
    collect = at.worker.ApiTestingRuntime._collect_file_ids

    def multipart(*parts: dict[str, Any]) -> str:
        return json.dumps(parts, ensure_ascii=False)

    ids: set[str] = set()
    collect(
        {
            "method": "POST",
            "path": "/upload",
            "bodyType": "multipart",
            "body": multipart(
                {"key": "file", "type": "file", "fileId": " fl-1 ", "filename": "a.txt", "enabled": True},
                {"key": "empty", "type": "file", "fileId": "", "enabled": True},
                {"key": "off", "type": "file", "fileId": "fl-2", "enabled": False},
                {"key": "note", "type": "text", "value": "x", "enabled": True},
            ),
        },
        ids,
    )
    assert ids == {"fl-1", "fl-2"}

    # 普通 JSON 请求体里的同名字段不是文件引用；解析不了的请求体直接跳过。
    collect(
        {"method": "POST", "path": "/pets", "bodyType": "json", "body": '{"fileId": "not-an-upload"}'},
        ids,
    )
    collect({"method": "POST", "path": "/upload", "bodyType": "multipart", "body": "not-json"}, ids)
    assert ids == {"fl-1", "fl-2"}

    # 请求体还是数组（未经规范化）时照旧；嵌在场景步骤里的请求也看得到。
    collect({"bodyType": "multipart", "body": [{"type": "file", "fileId": "fl-3"}]}, ids)
    collect(
        {
            "steps": [
                {
                    "type": "api",
                    "request": {
                        "bodyType": "multipart",
                        "body": multipart({"type": "file", "fileId": "fl-4"}),
                    },
                }
            ]
        },
        ids,
    )
    assert ids == {"fl-1", "fl-2", "fl-3", "fl-4"}


def test_run_reads_files_uploaded_to_the_host_and_to_the_plugin(runtime: Any, target: str) -> None:
    """带宿主文件客户端执行套件（线上形态）：页面上传到基座文件服务的文件（请求里只有基座文件 id）
    与早期经 files/upload 存在插件库里的文件都要读得到。基座文件只能在启动这一次调用里向宿主取
    （后台执行线程不能反向调用宿主）：套件里的接口用例、场景 api 步骤自带的请求、场景 case 步骤指向的
    套件外接口用例，三者引用的文件各取一次，执行用的就是这份快照。"""
    env = _seed_environment(runtime, target)
    passing = [{"source": "status", "operator": "eq", "value": "200"}]

    class HostFiles:
        """Stand-in for the SDK HostFilesClient: serves the ids it holds, None for any other."""

        def __init__(self, content: dict[str, bytes]) -> None:
            self.content = content
            self.asked: list[str] = []

        def get_bytes(self, file_id: str) -> tuple[dict[str, str], bytes] | None:
            self.asked.append(file_id)
            if file_id not in self.content:
                return None
            return {"filename": f"{file_id}.txt", "contentType": "text/plain"}, self.content[file_id]

    def upload_case(name: str, file_id: str) -> dict[str, Any]:
        return _create_item(
            runtime,
            name,
            "/upload",
            method="POST",
            request={
                "method": "POST",
                "path": "/upload",
                "bodyType": "multipart",
                "body": _multipart_body(file_id, note="x"),
            },
            assertions=passing,
        )

    host = HostFiles({f"fl-{key}": f"HOST-BYTES-{key}".encode() for key in ("in", "step", "out")})
    on_host = upload_case("基座文件用例", "fl-in")
    plugin_file_id = _upload_file(runtime, b"PLUGIN-BYTES", name="old.txt")["id"]
    in_plugin = upload_case("插件库文件用例", plugin_file_id)
    outside = upload_case("套件外用例", "fl-out")
    step_api = _seed_api(runtime, "上传接口", "/upload", method="POST")
    scenario = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "编排",
            "steps": [
                {
                    "type": "api",
                    "apiId": step_api["id"],
                    "request": {
                        "method": "POST",
                        "path": "/upload",
                        "bodyType": "multipart",
                        "body": _multipart_body("fl-step", note="x"),
                    },
                },
                {"type": "case", "itemId": outside["id"]},
            ],
        },
    )
    suite = _item(
        runtime,
        "suites/create",
        {
            "projectVersionId": "v1",
            "name": "上传套件",
            "itemIds": [on_host["id"], in_plugin["id"]],
            "scenarioIds": [scenario["id"]],
            "environmentId": env["id"],
        },
    )

    files = host
    res = runtime.handle_invoke(
        "suites/run", {"id": suite["id"], "_host": _host()}, host_files=files
    )
    assert res.get("ok") is True, res
    # 四个文件 id 各向宿主问一次；插件库那个宿主没有（回 None），执行时回落插件库。
    assert sorted(files.asked) == sorted(["fl-in", "fl-out", "fl-step", plugin_file_id])
    assert len(files.asked) == len(set(files.asked))

    def echoed(result: dict[str, Any]) -> str:
        assert result["status"] == "passed", result
        return str(json.loads(result["response"]["body"])["body"])

    done = _wait_run(runtime, str(res["item"]["id"]))
    assert done["status"] == "done" and done["passed"] == 3, done
    assert "HOST-BYTES-in" in echoed(done["results"][0])
    assert "PLUGIN-BYTES" in echoed(done["results"][1])
    step_rows = [row for row in done["results"][2]["steps"] if row.get("kind") == "item"]
    assert "HOST-BYTES-step" in echoed(step_rows[0])
    assert "HOST-BYTES-out" in echoed(step_rows[1])


def test_api_multipart_prefill_and_body_validation(runtime: Any) -> None:
    api = _seed_api(
        runtime,
        "上传接口",
        "/upload",
        method="POST",
        contentType="multipart/form-data",
        bodyExample=json.dumps(
            [
                {"key": "file", "type": "file", "filename": "a.txt"},
                {"key": "note", "type": "text", "value": "hi"},
            ],
            ensure_ascii=False,
        ),
    )
    item = _item(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "上传用例",
            "apiId": api["id"],
            "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
        },
    )
    assert item["request"]["bodyType"] == "multipart"
    parts = json.loads(item["request"]["body"])
    assert parts == [
        {"key": "file", "type": "file", "fileId": "", "filename": "a.txt", "enabled": True},
        {"key": "note", "type": "text", "value": "hi", "enabled": True},
    ]
    # Stored request is small metadata only (no file bytes travel in tests/get).
    assert "contentBase64" not in item["request"]["body"]

    invalid = _invoke(
        runtime,
        "tests/create",
        {
            "projectVersionId": "v1",
            "name": "坏请求",
            "apiId": api["id"],
            "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
            "request": {"method": "POST", "path": "/upload", "bodyType": "multipart", "body": "not-json"},
        },
    )
    assert invalid["code"] == "invalid_input"


# ---------- scenario CSV dataset (data-driven runs) ----------


def _dataset_case_steps(api_id: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "api",
            "apiId": api_id,
            "name": "取当前值",
            "request": {"method": "GET", "path": "/echo?value={{user}}"},
            "assertions": [
                {"source": "status", "operator": "eq", "value": "200"},
                # CSV 行值在断言期望值里渲染：提取到的响应值断等于当前行的列值。
                {"source": "variable", "property": "got", "operator": "eq", "value": "{{user}}"},
            ],
            "extracts": [{"variable": "got", "source": "json", "property": "$.query.value"}],
        },
        {
            "type": "api",
            "apiId": api_id,
            "name": "用当前值",
            "request": {"method": "GET", "path": "/echo?next={{got}}&account={{account}}"},
            "assertions": [{"source": "status", "operator": "eq", "value": "200"}],
        },
    ]


def test_dataset_csv_parse_and_validation(at: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    parser = at.dataset
    parsed = parser.parse_csv_bytes(
        "accounts.csv",
        "\ufeffusername,password,note\n alice ,p1,\"hello, world\"\n\nbob,p2,\"line1\nline2\"\n".encode(
            "utf-8"
        ),
    )
    assert parsed == {
        "filename": "accounts.csv",
        "columns": ["username", "password", "note"],
        "rows": [[" alice ", "p1", "hello, world"], ["bob", "p2", "line1\nline2"]],
    }
    gbk = parser.parse_csv_bytes("gbk.csv", "账号,密码\n张三,123\n".encode("gb18030"))
    assert gbk["columns"] == ["账号", "密码"] and gbk["rows"] == [["张三", "123"]]
    assert parser.parse_csv_bytes("x.csv", b"a,b\n1\n")["rows"] == [["1", ""]]

    def _err(name: str, raw: bytes) -> str:
        with pytest.raises(parser.DatasetError) as exc:
            parser.parse_csv_bytes(name, raw)
        return exc.value.message

    assert "为空" in _err("e.csv", b"")
    assert "至少需要一行数据" in _err("h.csv", b"a,b\n")
    assert "重复" in _err("d.csv", b"a,a\n1,2\n")
    assert "不是合法变量名" in _err("h.csv", b"a,bad name\n1,2\n")
    assert "表头为空" in _err("h.csv", b"a,\n1,2\n")
    assert "超过表头列数" in _err("w.csv", b"a,b\n1,2,3\n")
    assert "空字节" in _err("bin.csv", b"a,b\x00c\n1,2\n")
    monkeypatch.setattr(parser, "MAX_DATASET_CELL_CHARS", 3)
    assert "单元格" in _err("c.csv", b"a\nabcd\n")
    monkeypatch.setattr(parser, "MAX_DATASET_ROWS", 1)
    assert "最多" in _err("r.csv", b"a\n1\n2\n")
    monkeypatch.setattr(parser, "MAX_DATASET_FILE_BYTES", 4)
    assert "不能超过" in _err("s.csv", b"a\n1234\n")

    assert parser.normalize_dataset(None) is None
    assert parser.normalize_dataset(
        {"filename": "../normalized.csv", "columns": ["a"], "rows": [["1"]]}
    ) == {"filename": "normalized.csv", "columns": ["a"], "rows": [["1"]]}
    with pytest.raises(parser.DatasetError):
        parser.normalize_dataset({"columns": ["a"], "rows": [["1", "2"]]})


def test_scenarios_parse_dataset_action(
    at: SimpleNamespace, runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    res = _ok(
        runtime,
        "scenarios/parse-dataset",
        {
            "filename": "accounts.csv",
            "contentBase64": _b64(b"username,password\nalice,p1\nbob,p2\n"),
        },
    )
    assert res["dataset"] == {
        "filename": "accounts.csv",
        "columns": ["username", "password"],
        "rows": [["alice", "p1"], ["bob", "p2"]],
    }
    bad_b64 = _invoke(runtime, "scenarios/parse-dataset", {"filename": "x.csv", "contentBase64": "???"})
    assert bad_b64["code"] == "invalid_input"
    bad_csv = _invoke(
        runtime,
        "scenarios/parse-dataset",
        {"filename": "x.csv", "contentBase64": _b64(b"a,a\n1,2\n")},
    )
    assert bad_csv["code"] == "parse_failed" and "重复" in bad_csv["message"]
    monkeypatch.setattr(at.dataset, "MAX_DATASET_FILE_BYTES", 4)
    too_big = _invoke(
        runtime,
        "scenarios/parse-dataset",
        {"filename": "x.csv", "contentBase64": _b64(b"a\n1234\n")},
    )
    assert too_big["code"] == "file_too_large"


def test_scenario_dataset_persists_across_update_and_clone(runtime: Any) -> None:
    api = _seed_api(runtime, "登录", "/login", method="POST")
    dataset = {
        "filename": "accounts.csv",
        "columns": ["username", "password"],
        "rows": [["alice", "p1"], ["bob", "p2"]],
    }
    steps = [{"type": "api", "apiId": api["id"], "name": "登录", "request": {"method": "POST", "path": "/login"}}]
    scenario = _item(
        runtime,
        "scenarios/create",
        {"projectVersionId": "v1", "name": "账号遍历", "steps": steps, "dataset": dataset},
    )
    assert scenario["dataset"] == dataset
    assert (scenario["datasetName"], scenario["datasetRowCount"]) == ("accounts.csv", 2)
    stored = _item(runtime, "scenarios/get", {"id": scenario["id"]})
    assert stored["dataset"] == dataset
    listed = _ok(runtime, "scenarios/list", {"projectVersionId": "v1"})["items"][0]
    assert (listed["datasetName"], listed["datasetRowCount"]) == ("accounts.csv", 2)

    # Partial updates without a dataset field keep the stored dataset.
    renamed = _item(runtime, "scenarios/update", {"id": scenario["id"], "name": "账号遍历改名"})
    assert renamed["name"] == "账号遍历改名" and renamed["dataset"] == dataset
    desc = _item(runtime, "scenarios/update", {"id": scenario["id"], "description": "说明"})
    assert desc["dataset"] == dataset

    bad = _invoke(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "坏数据",
            "steps": steps,
            "dataset": {"filename": "x.csv", "columns": ["a", "a"], "rows": [["1", "2"]]},
        },
    )
    assert bad["code"] == "invalid_input" and "重复" in bad["message"]

    cleared = _item(runtime, "scenarios/update", {"id": scenario["id"], "dataset": None})
    assert cleared["dataset"] is None and cleared["datasetRowCount"] == 0
    _ok(runtime, "scenarios/update", {"id": scenario["id"], "dataset": dataset})

    _ok(runtime, "library/clone-from-version", {"projectVersionId": "v2", "fromVersionId": "v1"})
    cloned_id = _ok(runtime, "scenarios/list", {"projectVersionId": "v2"})["items"][0]["id"]
    assert _item(runtime, "scenarios/get", {"id": cloned_id})["dataset"] == dataset


def test_scenario_dataset_runs_each_row_in_order(runtime: Any, target: str) -> None:
    env = _seed_environment(runtime, target)
    api = _seed_api(runtime, "回显", "/echo", method="GET")
    dataset = {
        "filename": "accounts.csv",
        "columns": ["user", "account", "password"],
        "rows": [["alice", "acct1", "p1"], ["bob", "acct2", "p2"]],
    }
    scenario = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "按行执行",
            "steps": _dataset_case_steps(api["id"]),
            "dataset": dataset,
        },
    )
    run_id = _ok(
        runtime,
        "runs/start",
        {
            "projectVersionId": "v1",
            "name": "数据驱动",
            "scenarioIds": [scenario["id"]],
            "environmentId": env["id"],
        },
    )["item"]["id"]
    result = _wait_run(runtime, run_id)
    assert result["status"] == "done" and result["total"] == 2, result
    assert (result["passed"], result["failed"], result["error"]) == (2, 0, 0)
    rows = result["results"]
    assert len(rows) == 2
    for index, (user, account, password) in enumerate(
        [("alice", "acct1", "p1"), ("bob", "acct2", "p2")], start=1
    ):
        row = rows[index - 1]
        assert row["kind"] == "scenario" and row["status"] == "passed"
        # Row data is stored masked by credential-like column name; index/total are explicit.
        assert row["iteration"] == {
            "index": index,
            "total": 2,
            "data": {"user": user, "account": account, "password": MASK},
        }
        steps = row["steps"]
        assert len(steps) == 2
        assert f"value={user}" in steps[0]["request"]["url"]
        # The CSV column renders inside the assertion's expected value (same variable table
        # as request rendering); the stored echo shows the rendered row value.
        var_assert = steps[0]["assertions"][1]
        assert var_assert["source"] == "variable" and var_assert["success"] is True
        assert var_assert["expected"] == user and var_assert["actual"] == user
        # Extracted `got` stays inside the current row and feeds the next step.
        assert f"next={user}" in steps[1]["request"]["url"]
        assert f"account={account}" in steps[1]["request"]["url"]
        assert password not in steps[1]["request"]["url"]


def test_scenario_dataset_budget_counts_rows(
    at: SimpleNamespace, runtime: Any, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _seed_environment(runtime, target)
    api = _seed_api(runtime, "回显", "/echo", method="GET")
    scenario = _item(
        runtime,
        "scenarios/create",
        {
            "projectVersionId": "v1",
            "name": "预算",
            "steps": _dataset_case_steps(api["id"]),
            "dataset": {
                "filename": "accounts.csv",
                "columns": ["user", "account", "password"],
                "rows": [["alice", "acct1", "p1"], ["bob", "acct2", "p2"]],
            },
        },
    )
    monkeypatch.setattr(at.worker, "MAX_RUN_ITEMS", 3)
    res = _invoke(
        runtime,
        "runs/start",
        {
            "projectVersionId": "v1",
            "name": "超限",
            "scenarioIds": [scenario["id"]],
            "environmentId": env["id"],
        },
    )
    assert res["code"] == "invalid_input"
    assert "4 条请求" in res["message"] and "2 条结果" in res["message"]
