from __future__ import annotations

import base64
import os
from typing import Any

import pytest

import wharttest_plugin_sdk.seal as seal_mod
from wharttest_plugin_sdk import (
    SEAL_PREFIX,
    SealUnavailable,
    is_sealed,
    seal_available,
    seal_secret,
    unseal_secret,
)


def _key() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


def test_seal_roundtrip_uses_aead_prefix_and_hides_plaintext(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("cryptography")
    monkeypatch.setenv(seal_mod.SEAL_KEY_ENV, _key())
    assert seal_available() is True

    sealed = seal_secret("super-secret-token")
    assert sealed.startswith(SEAL_PREFIX)
    assert "super-secret-token" not in sealed
    assert is_sealed(sealed) is True
    assert unseal_secret(sealed) == "super-secret-token"
    assert seal_secret("super-secret-token") != sealed, "nonce must be random per write"


def test_seal_reads_legacy_plaintext_and_unopenable_blobs_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("cryptography")
    key_a = _key()
    monkeypatch.setenv(seal_mod.SEAL_KEY_ENV, key_a)
    sealed = seal_secret("secret-value")

    assert unseal_secret("legacy-plaintext") == "legacy-plaintext"
    assert is_sealed("legacy-plaintext") is False
    assert unseal_secret("enc:v1:not-base64!!!") == "enc:v1:not-base64!!!"
    assert unseal_secret("enc:v1:" + base64.b64encode(b"short").decode()) == (
        "enc:v1:" + base64.b64encode(b"short").decode()
    )

    tampered = sealed[:-4] + ("AAAA" if not sealed.endswith("AAAA") else "BBBB")
    assert unseal_secret(tampered) == tampered

    monkeypatch.setenv(seal_mod.SEAL_KEY_ENV, _key())
    assert unseal_secret(sealed) == sealed, "a different plugin key must not open the blob"


def test_seal_writes_fail_closed_without_key_or_crypto(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(seal_mod.SEAL_KEY_ENV, raising=False)
    assert seal_available() is False
    with pytest.raises(SealUnavailable):
        seal_secret("value")

    monkeypatch.setenv(seal_mod.SEAL_KEY_ENV, "not-32-bytes")
    assert seal_available() is False
    with pytest.raises(SealUnavailable):
        seal_secret("value")

    monkeypatch.setenv(seal_mod.SEAL_KEY_ENV, base64.b64encode(b"short").decode())
    with pytest.raises(SealUnavailable):
        seal_secret("value")

    monkeypatch.setenv(seal_mod.SEAL_KEY_ENV, _key())
    assert seal_available() is True
    original: Any = seal_mod._AESGCM
    monkeypatch.setattr(seal_mod, "_AESGCM", None)
    try:
        assert seal_available() is False
        with pytest.raises(SealUnavailable):
            seal_secret("value")
        stored = SEAL_PREFIX + base64.b64encode(os.urandom(40)).decode()
        assert unseal_secret(stored) == stored
    finally:
        monkeypatch.setattr(seal_mod, "_AESGCM", original)


def test_is_sealed_handles_non_strings() -> None:
    assert is_sealed(None) is False
    assert is_sealed(123) is False
    assert unseal_secret(None) is None  # type: ignore[arg-type]
