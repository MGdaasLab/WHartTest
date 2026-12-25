"""T1 worker fixture: flood 5 MB to stderr *before* speaking JSON-RPC.

The host must keep draining stderr or the child blocks on the 64 KB pipe and the
handshake times out; a bounded drain keeps the worker alive and the handshake fast.
"""

from __future__ import annotations

import os
import sys


def main() -> None:
    payload = "x" * 1024
    for _ in range(5 * 1024):
        sys.stderr.write(payload + "\n")
    sys.stderr.flush()

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from t1_jsonrpc_worker import main as worker_main

    worker_main()


if __name__ == "__main__":
    main()
