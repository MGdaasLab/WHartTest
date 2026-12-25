"""Deployment-bundled plugin discovery, fingerprinting, safe staging, and startup sync."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from wharttest_contracts import ServiceError
from wharttest_kernel import PluginLoader

from .archive import (
    _precheck_raw_manifest,
    _validate_archive_member_path,
    peek_plugin_package_id,
)
from .common import (
    MAX_MANIFEST_BYTES,
    MAX_PLUGIN_PACKAGE_FILES,
    MAX_PLUGIN_UPLOAD_BYTES_CAP,
    PLUGIN_ID_RE,
    SUPPORTED_ARCHIVE_SUFFIXES,
    VERSION_RE,
    effective_max_plugin_upload_bytes,
    list_local_package_metas,
    load_local_package_meta,
    logger,
    plugin_version_dir,
)
from .crypto_anchors import (
    ACTIVE_VERSION_HMAC_FIELD,
    INSTALL_RECORDS_FIELD,
    select_install_record,
    verify_active_version_anchor,
    verify_install_record,
    write_local_package_meta,
)
from .installer import (
    commit_replaced_version,
    extract_and_validate_plugin_package,
    install_staged_plugin_directory,
)

BUNDLED_MAX_ARCHIVE_BYTES = max(MAX_PLUGIN_UPLOAD_BYTES_CAP, effective_max_plugin_upload_bytes())
BUNDLED_MAX_UNCOMPRESSED_BYTES = MAX_PLUGIN_UPLOAD_BYTES_CAP * 2

_IGNORED_TOP_LEVEL_FILES = frozenset(
    {
        "README",
        "README.md",
        "README.txt",
        "LICENSE",
        "LICENSE.md",
        "NOTICE",
        ".gitkeep",
    }
)
_IGNORED_SOURCE_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "venv",
        "node_modules",
    }
)
_IGNORED_SOURCE_FILES = frozenset({".DS_Store", "Thumbs.db"})
_IGNORED_SOURCE_SUFFIXES = (".pyc", ".pyo")


def _max_bundled_archive_bytes() -> int:
    return max(MAX_PLUGIN_UPLOAD_BYTES_CAP, effective_max_plugin_upload_bytes())


def _is_ignored_source_file(name: str) -> bool:
    return name in _IGNORED_SOURCE_FILES or name.endswith(_IGNORED_SOURCE_SUFFIXES)


def list_bundled_plugin_entries(bundled_dir: Path) -> list[Path]:
    """Return sorted candidate plugin directories and archive files inside `bundled_dir`."""
    if not bundled_dir.is_dir():
        return []
    entries: list[Path] = []
    for entry in sorted(bundled_dir.iterdir(), key=lambda p: p.name):
        name = entry.name
        if name.startswith(".") or name == "__pycache__" or name in _IGNORED_TOP_LEVEL_FILES:
            continue
        if entry.is_symlink():
            logger.warning("预置插件目录忽略符号链接条目: %s", name)
            continue
        if entry.is_dir():
            entries.append(entry)
            continue
        if entry.is_file() and name.lower().endswith(SUPPORTED_ARCHIVE_SUFFIXES):
            entries.append(entry)
            continue
        logger.debug("预置插件目录忽略非插件条目: %s", name)
    return entries


def _hash_archive_entry(entry: Path) -> tuple[str, str, str]:
    info = entry.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise ServiceError(
            "offline_package_unsafe_archive",
            f"预置插件压缩包 {entry.name!r} 必须为普通单个文件（禁止软硬链接）",
            http_status=400,
        )
    max_bytes = _max_bundled_archive_bytes()
    if info.st_size > max_bytes:
        raise ServiceError(
            "offline_package_too_large",
            f"预置插件包 {entry.name!r} 体积超过 {max_bytes // (1024 * 1024)}MB 上限",
            http_status=400,
        )
    digest = hashlib.sha256()
    total = 0
    with entry.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ServiceError(
                    "offline_package_too_large",
                    f"预置插件包 {entry.name!r} 体积超过 {max_bytes // (1024 * 1024)}MB 上限",
                    http_status=400,
                )
            digest.update(chunk)
    sha_hex = digest.hexdigest()
    return ("archive", f"archive:{sha_hex}", sha_hex)


def _walk_bundled_source_files(src_dir: Path) -> list[tuple[Path, str, int]]:
    """Walk non-ignored regular files under `src_dir`, failing closed on symlinks/hardlinks/escapes."""
    root = src_dir.resolve()
    files: list[tuple[Path, str, int]] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(dirpath)
        keep_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in _IGNORED_SOURCE_DIRS:
                continue
            dpath = base / dname
            dinfo = dpath.lstat()
            if stat.S_ISLNK(dinfo.st_mode) or not stat.S_ISDIR(dinfo.st_mode):
                rel = dpath.relative_to(root).as_posix()
                raise ServiceError(
                    "offline_package_unsafe_archive",
                    f"预置插件源码目录包含符号链接或特殊条目，已拒绝: {rel}",
                    http_status=400,
                )
            keep_dirs.append(dname)
        dirnames[:] = keep_dirs

        for fname in sorted(filenames):
            if _is_ignored_source_file(fname):
                continue
            fpath = base / fname
            rel = fpath.relative_to(root).as_posix()
            finfo = fpath.lstat()
            if stat.S_ISLNK(finfo.st_mode) or not stat.S_ISREG(finfo.st_mode) or finfo.st_nlink > 1:
                raise ServiceError(
                    "offline_package_unsafe_archive",
                    f"预置插件源码目录包含符号链接 / 硬链接 / 特殊文件，已拒绝: {rel}",
                    http_status=400,
                )
            if not fpath.resolve().is_relative_to(root):
                raise ServiceError(
                    "offline_package_unsafe_archive",
                    f"预置插件源码目录条目越界，已拒绝: {rel}",
                    http_status=400,
                )
            files.append((fpath, rel, int(finfo.st_size)))
    return files


def compute_bundled_source_fingerprint(entry: Path) -> tuple[str, str, str]:
    """Return `(source_kind, fingerprint, content_sha256)` for a bundled dir or archive."""
    if entry.is_symlink():
        raise ServiceError(
            "offline_package_unsafe_archive",
            f"预置插件条目不允许为符号链接: {entry.name!r}",
            http_status=400,
        )
    if entry.is_file():
        return _hash_archive_entry(entry)
    if not entry.is_dir():
        raise ServiceError(
            "offline_package_corrupt_archive",
            f"预置插件条目不可读或类型不支持: {entry.name!r}",
            http_status=400,
        )

    files = _walk_bundled_source_files(entry)
    aggregate = hashlib.sha256()
    for fpath, rel, fsize in files:
        fhash = hashlib.sha256()
        with fpath.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                fhash.update(chunk)
        line = f"{rel}\0{fsize}\0{fhash.hexdigest()}\n".encode()
        aggregate.update(line)
    sha_hex = aggregate.hexdigest()
    return ("directory", f"dir:{sha_hex}", sha_hex)


def stage_bundled_directory(
    src_dir: Path,
    dest_dir: Path,
    *,
    max_uncompressed_bytes: int = BUNDLED_MAX_UNCOMPRESSED_BYTES,
) -> None:
    """Safely copy non-ignored files from `src_dir` into `dest_dir` with size & count caps."""
    files = _walk_bundled_source_files(src_dir)
    if len(files) > MAX_PLUGIN_PACKAGE_FILES:
        raise ServiceError(
            "offline_package_unsafe_archive",
            f"预置插件源码目录文件数超过限制（{MAX_PLUGIN_PACKAGE_FILES}）",
            http_status=400,
        )
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_root = dest_dir.resolve()
    total_bytes = 0
    for fpath, rel, _ in files:
        target = _validate_archive_member_path(rel, dest_root)
        if target is None:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with fpath.open("rb") as src, target.open("wb") as dst:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_uncompressed_bytes:
                    raise ServiceError(
                        "offline_package_unsafe_archive",
                        f"预置插件目录体积超过限制（{max_uncompressed_bytes // (1024 * 1024)}MB）",
                        http_status=400,
                    )
                dst.write(chunk)


def _match_unchanged_bundled_meta(
    plugins_root: Path,
    *,
    entry_name: str,
    bundled_fingerprint: str,
    package_sha256: str,
    install_record_key: bytes,
    source_kind: str,
    directory_manifest_ver: str | None = None,
) -> dict[str, Any] | None:
    for meta in list_local_package_metas(plugins_root):
        if meta.get("bundled") is not True:
            continue
        if meta.get("bundledFingerprint") != bundled_fingerprint:
            continue
        if meta.get("bundledSource") != entry_name:
            continue
        pid = str(meta.get("pluginId") or "").strip()
        active_ver = str(meta.get("activeVersion") or "").strip()
        if not PLUGIN_ID_RE.match(pid) or not VERSION_RE.match(active_ver):
            continue
        if source_kind == "directory" and directory_manifest_ver and active_ver != directory_manifest_ver:
            continue
        anchored = verify_install_record(install_record_key, select_install_record(meta, active_ver))
        if anchored is None or anchored.get("packageSha256") != package_sha256:
            continue
        records_map = meta.get(INSTALL_RECORDS_FIELD)
        multi_ver = isinstance(records_map, dict) and len(records_map) > 1
        if ACTIVE_VERSION_HMAC_FIELD in meta or multi_ver:
            if not verify_active_version_anchor(
                install_record_key, pid, active_ver, meta.get(ACTIVE_VERSION_HMAC_FIELD)
            ):
                continue
        ver_dir = plugin_version_dir(plugins_root, pid, active_ver)
        if ver_dir.is_symlink() or not ver_dir.is_dir():
            continue
        return meta
    return None


def _peek_directory_manifest_info(src_dir: Path) -> tuple[str | None, str | None]:
    """Safely inspect manifest id and version inside a bundled source dir for fast-path matching."""
    files = _walk_bundled_source_files(src_dir)
    manifest_candidates = [
        (len(Path(rel).parts), rel, fpath)
        for fpath, rel, _ in files
        if Path(rel).name in ("wharttest.plugin.yaml", "wharttest.plugin.yml")
    ]
    if not manifest_candidates:
        return None, None
    manifest_candidates.sort(key=lambda item: (item[0], item[1]))
    manifest_dir = manifest_candidates[0][2].parent
    info = manifest_candidates[0][2].lstat()
    if info.st_size > MAX_MANIFEST_BYTES:
        return None, None
    raw = _precheck_raw_manifest(manifest_dir)
    pid = str(raw.get("id") or "").strip() or None
    ver = str(raw.get("version") or "").strip() or None
    return pid, ver


def sync_bundled_entry(
    plugins_root: Path,
    entry: Path,
    *,
    loader: PluginLoader,
    builtin_plugin_ids: set[str],
    trusted_pubkeys: dict[str, bytes] | None,
    install_record_key: bytes,
    resolve_prior_enabled: Callable[[str, dict[str, Any] | None], bool],
    seen_plugin_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Synchronize one bundled plugin directory or archive into `plugins_root`."""
    source_kind, bundled_fingerprint, package_sha256 = compute_bundled_source_fingerprint(entry)
    dir_id_hint, dir_version_hint = (
        _peek_directory_manifest_info(entry) if source_kind == "directory" else (None, None)
    )
    if seen_plugin_ids is not None and dir_id_hint and dir_id_hint in seen_plugin_ids:
        return {
            "pluginId": dir_id_hint,
            "duplicate": True,
            "changed": False,
            "sourceKind": source_kind,
            "sourceName": entry.name,
        }
    unchanged = _match_unchanged_bundled_meta(
        plugins_root,
        entry_name=entry.name,
        bundled_fingerprint=bundled_fingerprint,
        package_sha256=package_sha256,
        install_record_key=install_record_key,
        source_kind=source_kind,
        directory_manifest_ver=dir_version_hint,
    )
    if unchanged is not None:
        matched_pid = str(unchanged["pluginId"])
        if seen_plugin_ids is not None and matched_pid in seen_plugin_ids:
            return {
                "pluginId": matched_pid,
                "duplicate": True,
                "changed": False,
                "sourceKind": source_kind,
                "sourceName": entry.name,
            }
        return {
            "pluginId": matched_pid,
            "version": str(unchanged["activeVersion"]),
            "meta": unchanged,
            "changed": False,
            "enabled": bool(resolve_prior_enabled(matched_pid, unchanged)),
            "sourceKind": source_kind,
            "sourceName": entry.name,
        }

    if source_kind == "archive":
        data = entry.read_bytes()
        peeked_id = peek_plugin_package_id(entry.name, data)
        if seen_plugin_ids is not None and peeked_id and peeked_id in seen_plugin_ids:
            return {
                "pluginId": peeked_id,
                "duplicate": True,
                "changed": False,
                "sourceKind": source_kind,
                "sourceName": entry.name,
            }
    else:
        data = b""

    plugins_root.mkdir(parents=True, exist_ok=True)
    extra_meta = {
        "bundled": True,
        "bundledSource": entry.name,
        "bundledSourceKind": source_kind,
        "bundledFingerprint": bundled_fingerprint,
    }

    if source_kind == "archive":
        result = extract_and_validate_plugin_package(
            plugins_root,
            entry.name,
            data,
            loader=loader,
            builtin_plugin_ids=builtin_plugin_ids,
            trusted_pubkeys=trusted_pubkeys,
            install_record_key=install_record_key,
            max_upload_bytes=_max_bundled_archive_bytes(),
            max_uncompressed_bytes=BUNDLED_MAX_UNCOMPRESSED_BYTES,
            extra_meta=extra_meta,
        )
    else:
        staging_dir = plugins_root / f".staging-bundled-{uuid4().hex[:10]}"
        try:
            staged_src = staging_dir / "src"
            stage_bundled_directory(
                entry,
                staged_src,
                max_uncompressed_bytes=BUNDLED_MAX_UNCOMPRESSED_BYTES,
            )
            result = install_staged_plugin_directory(
                plugins_root,
                staged_src,
                source_name=entry.name,
                package_sha256=package_sha256,
                loader=loader,
                builtin_plugin_ids=builtin_plugin_ids,
                trusted_pubkeys=trusted_pubkeys,
                install_record_key=install_record_key,
                extra_meta=extra_meta,
            )
        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

    commit_replaced_version(result.get("rollback"))
    manifest = result["manifest"]
    pid = manifest.id
    meta = dict(result["meta"])
    # Disk meta.json has not been overwritten yet by _validate_and_commit_staged_plugin,
    # so load_local_package_meta reflects pre-existing state (None on first deployment).
    prior_meta = load_local_package_meta(plugins_root, pid)
    enabled = bool(resolve_prior_enabled(pid, prior_meta))
    written_meta = write_local_package_meta(
        plugins_root,
        pid,
        meta,
        enabled=enabled,
        versions=[str(v) for v in meta.get("versions", []) if v],
        install_record_key=install_record_key,
    )
    return {
        "pluginId": pid,
        "version": manifest.version,
        "meta": written_meta,
        "changed": True,
        "enabled": enabled,
        "sourceKind": source_kind,
        "sourceName": entry.name,
    }
