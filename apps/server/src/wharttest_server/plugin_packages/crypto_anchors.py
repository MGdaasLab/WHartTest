"""Ed25519 package signatures, directory link scanning, and HMAC install-record/version anchors."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import posixpath
import stat
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from wharttest_contracts import ServiceError

from .archive import _validate_archive_member_path
from .common import (
    _B64_STD_RE,
    _B64_URL_PAD_RE,
    MAX_MANIFEST_BYTES,
    _atomic_write_json,
    load_local_package_meta,
    logger,
    plugin_root_dir,
    plugin_version_dir,
)

TRUSTED_PLUGIN_PUBKEYS_ENV = "WHARTTEST_PLUGIN_TRUSTED_PUBKEYS"

INSTALL_RECORD_FIELD = "installRecord"
INSTALL_RECORDS_FIELD = "installRecords"
INSTALL_RECORD_CONTEXT = b"wharttest-plugin-install-record-v1"
ACTIVE_VERSION_HMAC_FIELD = "activeVersionHmac"
_ACTIVE_VERSION_CONTEXT = "wharttest.plugin.active-version.v1"


def _normalize_package_relpath(raw: str) -> str:
    clean = str(raw or "").replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    clean = clean.lstrip("/")
    return posixpath.normpath(clean) if clean else ""


def _parse_ed25519_public_key_bytes(raw_key: str) -> bytes | None:
    text = str(raw_key or "").strip()
    if not text:
        return None
    if "BEGIN PUBLIC KEY" in text:
        try:
            loaded = serialization.load_pem_public_key(text.encode("utf-8"))
        except Exception:  # noqa: BLE001 - 非法 PEM 公钥按不可解析返回 None
            return None
        if isinstance(loaded, Ed25519PublicKey):
            return loaded.public_bytes_raw()
        return None
    for pattern, decoder in (
        (_B64_STD_RE, lambda raw_bytes: base64.b64decode(raw_bytes, validate=True)),
        (_B64_URL_PAD_RE, base64.urlsafe_b64decode),
    ):
        padded = text + "=" * (-len(text) % 4)
        if not pattern.match(padded):
            continue
        try:
            decoded = decoder(padded.encode("ascii"))
            if len(decoded) == 32:
                Ed25519PublicKey.from_public_bytes(decoded)
                return decoded
        except Exception:  # noqa: BLE001 - 尝试下一种编码格式或判定公钥无效
            continue
    return None


def load_trusted_plugin_pubkeys() -> dict[str, bytes]:
    """Load configured Ed25519 plugin verification public keys from env."""
    raw = os.environ.get(TRUSTED_PLUGIN_PUBKEYS_ENV, "").strip()
    if not raw:
        return {}
    keys: dict[str, bytes] = {}
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except Exception as exc:  # noqa: BLE001 - 环境变量 JSON 损坏时失败关闭为空信任集
            logger.error("%s JSON 格式无效，已忽略所有可信公钥: %s", TRUSTED_PLUGIN_PUBKEYS_ENV, exc)
            return {}
        if isinstance(parsed, dict):
            for key_id, key_val in parsed.items():
                kid = str(key_id or "").strip()
                pub = _parse_ed25519_public_key_bytes(str(key_val or ""))
                if kid and pub is not None:
                    keys[kid] = pub
                elif kid:
                    logger.error("%s 中的公钥 %r 格式无效，已忽略", TRUSTED_PLUGIN_PUBKEYS_ENV, kid)
        if not keys:
            logger.error("%s 未解析出任何有效的 Ed25519 公钥", TRUSTED_PLUGIN_PUBKEYS_ENV)
        return keys
    pub = _parse_ed25519_public_key_bytes(raw)
    if pub is not None:
        keys["default"] = pub
    else:
        logger.error("%s 配置了无法解析的 Ed25519 公钥", TRUSTED_PLUGIN_PUBKEYS_ENV)
    return keys


def sign_plugin_package_files(
    files: dict[str, bytes | str],
    *,
    private_key_pem: bytes,
    key_id: str,
) -> bytes:
    """Create canonical Ed25519 `wharttest.plugin.sig` bytes covering every package file."""
    priv = serialization.load_pem_private_key(private_key_pem, password=None)
    if not isinstance(priv, Ed25519PrivateKey):
        raise ValueError("private_key_pem must be an Ed25519 private key")
    hashes: dict[str, str] = {}
    for rel_path, content in sorted(files.items()):
        norm = _normalize_package_relpath(rel_path)
        raw = content.encode("utf-8") if isinstance(content, str) else content
        hashes[norm] = hashlib.sha256(raw).hexdigest()
    canonical = json.dumps(
        {"algo": "ed25519", "keyId": key_id, "files": hashes},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    sig_b64 = base64.b64encode(priv.sign(canonical)).decode("ascii")
    return json.dumps(
        {"algo": "ed25519", "keyId": key_id, "files": hashes, "signature": sig_b64},
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")


def scan_directory_links(package_dir: Path) -> list[str]:
    """Report symlinks / hardlinks / special files / escaping entries under a package directory.

    Verification must look at *directory entries*, not resolved targets: a signed T0 tree
    can otherwise carry `extra.so -> /tmp/evil.so` (or a hardlink / FIFO) and the old walk
    could skip or hang on it while the signature still matched.
    """
    root = package_dir.resolve()
    offenders: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in [*dirnames, *filenames]:
            entry = base / name
            try:
                rel = entry.relative_to(root).as_posix()
                info = entry.lstat()
            except OSError as exc:  # noqa: BLE001 - 读不到就当不可信
                offenders.append(f"{name} ({type(exc).__name__})")
                continue
            if stat.S_ISLNK(info.st_mode):
                offenders.append(f"{rel} (symlink)")
                continue
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                offenders.append(f"{rel} (special file)")
                continue
            if not stat.S_ISDIR(info.st_mode) and info.st_nlink > 1:
                offenders.append(f"{rel} (hardlink)")
                continue
            if not stat.S_ISDIR(info.st_mode):
                try:
                    if not entry.resolve().is_relative_to(root):
                        offenders.append(f"{rel} (escapes package dir)")
                except OSError:
                    offenders.append(f"{rel} (unreadable)")
    return offenders


def verify_plugin_package_signature(
    plugin_src: Path,
    raw_manifest: dict[str, Any],
    *,
    trusted_pubkeys: dict[str, bytes] | None = None,
) -> bool:
    """Cryptographically verify Ed25519 package signature against trusted platform keys."""

    def _invalid(detail: str = "插件包签名校验失败，文件可能已被篡改") -> ServiceError:
        return ServiceError("offline_package_invalid_signature", detail, http_status=400)

    sig_spec = raw_manifest.get("signature")
    if not isinstance(sig_spec, dict):
        return False
    algo = str(sig_spec.get("algo") or "").strip().lower()
    key_id = str(sig_spec.get("keyId") or "").strip()
    if algo != "ed25519" or not key_id:
        return False

    trusted = load_trusted_plugin_pubkeys() if trusted_pubkeys is None else trusted_pubkeys
    pub_bytes = trusted.get(key_id)
    if pub_bytes is None:
        # 声明了签名却用了平台不认识的 keyId：不静默当作「没签名」，要留痕便于排障
        # 与审计；语义上仍按未签名处理（T0 直接拒绝安装，T1/T2 安装后默认停用）。
        logger.warning(
            "插件包声明了未受信任的签名 keyId %r（plugin=%s），按未签名处理",
            key_id,
            raw_manifest.get("id"),
        )
        return False

    root = plugin_src.resolve()
    # 先做目录链接/特殊文件扫描：阻止读取外部 FIFO/软链签名文件或设备文件。
    offenders = scan_directory_links(root)
    if offenders:
        raise ServiceError(
            "offline_package_unsafe_archive",
            f"插件包目录包含符号链接 / 硬链接 / 越界条目，已拒绝: {', '.join(offenders[:5])}",
            http_status=400,
        )

    sig_rel = str(sig_spec.get("files") or "wharttest.plugin.sig").strip()
    try:
        sig_target = _validate_archive_member_path(sig_rel, root)
    except ServiceError as exc:
        raise _invalid("插件签名清单路径不合法") from exc
    if sig_target is None or sig_target.is_symlink() or not sig_target.is_file():
        raise _invalid("插件声明了受信任签名但缺少签名文件")
    try:
        sig_stat = sig_target.lstat()
        if not stat.S_ISREG(sig_stat.st_mode) or sig_stat.st_size > MAX_MANIFEST_BYTES * 8:
            raise _invalid("插件签名文件格式或体积异常")
    except OSError as exc:
        raise _invalid("读取插件签名文件失败") from exc

    try:
        sig_doc = json.loads(sig_target.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 任意编码或 JSON 解析错误统一映射为签名无效
        raise _invalid("插件签名文件格式无效") from exc
    if not isinstance(sig_doc, dict):
        raise _invalid()
    if str(sig_doc.get("algo") or "").strip().lower() != "ed25519":
        raise _invalid()
    if str(sig_doc.get("keyId") or "").strip() != key_id:
        raise _invalid()
    raw_files = sig_doc.get("files")
    raw_sig = sig_doc.get("signature")
    if not isinstance(raw_files, dict) or not isinstance(raw_sig, str) or not raw_sig:
        raise _invalid()

    expected_hashes = {str(k): str(v) for k, v in raw_files.items()}
    canonical = json.dumps(
        {"algo": "ed25519", "keyId": key_id, "files": expected_hashes},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    try:
        sig_bytes = base64.b64decode(raw_sig, validate=True)
        Ed25519PublicKey.from_public_bytes(pub_bytes).verify(sig_bytes, canonical)
    except (InvalidSignature, ValueError) as exc:
        raise _invalid() from exc

    sig_rel_norm = _normalize_package_relpath(sig_rel)
    actual_hashes: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == sig_rel_norm:
            continue
        actual_hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()

    if actual_hashes != expected_hashes:
        raise _invalid("插件包文件内容与签名清单不一致，可能已被篡改")

    declared_manifest_hash = str(sig_spec.get("manifestHash") or "").strip()
    if declared_manifest_hash:
        manifest_digest = next(
            (
                f"sha256:{actual_hashes[name]}"
                for name in ("wharttest.plugin.yaml", "wharttest.plugin.yml")
                if name in actual_hashes
            ),
            "",
        )
        if not hmac.compare_digest(declared_manifest_hash, manifest_digest):
            raise _invalid("插件清单哈希与声明不一致")

    return True


def sign_active_version_anchor(key: bytes, plugin_id: str, active_version: str) -> str:
    """Sign `(plugin_id, active_version)` so disk meta.json activeVersion cannot be downgraded."""
    payload = f"{_ACTIVE_VERSION_CONTEXT}\n{plugin_id}\n{active_version}".encode()
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def verify_active_version_anchor(
    key: bytes, plugin_id: str, active_version: str, digest: Any
) -> bool:
    """Verify HMAC anchor covering `activeVersion` when DB state is absent."""
    if (
        not key
        or not plugin_id
        or not active_version
        or not isinstance(digest, str)
        or len(digest) != 64
    ):
        return False
    expected = sign_active_version_anchor(key, plugin_id, active_version)
    return hmac.compare_digest(expected, digest)


def derive_install_record_key(raw_secret: str | bytes) -> bytes:
    """Derive the platform-side HMAC key that anchors install records."""
    secret = raw_secret.encode("utf-8") if isinstance(raw_secret, str) else bytes(raw_secret)
    return hmac.new(secret, INSTALL_RECORD_CONTEXT, hashlib.sha256).digest()


def compute_directory_tree_sha256(directory: Path) -> str:
    """Deterministic content hash of every entry in a plugin version directory.

    Hash every file, symlink (including directory symlinks), and special entry unconditionally
    with unambiguous JSON-line framing so post-install bytecode/file planting cannot slip through.
    """
    root = Path(directory)
    entries: list[str] = []

    def _frame(rel: str, kind: str, detail: str) -> str:
        return json.dumps([rel, kind, detail], ensure_ascii=False, separators=(",", ":"))

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        clean_dirs: list[str] = []
        base = Path(dirpath)
        for name in sorted(dirnames):
            dpath = base / name
            drel = dpath.relative_to(root).as_posix()
            try:
                dinfo = dpath.lstat()
            except OSError as exc:
                entries.append(_frame(drel, "dir_unreadable", type(exc).__name__))
                continue
            if stat.S_ISLNK(dinfo.st_mode):
                try:
                    entries.append(_frame(drel, "dir_symlink", os.readlink(dpath)))
                except OSError:
                    entries.append(_frame(drel, "dir_symlink", "?"))
                continue
            clean_dirs.append(name)
        dirnames[:] = clean_dirs

        for name in sorted(filenames):
            path = base / name
            rel = path.relative_to(root).as_posix()
            try:
                info = path.lstat()
            except OSError as exc:
                entries.append(_frame(rel, "unreadable", type(exc).__name__))
                continue
            if stat.S_ISLNK(info.st_mode):
                try:
                    entries.append(_frame(rel, "symlink", os.readlink(path)))
                except OSError:
                    entries.append(_frame(rel, "symlink", "?"))
                continue
            if not stat.S_ISREG(info.st_mode):
                entries.append(_frame(rel, "special", str(stat.S_IFMT(info.st_mode))))
                continue
            digest = hashlib.sha256()
            try:
                with path.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
            except OSError as exc:
                entries.append(_frame(rel, "unreadable", type(exc).__name__))
                continue
            entries.append(_frame(rel, "file", digest.hexdigest()))

    aggregate = hashlib.sha256()
    for entry in sorted(entries):
        aggregate.update(entry.encode("utf-8"))
        aggregate.update(b"\n")
    return aggregate.hexdigest()


def _install_record_payload(record: dict[str, Any]) -> bytes:
    return json.dumps(
        {
            "pluginId": str(record.get("pluginId") or ""),
            "version": str(record.get("version") or ""),
            "tier": str(record.get("tier") or ""),
            "distribution": str(record.get("distribution") or ""),
            "packageSha256": str(record.get("packageSha256") or ""),
            "keyId": str(record.get("keyId") or ""),
            "signed": bool(record.get("signed", False)),
            "directorySha256": str(record.get("directorySha256") or ""),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sign_install_record(
    key: bytes,
    *,
    plugin_id: str,
    version: str,
    tier: str,
    distribution: str,
    package_sha256: str,
    key_id: str,
    signed: bool,
    directory_sha256: str = "",
) -> dict[str, Any]:
    """Build the HMAC-anchored install record persisted in meta.json."""
    record: dict[str, Any] = {
        "pluginId": plugin_id,
        "version": version,
        "tier": tier,
        "distribution": distribution,
        "packageSha256": package_sha256,
        "keyId": key_id,
        "signed": bool(signed),
        "directorySha256": directory_sha256,
    }
    record["hmac"] = hmac.new(key, _install_record_payload(record), hashlib.sha256).hexdigest()
    return record


def verify_install_record(key: bytes, record: Any) -> dict[str, Any] | None:
    """Return the anchored fields when the record HMAC matches the platform key."""
    if not isinstance(record, dict) or not key:
        return None
    digest = str(record.get("hmac") or "")
    if len(digest) != 64:
        return None
    expected = hmac.new(key, _install_record_payload(record), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, digest):
        return None
    return {
        "pluginId": str(record.get("pluginId") or ""),
        "version": str(record.get("version") or ""),
        "tier": str(record.get("tier") or ""),
        "distribution": str(record.get("distribution") or ""),
        "packageSha256": str(record.get("packageSha256") or ""),
        "keyId": str(record.get("keyId") or ""),
        "signed": bool(record.get("signed", False)),
        "directorySha256": str(record.get("directorySha256") or ""),
    }


def select_install_record(meta: dict[str, Any], version: str) -> Any:
    """Pick the per-version install record that anchors the given (active) version.

    只认 installRecords[version]：每个落盘版本在安装时各生成一条 HMAC 记录，回滚/升级
    互不覆盖。顶层 meta（sha256 / signed / tier / distribution / keyId）没有 HMAC，只是
    展示与审计副本，任何信任判断都不许读它（回滚后它可能一时还是旧版本的值）。
    """
    records = meta.get(INSTALL_RECORDS_FIELD)
    if isinstance(records, dict) and version in records:
        return records[version]
    # 旧格式（顶层 installRecord）没有 per-version 记录，直接视为无锚点失败关闭。
    return None


def apply_active_install_record(meta: dict[str, Any], version: str) -> Any:
    """Rewrite the display-only top-level meta fields from installRecords[version].

    切换激活版本时必须调用：否则「v1 -> v2 -> 回滚 v1」会留下 v2 的 sha256 / signed /
    tier，与 v1 的锚点对不上，重启复验会把正常回滚误判成篡改。
    """
    record = select_install_record(meta, version)
    if not isinstance(record, dict):
        return None
    meta["sha256"] = str(record.get("packageSha256") or "")
    meta["signed"] = bool(record.get("signed", False))
    meta["tier"] = str(record.get("tier") or "")
    meta["distribution"] = str(record.get("distribution") or "")
    meta["keyId"] = str(record.get("keyId") or "")
    # 兼容旧库：顶层冗余副本已废弃（只保留 installRecords map）。
    meta.pop(INSTALL_RECORD_FIELD, None)
    return record


def switch_local_package_version(
    plugins_root: Path,
    plugin_id: str,
    target_version: str,
    *,
    install_record_key: bytes | None = None,
) -> Path:
    ver_dir = plugin_version_dir(plugins_root, plugin_id, target_version)
    if not ver_dir.is_dir():
        raise ServiceError(
            "plugin_snapshot_not_found",
            f"未找到插件 {plugin_id} 的本地版本快照 v{target_version}",
            http_status=404,
        )
    meta = load_local_package_meta(plugins_root, plugin_id)
    if meta is not None:
        versions = list(meta.get("versions") or [])
        if target_version not in versions:
            versions.append(target_version)
        meta["activeVersion"] = target_version
        meta["versions"] = versions
        # 顶层展示字段整体跟随目标版本：per-version 的 installRecords[version] 是唯一锚点，
        # 顶层的 sha256 / signed / tier / distribution / keyId 只是它的投影。
        apply_active_install_record(meta, target_version)
        if install_record_key:
            meta[ACTIVE_VERSION_HMAC_FIELD] = sign_active_version_anchor(
                install_record_key, plugin_id, target_version
            )
        _atomic_write_json(plugins_root / plugin_id / "meta.json", meta)
    return ver_dir


def write_local_package_meta(
    plugins_root: Path,
    plugin_id: str,
    meta: dict[str, Any],
    *,
    enabled: bool,
    versions: list[str],
    install_record_key: bytes | None = None,
) -> dict[str, Any]:
    """Persist meta.json exactly once, inside the caller's per-plugin + runtime locks.

    顶层 sha256 / signed / tier / distribution / keyId 只是 installRecords[activeVersion]
    的投影：写盘前统一从锚点对齐（并清掉旧格式的顶层 installRecord 副本）。
    """
    payload = dict(meta)
    active_version = str(payload.get("activeVersion") or "")
    payload["enabled"] = bool(enabled)
    payload["versions"] = [str(item) for item in versions]
    if active_version:
        apply_active_install_record(payload, active_version)
        if install_record_key:
            payload[ACTIVE_VERSION_HMAC_FIELD] = sign_active_version_anchor(
                install_record_key, plugin_id, active_version
            )
    payload.pop(INSTALL_RECORD_FIELD, None)
    _atomic_write_json(plugin_root_dir(plugins_root, plugin_id) / "meta.json", payload)
    return payload
