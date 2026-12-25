"""T1 源码插件示例 worker（JSON-RPC 2.0 over stdio）。

这是 examples/t1-source-plugin 里 entry.command 指向的进程入口，用来演示 T1 插件
必须提供一个真实的 stdio worker：宿主按 manifest 的 argv 在插件目录内启动它，
握手（hello）通过后才会把插件标记为 active；找不到 worker / 握手失败 = 激活失败。
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any


def _reply(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def main() -> None:
    capability_token: str | None = None
    capabilities: list[str] = []

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            _reply({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue

        req_id = req.get("id")
        method = str(req.get("method") or "")
        params: dict[str, Any] = req.get("params") or {}

        if method == "hello":
            proto = str(params.get("protocolVersion") or "wharttest.rpc/1")
            if proto not in ("wharttest.rpc/1", "wharttest.rpc/0"):
                _reply(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "status": "deny",
                            "pluginVersion": "0.2.0",
                            "methods": [],
                            "pid": os.getpid(),
                            "reason": f"protocol_version_mismatch: {proto}",
                        },
                    }
                )
                continue
            capability_token = str(params.get("capabilityToken") or "") or None
            capabilities = list(params.get("capabilities") or [])
            _reply(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "status": "accept",
                        "pluginVersion": "0.2.0",
                        "methods": ["hello", "health", "invoke", "renew", "shutdown"],
                        "pid": os.getpid(),
                    },
                }
            )
        elif method in ("health", "ping"):
            _reply(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "ok": True,
                        "pid": os.getpid(),
                        "transport": "jsonrpc/stdio",
                        "protocolVersion": "wharttest.rpc/1",
                        "hasToken": capability_token is not None,
                        "capabilitiesCount": len(capabilities),
                    },
                }
            )
        elif method == "renew":
            new_token = params.get("capabilityToken") or params.get("capability_token")
            if isinstance(new_token, str) and new_token:
                capability_token = new_token
            _reply({"jsonrpc": "2.0", "id": req_id, "result": {"ok": True, "renewed": True}})
        elif method == "invoke":
            refreshed = params.get("capabilityToken") or params.get("capability_token")
            if isinstance(refreshed, str) and refreshed:
                capability_token = refreshed
            payload = params.get("payload") or {}
            _reply(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "ok": True,
                        "channel": "wecom",
                        "target": payload.get("target", ""),
                        "tenant": params.get("tenant", "t-1"),
                        "pid": os.getpid(),
                    },
                }
            )
        elif method == "shutdown":
            _reply({"jsonrpc": "2.0", "id": req_id, "result": {"ok": True}})
            break
        else:
            _reply(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )


if __name__ == "__main__":
    main()
