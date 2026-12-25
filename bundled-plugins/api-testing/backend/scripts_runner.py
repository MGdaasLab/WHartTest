"""Sandbox subprocess entry for hook scripts (see scripts.py).

Reads one JSON payload from stdin, runs the script against a fresh quickjs Context and writes
one ASCII JSON object to stdout. The parent enforces the wall-clock deadline and kills this
process when it is exceeded.
"""

from __future__ import annotations

import json
import os
import sys

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

import scripts  # noqa: E402


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - malformed input gets a static error frame
        payload = None
    if not isinstance(payload, dict):
        result: dict[str, object] = {"ok": False, "error": "脚本运行参数不合法", "logs": []}
    else:
        result = scripts.run_child(payload)
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=True).encode("ascii"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
