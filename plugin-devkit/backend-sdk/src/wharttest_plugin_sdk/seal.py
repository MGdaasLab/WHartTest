"""Sealed secret values at rest (the plugin half of the host sealing primitive).

The host derives a per-plugin 32-byte data key (HKDF-SHA256 over the platform master key,
salted with the plugin id) and injects it as ``WHARTTEST_PLUGIN_SEAL_KEY`` (standard base64).
Secret values are stored as ``enc:v1:<base64(nonce || ciphertext+tag)>`` (AES-256-GCM, random
12-byte nonce). Anything without that prefix is legacy plaintext and is handed back as-is.

The key never leaves this process through logs, exports or API responses. Fail-closed: saving
a NEW secret while the primitive is unavailable (missing ``cryptography``, no injected key, or
a key that is not 32 bytes) raises :class:`SealUnavailable`; it never falls back to plaintext.
Reading never raises: legacy plaintext is returned untouched and an unopenable ``enc:v1:``
blob is returned as the opaque stored string.
"""

from __future__ import annotations

import base64
import binascii
import os

from .env import ENV_SEAL_KEY

SEAL_KEY_ENV = ENV_SEAL_KEY
SEAL_PREFIX = "enc:v1:"
_NONCE_BYTES = 12
_KEY_BYTES = 32

try:  # optional dependency: see pyproject `[project.optional-dependencies].seal`
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _AESGCM: type | None = AESGCM
except Exception:  # pragma: no cover - only when cryptography is genuinely unavailable
    # Any import failure must fail closed rather than crash the worker at import time.
    InvalidTag = Exception  # type: ignore[assignment,misc]
    _AESGCM = None


class SealUnavailable(Exception):
    """The sealing primitive is unusable; storing a NEW secret value must fail closed."""


def _load_key() -> bytes | None:
    """Return the injected 32-byte data key, or None when absent / malformed."""
    raw = str(os.environ.get(SEAL_KEY_ENV) or "").strip()
    if not raw:
        return None
    try:
        key = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True)
    except (binascii.Error, ValueError):
        return None
    return key if len(key) == _KEY_BYTES else None


def seal_available() -> bool:
    """True when a new secret value can be sealed right now."""
    return _AESGCM is not None and _load_key() is not None


def seal_secret(plaintext: str) -> str:
    """Encrypt one secret value for storage; raises :class:`SealUnavailable` when unavailable."""
    aesgcm = _AESGCM
    if aesgcm is None:
        raise SealUnavailable("缺少加密组件，无法保存 secret 值。")
    key = _load_key()
    if key is None:
        raise SealUnavailable("加密密钥不可用，无法保存 secret 值。")
    nonce = os.urandom(_NONCE_BYTES)
    sealed = aesgcm(key).encrypt(nonce, plaintext.encode("utf-8"), None)
    return SEAL_PREFIX + base64.b64encode(nonce + sealed).decode("ascii")


def is_sealed(stored: object) -> bool:
    """Whether *stored* carries the sealed-value prefix (never inspects ciphertext validity)."""
    return isinstance(stored, str) and stored.startswith(SEAL_PREFIX)


def unseal_secret(stored: str) -> str:
    """Decrypt a stored secret value; anything else (or unopenable) is returned untouched.

    Reads never raise: a blob this key cannot open (wrong plugin key, corruption, missing
    crypto component) comes back as the opaque stored string, never as half-decoded plaintext.
    """
    if not isinstance(stored, str) or not stored.startswith(SEAL_PREFIX):
        return stored
    aesgcm = _AESGCM
    key = _load_key()
    if aesgcm is None or key is None:
        return stored
    raw_part = stored[len(SEAL_PREFIX) :]
    try:
        raw = base64.b64decode(raw_part + "=" * (-len(raw_part) % 4), validate=True)
    except (binascii.Error, ValueError):
        return stored
    if len(raw) <= _NONCE_BYTES:
        return stored
    try:
        return aesgcm(key).decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], None).decode("utf-8")
    except (InvalidTag, UnicodeDecodeError, ValueError):
        # Wrong plugin key (cross-plugin isolation) or corrupted blob: not plaintext.
        return stored
