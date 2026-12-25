"""Secret masking and variable/step redaction helpers for the WHartTest UI Automation plugin."""

from __future__ import annotations

import re
from collections.abc import Collection
from urllib.parse import quote, quote_plus

MASK = "******"

# English and Chinese naming heuristics (WHTEST-964): a credential named 密码 / 口令 / 密钥
# must be masked just like "password". This is defense-in-depth on top of the explicit
# `secret` flag — the flag remains the authoritative mark (see README).
_SENSITIVE_NAME_RE = re.compile(
    r"(?:token|secret|password|passwd|pwd|passphrase|session|cookie|authorization|api[-_]?key|access[-_]?key|credential|auth"
    r"|密码|口令|密钥|秘钥|令牌|凭证|凭据|私钥)",
    re.IGNORECASE,
)


def is_sensitive_name(name: str) -> bool:
    """True when a variable or field name looks like it holds a credential or secret.

    Covers English keywords and their common Chinese counterparts (WHTEST-964), so Chinese
    element labels (密码输入框), query params and variable names are masked too.
    """
    return bool(name and _SENSITIVE_NAME_RE.search(name))


def sweep_secrets(text: str, secrets: Collection[str]) -> str:
    """Replace every non-empty secret (plus URL-encoded variants) with ``MASK``."""
    if not text or not secrets:
        return text
    out = text
    # Sort longest first so a shorter secret substring cannot partially break a longer one.
    ordered = sorted({str(s) for s in secrets if isinstance(s, str) and len(s) >= 2}, key=len, reverse=True)
    for secret in ordered:
        variants = {secret, quote(secret, safe=""), quote_plus(secret)}
        for variant in sorted(variants, key=len, reverse=True):
            if variant and variant in out:
                out = out.replace(variant, MASK)
    return out


def mask_step_value(value: str, *, field_hint: str = "", secrets: Collection[str] = ()) -> str:
    """Redact a step value before storing in execution logs or reports."""
    if not value:
        return ""
    if field_hint and is_sensitive_name(field_hint):
        return MASK
    return sweep_secrets(value, secrets)


def redact_url(url: str, secrets: Collection[str] = ()) -> str:
    """Redact credentials embedded in query params or matching known secret values."""
    if not url:
        return ""
    out = sweep_secrets(url, secrets)
    if "?" not in out:
        return out
    base, query = out.split("?", 1)
    fragment = ""
    if "#" in query:
        query, fragment = query.split("#", 1)
        fragment = "#" + fragment
    parts: list[str] = []
    for pair in query.split("&"):
        if "=" not in pair:
            parts.append(pair)
            continue
        k, v = pair.split("=", 1)
        parts.append(f"{k}={MASK}" if is_sensitive_name(k) else f"{k}={v}")
    return f"{base}?{'&'.join(parts)}{fragment}"
