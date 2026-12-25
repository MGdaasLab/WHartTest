from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import signal
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import ValidationError
from wharttest_contracts import (
    CapabilityTokenClaims,
    HelloParams,
    HelloResult,
    JsonRpcErrorCode,
)

from .errors import CapabilityDeniedError, KernelError
from .ports import DataStorePort

logger = logging.getLogger(__name__)


# T1 子进程只继承最小环境：PATH/HOME/LANG/TZ 这类运行时必需项。宿主凭据
# （DATABASE_URL、WHARTTEST_* 密钥、各类 LLM key）一律不传——T1 不是安全边界，
# 但仍不应主动把凭据交给插件代码。
_T1_WORKER_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    # 图形会话变量：插件 GUI 自动化子进程（whart-ui CLI / Playwright 等）需要连上
    # 宿主图形会话才能起有头浏览器，缺 DISPLAY 会报 "Missing X server or $DISPLAY"
    # 秒退（WHART-诊断 2026-12-13，WSLg 复现）。仅透传宿主已存在的值，不注入默认值。
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "XDG_RUNTIME_DIR",
)

# 密封原语（WHTEST-827）：宿主按插件派生的数据密钥（HKDF-SHA256，salt=plugin_id），
# base64 后经该变量注入，供插件把 secret 值以 AES-256-GCM 加密落盘。唯一的例外注入：
# 它不是主密钥——每插件派生一把、只出派生钥，跨插件互解不开；宿主侧派生失败时
# 不注入，插件按「密封不可用」失败关闭（保存新 secret 值直接报错，绝不回退明文）。
PLUGIN_SEAL_ENV = "WHARTTEST_PLUGIN_SEAL_KEY"


_B64URL_SEG_RE = re.compile(r"^[A-Za-z0-9_-]+\Z")


def build_worker_env(
    plugin_dir: Path | None = None,
    *,
    isolated_root: Path | None = None,
    plugin_data_dir: Path | None = None,
    seal_key: str | None = None,
) -> dict[str, str]:
    """Build the environment passed to a T1 worker: allowlist + plugin dir on PYTHONPATH."""
    env = {name: os.environ[name] for name in _T1_WORKER_ENV_ALLOWLIST if name in os.environ}
    # Prevent Python T1 workers from writing __pycache__/*.pyc into the verified plugin dir
    # or loading arbitrary packages from the host user's ~/.local site-packages.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    # T1 JSON-RPC stdio frames are UTF-8; do not inherit a Windows legacy console codec.
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if isolated_root is not None:
        root_str = str(isolated_root)
        home_dir = isolated_root / "home"
        tmp_dir = isolated_root / "tmp"
        cache_dir = isolated_root / "cache"
        env["HOME"] = str(home_dir if home_dir.is_dir() else root_str)
        env["TMPDIR"] = str(tmp_dir if tmp_dir.is_dir() else root_str)
        env["TEMP"] = env["TMPDIR"]
        env["TMP"] = env["TMPDIR"]
        env["XDG_CACHE_HOME"] = str(cache_dir)
    if plugin_data_dir is not None:
        data_str = str(plugin_data_dir)
        env["WHARTTEST_PLUGIN_DATA_DIR"] = data_str
        env["XDG_CACHE_HOME"] = str(plugin_data_dir / "cache")
    if plugin_dir is not None:
        env["PYTHONPATH"] = str(plugin_dir)
    if seal_key:
        env[PLUGIN_SEAL_ENV] = seal_key
    return env


class CapabilityBroker:
    """Issues and verifies short-lived T1 capability tokens (exp <= 15min, CONTRACTS-v1 C11)."""

    def __init__(self, secret: bytes | None = None):
        self._secret = secret or secrets.token_bytes(32)
        self._revoked_jti: set[str] = set()

    def revoke_token(self, jti: str) -> None:
        """Explicitly revoke a capability token jti so verify and auto-renew reject it."""
        if jti:
            self._revoked_jti.add(jti)

    def inspect_token_claims(
        self,
        token: str,
        *,
        expected_plugin_id: str | None = None,
        required_capability: str | None = None,
    ) -> CapabilityTokenClaims:
        """Verify token signature, revocation, and scope without enforcing expiry."""
        if not isinstance(token, str) or "." not in token:
            raise KernelError("invalid_capability_token", "Malformed capability token")
        payload_b64, sig_b64 = token.split(".", 1)
        if not _B64URL_SEG_RE.match(payload_b64) or not _B64URL_SEG_RE.match(sig_b64):
            raise KernelError("invalid_capability_token", "Malformed capability token")

        expected_sig = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        expected_sig_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
        if not hmac.compare_digest(sig_b64, expected_sig_b64):
            raise KernelError("invalid_capability_token", "Capability token signature mismatch")

        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        try:
            decoded_payload = base64.urlsafe_b64decode(padded.encode("ascii"))
            claims = CapabilityTokenClaims.model_validate_json(decoded_payload)
        except (
            UnicodeEncodeError,
            UnicodeDecodeError,
            binascii.Error,
            ValueError,
            ValidationError,
        ) as exc:
            raise KernelError("invalid_capability_token", "Malformed capability token claims") from exc
        if claims.jti in self._revoked_jti:
            raise KernelError("capability_token_revoked", f"Capability token {claims.jti} is revoked")
        if expected_plugin_id and claims.aud != expected_plugin_id:
            raise CapabilityDeniedError(expected_plugin_id, f"aud={claims.aud}")
        if required_capability and required_capability not in claims.scope:
            raise CapabilityDeniedError(claims.aud, required_capability)
        return claims

    def issue_token(
        self,
        plugin_id: str,
        capabilities: list[str],
        *,
        tenant: str = "t-1",
        ttl_seconds: int = 900,
    ) -> str:
        if ttl_seconds > 900:
            raise ValueError("Capability token TTL must be <= 900 seconds (15 minutes)")
        now = int(time.time())
        claims = CapabilityTokenClaims(
            aud=plugin_id,
            scope=list(capabilities),
            tenant=tenant,
            iat=now,
            exp=now + ttl_seconds,
            jti=f"cap-{uuid4().hex[:12]}",
        )
        payload_bytes = json.dumps(claims.model_dump(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
        sig = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
        return f"{payload_b64}.{sig_b64}"

    def verify_token(
        self,
        token: str,
        *,
        expected_plugin_id: str | None = None,
        required_capability: str | None = None,
        now: int | None = None,
    ) -> CapabilityTokenClaims:
        claims = self.inspect_token_claims(
            token,
            expected_plugin_id=expected_plugin_id,
            required_capability=required_capability,
        )
        current_ts = now if now is not None else int(time.time())
        if current_ts > claims.exp:
            raise KernelError("capability_token_expired", f"Capability token expired at {claims.exp}")
        return claims


class T1RpcError(KernelError):
    def __init__(self, code: int, message: str, plugin_id: str | None = None):
        super().__init__(f"rpc_{code}", message, plugin_id=plugin_id)
        self.rpc_code = code


class T1PluginClient:
    """T1 Out-of-process JSON-RPC 2.0 over stdio client managed by T1Supervisor (CONTRACTS-v1 C11)."""

    def __init__(
        self,
        plugin_id: str,
        process: asyncio.subprocess.Process,
        broker: CapabilityBroker,
        capability_token: str,
        capabilities: list[str],
        data_store: DataStorePort | None = None,
        *,
        tenant: str = "t-1",
        token_ttl_seconds: int = 900,
        host_rpc_handler: Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]
        | None = None,
    ):
        self.plugin_id = plugin_id
        self.process = process
        self.broker = broker
        self.capability_token = capability_token
        self.capabilities = list(capabilities)
        self.data_store = data_store
        self.tenant = tenant
        self.token_ttl_seconds = max(60, min(900, int(token_ttl_seconds)))
        # Host-side handler for reverse RPC requests a worker sends while an invoke is in flight
        # (`host.files.get` etc.). Only advertised in the `hello` handshake when present.
        self.host_rpc_handler = host_rpc_handler
        self._active_host_scope: dict[str, Any] = {}
        self._next_id = 0
        self._lock = asyncio.Lock()
        self._renew_lock = asyncio.Lock()
        self.hello_result: HelloResult | None = None
        # stderr drain 任务挂在 client 实例上（而非 supervisor 按 plugin_id 的表里）：
        # 同 id 重复 spawn / 并发握手失败时互不错杀对方的 drain。
        self.stderr_drain_task: asyncio.Task[None] | None = None
        self.stderr_tail: deque[str] = deque(maxlen=12)

    @property
    def pid(self) -> int | None:
        return self.process.pid

    @property
    def busy(self) -> bool:
        """是否有一次调用在途。宿主对可选方法（如 ``notifications/drain``）的轮询据此让路，不排在业务请求前面。"""
        return self._lock.locked()

    def supports_method(self, method: str) -> bool:
        """worker 是否在握手里声明了这个可选方法（见 ``OPTIONAL_T1_RPC_METHODS``）。"""
        return self.hello_result is not None and method in (self.hello_result.methods or [])

    def _signal_worker_group(self, sig: signal.Signals, *, force: bool = False) -> None:
        pid = self.process.pid
        if os.name == "posix" and isinstance(pid, int) and pid > 0:
            try:
                if os.getpgid(pid) == pid:
                    os.killpg(pid, sig)
                    return
            except ProcessLookupError:
                return
            except OSError:
                pass
        if force:
            self.process.kill()
        else:
            self.process.terminate()

    async def _terminate_process(self) -> None:
        """Close stdin pipe and terminate/kill the subprocess tree without sending RPC frames."""
        if self.process.stdin:
            try:
                self.process.stdin.close()
            except Exception:  # noqa: BLE001
                pass
        if self.process.returncode is None:
            try:
                self._signal_worker_group(signal.SIGTERM, force=False)
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(self.process.wait(), timeout=2.0)
            except TimeoutError:
                try:
                    self._signal_worker_group(signal.SIGKILL, force=True)
                except ProcessLookupError:
                    return
                await self.process.wait()
            except BaseException:
                try:
                    self._signal_worker_group(signal.SIGKILL, force=True)
                except ProcessLookupError:
                    pass
                raise

    async def _ensure_fresh_token(self, *, refresh_margin_seconds: int = 60) -> None:
        """Renew capability token before expiry while respecting worker advertised RPC methods."""
        effective_margin = min(refresh_margin_seconds, max(1, self.token_ttl_seconds // 3))
        claims = self.broker.inspect_token_claims(
            self.capability_token,
            expected_plugin_id=self.plugin_id,
        )
        now_ts = int(time.time())
        if claims.exp - now_ts > effective_margin:
            return
        async with self._renew_lock:
            claims = self.broker.inspect_token_claims(
                self.capability_token,
                expected_plugin_id=self.plugin_id,
            )
            now_ts = int(time.time())
            if claims.exp - now_ts > effective_margin:
                return
            new_token = self.broker.issue_token(
                self.plugin_id,
                self.capabilities,
                tenant=claims.tenant or self.tenant,
                ttl_seconds=self.token_ttl_seconds,
            )
            advertised = list(self.hello_result.methods) if self.hello_result is not None else []
            if "renew" in advertised:
                try:
                    await self.call("renew", {"capabilityToken": new_token}, timeout=5.0)
                except Exception as exc:  # noqa: BLE001 - commit renewed token only after ack
                    logger.warning(
                        "T1 worker %s renew 失败（已忽略，保持原令牌）: %s",
                        self.plugin_id,
                        exc,
                    )
                    return
                self.capability_token = new_token
                return
            # Worker adheres to base C11 methods without optional `renew`: rotate host token
            # cleanly and deliver the refreshed token via `invoke.capabilityToken`.
            self.capability_token = new_token

    @staticmethod
    def _is_host_rpc_request(response: dict[str, Any]) -> bool:
        return (
            isinstance(response.get("method"), str)
            and bool(response.get("method"))
            and "id" in response
            and "result" not in response
            and "error" not in response
        )

    async def _write_worker_frame(self, payload: dict[str, Any], *, timeout: float = 5.0) -> None:
        assert self.process.stdin is not None
        raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self.process.stdin.write(raw)
        await asyncio.wait_for(self.process.stdin.drain(), timeout=timeout)

    async def _handle_host_rpc(self, request: dict[str, Any]) -> None:
        """Serve one reverse JSON-RPC request sent by the worker on stdout during an invoke."""
        frame_id = request.get("id")
        method = str(request.get("method") or "")
        raw_params = request.get("params")
        params: dict[str, Any] = dict(raw_params) if isinstance(raw_params, dict) else {}
        handler = self.host_rpc_handler
        if handler is None:
            await self._write_worker_frame(
                {
                    "jsonrpc": "2.0",
                    "id": frame_id,
                    "error": {"code": -32601, "message": "Host RPC not supported"},
                }
            )
            return
        try:
            result = await handler(method, params, dict(self._active_host_scope))
            frame = {"jsonrpc": "2.0", "id": frame_id, "result": result if isinstance(result, dict) else {"value": result}}
        except Exception as exc:  # noqa: BLE001 - host RPC failures must answer the waiting worker
            code = int(JsonRpcErrorCode.INTERNAL_ERROR)
            message = "Host RPC failed"
            data: dict[str, Any] | None = None
            service_code = getattr(exc, "code", None)
            if isinstance(exc, KernelError) or isinstance(service_code, str):
                code = -32000
                message = str(getattr(exc, "message", None) or exc)
                if isinstance(service_code, str) and service_code:
                    data = {"code": service_code}
            else:
                logger.warning(
                    "T1 worker %s host RPC %s failed (%s)",
                    self.plugin_id,
                    method,
                    type(exc).__name__,
                )
            error: dict[str, Any] = {"code": code, "message": message}
            if data:
                error["data"] = data
            frame = {"jsonrpc": "2.0", "id": frame_id, "error": error}
        await self._write_worker_frame(frame)

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
        wait_for_lock: bool = True,
        host_scope: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise T1RpcError(
                JsonRpcErrorCode.TIMEOUT,
                f"T1 call {method!r} timed out after {timeout}s",
                plugin_id=self.plugin_id,
            )
        if not wait_for_lock and self._lock.locked():
            # 可选方法（如 notifications/drain）的「尽力让路」：锁被业务调用占着就立刻放弃，
            # 绝不排在业务请求后面；锁空闲时与常规调用完全一致（WHTEST-938）。
            raise T1RpcError(
                JsonRpcErrorCode.TIMEOUT,
                f"T1 call {method!r} skipped: worker busy",
                plugin_id=self.plugin_id,
            )
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=remaining)
        except TimeoutError as exc:
            raise T1RpcError(
                JsonRpcErrorCode.TIMEOUT,
                f"T1 call {method!r} timed out waiting for worker lock after {timeout}s",
                plugin_id=self.plugin_id,
            ) from exc

        try:
            previous_scope = self._active_host_scope
            self._active_host_scope = dict(host_scope or {})
        except Exception:
            self._lock.release()
            raise
        try:
            if self.process.returncode is not None:
                raise T1RpcError(
                    JsonRpcErrorCode.PLUGIN_CRASHED,
                    f"T1 worker exited with code {self.process.returncode}",
                    plugin_id=self.plugin_id,
                )
            if self.process.stdin is None or self.process.stdout is None:
                raise T1RpcError(
                    JsonRpcErrorCode.PLUGIN_CRASHED,
                    "T1 worker pipes unavailable",
                    plugin_id=self.plugin_id,
                )

            self._next_id += 1
            req_id = self._next_id
            envelope = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": params or {},
            }
            payload_bytes = (json.dumps(envelope, ensure_ascii=False) + "\n").encode("utf-8")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise T1RpcError(
                    JsonRpcErrorCode.TIMEOUT,
                    f"T1 call {method!r} timed out after {timeout}s",
                    plugin_id=self.plugin_id,
                )
            try:
                self.process.stdin.write(payload_bytes)
                await asyncio.wait_for(self.process.stdin.drain(), timeout=remaining)
            except TimeoutError as exc:
                await self._terminate_process()
                raise T1RpcError(
                    JsonRpcErrorCode.TIMEOUT,
                    f"T1 call {method!r} timed out while writing to worker stdin",
                    plugin_id=self.plugin_id,
                ) from exc
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise T1RpcError(
                    JsonRpcErrorCode.PLUGIN_CRASHED,
                    f"T1 worker {self.plugin_id} pipe error: {exc}",
                    plugin_id=self.plugin_id,
                ) from exc

            skipped = 0
            max_skipped = 16
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise T1RpcError(
                        JsonRpcErrorCode.TIMEOUT,
                        f"T1 call {method!r} timed out after {timeout}s",
                        plugin_id=self.plugin_id,
                    )
                try:
                    line = await asyncio.wait_for(self.process.stdout.readline(), timeout=remaining)
                except TimeoutError as exc:
                    raise T1RpcError(
                        JsonRpcErrorCode.TIMEOUT,
                        f"T1 call {method!r} timed out after {timeout}s",
                        plugin_id=self.plugin_id,
                    ) from exc
                except ValueError as exc:
                    await self._terminate_process()
                    raise T1RpcError(
                        JsonRpcErrorCode.PARSE_ERROR,
                        f"T1 worker {self.plugin_id} sent oversized stdout frame",
                        plugin_id=self.plugin_id,
                    ) from exc

                if not line:
                    raise T1RpcError(
                        JsonRpcErrorCode.PLUGIN_CRASHED,
                        "T1 worker exited before responding",
                        plugin_id=self.plugin_id,
                    )
                try:
                    response = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    await self._terminate_process()
                    raise T1RpcError(
                        JsonRpcErrorCode.PARSE_ERROR,
                        f"T1 worker {self.plugin_id} returned invalid JSON-RPC frame",
                        plugin_id=self.plugin_id,
                    ) from exc
                if not isinstance(response, dict):
                    await self._terminate_process()
                    raise T1RpcError(
                        JsonRpcErrorCode.PARSE_ERROR,
                        f"T1 worker {self.plugin_id} returned non-object JSON-RPC frame",
                        plugin_id=self.plugin_id,
                    )
                if self._is_host_rpc_request(response):
                    await self._handle_host_rpc(response)
                    continue
                resp_id = response.get("id")
                if resp_id != req_id:
                    skipped += 1
                    logger.warning(
                        "T1 worker %s 返回失配帧 id=%r（期望 %s），已丢弃（%d/%d）",
                        self.plugin_id,
                        resp_id,
                        req_id,
                        skipped,
                        max_skipped,
                    )
                    if skipped > max_skipped:
                        await self._terminate_process()
                        raise T1RpcError(
                            JsonRpcErrorCode.PARSE_ERROR,
                            f"T1 worker {self.plugin_id} protocol desynchronized",
                            plugin_id=self.plugin_id,
                        )
                    continue
                if "error" in response and response["error"] is not None:
                    err = response["error"]
                    if not isinstance(err, dict):
                        raise T1RpcError(
                            JsonRpcErrorCode.INTERNAL_ERROR,
                            str(err),
                            plugin_id=self.plugin_id,
                        )
                    raw_code = err.get("code", JsonRpcErrorCode.INTERNAL_ERROR)
                    try:
                        rpc_code = int(raw_code)
                    except (TypeError, ValueError):
                        rpc_code = int(JsonRpcErrorCode.INTERNAL_ERROR)
                    raise T1RpcError(
                        rpc_code,
                        str(err.get("message", "T1 worker error")),
                        plugin_id=self.plugin_id,
                    )
                result_val = response.get("result")
                return result_val if isinstance(result_val, dict) else ({} if result_val is None else {"value": result_val})
        finally:
            try:
                self._active_host_scope = previous_scope
            finally:
                self._lock.release()

    async def handshake(
        self,
        *,
        protocol_version: str = "wharttest.rpc/1",
        api_version: str = "1.x",
        plugin_version: str = "0.1.0",
        timeout: float = 30.0,
    ) -> HelloResult:
        # 握手超时不能沿用 call 的默认 5s：worker 回 hello 之前要先跑完进程冷启动、import
        # 与插件自己的数据迁移/归一（NFS 慢盘上可达十几秒）。5s 会让启用流程把还在初始化的
        # worker 误判为失败并 terminate，enable 回滚 enabled=false 后插件就再也拉不起来
        # （WHTEST-2627：测试用例插件在测试环境启用必现 hello 5s 超时）。
        hello = HelloParams(
            protocol_version=protocol_version,
            api_version=api_version,
            plugin_version=plugin_version,
            capabilities=self.capabilities,
            capability_token=self.capability_token,
            host_capabilities=["host.files", "host.node.http"] if self.host_rpc_handler is not None else [],
        )
        raw = await self.call("hello", hello.model_dump(by_alias=True), timeout=timeout)
        result = HelloResult.model_validate(raw)
        if result.status != "accept":
            raise T1RpcError(
                JsonRpcErrorCode.PROTOCOL_VERSION_MISMATCH,
                result.reason or "T1 plugin denied handshake",
                plugin_id=self.plugin_id,
            )
        self.hello_result = result
        return result

    async def health(self) -> dict[str, Any]:
        return await self.call("health")

    async def invoke(
        self,
        action: str,
        payload: dict[str, Any] | None = None,
        *,
        tenant: str = "t-1",
        required_capability: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        await self._ensure_fresh_token()
        self.broker.verify_token(
            self.capability_token,
            expected_plugin_id=self.plugin_id,
            required_capability=required_capability,
        )
        raw_host = payload.get("_host") if isinstance(payload, dict) else None
        return await self.call(
            "invoke",
            {
                "action": action,
                "payload": payload or {},
                "requestId": f"req-{uuid4().hex[:10]}",
                "deadline": int(timeout * 1000),
                "tenant": tenant,
                "capabilityToken": self.capability_token,
            },
            timeout=timeout,
            host_scope=raw_host if isinstance(raw_host, dict) else None,
        )

    async def sync(self, project: str = "QA", *, tenant: str = "t-1") -> dict[str, Any]:
        """Convenience method for defect.sync provider."""
        res = await self.invoke("sync", {"project": project}, tenant=tenant)
        if self.data_store is not None and any(c.startswith("data:store:") for c in self.capabilities):
            await asyncio.to_thread(
                self.data_store.put,
                tenant,
                self.plugin_id,
                "sync_history",
                project,
                {"project": project, "synced": res.get("synced", 0), "pid": res.get("pid")},
            )
        return res

    async def cancel(self, request_id: str) -> dict[str, Any]:
        return await self.call("cancel", {"requestId": request_id})

    async def close(self) -> None:
        if self.process.returncode is None:
            try:
                await self.call("shutdown", timeout=1.5)
            except Exception:  # noqa: BLE001
                pass
            finally:
                await self._terminate_process()


class T1Supervisor:
    """Control-plane T1 process supervisor (CONTRACTS-v1 C11)."""

    def __init__(
        self,
        broker: CapabilityBroker | None = None,
        data_store: DataStorePort | None = None,
        python_resolver: Callable[[], str] | None = None,
        plugin_data_dir_resolver: Callable[[str], Path | None] | None = None,
        seal_key_resolver: Callable[[str], str | None] | None = None,
        host_rpc_handler: Callable[[str, str, dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]
        | None = None,
    ):
        self.broker = broker or CapabilityBroker()
        self.data_store = data_store
        self._python_resolver = python_resolver
        self._plugin_data_dir_resolver = plugin_data_dir_resolver
        # 密封原语：plugin_id -> base64 派生密钥（返回 None 表示宿主侧不可得，不注入）。
        # 派生与主密钥解耦由宿主（services 层）负责，内核只负责把结果放进 worker 环境。
        self._seal_key_resolver = seal_key_resolver
        # 反向 RPC 处理 (plugin_id, method, params, scope) -> result；未配置时不向 worker 广告。
        self.host_rpc_handler = host_rpc_handler
        self.clients: dict[str, T1PluginClient] = {}
        self._plugin_locks: dict[str, asyncio.Lock] = {}
        self._last_stderr_by_plugin: dict[str, list[str]] = {}

    def last_stderr_summary(self, plugin_id: str, *, max_chars: int = 360) -> str:
        """Return recent worker stderr lines for diagnostic display when handshake/smoke fails."""
        active = self.clients.get(plugin_id)
        lines = list(active.stderr_tail) if active is not None and active.stderr_tail else list(
            self._last_stderr_by_plugin.get(plugin_id) or ()
        )
        if not lines:
            return ""
        joined = " | ".join(lines[-4:])
        return joined[:max_chars] + ("…" if len(joined) > max_chars else "")

    def resolve_python(self) -> str:
        """Return the Python executable used for T1 plugin workers (plugin-venv if initialized)."""
        if self._python_resolver is not None:
            resolved = str(self._python_resolver() or "").strip()
            if resolved:
                return resolved
        return sys.executable

    def _lock_for(self, plugin_id: str) -> asyncio.Lock:
        lock = self._plugin_locks.get(plugin_id)
        if lock is None:
            lock = asyncio.Lock()
            self._plugin_locks[plugin_id] = lock
        return lock

    async def spawn_stdio_worker(
        self,
        plugin_id: str,
        worker: Path | Sequence[str],
        *,
        cwd: Path | None = None,
        capabilities: list[str] | None = None,
        tenant: str = "t-1",
        protocol_version: str = "wharttest.rpc/1",
        api_version: str = "1.x",
        plugin_version: str = "0.1.0",
        isolated_root: Path | None = None,
        plugin_data_dir: Path | None = None,
        handshake_timeout: float = 30.0,
    ) -> T1PluginClient:
        """Spawn the T1 worker with exactly the argv the manifest declared.

        worker is either a script path (convenience: current interpreter with -u) or a
        ready argv sequence (manifest entry.command). cwd is the plugin directory, so a
        relative script or -m module resolves inside the package instead of the host cwd.
        """
        if isinstance(worker, (str, Path)):
            argv = [self.resolve_python(), "-u", str(worker)]
        else:
            argv = [str(part) for part in worker]
        if not argv:
            raise KernelError("t1_command_empty", "T1 worker command is empty", plugin_id=plugin_id)
        resolved_data_dir = plugin_data_dir
        if resolved_data_dir is None and isolated_root is None and self._plugin_data_dir_resolver is not None:
            resolved_data_dir = self._plugin_data_dir_resolver(plugin_id)
        if resolved_data_dir is not None:
            resolved_data_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(resolved_data_dir, 0o700)
            except OSError:
                pass
        caps = list(capabilities or [])
        seal_key = (
            self._seal_key_resolver(plugin_id) if self._seal_key_resolver is not None else None
        )
        async with self._lock_for(plugin_id):
            token = self.broker.issue_token(plugin_id, caps, tenant=tenant)
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(cwd) if cwd is not None else None,
                env=build_worker_env(
                    cwd,
                    isolated_root=isolated_root,
                    plugin_data_dir=resolved_data_dir,
                    seal_key=seal_key,
                ),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # 4 MiB line limit: keeps generous headroom above the 1 MiB interop payload cap so
                # oversized responses are read cleanly and rejected with HTTP 413 instead of
                # raising ValueError and killing the resident T1 worker process (PLUGIN-INTEROP-CONTRACT §3.2).
                limit=4 * 1024 * 1024,
                start_new_session=(os.name == "posix"),
            )
            supervisor_handler = self.host_rpc_handler

            async def _scoped_host_rpc(
                method: str, params: dict[str, Any], scope: dict[str, Any]
            ) -> dict[str, Any]:
                assert supervisor_handler is not None
                return await supervisor_handler(plugin_id, method, params, scope)

            client = T1PluginClient(
                plugin_id=plugin_id,
                process=process,
                broker=self.broker,
                capability_token=token,
                capabilities=caps,
                data_store=self.data_store,
                tenant=tenant,
                token_ttl_seconds=900,
                host_rpc_handler=_scoped_host_rpc if supervisor_handler is not None else None,
            )
            # stderr drain 必须在握手前启动：worker 可能在进入协议循环前就向 stderr
            # 写出超过 64KB 管道缓冲的内容，不排空会卡死 worker 与握手本身。
            self._start_stderr_drain(client)
            try:
                await client.handshake(
                    protocol_version=protocol_version,
                    api_version=api_version,
                    plugin_version=plugin_version,
                    timeout=handshake_timeout,
                )
                stale = self.clients.get(plugin_id)
                if stale is not None and stale is not client:
                    # 同插件重复 spawn（升级/重装路径）：先关掉旧 worker，避免旧子进程与管道泄漏。
                    try:
                        await stale.close()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("关闭 T1 插件 %s 的旧 worker 失败: %s", plugin_id, exc)
                    finally:
                        await self._finish_client_drain(stale)
                self.clients[plugin_id] = client
                return client
            except BaseException:
                try:
                    await client.close()
                except Exception as close_exc:  # noqa: BLE001
                    logger.warning(
                        "关闭握手或切换失败的 T1 worker %s 出错: %s", plugin_id, close_exc
                    )
                finally:
                    await self._finish_client_drain(client)
                raise

    def _start_stderr_drain(self, client: T1PluginClient) -> None:
        stderr = client.process.stderr
        if stderr is None:
            return

        async def _drain() -> None:
            max_line_len = 512
            window_seconds = 10.0
            max_per_window = 50
            window_start = time.monotonic()
            emitted_in_window = 0
            suppressed = 0

            def _emit_stderr(raw_text: str) -> None:
                nonlocal window_start, emitted_in_window, suppressed
                now_m = time.monotonic()
                if now_m - window_start >= window_seconds:
                    if suppressed > 0:
                        logger.warning(
                            "T1 worker %s stderr 已抑制 %d 条高频日志",
                            client.plugin_id,
                            suppressed,
                        )
                        suppressed = 0
                    window_start = now_m
                    emitted_in_window = 0
                if emitted_in_window >= max_per_window:
                    suppressed += 1
                    return
                emitted_in_window += 1
                clipped = (
                    raw_text[:max_line_len] + "…"
                    if len(raw_text) > max_line_len
                    else raw_text
                )
                logger.warning("T1 worker %s stderr: %s", client.plugin_id, clipped)

            try:
                while True:
                    try:
                        line = await stderr.readline()
                    except ValueError:
                        # 单行超过 StreamReader limit：读取已截断，继续排空防止管道堵死。
                        _emit_stderr("stderr 单行超长已截断")
                        continue
                    except Exception:  # noqa: BLE001 - 流异常（进程退出竞态）按 EOF 处理
                        return
                    if not line:
                        return
                    text = line.decode("utf-8", errors="replace").strip()
                    if text:
                        client.stderr_tail.append(text[:300])
                        _emit_stderr(text)
            finally:
                if suppressed > 0:
                    logger.warning(
                        "T1 worker %s stderr 共抑制 %d 条高频日志",
                        client.plugin_id,
                        suppressed,
                    )

        client.stderr_drain_task = asyncio.create_task(_drain())

    async def _finish_client_drain(self, client: T1PluginClient) -> None:
        """回收 client 的 stderr drain 任务：正常路径 EOF 已让它结束；这里只兜底取消。

        任务挂在 client 实例上，按 plugin_id 簿记会在同 id 重复 spawn 时把
        新 client 的 drain 错杀掉，所以必须以 client 身份回收。
        """
        task = client.stderr_drain_task
        if task is not None:
            client.stderr_drain_task = None
            if not task.done():
                try:
                    await asyncio.wait_for(task, timeout=0.15)
                except TimeoutError:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                except Exception:  # noqa: BLE001 - drain task error must not break cleanup
                    pass
            else:
                # 取过一次异常，避免 "exception was never retrieved" 的 GC 告警。
                task.cancelled() or task.exception()
        if client.stderr_tail:
            self._last_stderr_by_plugin[client.plugin_id] = list(client.stderr_tail)

    async def stop_plugin(self, plugin_id: str) -> None:
        async with self._lock_for(plugin_id):
            client = self.clients.pop(plugin_id, None)
            if client is not None:
                try:
                    await client.close()
                finally:
                    await self._finish_client_drain(client)

    async def stop_all(self) -> None:
        clients = list(self.clients.values())
        self.clients.clear()
        for client in clients:
            # 单个 worker 关闭失败不能中断其余 worker 的停机：逐个兜底并只记日志。
            try:
                await client.close()
            except Exception as exc:  # noqa: BLE001 - shutdown best effort
                logger.warning("关闭 T1 worker 失败（已忽略）: %s", exc)
            finally:
                try:
                    await self._finish_client_drain(client)
                except Exception as exc:  # noqa: BLE001 - shutdown best effort
                    logger.warning("收尾 T1 worker stderr drain 失败（已忽略）: %s", exc)
