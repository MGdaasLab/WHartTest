"""Regression tests covering valid P0 and P1 security/architecture review fixes."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import struct
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from wharttest_ai import (
    PLATFORM_TOOL_REGISTRY,
    DefaultAgentScopeRunner,
    define_tool,
    register_platform_tool,
)
from wharttest_contracts import (
    CreateSessionInput,
    RoleCreateRequest,
    ServiceError,
    UserInviteRequest,
    UserUpdateRequest,
)
from wharttest_licensing import (
    DEFAULT_AUTHORITY,
    LicClaims,
    LicenseError,
    PluginLicenseClaim,
    build_lic_file,
    verify_lic_file,
)
from wharttest_licensing.cms_container import _decode_pub_point
from wharttest_server import PlatformRuntime, create_app
from wharttest_services.git_policy import _is_blocked as _is_git_ip_blocked
from wharttest_services.identity.common import (
    _legacy_sha256_hash,
    hash_password,
    verify_password,
)
from wharttest_services.mcp_client import RemoteMcpClient, validate_remote_mcp_url
from wharttest_services.mcp_oauth import discover_from_authorization_server
from wharttest_services.persistence import DatabasePersistenceManager
from wharttest_services.pg_driver import PostgresWireConnection


def _wire_packet(msg_type: bytes, payload: bytes) -> bytes:
    return msg_type + struct.pack("!I", len(payload) + 4) + payload


def _build_row_description(cols: list[tuple[str, int]]) -> bytes:
    body = bytearray(struct.pack("!H", len(cols)))
    for name, type_oid in cols:
        body.extend(name.encode("utf-8") + b"\x00")
        body.extend(struct.pack("!IhIhih", 0, 0, type_oid, -1, -1, 0))
    return _wire_packet(b"T", bytes(body))


def _build_data_row(values: list[bytes | None]) -> bytes:
    body = bytearray(struct.pack("!H", len(values)))
    for val in values:
        if val is None:
            body.extend(struct.pack("!i", -1))
        else:
            body.extend(struct.pack("!i", len(val)))
            body.extend(val)
    return _wire_packet(b"D", bytes(body))


class _FakeWireSocket:
    """Scripted PG wire-protocol socket for unit-testing PostgresWireConnection without PostgreSQL."""

    def __init__(self, server_chunks: list[bytes]) -> None:
        self._rx = bytearray(b"".join(server_chunks))
        self.sent: list[bytes] = []

    def sendall(self, data: bytes) -> None:
        self.sent.append(bytes(data))

    def recv(self, n: int) -> bytes:
        if not self._rx:
            return b""
        chunk = bytes(self._rx[:n])
        del self._rx[:n]
        return chunk

    def close(self) -> None:
        pass


def _make_stub_pg_conn(server_chunks: list[bytes]) -> tuple[PostgresWireConnection, _FakeWireSocket]:
    conn = PostgresWireConnection.__new__(PostgresWireConnection)
    conn.host = "127.0.0.1"
    conn.port = 5432
    conn.user = "wharttest"
    conn.password = "wharttest"
    conn.database = "wharttest"
    conn.timeout = 5.0
    conn._sslmode = "disable"
    conn._sslrootcert = None
    conn._in_transaction = False
    sock = _FakeWireSocket(server_chunks)
    conn._sock = sock  # type: ignore[assignment]
    return conn, sock


# ----------------------------------------------------------------------
# Batch C: pg_driver OID decoding, NUL guard, and explicit transactions
# ----------------------------------------------------------------------


def test_pg_driver_decodes_by_type_oid_preserving_leading_zeros_and_unicode_digits() -> None:
    row_desc = _build_row_description(
        [
            ("code_str", 25),   # text
            ("super_str", 1043),  # varchar
            ("slash_x", 25),    # text literal starting with \x
            ("num_i4", 23),     # int4
            ("flag_bool", 16),  # bool
            ("raw_bin", 17),    # bytea
        ]
    )
    data_row = _build_data_row(
        [
            b"00123",
            "²①".encode(),
            b"\\xdeadbeef",
            b"42",
            b"t",
            b"\\x4142",
        ]
    )
    ready = _wire_packet(b"Z", b"I")
    conn, _sock = _make_stub_pg_conn([row_desc, data_row, ready])

    rows = conn.execute("SELECT code_str, super_str, slash_x, num_i4, flag_bool, raw_bin FROM t")
    assert rows == [
        {
            "code_str": "00123",
            "super_str": "²①",
            "slash_x": "\\xdeadbeef",
            "num_i4": 42,
            "flag_bool": True,
            "raw_bin": b"AB",
        }
    ]


def test_pg_driver_rejects_nul_byte_in_params() -> None:
    with pytest.raises(ValueError, match="NUL"):
        PostgresWireConnection._format_param("abc\x00def")


def test_pg_driver_transaction_commit_and_rollback() -> None:
    ok_conn, ok_sock = _make_stub_pg_conn(
        [
            _wire_packet(b"Z", b"T"),  # BEGIN
            _wire_packet(b"Z", b"T"),  # SELECT 1
            _wire_packet(b"Z", b"I"),  # COMMIT
        ]
    )
    with ok_conn.transaction():
        ok_conn.execute("SELECT 1")
    queries = [pkt[5:-1].decode("utf-8") for pkt in ok_sock.sent]
    assert queries == ["BEGIN", "SELECT 1", "COMMIT"]

    fail_conn, fail_sock = _make_stub_pg_conn(
        [
            _wire_packet(b"Z", b"T"),  # BEGIN
            _wire_packet(b"Z", b"I"),  # ROLLBACK
        ]
    )
    with pytest.raises(RuntimeError, match="boom"):
        with fail_conn.transaction():
            raise RuntimeError("boom")
    fail_queries = [pkt[5:-1].decode("utf-8") for pkt in fail_sock.sent]
    assert fail_queries == ["BEGIN", "ROLLBACK"]


# ----------------------------------------------------------------------
# Batch A & F: persistence transient failure recovery + /api/state auth
# ----------------------------------------------------------------------


def test_persistence_transient_write_error_keeps_enabled_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = PlatformRuntime(database_url=":memory:")
    mgr = DatabasePersistenceManager(database_url=":memory:")
    mgr.memory_only = False
    mgr.dsn = "postgresql://wharttest:wharttest@127.0.0.1:5432/wharttest"
    mgr.backend = "postgresql"
    mgr.enabled = True

    class _BoomConn:
        def __enter__(self) -> _BoomConn:
            raise OSError("temporary network blip")

        def __exit__(self, *_a: Any) -> None:
            pass

    class _OkConn:
        def __init__(self) -> None:
            self.executed: list[str] = []

        def __enter__(self) -> _OkConn:
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

        def execute(self, sql: str, _params: Any = ()) -> list[dict[str, Any]]:
            self.executed.append(sql)
            return []

    monkeypatch.setattr(mgr, "_connect_pg", lambda: _BoomConn())
    with pytest.raises(ServiceError) as exc_info:
        mgr.save_from_runtime(rt, only="audit")
    assert exc_info.value.code == "persistence_write_failed"
    assert exc_info.value.http_status == 503
    assert mgr.enabled is True
    assert mgr.error

    ok_conn = _OkConn()
    monkeypatch.setattr(mgr, "_connect_pg", lambda: ok_conn)
    mgr.save_from_runtime(rt, only="audit")
    assert mgr.enabled is True
    assert mgr.error is None
    assert ok_conn.executed


@pytest.mark.asyncio
async def test_api_state_requires_plugin_manage_when_auth_enabled() -> None:
    rt = PlatformRuntime(database_url=":memory:")
    viewer_role = rt.core.identity.create_role(
        RoleCreateRequest(name="只读成员", code="viewer_state_test", permissions=["project.view"])
    )
    rt.core.identity.invite_user(
        UserInviteRequest(
            email="member-state@wharttest.local",
            display_name="普通成员",
            role=viewer_role.id,
            initial_password="Password@123",
        )
    )
    app = create_app(rt, require_auth=True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        unauth = await client.get("/api/state")
        assert unauth.status_code == 401

        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "member-state@wharttest.local", "password": "Password@123"},
        )
        assert login.status_code == 200, login.text

        denied = await client.get("/api/state")
        assert denied.status_code == 403


# ----------------------------------------------------------------------
# Batch B: Platform MCP OAuth user context, approval fail-closed & audit
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_platform_mcp_oauth_binds_user_enforces_approval_and_writes_oplogs() -> None:
    from wharttest_server.runtime import PlatformRuntime as _RT

    class EchoArgs(BaseModel):
        value: str = "ok"

    observed_users: list[str] = []
    rt = _RT(database_url=":memory:")
    app = create_app(rt, require_auth=False)

    def _pkce_s256(verifier: str) -> str:
        return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")

    try:
        register_platform_tool(
            define_tool(
                domain="archfix",
                action="whoami",
                description="检查请求绑定身份",
                input_model=EchoArgs,
                handler=lambda payload: (
                    observed_users.append(rt.core.identity.current_user_id)
                    or {"userId": rt.core.identity.current_user_id, "value": payload.value}
                ),
                approval="never",
                mode="读",
            )
        )
        register_platform_tool(
            define_tool(
                domain="archfix",
                action="danger_op",
                description="高危默认需审批工具",
                input_model=EchoArgs,
                handler=lambda payload: {"ran": payload.value},
                approval="always",
                mode="写",
            )
        )

        # 创建一个非默认管理员的活跃用户并用该用户签发 MCP OAuth Token
        viewer_role = rt.core.identity.create_role(
            RoleCreateRequest(name="MCP测试成员", code="mcp_member_test", permissions=["project.view"])
        )
        viewer = rt.core.identity.invite_user(
            UserInviteRequest(
                email="mcp-member@wharttest.local",
                display_name="MCP成员",
                role=viewer_role.id,
                initial_password="Password@123",
            )
        )
        viewer_id = viewer.id

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
            dcr = await client.post(
                "/oauth/register",
                json={"client_name": "MCP Audit Check", "redirect_uris": ["http://127.0.0.1:54322/cb"]},
            )
            assert dcr.status_code == 201
            client_id = dcr.json()["client_id"]

            verifier = "archfix-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
            issued = rt.core.mcp_oauth.issue_authorization_code(
                request_meta={
                    "clientId": client_id,
                    "clientName": "MCP Audit Check",
                    "redirectUri": "http://127.0.0.1:54322/cb",
                    "scope": "mcp:tools",
                    "state": "s1",
                    "resource": "",
                    "codeChallenge": _pkce_s256(verifier),
                },
                tenant_id="t-1",
                user_id=viewer_id,
                user_name="MCP成员",
                user_email="mcp-member@wharttest.local",
            )
            code = parse_qs(urlparse(issued["redirectTo"]).query)["code"][0]
            tok_resp = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:54322/cb",
                    "code_verifier": verifier,
                },
            )
            assert tok_resp.status_code == 200
            access_token = tok_resp.json()["access_token"]

            # 1. OAuth 调用 /mcp 时上下文真实身份为 viewer_id，而非 u-admin
            whoami_resp = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {access_token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "wharttest__archfix_whoami", "arguments": {"value": "hi"}},
                },
            )
            assert whoami_resp.status_code == 200
            assert whoami_resp.json()["result"]["isError"] is False
            assert observed_users == [viewer_id]

            # 2. approval="always" 工具在 /mcp 通道 fail-closed 被拒
            danger_blocked = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {access_token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "wharttest__archfix_danger_op", "arguments": {"value": "go"}},
                },
            )
            assert danger_blocked.status_code == 200
            assert danger_blocked.json()["result"]["isError"] is True
            assert "审批" in danger_blocked.json()["result"]["content"][0]["text"]

            # 3. 显式规则设 "需审批" 的工具同样被 /mcp 拦截
            rt.core.ai_gateway.update_tool_approval_rules(
                {"rules": [{"tool": "wharttest__archfix_whoami", "policy": "需审批"}]}
            )
            ask_blocked = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {access_token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "wharttest__archfix_whoami", "arguments": {"value": "x"}},
                },
            )
            assert ask_blocked.status_code == 200
            assert ask_blocked.json()["result"]["isError"] is True

            # 4. 停用授权用户账号后，原有 OAuth token 立即 fail-closed 401
            rt.core.identity.update_user(viewer_id, UserUpdateRequest(status="disabled"))
            disabled_resp = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {access_token}"},
                json={"jsonrpc": "2.0", "id": 4, "method": "ping"},
            )
            assert disabled_resp.status_code == 401

            # 5. /mcp 写请求写入操作日志（actor=viewer_id, module=ai），且无明文令牌泄露
            oplogs = (await client.get("/api/v1/security/oplogs", params={"page": 1, "page_size": 100})).json()["items"]
            mcp_logs = [item for item in oplogs if item["path"] == "/mcp"]
            assert mcp_logs
            assert any(item["actor"] == viewer_id and item["module"] == "ai" for item in mcp_logs)
            assert access_token not in json.dumps(mcp_logs, ensure_ascii=False)
    finally:
        PLATFORM_TOOL_REGISTRY.clear()


# ----------------------------------------------------------------------
# Batch D: scrypt password KDF + .lic curve point & fail-closed Root CA
# ----------------------------------------------------------------------


def test_password_scrypt_and_legacy_rehash_on_login() -> None:
    hashed = hash_password("Secret#123")
    assert hashed.startswith("scrypt$")
    assert verify_password("Secret#123", hashed)
    assert not verify_password("Wrong#123", hashed)

    rt = PlatformRuntime(database_url=":memory:")
    admin_user = rt.core.identity._users["u-admin"]
    admin_user["passwordHash"] = _legacy_sha256_hash("Admin@2026!", "legacy1234567890")
    resp = rt.core.identity.login(
        type("LoginReq", (), {"email": admin_user["email"], "password": "Admin@2026!", "mfa_code": None, "remember_me": False})()  # type: ignore[arg-type]
    )
    assert resp.ok is True
    assert str(admin_user["passwordHash"]).startswith("scrypt$")
    assert verify_password("Admin@2026!", str(admin_user["passwordHash"]))


def test_lic_rejects_off_curve_point_and_missing_root_ca_outside_pytest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    off_curve_raw = b"\x04" + (1).to_bytes(32, "big") + (1).to_bytes(32, "big")
    with pytest.raises(ValueError, match="not on P-256 curve"):
        _decode_pub_point(off_curve_raw)

    claims = LicClaims(
        v=1,
        id="LIC-CA-CHECK",
        cust="cust-1",
        fingerprint="sha256:fp-1",
        issued_at=1700000000,
        not_after=1900000000,
        plugins=[
            PluginLicenseClaim(
                id="wharttest.module.sec",
                sku="wharttest.module.sec",
                seats=1,
                seat_mode="named",
                expires_at=1900000000,
                grace_days=7,
            )
        ],
    )
    lic_bytes = build_lic_file(claims)

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("WHARTTEST_ALLOW_DEV_LICENSE_CA", raising=False)
    monkeypatch.delenv("WHARTTEST_LICENSE_ROOT_CA_PEM", raising=False)

    with pytest.raises(LicenseError) as uncfg:
        verify_lic_file(lic_bytes, expected_fingerprint="sha256:fp-1")
    assert uncfg.value.code == "license_root_ca_unconfigured"

    monkeypatch.setenv("WHARTTEST_LICENSE_ROOT_CA_PEM", DEFAULT_AUTHORITY.root_ca_pem.decode("utf-8"))
    verified = verify_lic_file(lic_bytes, expected_fingerprint="sha256:fp-1")
    assert verified.id == "LIC-CA-CHECK"


# ----------------------------------------------------------------------
# Batch F: MCP SSRF / redirects / SSE origin, Git IPv6, ALLOW rule, AI eviction
# ----------------------------------------------------------------------


def test_remote_mcp_ssrf_redirects_and_sse_same_origin() -> None:
    for bad in (
        "http://169.254.169.254/latest/meta-data",
        "http://100.100.100.200/latest/meta-data",
        "http://metadata.google.internal/computeMetadata/v1/",
    ):
        with pytest.raises(ServiceError) as err:
            validate_remote_mcp_url(bad)
        assert err.value.code == "blocked_mcp_url"

    client = RemoteMcpClient(url="https://mcp.example.com/sse", transport="SSE")
    with client._open_http_client() as hc:
        assert hc.follow_redirects is False

    dummy_resp = httpx.Response(200, request=httpx.Request("GET", "https://mcp.example.com/sse"))
    with pytest.raises(ServiceError) as origin_err:
        client._sse_open_post_url(dummy_resp, iter([("endpoint", "https://evil.example.org/post")]))
    assert "跨域" in origin_err.value.message


def test_oauth_metadata_rejects_non_http_endpoints() -> None:
    doc = {
        "authorization_endpoint": "javascript:alert(1)",
        "token_endpoint": "https://auth.example.com/token",
    }
    handler = lambda req: httpx.Response(200, json=doc)  # noqa: E731
    factory = lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw)  # noqa: E731
    with pytest.raises(ServiceError, match="仅允许 http/https"):
        discover_from_authorization_server(
            "https://auth.example.com",
            resource_url="https://mcp.example.com/mcp",
            http_client_factory=factory,
        )


def test_git_policy_blocks_6to4_and_nat64_ipv6() -> None:
    assert _is_git_ip_blocked(ipaddress.ip_address("2002:0a00:0001::1"), allow_loopback=True)
    assert _is_git_ip_blocked(ipaddress.ip_address("64:ff9b::10.0.0.1"), allow_loopback=True)
    assert _is_git_ip_blocked(ipaddress.ip_address("64:ff9b:1::10.0.0.1"), allow_loopback=True)


@pytest.mark.asyncio
async def test_ai_runner_eviction_preserves_active_turn_sessions() -> None:
    runner = DefaultAgentScopeRunner()
    created_ids: list[str] = []
    for idx in range(205):
        sess = await runner.create_session(
            CreateSessionInput(
                tenant_id="t-1",
                project_id="p-1",
                preset_id="platform-assistant",
                model_profile="m-1",
            )
        )
        if idx == 0:
            sess._active_turns = 1
        created_ids.append(sess.native_session_id)

    assert len(runner._sessions) == 200
    assert created_ids[0] in runner._sessions
