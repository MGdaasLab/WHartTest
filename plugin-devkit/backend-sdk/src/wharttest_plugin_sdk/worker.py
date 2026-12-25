"""T1 plugin worker runtime: JSON-RPC 2.0 over stdio.

The supervisor spawns a T1 worker as a subprocess and speaks line-delimited JSON-RPC 2.0 over
stdin/stdout (``CONTRACTS-v1`` C11). This module owns the protocol envelope so a plugin only
registers action handlers::

    from wharttest_plugin_sdk import ActionContext, PluginError, PluginWorker

    worker = PluginWorker("com.example.hello", "0.1.0")

    @worker.action("items/list")
    def items_list(ctx: ActionContext) -> dict:
        return {"ok": True, "projectId": ctx.project_id, "items": []}

    if __name__ == "__main__":
        worker.run()

Protocol guarantees implemented here:

- handshake negotiation (``hello`` accept / deny for unsupported protocol versions),
  optional ``renew`` token refresh, ``health`` / ``ping``, ``shutdown`` and the optional
  ``notifications/drain`` pull method;
- stdout carries JSON-RPC frames only (UTF-8 bytes, compact JSON); diagnostics go to stderr;
- ``PluginError`` becomes the standard business failure result ``{"ok": false, "code", ...}``;
  unknown actions answer JSON-RPC ``-32601``; unexpected exceptions log to stderr and answer a
  static ``-32603`` without leaking internals;
- a result frame above the configured byte budget is replaced by a ``response_too_large``
  failure instead of emitting a line that could kill the resident worker;
- handlers may be sync or async (coroutines are awaited); host context is parsed from the
  authoritative ``_host`` payload member and stripped from ``ctx.payload``.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import os
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

from .errors import HostRpcError, PluginError
from .host import HostContext
from .notify import NotificationEvent, NotificationQueue
from .outbound import OutboundClient

PROTOCOL_VERSION = "wharttest.rpc/1"
SUPPORTED_PROTOCOL_VERSIONS = ("wharttest.rpc/1", "wharttest.rpc/0")
DEFAULT_FRAME_BUDGET_BYTES = 900_000
DEFAULT_FRAME_TOO_LARGE_MESSAGE = "结果数据量超过单帧上限，请缩小范围或分页后重试。"


class RpcErrorCode(IntEnum):
    """Standard JSON-RPC 2.0 error codes used by the T1 protocol."""

    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL_ERROR = -32603


ActionHandler = Callable[["ActionContext"], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]


def _normalize_action(name: Any) -> str:
    return str(name or "").strip().strip("/").lower()


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


async def _await_any(awaitable: Awaitable[Any]) -> Any:
    return await awaitable


@dataclass(frozen=True)
class ActionContext:
    """Everything one ``invoke`` hands to an action handler."""

    action: str
    payload: dict[str, Any]
    tenant: str
    host: HostContext
    notifications: NotificationQueue
    request_id: str = ""
    deadline_ms: int | None = None
    capability_token: str | None = None
    _log: Callable[[str], None] | None = field(default=None, repr=False, compare=False)
    _host_call: Callable[[str, dict[str, Any]], dict[str, Any]] | None = field(
        default=None, repr=False, compare=False
    )

    @property
    def files(self) -> Any:
        """Host-managed project file client (``ctx.files.put_bytes`` / ``get_bytes`` / ``list``)."""
        from .files import HostFilesClient

        return HostFilesClient(self._require_host_call())

    @property
    def host_files(self) -> Any:
        """Host-managed project file client when the host advertises ``host.files``; else None."""
        if self._host_call is None:
            return None
        from .files import HostFilesClient

        return HostFilesClient(self._host_call)

    @property
    def node_http(self) -> Any:
        """Host-proxied execution-node HTTP client when the host advertises ``host.node.http``; else None."""
        if self._host_call is None:
            return None
        from .node_http import HostNodeHttpClient

        return HostNodeHttpClient(self._host_call)

    def _require_host_call(self) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
        if self._host_call is None:
            raise PluginError(
                "host_files_unavailable",
                "当前宿主不支持基座文件服务（host.files）：请升级平台宿主后重试。",
            )
        return self._host_call

    def host_call(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Invoke a host-side reverse RPC (advertised by ``hello.hostCapabilities``)."""
        call = self._require_host_call()
        return call(str(method), dict(params or {}))

    @property
    def tenant_id(self) -> str:
        return self.host.tenant_id

    @property
    def project_id(self) -> str:
        return self.host.project_id

    @property
    def user_id(self) -> str:
        return self.host.user_id

    @property
    def display_name(self) -> str:
        return self.host.user_display_name or self.host.user_id

    @property
    def outbound(self) -> OutboundClient:
        """HTTP client restricted to the ``_host.outboundTargets`` allowlist for this call."""
        return OutboundClient.from_host(self.host)

    def notify(
        self,
        event: str,
        instance_key: str,
        *,
        target_id: str = "",
        target_name: str = "",
        link_query: str = "",
        facts: Mapping[str, Any] | None = None,
    ) -> NotificationEvent:
        """Queue a manifest-declared notification event for the host's next drain poll."""
        return self.notifications.emit(
            event,
            instance_key,
            host=self.host,
            target_id=target_id,
            target_name=target_name,
            link_query=link_query,
            facts=facts,
        )

    def log(self, message: str) -> None:
        """Write one diagnostic line to stderr (never stdout)."""
        if self._log is not None:
            self._log(str(message))


class PluginWorker:
    """JSON-RPC stdio worker owning the T1 protocol loop for one plugin."""

    def __init__(
        self,
        plugin_id: str,
        plugin_version: str = "0.1.0",
        *,
        default_tenant: str = "t-1",
        frame_budget_bytes: int | None = DEFAULT_FRAME_BUDGET_BYTES,
        notifications: NotificationQueue | None = None,
        enable_notifications: bool = True,
        stderr: Any | None = None,
    ) -> None:
        self.plugin_id = str(plugin_id).strip()
        if not self.plugin_id:
            raise ValueError("plugin_id must be non-empty")
        self.plugin_version = str(plugin_version or "0.1.0")
        self.default_tenant = str(default_tenant or "t-1")
        self.frame_budget_bytes = frame_budget_bytes
        self.enable_notifications = bool(enable_notifications)
        # NotificationQueue implements __len__, so an injected empty queue is falsy: test None.
        self.notifications = notifications if notifications is not None else NotificationQueue()
        self._handlers: dict[str, ActionHandler] = {}
        self._token: str | None = None
        self._capabilities: tuple[str, ...] = ()
        self._stopping = False
        self._stderr = stderr
        self._host_rpc_reader: Any = None
        self._host_rpc_stdout: Any = None
        self._host_rpc_enabled = False
        self._host_rpc_seq = 0
        self._methods = ["hello", "health", "invoke", "renew", "shutdown"]
        if self.enable_notifications:
            self._methods.append("notifications/drain")

    # ---------- registration ----------

    def register_action(self, name: str, handler: ActionHandler) -> None:
        """Register *handler* for *name* (case-insensitive, surrounding slashes ignored)."""
        key = _normalize_action(name)
        if not key:
            raise ValueError("action name must be non-empty")
        if not callable(handler):
            raise TypeError("action handler must be callable")
        if key in self._handlers:
            raise ValueError(f"action already registered: {key}")
        self._handlers[key] = handler

    def action(self, name: str) -> Callable[[ActionHandler], ActionHandler]:
        """Decorator form of :meth:`register_action` (validates *name* eagerly)."""
        key = _normalize_action(name)
        if not key:
            raise ValueError("action name must be non-empty")

        def decorator(handler: ActionHandler) -> ActionHandler:
            self.register_action(key, handler)
            return handler

        return decorator

    @property
    def actions(self) -> tuple[str, ...]:
        return tuple(self._handlers)

    @property
    def capability_token(self) -> str | None:
        return self._token

    # ---------- diagnostics ----------

    def log(self, message: str) -> None:
        """Write a prefixed diagnostic line to stderr; never touches stdout."""
        stream = self._stderr if self._stderr is not None else sys.stderr
        try:
            stream.write(f"[{self.plugin_id}] {message}\n")
            stream.flush()
        except Exception:  # noqa: BLE001 - diagnostics must never break the protocol loop
            pass

    # ---------- protocol ----------

    def run(self) -> None:
        """Serve stdio until EOF or ``shutdown``."""
        self.serve(sys.stdin, sys.stdout)

    def serve(self, stdin: Any, stdout: Any) -> None:
        """Serve a pair of streams (text or binary; useful for embedding and tests)."""
        self._stopping = False
        reader = getattr(stdin, "buffer", stdin)
        self._host_rpc_reader = reader
        self._host_rpc_stdout = stdout
        try:
            self._serve_loop(reader, stdout)
        finally:
            self._host_rpc_reader = None
            self._host_rpc_stdout = None
            self._host_rpc_enabled = False

    def _serve_loop(self, reader: Any, stdout: Any) -> None:
        while True:
            try:
                raw = reader.readline()
            except (KeyboardInterrupt, EOFError):
                break
            if raw is None or raw == b"" or raw == "":
                break
            if isinstance(raw, bytes):
                try:
                    line = raw.decode("utf-8").strip()
                except UnicodeDecodeError:
                    self._write_frame(
                        stdout,
                        self._error(None, RpcErrorCode.PARSE_ERROR, "Parse error"),
                    )
                    continue
            else:
                line = str(raw).strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                self._write_frame(
                    stdout,
                    self._error(None, RpcErrorCode.PARSE_ERROR, "Parse error"),
                )
                continue
            response = self.handle_request(request)
            if response is not None:
                self._write_frame(stdout, response)
            if self._stopping:
                break

    def handle_request(self, request: Any) -> dict[str, Any] | None:
        """Handle one decoded JSON-RPC request object and return the response frame."""
        if not isinstance(request, Mapping):
            return self._error(None, RpcErrorCode.INVALID_REQUEST, "Invalid Request")
        req_id = request.get("id")
        method = str(request.get("method") or "")
        raw_params = request.get("params")
        params: Mapping[str, Any] = raw_params if isinstance(raw_params, Mapping) else {}
        try:
            if method == "hello":
                return self._hello(req_id, params)
            if method in ("health", "ping"):
                return self._health(req_id)
            if method == "renew":
                return self._renew(req_id, params)
            if method == "notifications/drain" and self.enable_notifications:
                return self._drain(req_id)
            if method == "invoke":
                return self._invoke(req_id, params)
            if method == "shutdown":
                self._stopping = True
                return {"jsonrpc": "2.0", "id": req_id, "result": {"ok": True}}
            return self._error(
                req_id, RpcErrorCode.METHOD_NOT_FOUND, f"Method not found: {method}"
            )
        except Exception as exc:  # noqa: BLE001 - protocol loop must answer every request
            self.log(f"unhandled request error ({type(exc).__name__}): {exc}")
            return self._error(req_id, RpcErrorCode.INTERNAL_ERROR, "Worker internal error")

    def _hello(self, req_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        proto = str(
            params.get("protocolVersion") or params.get("protocol_version") or PROTOCOL_VERSION
        )
        if proto not in SUPPORTED_PROTOCOL_VERSIONS:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "status": "deny",
                    "pluginVersion": self.plugin_version,
                    "methods": [],
                    "pid": os.getpid(),
                    "reason": f"protocol_version_mismatch: {proto}",
                },
            }
        self._capture_token(params)
        raw_capabilities = params.get("capabilities")
        if isinstance(raw_capabilities, (list, tuple)):
            self._capabilities = tuple(str(item) for item in raw_capabilities)
        raw_host_caps = params.get("hostCapabilities")
        if not isinstance(raw_host_caps, (list, tuple)):
            raw_host_caps = params.get("host_capabilities")
        host_caps = (
            {str(item) for item in raw_host_caps}
            if isinstance(raw_host_caps, (list, tuple))
            else set()
        )
        self._host_rpc_enabled = (
            bool({"host.files", "host.node.http"} & host_caps)
            and self._host_rpc_reader is not None
            and self._host_rpc_stdout is not None
        )
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "status": "accept",
                "pluginVersion": self.plugin_version,
                "methods": list(self._methods),
                "pid": os.getpid(),
            },
        }

    def _health(self, req_id: Any) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "ok": True,
                "pid": os.getpid(),
                "transport": "jsonrpc/stdio",
                "protocolVersion": PROTOCOL_VERSION,
                "hasToken": self._token is not None,
                "pluginId": self.plugin_id,
                "pluginVersion": self.plugin_version,
            },
        }

    def _renew(self, req_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        self._capture_token(params)
        return {"jsonrpc": "2.0", "id": req_id, "result": {"ok": True, "renewed": True}}

    def _drain(self, req_id: Any) -> dict[str, Any]:
        events, dropped = self.notifications.drain()
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"events": events, "dropped": dropped},
        }

    def _capture_token(self, params: Mapping[str, Any]) -> None:
        raw = params.get("capabilityToken")
        if not isinstance(raw, str) or not raw:
            raw = params.get("capability_token")
        if isinstance(raw, str) and raw:
            self._token = raw

    def _invoke(self, req_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        self._capture_token(params)
        action_raw = params.get("action")
        action_text = str(action_raw) if action_raw else "status"
        action = _normalize_action(action_text)
        raw_payload = params.get("payload")
        payload: dict[str, Any] = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
        tenant = str(params.get("tenant") or self.default_tenant).strip() or self.default_tenant

        handler = self._handlers.get(action)
        if handler is None:
            return self._error(
                req_id, RpcErrorCode.METHOD_NOT_FOUND, f"Unknown action: {action_text}"
            )

        host = HostContext.from_payload(payload, default_tenant=tenant)
        business_payload = {key: value for key, value in payload.items() if key != "_host"}
        context = ActionContext(
            action=action,
            payload=business_payload,
            tenant=tenant,
            host=host,
            notifications=self.notifications,
            request_id=str(params.get("requestId") or params.get("request_id") or ""),
            deadline_ms=self._deadline_ms(params),
            capability_token=self._token,
            _log=self.log,
            _host_call=self._host_call if self._host_rpc_enabled else None,
        )
        try:
            result = handler(context)
            if inspect.isawaitable(result):
                result = asyncio.run(_await_any(result))
            if not isinstance(result, Mapping):
                raise TypeError(f"action {action!r} handler must return a mapping")
            return self._result_response(req_id, dict(result))
        except PluginError as exc:
            return self._result_response(req_id, exc.to_result())
        except Exception as exc:  # noqa: BLE001 - isolate unexpected plugin failures
            self.log(f"unhandled invoke error ({type(exc).__name__}): {exc}")
            return self._error(req_id, RpcErrorCode.INTERNAL_ERROR, "Worker internal error")

    def _host_call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Send one reverse host RPC request and wait for its response frame.

        Runs synchronously on the worker's single protocol thread while the host is waiting for
        our invoke result; the host's T1 client serializes calls, so no other frame can arrive
        in between except the response for this id.
        """
        reader = self._host_rpc_reader
        stdout = self._host_rpc_stdout
        if reader is None or stdout is None:
            raise HostRpcError("host_rpc_unavailable", "Host RPC channel is not available")
        self._host_rpc_seq += 1
        req_id = f"host-{os.getpid()}-{self._host_rpc_seq}"
        self._write_frame(
            stdout,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": str(method),
                "params": dict(params or {}),
            },
        )
        for _ in range(32):
            try:
                raw = reader.readline()
            except (KeyboardInterrupt, EOFError) as exc:
                raise HostRpcError("host_rpc_closed", "Host RPC channel closed") from exc
            if raw is None or raw == b"" or raw == "":
                raise HostRpcError("host_rpc_closed", "Host RPC channel closed before response")
            if isinstance(raw, bytes):
                line = raw.decode("utf-8", errors="replace").strip()
            else:
                line = str(raw).strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, Mapping) or message.get("id") != req_id:
                continue
            error = message.get("error")
            if isinstance(error, Mapping):
                data = error.get("data") if isinstance(error.get("data"), Mapping) else {}
                code = str(data.get("code") or "host_rpc_error")
                raise HostRpcError(code, str(error.get("message") or "Host RPC failed"))
            if "error" in message and message.get("error") is not None:
                raise HostRpcError("host_rpc_error", str(message.get("error")))
            result = message.get("result")
            return dict(result) if isinstance(result, Mapping) else {}
        raise HostRpcError("host_rpc_error", "Host RPC response was not received")

    @staticmethod
    def _deadline_ms(params: Mapping[str, Any]) -> int | None:
        raw = params.get("deadline_ms", params.get("deadlineMs", params.get("deadline")))
        if isinstance(raw, bool) or raw is None:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def _result_response(self, req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        response: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "result": result}
        budget = self.frame_budget_bytes
        if budget is not None and budget > 0:
            size = len(_json_bytes(response))
            if size > budget:
                self.log(f"response frame too large ({size} > {budget} bytes); replaced")
                response = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "ok": False,
                        "code": "response_too_large",
                        "message": DEFAULT_FRAME_TOO_LARGE_MESSAGE,
                    },
                }
        return response

    @staticmethod
    def _error(req_id: Any, code: RpcErrorCode, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": int(code), "message": message},
        }

    @staticmethod
    def _write_frame(stdout: Any, payload: Mapping[str, Any]) -> None:
        encoded = _json_bytes(payload) + b"\n"
        if hasattr(stdout, "buffer"):
            stream = stdout.buffer
            stream.write(encoded)
            stream.flush()
            return
        stream = stdout
        binary = isinstance(stream, (io.BufferedIOBase, io.RawIOBase, io.BytesIO)) or "b" in str(
            getattr(stream, "mode", "")
        )
        if binary:
            stream.write(encoded)
        else:
            stream.write(encoded.decode("utf-8"))
        stream.flush()
