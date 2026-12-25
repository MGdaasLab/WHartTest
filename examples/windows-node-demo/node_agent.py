"""Minimal Windows/Cross-platform Node Execution Agent (`wharttest-node` MVP).

Connects outbound via WebSocket to WHartTest Control Plane `/api/ws/nodes/connect`
and serves JSON-RPC 2.0 `exec.run` and `fs.*` calls strictly confined inside
configured `allowed_roots` (Path Jail + command denylist + env allowlist).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import websockets

DEFAULT_DENY_PATTERNS: tuple[str, ...] = (
    r"(^|\s)rm\s+-rf\s+/",
    r"(^|\s)(format-volume|mkfs|shutdown|reboot|poweroff)\b",
    r"remove-item\b[^\n]*-recurse[^\n]*\b[a-z]:\\(\s|$)",
    r"169\.254\.169\.254",
)

DEFAULT_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "COMSPEC",
        "WINDIR",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "USERNAME",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "HOME",
        "LANG",
        "LC_ALL",
        "TERM",
    }
)


class NodePolicyError(PermissionError):
    """Raised when a remote RPC request violates local node guardrails."""


class LocalNodeExecutor:
    """Sandboxed local host executor enforcing Path Jail, command denylist, and env stripping."""

    def __init__(
        self,
        *,
        allowed_roots: Iterable[str | Path],
        workdir: str | Path | None = None,
        read_only: bool = False,
        deny_patterns: Iterable[str] = DEFAULT_DENY_PATTERNS,
        env_allowlist: Iterable[str] = DEFAULT_ENV_ALLOWLIST,
        max_output_bytes: int = 1_048_576,
    ) -> None:
        roots = [os.path.realpath(os.path.abspath(str(r))) for r in allowed_roots if str(r).strip()]
        if not roots:
            roots = [os.path.realpath(os.getcwd())]
        self.allowed_roots: list[str] = roots
        default_wd = os.path.realpath(os.path.abspath(str(workdir))) if workdir else roots[0]
        self.workdir: str = self.resolve_path(default_wd)
        self.read_only = read_only
        self._deny_regexes = [re.compile(pat, re.IGNORECASE) for pat in deny_patterns]
        self._env_allow = {k.upper() for k in env_allowlist}
        self.max_output_bytes = max(4096, int(max_output_bytes))

    def _is_within_allowed_roots(self, resolved: str) -> bool:
        for root in self.allowed_roots:
            try:
                if os.path.commonpath([root, resolved]) == root:
                    return True
            except ValueError:
                continue
        return False

    def resolve_path(self, raw_path: str) -> str:
        text = str(raw_path or "").strip()
        if not text:
            return self.workdir
        candidate = text if os.path.isabs(text) else os.path.join(self.workdir, text)
        resolved = os.path.realpath(os.path.normpath(candidate))
        if not self._is_within_allowed_roots(resolved):
            raise NodePolicyError(
                f"路径 {raw_path!r} 超出节点允许根目录范围：{self.allowed_roots}"
            )
        if os.sep != "\\" and "\\" in text:
            if re.match(r"^[A-Za-z]:", text) or text.startswith("\\\\"):
                raise NodePolicyError(
                    f"路径 {raw_path!r} 超出节点允许根目录范围：{self.allowed_roots}"
                )
            alt_text = text.replace("\\", os.sep)
            alt_candidate = alt_text if os.path.isabs(alt_text) else os.path.join(self.workdir, alt_text)
            alt_resolved = os.path.realpath(os.path.normpath(alt_candidate))
            if not self._is_within_allowed_roots(alt_resolved):
                raise NodePolicyError(
                    f"路径 {raw_path!r} 超出节点允许根目录范围：{self.allowed_roots}"
                )
        return resolved

    def filtered_env(self) -> dict[str, str]:
        return {
            key: val
            for key, val in os.environ.items()
            if key.upper() in self._env_allow
        }

    def check_command(self, command: list[str]) -> None:
        joined = " ".join(command)
        for regex in self._deny_regexes:
            if regex.search(joined):
                raise NodePolicyError(f"命令命中节点本地禁止规则，已被拦截：{regex.pattern}")

    async def handle_rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "fs.getcwd":
            return {"cwd": self.workdir}

        if method == "fs.expanduser":
            raw = str(params.get("path") or "")
            resolved = self.resolve_path(os.path.expanduser(raw))
            return {"path": resolved}

        if method == "fs.stat":
            target = self.resolve_path(str(params.get("path") or ""))
            if not os.path.lexists(target):
                return {"exists": False}
            st = os.stat(target)
            return {
                "exists": True,
                "name": os.path.basename(target) or target,
                "isDir": os.path.isdir(target),
                "sizeBytes": None if os.path.isdir(target) else int(st.st_size),
                "mtime": float(st.st_mtime),
            }

        if method == "fs.list":
            target = self.resolve_path(str(params.get("path") or self.workdir))
            recursive = bool(params.get("recursive", False))
            if not os.path.isdir(target):
                return {"entries": []}
            entries: list[dict[str, Any]] = []
            if recursive:
                for dirpath, _, filenames in os.walk(target):
                    for fname in filenames:
                        full = os.path.join(dirpath, fname)
                        rel = os.path.relpath(full, target)
                        st = os.stat(full)
                        entries.append({"name": rel, "isDir": False, "sizeBytes": int(st.st_size), "mtime": float(st.st_mtime)})
                        if len(entries) >= 500:
                            break
                    if len(entries) >= 500:
                        break
            else:
                with os.scandir(target) as it:
                    for item in it:
                        try:
                            st = item.stat()
                            is_dir = item.is_dir()
                            entries.append(
                                {
                                    "name": item.name,
                                    "isDir": is_dir,
                                    "sizeBytes": None if is_dir else int(st.st_size),
                                    "mtime": float(st.st_mtime),
                                }
                            )
                        except OSError:
                            continue
                entries.sort(key=lambda e: (not e["isDir"], e["name"].lower()))
            return {"entries": entries}

        if method == "fs.read":
            target = self.resolve_path(str(params.get("path") or ""))
            if not os.path.isfile(target):
                raise FileNotFoundError(f"文件不存在：{target}")
            raw_bytes = Path(target).read_bytes()
            return {"contentB64": base64.b64encode(raw_bytes).decode("ascii")}

        if method == "fs.write":
            if self.read_only:
                raise NodePolicyError("节点处于只读模式（readOnly=true），禁止写入文件。")
            target = self.resolve_path(str(params.get("path") or ""))
            data = base64.b64decode(params.get("contentB64") or "")
            p = Path(target)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            return {"ok": True, "bytes": len(data), "path": target}

        if method == "fs.delete":
            if self.read_only:
                raise NodePolicyError("节点处于只读模式（readOnly=true），禁止删除文件。")
            target = self.resolve_path(str(params.get("path") or ""))
            if os.path.isdir(target):
                shutil.rmtree(target, ignore_errors=True)
            elif os.path.exists(target):
                os.remove(target)
            return {"ok": True}

        if method == "exec.run":
            if self.read_only:
                raise NodePolicyError("节点处于只读模式（readOnly=true），禁止执行 Shell。")
            raw_cmd = params.get("command")
            if not isinstance(raw_cmd, list) or not raw_cmd:
                raise ValueError("exec.run requires non-empty command argv list")
            command = [str(part) for part in raw_cmd]
            self.check_command(command)
            cwd = self.resolve_path(str(params.get("cwd") or self.workdir))
            timeout_sec = max(1.0, min(float(params.get("timeoutMs") or 120000) / 1000.0, 600.0))

            kwargs: dict[str, Any] = {
                "cwd": cwd,
                "env": self.filtered_env(),
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200) | getattr(
                    subprocess, "CREATE_NO_WINDOW", 0x08000000
                )
            else:
                kwargs["start_new_session"] = True

            started = time.monotonic()
            proc = await asyncio.create_subprocess_exec(*command, **kwargs)
            timed_out = False
            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
            except TimeoutError:
                timed_out = True
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                stdout_b, stderr_b = await proc.communicate()
                if not stderr_b:
                    stderr_b = b"timed out"

            duration_ms = int((time.monotonic() - started) * 1000)
            stdout_b = stdout_b[: self.max_output_bytes]
            stderr_b = stderr_b[: self.max_output_bytes]
            return {
                "exitCode": -1 if timed_out else int(proc.returncode or 0),
                "timedOut": timed_out,
                "durationMs": duration_ms,
                "stdoutB64": base64.b64encode(stdout_b).decode("ascii"),
                "stderrB64": base64.b64encode(stderr_b).decode("ascii"),
            }

        raise ValueError(f"Unsupported RPC method: {method!r}")


def detect_host_profile() -> dict[str, Any]:
    """Inspect local OS/arch/shells for node handshake."""
    is_win = os.name == "nt"
    shells: list[str] = []
    if is_win:
        for exe in ("pwsh", "powershell.exe", "cmd.exe"):
            if shutil.which(exe):
                shells.append(exe.removesuffix(".exe"))
        if not shells:
            shells = ["powershell", "cmd"]
    else:
        for exe in ("bash", "sh"):
            if shutil.which(exe):
                shells.append(exe)
        if not shells:
            shells = ["sh"]
    return {
        "name": platform.node() or ("windows-host" if is_win else "linux-host"),
        "osName": os.name,
        "distro": f"{platform.system()} {platform.release()}".strip(),
        "arch": platform.machine().lower() or "amd64",
        "shells": shells,
    }


def _ws_url_from_http(server_url: str) -> str:
    parsed = urlparse(server_url.rstrip("/"))
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}/api/ws/nodes/connect"


async def register_node_token(server_url: str, registration_token: str, *, name: str = "") -> dict[str, Any]:
    profile = detect_host_profile()
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            f"{server_url.rstrip('/')}/api/v1/nodes/register",
            json={
                "registrationToken": registration_token,
                "name": name or profile["name"],
                "osName": profile["osName"],
                "distro": profile["distro"],
                "arch": profile["arch"],
            },
        )
        resp.raise_for_status()
        return dict(resp.json())


async def run_node_loop(
    *,
    server_url: str,
    node_token: str,
    executor: LocalNodeExecutor,
    name: str = "",
    stop_event: asyncio.Event | None = None,
    on_connected: asyncio.Event | None = None,
) -> None:
    ws_url = _ws_url_from_http(server_url)
    profile = detect_host_profile()
    hello_params = {
        "token": node_token,
        "name": name or profile["name"],
        "osName": profile["osName"],
        "distro": profile["distro"],
        "arch": profile["arch"],
        "shells": profile["shells"],
        "workdir": executor.workdir,
        "allowedRoots": executor.allowed_roots,
        "readOnly": executor.read_only,
        "capabilities": ["shell", "fs"],
    }

    async with websockets.connect(
        ws_url,
        additional_headers={"Authorization": f"Bearer {node_token}"},
        max_size=8 * 1024 * 1024,
    ) as ws:
        await ws.send(
            json.dumps(
                {"jsonrpc": "2.0", "id": "hello-1", "method": "node.hello", "params": hello_params},
                ensure_ascii=False,
            )
        )
        hello_ack = json.loads(await ws.recv())
        if "error" in hello_ack:
            raise RuntimeError(f"Node handshake rejected: {hello_ack['error']}")
        if on_connected is not None:
            on_connected.set()

        send_lock = asyncio.Lock()

        async def _send_json(obj: dict[str, Any]) -> None:
            async with send_lock:
                await ws.send(json.dumps(obj, ensure_ascii=False))

        async def _heartbeat_loop() -> None:
            hb_seq = 0
            while stop_event is None or not stop_event.is_set():
                await asyncio.sleep(5.0)
                hb_seq += 1
                await _send_json(
                    {"jsonrpc": "2.0", "id": f"hb-{hb_seq}", "method": "node.heartbeat", "params": {}}
                )

        async def _dispatch_request(msg: dict[str, Any]) -> None:
            req_id = msg.get("id")
            method = str(msg.get("method") or "")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            try:
                result = await executor.handle_rpc(method, params)
                if req_id is not None:
                    await _send_json({"jsonrpc": "2.0", "id": req_id, "result": result})
            except Exception as exc:  # noqa: BLE001
                if req_id is not None:
                    code = "node_policy_denied" if isinstance(exc, NodePolicyError) else "node_exec_error"
                    await _send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": code, "message": str(exc)},
                        }
                    )

        hb_task = asyncio.create_task(_heartbeat_loop())
        active_tasks: set[asyncio.Task[Any]] = set()
        try:
            while stop_event is None or not stop_event.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                except TimeoutError:
                    continue
                msg = json.loads(raw)
                if not isinstance(msg, dict) or "method" not in msg:
                    continue
                task = asyncio.create_task(_dispatch_request(msg))
                active_tasks.add(task)
                task.add_done_callback(active_tasks.discard)
        finally:
            hb_task.cancel()
            for task in list(active_tasks):
                task.cancel()
            await asyncio.gather(hb_task, *active_tasks, return_exceptions=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="WHartTest Windows/Cross-platform Node Agent")
    parser.add_argument("--server", default="http://127.0.0.1:8080", help="Control plane HTTP(S) base URL")
    parser.add_argument("--register-token", default="", help="One-time registration token from /api/v1/nodes/tokens")
    parser.add_argument("--node-token", default="", help="Persistent node credential token")
    parser.add_argument("--name", default="", help="Display name for this host node")
    parser.add_argument("--root", action="append", default=[], help="Allowed workspace root (repeatable)")
    parser.add_argument("--workdir", default="", help="Default working directory inside allowed roots")
    parser.add_argument("--read-only", action="store_true", help="Disable Write/Edit/Shell mutations")
    args = parser.parse_args()

    async def _run() -> None:
        node_token = args.node_token.strip()
        if not node_token:
            if not args.register_token.strip():
                raise SystemExit("Either --register-token or --node-token is required.")
            reg = await register_node_token(args.server, args.register_token.strip(), name=args.name)
            node_token = reg["nodeToken"]
            print(f"[node-agent] registered nodeId={reg['nodeId']} name={reg['name']}", flush=True)

        roots = args.root or [os.getcwd()]
        executor = LocalNodeExecutor(
            allowed_roots=roots,
            workdir=args.workdir or roots[0],
            read_only=args.read_only,
        )
        print(
            f"[node-agent] connecting to {args.server} | os={os.name} | roots={executor.allowed_roots}",
            flush=True,
        )
        await run_node_loop(
            server_url=args.server,
            node_token=node_token,
            executor=executor,
            name=args.name,
        )

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        print("\n[node-agent] stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
