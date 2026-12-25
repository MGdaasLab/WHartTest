"""Business failure envelope shared by all T1 plugin actions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class PluginError(Exception):
    """An expected business failure the host should surface to the caller.

    ``PluginWorker`` turns it into the standard result envelope
    ``{"ok": False, "code": ..., "message": ...}`` (plus any extra fields in *details*).
    Hosts never accept ``200 + {ok: false}`` for transport failures, so raise this only for
    domain errors; protocol errors stay JSON-RPC errors.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = str(code or "plugin_error").strip() or "plugin_error"
        self.message = "" if message is None else str(message)
        self.details: dict[str, Any] = dict(details) if details else {}
        super().__init__(self.message)

    def to_result(self) -> dict[str, Any]:
        # code / message always win over same-named keys smuggled through details.
        return {**self.details, "ok": False, "code": self.code, "message": self.message}


class HostRpcError(Exception):
    """A reverse host RPC (``ctx.host_call`` / ``ctx.files``) failed on the host side."""

    def __init__(self, code: str, message: str) -> None:
        self.code = str(code or "host_rpc_error").strip() or "host_rpc_error"
        self.message = str(message or "")
        super().__init__(self.message or self.code)
