"""Default redaction of credential-like fields in the previews a run result stores.

Run results can be read by everyone who sees the plugin, so a response that hands out a session
id or a token must not be persisted in clear. The rule works by name: in every name -> value
container of a result (JSON keys, header names, query and form parameters, extract names and
source paths) a string value whose name looks like a credential — ``sessionId``,
``accessToken``, ``password`` ... — is replaced by a mask.

It is a safety net by name, not a guarantee: the plugin README lists what it does not cover.
Assertion evaluation and variable extraction always work on the raw response; only the stored
previews go through this module.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import unquote_plus

MASK = "******"
# A masked value shorter than this is not matched again elsewhere (an assertion's actual value):
# a one-character string such as "1" would hit unrelated fields far too often.
_MIN_MATCHED_VALUE = 4

# Credential-like words, matched anywhere in a name and regardless of case.
SENSITIVE_NAME_RE = re.compile(
    r"token|secret|password|passwd|pwd|session|cookie|authorization"
    r"|api[-_]?key|access[-_]?key|credential",
    re.IGNORECASE,
)
_JSON_STRING = r'"(?:[^"\\]|\\.)*"'
# "key" : "value" — three groups: the key, the separator, the value.
_PAIR_RE = re.compile(f"({_JSON_STRING})(\\s*:\\s*)({_JSON_STRING})")


def is_sensitive_name(name: Any) -> bool:
    """True when a key / parameter / variable / header name looks like a credential."""
    return bool(SENSITIVE_NAME_RE.search(str(name or "")))


def redact_json(value: Any, masked: set[str] | None = None) -> Any:
    """Copy of a parsed JSON value with credential-like string values replaced by the mask.

    Non-string values are kept as they are. A container under a matching key is walked like any
    other, so its own keys decide what is masked inside it. Every string that gets masked is
    added to ``masked`` so that other previews can hide the very same values.
    """
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(item, str) and item and is_sensitive_name(key):
                out[key] = MASK
                if masked is not None and len(item) >= _MIN_MATCHED_VALUE:
                    masked.add(item)
            else:
                out[key] = redact_json(item, masked)
        return out
    if isinstance(value, list):
        return [redact_json(item, masked) for item in value]
    return value


def _json_string(raw: str) -> str:
    """The text of a JSON string literal (falls back to the literal itself when invalid)."""
    try:
        loaded = json.loads(raw)
    except ValueError:
        return raw
    return loaded if isinstance(loaded, str) else raw


def _mask_pairs(text: str, masked: set[str]) -> str:
    """Mask ``"key": "value"`` pairs of a text that is not (or no longer) valid JSON."""

    def _sub(match: re.Match[str]) -> str:
        if not is_sensitive_name(_json_string(match.group(1))):
            return match.group(0)
        value = _json_string(match.group(3))
        if not value:
            return match.group(0)
        if len(value) >= _MIN_MATCHED_VALUE:
            masked.add(value)
        return f"{match.group(1)}{match.group(2)}{json.dumps(MASK)}"

    return _PAIR_RE.sub(_sub, text)


def redact_text_collecting(text: str) -> tuple[str, set[str]]:
    """Redact a body text and report which string values were masked.

    A JSON object or array is parsed and walked; anything else (and JSON nested too deeply to
    walk) gets the ``"key": "value"`` form masked by pattern. The original text is returned
    unchanged when nothing had to be masked, so an ordinary body keeps its formatting.
    """
    masked: set[str] = set()
    text = str(text or "")
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            data = None
        if data is not None:
            try:
                redacted = redact_json(data, masked)
            except RecursionError:
                return _mask_pairs(text, masked), masked
            return (json.dumps(redacted, ensure_ascii=False) if masked else text), masked
    return _mask_pairs(text, masked), masked


def redact_text(text: str) -> str:
    """``redact_text_collecting`` for callers that only need the redacted text."""
    return redact_text_collecting(text)[0]


def redact_query_collecting(query: str) -> tuple[str, set[str]]:
    """Mask the values of credential-like parameters in an ``a=1&b=2`` string.

    Used for URL query strings and ``application/x-www-form-urlencoded`` bodies. Only the masked
    values change; every other pair keeps exactly the encoding it came with.
    """
    masked: set[str] = set()
    query = str(query or "")
    if not query:
        return query, masked
    pairs: list[str] = []
    for pair in query.split("&"):
        key, sep, value = pair.partition("=")
        if sep and value and is_sensitive_name(unquote_plus(key)):
            if len(value) >= _MIN_MATCHED_VALUE:
                masked.add(unquote_plus(value))
            pairs.append(f"{key}={MASK}")
        else:
            pairs.append(pair)
    return "&".join(pairs), masked


def redact_query(query: str) -> str:
    """``redact_query_collecting`` for callers that only need the redacted string."""
    return redact_query_collecting(query)[0]


def redact_url(url: str) -> str:
    """``redact_query`` applied to the query part of a URL; everything before it is untouched."""
    base, sep, query = str(url or "").partition("?")
    return f"{base}{sep}{redact_query(query)}" if sep else base


def redact_multipart(text: str) -> str:
    """Mask the value block of credential-named parts in a multipart/form-data preview.

    The preview is the readable block listing (``Content-Disposition: form-data;
    name="password"`` followed by the value); only the value lines of a sensitive-named part
    are replaced, headers and boundaries stay readable. A body that is not parseable as
    multipart is returned untouched.
    """
    lines = str(text or "").split("\r\n")
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.startswith("--"):
            out.append(line)
            index += 1
            continue
        out.append(line)
        index += 1
        headers: list[str] = []
        while index < len(lines) and lines[index] != "":
            headers.append(lines[index])
            index += 1
        out.extend(headers)
        sensitive = False
        for header in headers:
            lowered = header.lower()
            if not lowered.startswith("content-disposition:"):
                continue
            match = re.search(r'name="((?:[^"\\]|\\.)*)"', header)
            if match:
                name = match.group(1).replace('\\"', '"').replace("\\\\", "\\")
                sensitive = is_sensitive_name(name)
        if index < len(lines) and lines[index] == "":
            out.append("")
            index += 1
        body: list[str] = []
        while index < len(lines) and not lines[index].startswith("--"):
            body.append(lines[index])
            index += 1
        if sensitive and body:
            out.append(MASK)
        else:
            out.extend(body)
    return "\r\n".join(out)


class BodyRedactor:
    """Redaction of one response body, shared by its stored preview and by the ``actual`` values
    of the assertions about it, so the two never disagree on what is hidden.

    ``form`` tells that the body is ``application/x-www-form-urlencoded``: its pairs are masked
    by parameter name instead of walking it as JSON.
    """

    def __init__(self, text: str, *, form: bool = False) -> None:
        self.form = form
        if form:
            self.redacted, self.masked_values = redact_query_collecting(text)
        else:
            self.redacted, self.masked_values = redact_text_collecting(text)

    def excerpt(self, text: str) -> str:
        """Redact a free text about the same body (the excerpt shown for a ``text`` assertion)."""
        return redact_query(text) if self.form else redact_text(text)
