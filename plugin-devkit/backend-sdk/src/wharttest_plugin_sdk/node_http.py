"""Host-proxied execution-node HTTP client for T1 plugin workers (``ctx.node_http``).

Calls travel as ``host.node.httpRequest`` reverse JSON-RPC requests over the worker's stdio
channel; the control plane verifies ``node:exec`` + ``outbound:http`` capabilities, ``node.exec``
RBAC, node visibility, and injects the authoritative project outbound allowlist before forwarding
``http.request`` to the target ``wharttest-node``.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Sequence
from typing import Any

from .errors import HostRpcError
from .outbound import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_BODY_BYTES,
    MAX_RESPONSE_BYTES,
    OutboundAllowlist,
    OutboundError,
    PreparedRequest,
)


class HostNodeHttpClient:
    """Typed facade over ``host.node.httpRequest`` reverse RPC."""

    def __init__(self, host_call: Callable[[str, dict[str, Any]], dict[str, Any]]) -> None:
        self._call = host_call

    def send(
        self,
        node_id: str,
        request: PreparedRequest,
        *,
        insecure_skip_verify: bool = False,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        follow_redirects: bool = False,
        with_raw_body: bool = False,
    ) -> dict[str, Any]:
        """Execute one PreparedRequest on ``node_id`` and return an ``outbound.send()``-shaped dict."""
        clean_node = str(node_id or "").strip()
        if not clean_node:
            raise OutboundError("invalid_input", "缺少目标执行节点 nodeId。")
        payload = request.body or b""
        if len(payload) > MAX_BODY_BYTES:
            raise OutboundError("request_error", "请求体过大（上限 5 MB）。")

        raw_headers = request.headers or ()
        pairs = raw_headers.items() if isinstance(raw_headers, dict) else raw_headers
        headers: dict[str, str] = {}
        for item in pairs:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                continue
            k, v = item
            name = str(k or "").strip()
            if name:
                headers[name] = str(v if v is not None else "")

        params: dict[str, Any] = {
            "nodeId": clean_node,
            "method": str(request.method or "GET").strip().upper() or "GET",
            "url": str(request.url or "").strip(),
            "headers": headers,
            "timeoutMs": max(1000, int(round(float(timeout or DEFAULT_TIMEOUT_SECONDS) * 1000))),
            "maxResponseBytes": int(max_response_bytes or MAX_RESPONSE_BYTES),
            "insecureSkipVerify": bool(insecure_skip_verify),
            "followRedirects": bool(follow_redirects),
            "includeRawBody": bool(with_raw_body),
        }
        if payload:
            try:
                params["body"] = payload.decode("utf-8")
            except UnicodeDecodeError:
                params["bodyBase64"] = base64.b64encode(payload).decode("ascii")

        try:
            raw = self._call("host.node.httpRequest", params)
        except HostRpcError as exc:
            code = exc.code or "connect_error"
            raise OutboundError(code, exc.message) from exc

        result: dict[str, Any] = {
            "statusCode": int(raw.get("statusCode") or 0),
            "statusText": str(raw.get("statusText") or ""),
            "durationMs": int(raw.get("durationMs") or 0),
            "size": int(raw.get("size") or 0),
            "headers": dict(raw.get("headers") or {}) if isinstance(raw.get("headers"), dict) else {},
            "body": str(raw.get("body") or ""),
            "truncated": bool(raw.get("truncated")),
            "contentType": str(raw.get("contentType") or ""),
            "error": raw.get("error"),
        }
        if with_raw_body:
            b64 = raw.get("bodyBase64")
            if isinstance(b64, str) and b64:
                try:
                    result["bodyBytes"] = base64.b64decode(b64, validate=True)
                except (binascii.Error, ValueError):
                    result["bodyBytes"] = result["body"].encode("utf-8", errors="replace")
            else:
                result["bodyBytes"] = result["body"].encode("utf-8", errors="replace")
        return result

    def make_sender(self, node_id: str) -> Callable[..., dict[str, Any]]:
        """Return a drop-in replacement for ``wharttest_plugin_sdk.outbound.send`` pinned to ``node_id``."""
        clean_node = str(node_id or "").strip()

        def _node_send(
            request: PreparedRequest,
            *,
            allowed_targets: OutboundAllowlist | Sequence[str] | str | None = (),
            insecure_skip_verify: bool = False,
            timeout: float = DEFAULT_TIMEOUT_SECONDS,
            max_response_bytes: int = MAX_RESPONSE_BYTES,
            with_raw_body: bool = False,
        ) -> dict[str, Any]:
            # Control plane injects authoritative project outbound allowlist; worker argument unused.
            del allowed_targets
            return self.send(
                clean_node,
                request,
                insecure_skip_verify=insecure_skip_verify,
                timeout=timeout,
                max_response_bytes=max_response_bytes,
                with_raw_body=with_raw_body,
            )

        return _node_send
