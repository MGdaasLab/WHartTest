"""WHTEST-999 / 1000 / 1004 / 997 / 1151 / 1159 / 1206 回归：MCP 客户端 DNS 钉住、异步解析与受控重定向。"""

from __future__ import annotations

import asyncio
import json
import socket
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from wharttest_contracts import ServiceError
from wharttest_services import mcp_client as mcp_client_module
from wharttest_services.mcp_client import RemoteMcpClient

_ORIG_HTTPX_CLIENT = httpx.Client


@pytest.fixture(autouse=True)
def _clear_mcp_dns_cache():
    mcp_client_module._MCP_DNS_CACHE.clear()
    mcp_client_module._MCP_DNS_CACHE_SWEEP_AT = 0.0
    yield
    mcp_client_module._MCP_DNS_CACHE.clear()
    mcp_client_module._MCP_DNS_CACHE_SWEEP_AT = 0.0


def _addr(ip: str) -> tuple[Any, ...]:
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return (family, socket.SOCK_STREAM, 6, "", (ip, 0))


def _rpc_response(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content.decode("utf-8")) if request.content else {}
    method = body.get("method")
    req_id = body.get("id")
    if method == "initialize":
        return httpx.Response(
            200,
            headers={"Mcp-Session-Id": "sess-pin", "Content-Type": "application/json"},
            json={
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "serverInfo": {"name": "pin-test", "version": "1.0"},
                },
            },
            request=request,
        )
    if method == "notifications/initialized":
        return httpx.Response(202, request=request)
    if method == "tools/list":
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {"name": "echo", "description": "d", "inputSchema": {"type": "object", "properties": {}}}
                    ]
                },
            },
            request=request,
        )
    return httpx.Response(404, request=request)


# ----------------------------------------------------------------------
# WHTEST-999：DNS rebinding —— 校验期解析结果必须钉住到连接
# ----------------------------------------------------------------------


def test_pinned_transport_connects_to_validated_ip_not_rebound_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原缺陷复现：校验期解析到公网 IP，连接前 DNS 重绑定到元数据地址。

    修复后连接只发往校验期已验证的 IP（Host / SNI 保持原域名），且全程只解析一次；
    旧实现里 httpx 会在连接期二次独立解析，重绑定即绕过黑名单。
    """
    answers = [[_addr("93.184.216.34")], [_addr("169.254.169.254")]]
    calls: list[str] = []

    def fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        calls.append(host)
        return answers[min(len(calls) - 1, 1)]

    monkeypatch.setattr(mcp_client_module.socket, "getaddrinfo", fake_getaddrinfo)
    seen: list[httpx.Request] = []

    def fake_handle(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _rpc_response(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_handle)
    client = RemoteMcpClient(
        url="https://rebind.example.com/mcp", transport="HTTP", auth_token="tok"
    )
    discovered = client.discover_tools()
    assert [t["name"] for t in discovered["tools"]] == ["echo"]
    # 只在校验期解析一次；连接期不再独立解析（rebinding 窗口被消除）
    assert calls == ["rebind.example.com"]
    assert seen and all(r.url.host == "93.184.216.34" for r in seen)
    assert all(r.headers["host"] == "rebind.example.com" for r in seen)
    assert all(r.extensions.get("sni_hostname") == "rebind.example.com" for r in seen)


def test_rebind_after_cache_ttl_is_blocked_before_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缓存过期后重新解析：此时 DNS 已重绑定到元数据地址，必须在建立连接前拒绝。"""
    answers = iter([[_addr("93.184.216.34")], [_addr("169.254.169.254")]])
    monkeypatch.setattr(
        mcp_client_module.socket, "getaddrinfo", lambda *a, **k: next(answers)
    )
    client = RemoteMcpClient(url="https://rebind-ttl.example.com/mcp", transport="HTTP")
    host = "rebind-ttl.example.com"
    _expires, ips = mcp_client_module._MCP_DNS_CACHE[host]
    mcp_client_module._MCP_DNS_CACHE[host] = (time.monotonic() - 1.0, ips)
    with pytest.raises(ServiceError) as err:
        client.discover_tools()
    assert err.value.code == "blocked_mcp_url"


def test_pinned_transport_failover_to_next_validated_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """多条 A 记录：首个已校验 IP 连接失败时按序切换下一个（仅连接阶段错误）。"""
    infos = [_addr("93.184.216.34"), _addr("93.184.216.35")]
    monkeypatch.setattr(mcp_client_module.socket, "getaddrinfo", lambda *a, **k: infos)
    tried: list[str] = []

    def fake_handle(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        tried.append(request.url.host)
        if request.url.host == "93.184.216.34":
            raise httpx.ConnectError("connection refused", request=request)
        return _rpc_response(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_handle)
    client = RemoteMcpClient(url="https://failover.example.com/mcp", transport="HTTP")
    assert [t["name"] for t in client.discover_tools()["tools"]] == ["echo"]
    assert "93.184.216.35" in tried


# ----------------------------------------------------------------------
# WHTEST-1000：异步路径不得阻塞 DNS
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_validate_on_loop_never_blocks_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """事件循环上构造 / 校验（聊天装配形态）：冷缓存也不得调用阻塞 getaddrinfo。"""

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("事件循环上发生了阻塞 DNS 解析")

    monkeypatch.setattr(mcp_client_module.socket, "getaddrinfo", boom)
    assert (
        mcp_client_module.validate_remote_mcp_url("https://cold.example.com/mcp")
        == "https://cold.example.com/mcp"
    )
    client = RemoteMcpClient(url="https://cold-chat.example.com/mcp", transport="HTTP")
    assert client.url == "https://cold-chat.example.com/mcp"
    # 结构 / 字面量黑名单在循环上仍然即时生效（不依赖 DNS）
    with pytest.raises(ServiceError) as err:
        mcp_client_module.validate_remote_mcp_url("http://169.254.169.254/latest")
    assert err.value.code == "blocked_mcp_url"


@pytest.mark.asyncio
async def test_async_validator_uses_loop_getaddrinfo_and_warms_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """异步校验走 loop.getaddrinfo；结果入缓存后同步校验 / 连接复用，不再阻塞解析。"""

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("异步校验路径发生了阻塞 DNS 解析")

    monkeypatch.setattr(mcp_client_module.socket, "getaddrinfo", boom)
    resolved: list[str] = []
    loop = asyncio.get_running_loop()

    async def fake_loop_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        resolved.append(host)
        return [_addr("93.184.216.34")]

    monkeypatch.setattr(loop, "getaddrinfo", fake_loop_getaddrinfo)
    await mcp_client_module.validate_remote_mcp_url_async("https://warm.example.com/mcp")
    assert resolved == ["warm.example.com"]
    # 缓存命中：同步校验不再触发任何解析
    assert (
        mcp_client_module.validate_remote_mcp_url("https://warm.example.com/mcp")
        == "https://warm.example.com/mcp"
    )
    assert resolved == ["warm.example.com"]

    async def blocked_loop_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        return [_addr("169.254.169.254")]

    monkeypatch.setattr(loop, "getaddrinfo", blocked_loop_getaddrinfo)
    with pytest.raises(ServiceError) as err:
        await mcp_client_module.validate_remote_mcp_url_async("https://evil.example.com/mcp")
    assert err.value.code == "blocked_mcp_url"


# ----------------------------------------------------------------------
# WHTEST-1004：受控重定向（同源保留凭据，跨源 / 降级剥离，逐跳 SSRF 校验）
# ----------------------------------------------------------------------


def _factory(handler: Any) -> Any:
    # 自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输、只构造一次（WHTEST-1206）。
    def factory(*, timeout: Any = None, follow_redirects: bool = False) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(handler),
            timeout=timeout,
            follow_redirects=follow_redirects,
        )

    return factory


def test_same_origin_307_trailing_slash_redirect_keeps_credentials() -> None:
    """原缺陷复现：POST /mcp 被 307 补尾斜杠，旧实现一刀切禁用重定向导致协议错误。"""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/mcp":
            return httpx.Response(307, headers={"Location": "/mcp/"})
        return _rpc_response(request)

    client = RemoteMcpClient(
        url="https://93.184.216.34/mcp",
        transport="HTTP",
        auth_token="tok",
        http_client_factory=_factory(handler),
    )
    assert [t["name"] for t in client.discover_tools()["tools"]] == ["echo"]
    posts = [r for r in seen if r.method == "POST" and r.url.path == "/mcp/"]
    assert posts and all(r.headers.get("authorization") == "Bearer tok" for r in posts)


def test_http_to_https_upgrade_redirect_keeps_credentials() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.scheme == "http":
            return httpx.Response(
                308, headers={"Location": "https://93.184.216.34/mcp"}
            )
        return _rpc_response(request)

    client = RemoteMcpClient(
        url="http://93.184.216.34/mcp",
        transport="HTTP",
        auth_token="tok",
        http_client_factory=_factory(handler),
    )
    assert client.discover_tools()["tools"]
    secure = [r for r in seen if r.url.scheme == "https"]
    assert secure and all(r.headers.get("authorization") == "Bearer tok" for r in secure)


def test_cross_origin_redirect_strips_credentials_but_follows() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "93.184.216.34":
            return httpx.Response(
                307, headers={"Location": "https://93.184.216.35/mcp"}
            )
        # 跨源目标绝不能收到凭据：Authorization / 自定义密钥头 / 会话 ID 一律剥离
        assert "authorization" not in request.headers
        assert "x-api-key" not in request.headers
        assert "mcp-session-id" not in request.headers
        return _rpc_response(request)

    client = RemoteMcpClient(
        url="https://93.184.216.34/mcp",
        transport="HTTP",
        auth_token="tok",
        headers={"X-Api-Key": "secret"},
        http_client_factory=_factory(handler),
    )
    assert client.discover_tools()["tools"]
    assert any(r.url.host == "93.184.216.35" for r in seen)


def test_https_to_http_downgrade_redirect_strips_credentials() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "https":
            return httpx.Response(
                307, headers={"Location": "http://93.184.216.34/mcp"}
            )
        assert "authorization" not in request.headers
        return _rpc_response(request)

    client = RemoteMcpClient(
        url="https://93.184.216.34/mcp",
        transport="HTTP",
        auth_token="tok",
        http_client_factory=_factory(handler),
    )
    assert client.discover_tools()["tools"]


def test_redirect_to_metadata_ip_is_blocked_per_hop() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            307, headers={"Location": "http://169.254.169.254/latest/meta-data"}
        )

    client = RemoteMcpClient(
        url="https://93.184.216.34/mcp",
        transport="HTTP",
        http_client_factory=_factory(handler),
    )
    with pytest.raises(ServiceError) as err:
        client.discover_tools()
    assert err.value.code == "blocked_mcp_url"


def test_redirect_loop_is_capped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(307, headers={"Location": "/mcp"})

    client = RemoteMcpClient(
        url="https://93.184.216.34/mcp",
        transport="HTTP",
        http_client_factory=_factory(handler),
    )
    with pytest.raises(ServiceError) as err:
        client.discover_tools()
    assert err.value.code == "mcp_protocol_error"
    assert "上限" in err.value.message


def test_redirect_without_location_is_protocol_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(307)

    client = RemoteMcpClient(
        url="https://93.184.216.34/mcp",
        transport="HTTP",
        http_client_factory=_factory(handler),
    )
    with pytest.raises(ServiceError) as err:
        client.discover_tools()
    assert err.value.code == "mcp_protocol_error"


def test_sse_get_redirect_and_relative_endpoint_resolve_to_final_url() -> None:
    """SSE 握手 GET 被 307 补尾斜杠后，相对 endpoint 以最终 URL 为基准解析。"""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET" and request.url.path == "/sse":
            return httpx.Response(307, headers={"Location": "/sse/"})
        if request.method == "GET" and request.url.path == "/sse/":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=b"event: endpoint\ndata: messages?sessionId=abc\n\n",
            )
        if request.method == "POST" and request.url.path == "/sse/messages":
            assert request.url.params.get("sessionId") == "abc"
            assert request.headers.get("authorization") == "Bearer tok"
            return _rpc_response(request)
        return httpx.Response(404)

    client = RemoteMcpClient(
        url="https://93.184.216.34/sse",
        transport="SSE",
        auth_token="tok",
        http_client_factory=_factory(handler),
    )
    assert [t["name"] for t in client.discover_tools()["tools"]] == ["echo"]
    assert any(r.method == "GET" and r.url.path == "/sse/" for r in seen)


# ----------------------------------------------------------------------
# WHTEST-1159：中间重定向响应读完 + close，连接回连接池
# ----------------------------------------------------------------------


class _PoolLikeStream(httpx.SyncByteStream):
    """模拟 httpcore 连接池语义的响应流：读到 EOF 后 close 才回池，未读完就 close 即断开连接。"""

    def __init__(self, body: bytes, log: list[str], name: str) -> None:
        self._body = body
        self._log = log
        self._name = name
        self._sent = 0
        self.eof = False
        self.pooled = False

    def __iter__(self) -> Iterator[bytes]:
        # 分两块吐出，保证「只读了一部分」与「读到 EOF」可区分。
        step = max(1, len(self._body) // 2)
        while self._sent < len(self._body):
            chunk = self._body[self._sent : self._sent + step]
            self._sent += len(chunk)
            yield chunk
        self.eof = True
        self._log.append(f"{self._name}:eof")

    def close(self) -> None:
        self.pooled = self.eof
        self._log.append(f"{self._name}:close(pooled={self.pooled})")


def _redirect_then_ok_handler(
    log: list[str], streams: list[_PoolLikeStream], *, body: bytes = b"redirect-body"
) -> Any:
    """首个请求回 307 补尾斜杠（带响应体），之后按正常 MCP 握手应答。"""

    def handler(request: httpx.Request) -> httpx.Response:
        log.append(f"request:{request.method}:{request.url.path}")
        if request.url.path in ("/mcp", "/sse"):
            stream = _PoolLikeStream(body, log, "hop1")
            streams.append(stream)
            return httpx.Response(307, headers={"Location": request.url.path + "/"}, stream=stream)
        if request.url.path == "/sse/":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=b"event: endpoint\ndata: messages?sessionId=abc\n\n",
            )
        return _rpc_response(request)

    return handler


def _assert_every_hop_released_before_following(log: list[str], *, redirected: str) -> None:
    """每个被重定向的请求，其中间响应都在下一跳请求发出之前 close。"""
    closes = 0
    for i, entry in enumerate(log):
        if entry != f"request:{redirected}":
            continue
        next_request = next(j for j in range(i + 1, len(log)) if log[j].startswith("request:"))
        close_at = next(j for j in range(i, len(log)) if log[j].startswith("hop1:close("))
        assert close_at < next_request, log
        closes += 1
    assert closes >= 1, log


def test_http_intermediate_redirect_response_is_drained_before_next_hop() -> None:
    """HTTP 请求路径：中间重定向响应在下一跳发出前已读到 EOF 并 close（连接回池）。"""
    log: list[str] = []
    streams: list[_PoolLikeStream] = []
    client = RemoteMcpClient(
        url="https://93.184.216.34/mcp",
        transport="HTTP",
        auth_token="tok",
        http_client_factory=_factory(_redirect_then_ok_handler(log, streams)),
    )
    assert [t["name"] for t in client.discover_tools()["tools"]] == ["echo"]
    # 一次会话的三个请求（initialize / initialized 通知 / tools/list）各自被补尾斜杠重定向。
    assert len(streams) == 3
    assert all(s.eof and s.pooled for s in streams), log
    _assert_every_hop_released_before_following(log, redirected="POST:/mcp")


def test_sse_intermediate_redirect_response_is_drained_before_next_hop() -> None:
    """原缺陷复现：SSE GET 流的中间重定向响应未读体就随 with 关闭，httpcore 直接断连、不回池。"""
    log: list[str] = []
    streams: list[_PoolLikeStream] = []
    client = RemoteMcpClient(
        url="https://93.184.216.34/sse",
        transport="SSE",
        auth_token="tok",
        http_client_factory=_factory(_redirect_then_ok_handler(log, streams)),
    )
    assert [t["name"] for t in client.discover_tools()["tools"]] == ["echo"]
    assert len(streams) == 1
    assert streams[0].eof, log
    assert streams[0].pooled, log
    _assert_every_hop_released_before_following(log, redirected="GET:/sse")


def test_oversized_redirect_body_is_not_read_unbounded_and_redirect_is_followed() -> None:
    """排空有上限：超大中间响应体不无界读入，直接 close（连接不回池），重定向照常跟随。"""
    log: list[str] = []
    streams: list[_PoolLikeStream] = []
    cap = mcp_client_module._MAX_REDIRECT_BODY_DRAIN_BYTES
    client = RemoteMcpClient(
        url="https://93.184.216.34/sse",
        transport="SSE",
        http_client_factory=_factory(
            _redirect_then_ok_handler(log, streams, body=b"x" * (cap * 3))
        ),
    )
    assert [t["name"] for t in client.discover_tools()["tools"]] == ["echo"]
    assert len(streams) == 1
    assert streams[0].eof is False and streams[0].pooled is False, log
    _assert_every_hop_released_before_following(log, redirected="GET:/sse")


def test_blocked_redirect_target_still_releases_intermediate_response() -> None:
    """重定向目标被 SSRF 校验拒绝时，中间响应同样已读完并关闭，不留给 GC。"""
    log: list[str] = []
    streams: list[_PoolLikeStream] = []

    def handler(request: httpx.Request) -> httpx.Response:
        stream = _PoolLikeStream(b"redirect-body", log, "hop1")
        streams.append(stream)
        return httpx.Response(
            307,
            headers={"Location": "http://169.254.169.254/latest/meta-data"},
            stream=stream,
        )

    client = RemoteMcpClient(
        url="https://93.184.216.34/mcp",
        transport="HTTP",
        http_client_factory=_factory(handler),
    )
    with pytest.raises(ServiceError) as err:
        client.discover_tools()
    assert err.value.code == "blocked_mcp_url"
    assert len(streams) == 1 and streams[0].pooled


# ----------------------------------------------------------------------
# WHTEST-1151：注入路径（factory / 被整体替换的 httpx.Client）补回 DNS 校验与连接期钉住
# ----------------------------------------------------------------------


def _passthrough_factory(**kwargs: Any) -> httpx.Client:
    """不自带传输的注入工厂：只转发构造参数。"""

    return _ORIG_HTTPX_CLIENT(**kwargs)


@pytest.mark.asyncio
async def test_injected_factory_blocks_blacklisted_dns_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原缺陷复现：事件循环上冷缓存构造（按 WHTEST-1000 跳过解析）后，注入路径不做 DNS 复核
    就把请求发了出去。修复后连接前补一次同步解析，解析到元数据地址即拒绝、一个请求都不发。"""
    monkeypatch.setattr(
        mcp_client_module.socket, "getaddrinfo", lambda *a, **k: [_addr("169.254.169.254")]
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _rpc_response(request)

    client = RemoteMcpClient(
        url="https://rebind-factory.example.com/mcp",
        transport="HTTP",
        http_client_factory=_factory(handler),
    )
    # 冷缓存：构造期确实没有解析（否则测的不是「连接前补校验」这条路径）。
    assert "rebind-factory.example.com" not in mcp_client_module._MCP_DNS_CACHE

    with pytest.raises(ServiceError) as err:
        await asyncio.to_thread(client.discover_tools)
    assert err.value.code == "blocked_mcp_url"
    assert seen == []


@pytest.mark.asyncio
async def test_injected_factory_without_own_transport_connects_to_pinned_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不自带传输的注入工厂拿到的是钉住传输：连接只发往校验期已验证的 IP，且全程只解析一次。"""
    answers = [[_addr("93.184.216.34")], [_addr("169.254.169.254")]]
    calls: list[str] = []

    def fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        calls.append(host)
        return answers[min(len(calls) - 1, 1)]

    monkeypatch.setattr(mcp_client_module.socket, "getaddrinfo", fake_getaddrinfo)
    seen: list[httpx.Request] = []

    def fake_handle(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _rpc_response(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_handle)
    client = RemoteMcpClient(
        url="https://pin-factory.example.com/mcp",
        transport="HTTP",
        http_client_factory=_passthrough_factory,
    )
    discovered = await asyncio.to_thread(client.discover_tools)
    assert [t["name"] for t in discovered["tools"]] == ["echo"]
    # 只在连接前校验解析一次；连接期复用校验结果，重绑定（第二次解析）没有机会发生。
    assert calls == ["pin-factory.example.com"]
    assert seen and all(r.url.host == "93.184.216.34" for r in seen)
    assert all(r.headers["host"] == "pin-factory.example.com" for r in seen)
    assert all(r.extensions.get("sni_hostname") == "pin-factory.example.com" for r in seen)


@pytest.mark.asyncio
async def test_injected_factory_unresolvable_host_is_left_to_connection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """解析不到不误报成黑名单：与默认路径同口径，交给连接期报「无法连接」。"""

    def nx(*args: Any, **kwargs: Any) -> list[Any]:
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(mcp_client_module.socket, "getaddrinfo", nx)
    client = RemoteMcpClient(
        url="https://nx-factory.example.com/mcp",
        transport="HTTP",
        http_client_factory=_passthrough_factory,
    )
    with pytest.raises(ServiceError) as err:
        await asyncio.to_thread(client.discover_tools)
    assert err.value.code == "mcp_unreachable"


@pytest.mark.asyncio
async def test_replaced_httpx_client_seam_is_dns_checked_and_pinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """httpx.Client 被整体替换的注入 seam：替换方不自带传输时同样先做 DNS 复核、再由钉住传输连接。"""

    class _ReplacedClient(_ORIG_HTTPX_CLIENT):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)

    monkeypatch.setattr(mcp_client_module.httpx, "Client", _ReplacedClient)
    answers = [[_addr("93.184.216.34")], [_addr("169.254.169.254")]]
    calls: list[str] = []

    def fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        calls.append(host)
        return answers[min(len(calls) - 1, 1)]

    monkeypatch.setattr(mcp_client_module.socket, "getaddrinfo", fake_getaddrinfo)
    seen: list[httpx.Request] = []

    def fake_handle(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _rpc_response(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_handle)
    client = RemoteMcpClient(url="https://pin-replaced.example.com/mcp", transport="HTTP")
    assert [t["name"] for t in (await asyncio.to_thread(client.discover_tools))["tools"]] == [
        "echo"
    ]
    assert calls == ["pin-replaced.example.com"]
    assert seen and all(r.url.host == "93.184.216.34" for r in seen)
    assert all(r.headers["host"] == "pin-replaced.example.com" for r in seen)

# WHTEST-1151：注入分支（factory / httpx.Client 整体替换）不得静默失去 DNS 校验
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_factory_branch_revalidates_dns_before_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原缺陷复现：事件循环上冷缓存构造跳过 DNS 校验，factory 分支又不注入钉住传输——
    修复前连接期会直发重绑定后的元数据地址；修复后打开连接前必须补一次同步解析兜底，
    命中受限网段 fail-closed 拒绝，且 factory 不得被调用。"""
    monkeypatch.setattr(
        mcp_client_module.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [_addr("169.254.169.254")],
    )
    factory_called: list[int] = []

    def factory(*, timeout: Any = None, follow_redirects: bool = False) -> httpx.Client:
        factory_called.append(1)
        return httpx.Client(
            transport=httpx.MockTransport(lambda request: _rpc_response(request)),
            timeout=timeout,
            follow_redirects=follow_redirects,
        )

    # 事件循环上构造：DNS 校验按 WHTEST-1000 被跳过（结构校验仍过），连接期兜底必须拒绝。
    client = RemoteMcpClient(
        url="https://rebind-gap-factory.example.com/mcp",
        transport="HTTP",
        http_client_factory=factory,
    )
    with pytest.raises(ServiceError) as err:
        client._open_http_client()
    assert err.value.code == "blocked_mcp_url"
    assert factory_called == []


def test_factory_branch_still_connects_for_clean_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """兜底校验不得误伤正常主机名：解析干净的注入分支照常完成握手。"""
    monkeypatch.setattr(
        mcp_client_module.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [_addr("93.184.216.34")],
    )
    client = RemoteMcpClient(
        url="https://factory-ok.example.com/mcp",
        transport="HTTP",
        http_client_factory=_factory(lambda request: _rpc_response(request)),
    )
    assert [t["name"] for t in client.discover_tools()["tools"]] == ["echo"]


@pytest.mark.asyncio
async def test_replaced_httpx_client_branch_revalidates_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """httpx.Client 被整体替换的注入分支同样不得静默跳过：解析到受限网段一律拒绝。"""

    class _ReplacedClient(httpx.Client):
        pass

    monkeypatch.setattr(httpx, "Client", _ReplacedClient)
    monkeypatch.setattr(
        mcp_client_module.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [_addr("169.254.169.254")],
    )
    client = RemoteMcpClient(
        url="https://rebind-gap-replaced.example.com/mcp",
        transport="HTTP",
    )
    with pytest.raises(ServiceError) as err:
        client._open_http_client()
    assert err.value.code == "blocked_mcp_url"


# ----------------------------------------------------------------------
# WHTEST-1206：注入 http 客户端按签名探测、工厂只构造一次、钉住传输不得被静默弃用
# ----------------------------------------------------------------------


def test_injected_factory_with_side_effects_runs_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原缺陷复现：工厂先建客户端（副作用）再抛 TypeError，旧实现裸参重试让它跑了两遍、
    第一个产物无人关闭；修复后工厂只构造一次，它自己的错误原样上抛。"""
    monkeypatch.setattr(
        mcp_client_module.socket, "getaddrinfo", lambda *a, **k: [_addr("93.184.216.34")]
    )
    built: list[httpx.Client] = []

    def factory(**kwargs: Any) -> httpx.Client:
        built.append(httpx.Client(timeout=kwargs.get("timeout")))
        raise TypeError("工厂内部出错")

    client = RemoteMcpClient(
        url="https://factory-once.example.com/mcp", transport="HTTP", http_client_factory=factory
    )
    with pytest.raises(TypeError, match="工厂内部出错"):
        client._open_http_client()
    assert len(built) == 1
    built[0].close()


def test_kwargs_factory_that_drops_the_pinned_transport_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原缺陷复现：签名含 **kwargs 却忽略 transport 的工厂，旧实现把钉住传输静默弃用；
    修复后构造一次即 fail-closed 报错，交回的客户端被关闭，一个请求都不发。"""
    monkeypatch.setattr(
        mcp_client_module.socket, "getaddrinfo", lambda *a, **k: [_addr("93.184.216.34")]
    )
    calls: list[dict[str, Any]] = []
    closed: list[int] = []

    class _OwnTransportClient(httpx.Client):
        def close(self) -> None:
            closed.append(1)
            super().close()

    def factory(**kwargs: Any) -> httpx.Client:
        calls.append(dict(kwargs))
        kwargs.pop("transport", None)  # 收下了关键字却没用上
        return _OwnTransportClient(
            transport=httpx.MockTransport(lambda request: _rpc_response(request)), **kwargs
        )

    client = RemoteMcpClient(
        url="https://factory-drops.example.com/mcp", transport="HTTP", http_client_factory=factory
    )
    with pytest.raises(ServiceError) as err:
        client.discover_tools()
    assert err.value.code == "mcp_injected_transport_unpinned"
    assert len(calls) == 1
    assert isinstance(calls[0]["transport"], mcp_client_module._PinnedMcpTransport)
    assert closed == [1]


def test_factory_declaring_transport_receives_the_pinned_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """显式声明 transport 形参的工厂：钉住传输交给它、只构造一次，交回的客户端确实绑定了它。"""
    monkeypatch.setattr(
        mcp_client_module.socket, "getaddrinfo", lambda *a, **k: [_addr("93.184.216.34")]
    )
    seen: list[httpx.BaseTransport] = []

    def factory(
        *, timeout: float, follow_redirects: bool, transport: httpx.BaseTransport
    ) -> httpx.Client:
        seen.append(transport)
        return httpx.Client(timeout=timeout, follow_redirects=follow_redirects, transport=transport)

    client = RemoteMcpClient(
        url="https://factory-pinned.example.com/mcp", transport="HTTP", http_client_factory=factory
    )
    built = client._open_http_client()
    try:
        assert len(seen) == 1
        assert isinstance(seen[0], mcp_client_module._PinnedMcpTransport)
        assert built._transport is seen[0]  # noqa: SLF001 - httpx 没有公开的传输读取口
    finally:
        built.close()


def test_wrapping_transport_holding_the_pinned_one_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重试 / 记日志这类包装传输把钉住传输持在自己的属性里：同样算绑定，照常放行。"""
    monkeypatch.setattr(
        mcp_client_module.socket, "getaddrinfo", lambda *a, **k: [_addr("93.184.216.34")]
    )

    class _LoggingTransport(httpx.BaseTransport):
        def __init__(self, inner: httpx.BaseTransport) -> None:
            self.handled = 0
            self._inner = inner

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            self.handled += 1
            return self._inner.handle_request(request)

    def factory(
        *, transport: httpx.BaseTransport, timeout: float, follow_redirects: bool
    ) -> httpx.Client:
        return httpx.Client(
            timeout=timeout,
            follow_redirects=follow_redirects,
            transport=_LoggingTransport(transport),
        )

    client = RemoteMcpClient(
        url="https://factory-wrapped.example.com/mcp", transport="HTTP", http_client_factory=factory
    )
    built = client._open_http_client()
    try:
        wrapper = built._transport  # noqa: SLF001 - httpx 没有公开的传输读取口
        assert isinstance(wrapper, _LoggingTransport)
        assert isinstance(wrapper._inner, mcp_client_module._PinnedMcpTransport)  # noqa: SLF001
    finally:
        built.close()


def test_factory_without_transport_parameter_is_called_once_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """签名明确不接收 transport 的工厂：按既有契约视为自带传输，裸参构造一次（不再先试后重试）。"""
    monkeypatch.setattr(
        mcp_client_module.socket, "getaddrinfo", lambda *a, **k: [_addr("93.184.216.34")]
    )
    calls: list[dict[str, Any]] = []

    def factory(*, timeout: float, follow_redirects: bool) -> httpx.Client:
        calls.append({"timeout": timeout, "follow_redirects": follow_redirects})
        return httpx.Client(
            transport=httpx.MockTransport(lambda request: _rpc_response(request)),
            timeout=timeout,
            follow_redirects=follow_redirects,
        )

    client = RemoteMcpClient(
        url="https://factory-own.example.com/mcp",
        transport="HTTP",
        http_client_factory=factory,
        timeout=9,
    )
    assert [t["name"] for t in client.discover_tools()["tools"]] == ["echo"]
    assert calls == [{"timeout": 9.0, "follow_redirects": False}]


def test_replaced_httpx_client_forcing_its_own_transport_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """被整体替换的 httpx.Client 若收下 transport 又用别的传输覆盖，同样明确报错而不是静默放行。"""
    monkeypatch.setattr(
        mcp_client_module.socket, "getaddrinfo", lambda *a, **k: [_addr("93.184.216.34")]
    )

    class _ForcingClient(_ORIG_HTTPX_CLIENT):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(lambda request: _rpc_response(request))
            super().__init__(**kwargs)

    monkeypatch.setattr(mcp_client_module.httpx, "Client", _ForcingClient)
    client = RemoteMcpClient(url="https://replaced-forcing.example.com/mcp", transport="HTTP")
    with pytest.raises(ServiceError) as err:
        client._open_http_client()
    assert err.value.code == "mcp_injected_transport_unpinned"
