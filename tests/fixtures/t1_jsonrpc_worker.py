from __future__ import annotations

import json
import os
import sys
import time
from typing import Any


def main() -> None:
    """T1 JSON-RPC 2.0 over stdio worker used by the kernel supervisor tests.

    Implements CONTRACTS-v1 C11: hello, health, invoke, cancel, shutdown.
    It is deliberately plugin-agnostic: the supervisor/kernel contract is what
    these tests exercise, not any official (bundled) plugin.
    """
    capability_token: str | None = None
    capabilities: list[str] = []
    cancelled_requests: set[str] = set()

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    }
                ),
                flush=True,
            )
            continue

        req_id = req.get("id")
        method = req.get("method")
        params: dict[str, Any] = req.get("params") or {}

        if method == "hello":
            proto = params.get("protocolVersion", "wharttest.rpc/1")
            if proto not in ("wharttest.rpc/1", "wharttest.rpc/0"):
                result = {
                    "status": "deny",
                    "pluginVersion": "1.2.0",
                    "methods": [],
                    "pid": os.getpid(),
                    "reason": f"protocol_version_mismatch: {proto}",
                }
            else:
                capability_token = params.get("capabilityToken")
                capabilities = list(params.get("capabilities") or [])
                result = {
                    "status": "accept",
                    "pluginVersion": "1.2.0",
                    "methods": ["hello", "health", "invoke", "cancel", "shutdown", "renew", "ping", "sync"],
                    "pid": os.getpid(),
                }
            print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}), flush=True)

        elif method in ("health", "ping"):
            print(
                json.dumps(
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
                ),
                flush=True,
            )

        elif method == "renew":
            new_token = params.get("capabilityToken") or params.get("capability_token")
            if isinstance(new_token, str) and new_token:
                capability_token = new_token
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"ok": True, "renewed": True},
                    }
                ),
                flush=True,
            )

        elif method == "invoke":
            refreshed = params.get("capabilityToken") or params.get("capability_token")
            if isinstance(refreshed, str) and refreshed:
                capability_token = refreshed
            action = params.get("action")
            payload = params.get("payload") or {}
            invoke_req_id = params.get("requestId", "")
            if invoke_req_id in cancelled_requests:
                print(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32005, "message": "Request cancelled"},
                        }
                    ),
                    flush=True,
                )
                continue

            if action == "sync":
                project = payload.get("project", "QA")
                print(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "project": project,
                                "synced": 3,
                                "source": "t1-subprocess",
                                "pid": os.getpid(),
                                "tenant": params.get("tenant", "t-1"),
                            },
                        }
                    ),
                    flush=True,
                )
            elif action == "slow":
                delay = float(payload.get("sleep", 2.0))
                time.sleep(delay)
                print(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"slept": delay, "pid": os.getpid()},
                        }
                    ),
                    flush=True,
                )
            else:
                print(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32601, "message": f"Unknown invoke action: {action}"},
                        }
                    ),
                    flush=True,
                )

        elif method == "sync":
            project = params.get("project", "QA")
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "project": project,
                            "synced": 3,
                            "source": "t1-subprocess",
                            "pid": os.getpid(),
                        },
                    }
                ),
                flush=True,
            )

        elif method == "cancel":
            target_id = params.get("requestId", "")
            if target_id:
                cancelled_requests.add(target_id)
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"cancelled": True, "requestId": target_id},
                    }
                ),
                flush=True,
            )

        elif method == "shutdown":
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"shutdown": True, "pid": os.getpid()},
                    }
                ),
                flush=True,
            )
            break

        else:
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    main()
