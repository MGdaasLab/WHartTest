"""T1 JSON-RPC worker that reports (never leaks) the injected WHARTTEST_PLUGIN_SEAL_KEY.

Used by the sealed-secret primitive tests (WHTEST-827): ``health`` answers with the key's
presence and a short SHA-256 digest only — the raw derived key never crosses the pipe.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from typing import Any


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            print(
                json.dumps(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
                ),
                flush=True,
            )
            continue
        req_id = req.get("id")
        method = req.get("method")
        params: dict[str, Any] = req.get("params") or {}
        if method == "hello":
            proto = params.get("protocolVersion", "wharttest.rpc/1")
            if proto != "wharttest.rpc/1":
                result = {
                    "status": "deny",
                    "pluginVersion": "1.0.0",
                    "methods": [],
                    "pid": os.getpid(),
                    "reason": f"protocol_version_mismatch: {proto}",
                }
            else:
                result = {
                    "status": "accept",
                    "pluginVersion": "1.0.0",
                    "methods": ["hello", "health", "shutdown"],
                    "pid": os.getpid(),
                }
            print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}), flush=True)
        elif method in ("health", "ping"):
            raw = os.environ.get("WHARTTEST_PLUGIN_SEAL_KEY", "")
            digest = hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:16] if raw else ""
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
                            "hasSealKey": bool(raw),
                            "sealKeyDigest": digest,
                        },
                    }
                ),
                flush=True,
            )
        elif method == "shutdown":
            print(
                json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"shutdown": True, "pid": os.getpid()}}),
                flush=True,
            )
            break
        else:
            print(
                json.dumps(
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
                ),
                flush=True,
            )


if __name__ == "__main__":
    main()
