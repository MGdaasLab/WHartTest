"""Outbound re-exports for the API Testing plugin, on the backend SDK.

The outbound guard and pinned HTTP(S) sender live in ``wharttest_plugin_sdk.outbound`` (the
plugin's original module was promoted into the SDK verbatim). This module only re-exports the
names the plugin imports and keeps the two masking helpers that are plugin policy: which header
/ field names count as credentials is defined by ``redact`` (the same list the result previews
use), so they do not belong in the generic SDK.

Redirects are not followed automatically: callers that follow a ``Location`` must re-check the
next hop through the same guard (worker's ``apis/import-preview-url`` does exactly that).
"""

from __future__ import annotations

import re
from typing import Any

from wharttest_plugin_sdk import (
    DEFAULT_TIMEOUT_SECONDS,
    OutboundAllowlist,
    OutboundError,
    PreparedRequest,
    Target,
    is_blocked_ip,
    parse_allowlist,
    resolve_target,
    send,
)
from wharttest_plugin_sdk.outbound import resolve_host

from redact import MASK, is_sensitive_name

__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "OutboundAllowlist",
    "OutboundError",
    "PreparedRequest",
    "Target",
    "is_blocked_ip",
    "is_sensitive_header",
    "mask_headers",
    "parse_allowlist",
    "resolve_host",
    "resolve_target",
    "send",
]

# Header names that carry credentials or session material in addition to the redact list; their
# values are never shown or stored.
_SIGNATURE_HEADER_RE = re.compile(r"signature", re.IGNORECASE)


def is_sensitive_header(name: Any) -> bool:
    return is_sensitive_name(name) or bool(_SIGNATURE_HEADER_RE.search(str(name or "")))


def mask_headers(headers: Any) -> dict[str, str]:
    """Return a copy of ``headers`` (mapping or pair list) with sensitive values masked."""
    pairs = headers.items() if isinstance(headers, dict) else headers
    return {
        str(name): (MASK if is_sensitive_header(name) else str(value or ""))
        for name, value in pairs
    }
