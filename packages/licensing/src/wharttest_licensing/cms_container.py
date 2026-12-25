from __future__ import annotations

import base64
import hashlib
import hmac
import os
from dataclasses import dataclass

from .cbor_codec import dumps_cbor, loads_cbor
from .models import LicClaims, LicenseError

# NIST P-256 (secp256r1) curve parameters for ECDSA P-256 + SHA-256
_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_G = (_GX, _GY)

# ASN.1 DER SEQUENCE header for CMS SignedData (.lic binary container, LICENSE-FILE-SPEC.md §3)
_MAGIC_CMS_HEADER = b"\x30\x82"
# OID 1.2.840.113549.1.7.2 (pkcs7-signedData) in DER
_OID_PKCS7_SIGNED_DATA = bytes.fromhex("06092a864886f70d010702")


Point = tuple[int, int] | None


def _point_add(p1: Point, p2: Point) -> Point:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % _P == 0:
        return None
    if x1 == x2 and y1 == y2:
        if y1 == 0:
            return None
        lam = (3 * x1 * x1 + _A) * pow(2 * y1, -1, _P) % _P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return (x3, y3)


def _scalar_mult(k: int, point: Point) -> Point:
    result: Point = None
    addend = point
    scalar = k % _N
    while scalar > 0:
        if scalar & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        scalar >>= 1
    return result


def ecdsa_p256_sign(private_scalar: int, data: bytes) -> bytes:
    """Sign data using ECDSA P-256 + SHA-256 (deterministic nonce per RFC 6979 spirit)."""
    z = int.from_bytes(hashlib.sha256(data).digest(), "big")
    priv_bytes = private_scalar.to_bytes(32, "big")
    counter = 0
    while True:
        k_digest = hmac.new(priv_bytes, data + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        k = (int.from_bytes(k_digest, "big") % (_N - 1)) + 1
        pt = _scalar_mult(k, _G)
        if pt is None:
            counter += 1
            continue
        r = pt[0] % _N
        if r == 0:
            counter += 1
            continue
        s = (pow(k, -1, _N) * (z + r * private_scalar)) % _N
        if s == 0:
            counter += 1
            continue
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def ecdsa_p256_verify(public_point: tuple[int, int], data: bytes, signature: bytes) -> bool:
    """Verify an ECDSA P-256 + SHA-256 signature."""
    if not _is_on_p256_curve(*public_point):
        return False
    if len(signature) != 64:
        return False
    r = int.from_bytes(signature[:32], "big")
    s = int.from_bytes(signature[32:], "big")
    if not (1 <= r < _N and 1 <= s < _N):
        return False
    z = int.from_bytes(hashlib.sha256(data).digest(), "big")
    w = pow(s, -1, _N)
    u1 = (z * w) % _N
    u2 = (r * w) % _N
    pt = _point_add(_scalar_mult(u1, _G), _scalar_mult(u2, public_point))
    if pt is None:
        return False
    return (pt[0] % _N) == r


def _is_on_p256_curve(x: int, y: int) -> bool:
    if not (0 <= x < _P and 0 <= y < _P):
        return False
    return (y * y - (x * x * x + _A * x + _B)) % _P == 0


def _encode_pub_point(pt: tuple[int, int]) -> bytes:
    return b"\x04" + pt[0].to_bytes(32, "big") + pt[1].to_bytes(32, "big")


def _decode_pub_point(raw: bytes) -> tuple[int, int]:
    if len(raw) != 65 or raw[0] != 0x04:
        raise ValueError("Invalid uncompressed P-256 public key point")
    x = int.from_bytes(raw[1:33], "big")
    y = int.from_bytes(raw[33:65], "big")
    if not _is_on_p256_curve(x, y):
        raise ValueError("Public key point is not on P-256 curve")
    return (x, y)


@dataclass
class LicenseAuthorityKeys:
    common_name: str
    root_private: int
    root_public: tuple[int, int]
    signer_private: int
    signer_public: tuple[int, int]
    signer_cert_der: bytes

    @property
    def root_ca_pem(self) -> bytes:
        body = base64.b64encode(_encode_pub_point(self.root_public)).decode("ascii")
        return (
            f"-----BEGIN WHARTTEST LICENSE ROOT CA-----\n{body}\n-----END WHARTTEST LICENSE ROOT CA-----\n"
        ).encode()


def _parse_root_ca_pem(pem_bytes: bytes) -> tuple[int, int]:
    lines = [
        line.strip()
        for line in pem_bytes.decode("utf-8").splitlines()
        if line.strip() and not line.strip().startswith("-----")
    ]
    raw = base64.b64decode("".join(lines))
    return _decode_pub_point(raw)


def generate_license_ca_chain(common_name: str = "WHartTest License Root CA") -> LicenseAuthorityKeys:
    """Generate deterministic Root CA + Signer Certificate chain using ECDSA P-256 + SHA-256."""
    root_seed = hashlib.sha256(f"root:{common_name}:v1".encode()).digest()
    root_priv = (int.from_bytes(root_seed, "big") % (_N - 1)) + 1
    root_pub = _scalar_mult(root_priv, _G)
    assert root_pub is not None

    signer_seed = hashlib.sha256(f"signer:{common_name}:v1".encode()).digest()
    signer_priv = (int.from_bytes(signer_seed, "big") % (_N - 1)) + 1
    signer_pub = _scalar_mult(signer_priv, _G)
    assert signer_pub is not None

    tbs_cert = dumps_cbor(
        {
            "issuer": common_name,
            "subject": "WHartTest Plugin License Issuer",
            "algo": "ecdsa-p256-sha256",
            "signerPub": _encode_pub_point(signer_pub),
        }
    )
    cert_sig = ecdsa_p256_sign(root_priv, tbs_cert)
    signer_cert_der = dumps_cbor({"tbs": tbs_cert, "sig": cert_sig})

    return LicenseAuthorityKeys(
        common_name=common_name,
        root_private=root_priv,
        root_public=root_pub,
        signer_private=signer_priv,
        signer_public=signer_pub,
        signer_cert_der=signer_cert_der,
    )


DEFAULT_AUTHORITY = generate_license_ca_chain()


def build_lic_file(claims: LicClaims, authority: LicenseAuthorityKeys = DEFAULT_AUTHORITY) -> bytes:
    """Create a binary .lic file: CMS SignedData (DER) + embedded certificate chain +
    ECDSA P-256 signature + deterministic CBOR claims (LICENSE-FILE-SPEC.md §3).
    """
    cbor_payload = dumps_cbor(claims.model_dump(by_alias=True, exclude_none=True))
    ecdsa_sig = ecdsa_p256_sign(authority.signer_private, cbor_payload)

    cms_body = dumps_cbor(
        {
            "oid": _OID_PKCS7_SIGNED_DATA,
            "e_content": cbor_payload,
            "signer_cert": authority.signer_cert_der,
            "root_pub": _encode_pub_point(authority.root_public),
            "sig": ecdsa_sig,
        }
    )
    total_len = len(cms_body)
    if total_len > 65535:
        raise LicenseError("license_invalid", f".lic payload exceeds 65535-byte DER container limit ({total_len})")
    return _MAGIC_CMS_HEADER + total_len.to_bytes(2, "big") + cms_body


def resolve_license_root_ca_pem(explicit: bytes | None = None) -> bytes | None:
    """Resolve the effective License Root CA PEM (public key material, never a secret).

    Priority: explicit argument > ``WHARTTEST_LICENSE_ROOT_CA_PEM`` env. Returns ``None``
    when neither is configured; callers must then fail closed unless the development CA
    is explicitly allowed. Single source of truth shared by :func:`verify_lic_file` and
    the persistence layer's root-CA pinning so a restart can re-verify against the same
    anchored root without re-reading deployment config (WHTEST-996).
    """
    if explicit:
        return explicit
    env_pem = os.environ.get("WHARTTEST_LICENSE_ROOT_CA_PEM", "").strip()
    return env_pem.encode("utf-8") if env_pem else None


def _dev_ca_allowed() -> bool:
    """内置开发 CA 是否被显式放行：pytest 环境，或显式设置 WHARTTEST_ALLOW_DEV_LICENSE_CA。"""
    return "PYTEST_CURRENT_TEST" in os.environ or os.environ.get(
        "WHARTTEST_ALLOW_DEV_LICENSE_CA", ""
    ).strip().lower() in {"1", "true", "yes", "on"}


def license_root_ca_configured() -> bool:
    """不显式传 root_ca_pem 时 verify_lic_file 能否找到可用 Root CA（环境变量或显式放行开发 CA）。

    启动恢复快照的路径用它判断「存在 .lic 授权但根证书未配置」，给出显式告警
    （WHTEST-996），避免验签失败被当成普通脏数据告警吞掉、商业插件静默停摆。
    """
    return bool(os.environ.get("WHARTTEST_LICENSE_ROOT_CA_PEM", "").strip()) or _dev_ca_allowed()


def verify_lic_file(
    lic_bytes: bytes,
    root_ca_pem: bytes | None = None,
    *,
    expected_fingerprint: str | None = None,
) -> LicClaims:
    """Verify a binary .lic file offline against Root CA and deployment fingerprint."""
    if not lic_bytes or len(lic_bytes) < 6 or lic_bytes[:2] != _MAGIC_CMS_HEADER:
        raise LicenseError("license_invalid", "Not a valid DER/CMS .lic binary container")

    declared_len = int.from_bytes(lic_bytes[2:4], "big")
    body = lic_bytes[4:]
    if len(body) != declared_len:
        raise LicenseError("license_invalid", "Truncated or corrupted .lic DER container")

    try:
        unpacked = loads_cbor(body)
        if unpacked.get("oid") != _OID_PKCS7_SIGNED_DATA:
            raise ValueError("Missing pkcs7-signedData OID")
        cbor_payload: bytes = unpacked["e_content"]
        signer_cert_raw: bytes = unpacked["signer_cert"]
        sig: bytes = unpacked["sig"]
        signer_cert = loads_cbor(signer_cert_raw)
        tbs_cert: bytes = signer_cert["tbs"]
        cert_sig: bytes = signer_cert["sig"]
        tbs_obj = loads_cbor(tbs_cert)
        signer_pub = _decode_pub_point(tbs_obj["signerPub"])
    except Exception as exc:
        raise LicenseError("license_invalid", f"Corrupted .lic CMS/CBOR structure: {exc}") from exc

    effective_pem = resolve_license_root_ca_pem(root_ca_pem)
    try:
        if effective_pem:
            root_pub = _parse_root_ca_pem(effective_pem)
        elif _dev_ca_allowed():
            root_pub = DEFAULT_AUTHORITY.root_public
        else:
            raise LicenseError(
                "license_root_ca_unconfigured",
                "Commercial license Root CA is not configured (set WHARTTEST_LICENSE_ROOT_CA_PEM)",
            )
    except LicenseError:
        raise
    except Exception as exc:
        raise LicenseError("license_invalid", f"Invalid Root CA PEM: {exc}") from exc

    # 1. Verify certificate chain: signer certificate signed by Root CA (ECDSA P-256 + SHA-256)
    if not ecdsa_p256_verify(root_pub, tbs_cert, cert_sig):
        raise LicenseError("license_invalid", "Certificate chain verification failed against Root CA")

    # 2. Verify ECDSA P-256 signature over canonical CBOR claims
    if not ecdsa_p256_verify(signer_pub, cbor_payload, sig):
        raise LicenseError("license_invalid", "ECDSA P-256 signature verification failed")

    # 3. Decode CBOR claims
    try:
        raw_claims = loads_cbor(cbor_payload)
        claims = LicClaims.model_validate(raw_claims)
    except Exception as exc:
        raise LicenseError("license_invalid", f"Invalid CBOR license claims: {exc}") from exc

    # 4. Verify deployment fingerprint if provided
    if expected_fingerprint and claims.fingerprint != expected_fingerprint:
        raise LicenseError(
            "license_fingerprint_mismatch",
            f"License fingerprint {claims.fingerprint!r} does not match instance {expected_fingerprint!r}",
        )

    return claims
