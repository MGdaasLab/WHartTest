"""Cross-process install lock, package extraction/validation pipeline, and startup orphan recovery."""

from __future__ import annotations

import errno
import hashlib
import math
import os
import re
import shutil
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

try:  # POSIX-only: 跨进程安装锁；其它平台退化为进程内串行（仍不允许并发写同一插件）。
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

from wharttest_contracts import PluginManifest, ServiceError
from wharttest_kernel import KernelError, PluginLoader

from .archive import (
    _find_manifest_dir,
    _precheck_raw_manifest,
    _validate_archive_upload_header,
    safe_extract_archive,
)
from .common import (
    PLUGIN_ID_RE,
    VERSION_RE,
    load_local_package_meta,
    logger,
    plugin_root_dir,
    plugin_version_dir,
)
from .crypto_anchors import (
    INSTALL_RECORD_FIELD,
    INSTALL_RECORDS_FIELD,
    compute_directory_tree_sha256,
    load_trusted_plugin_pubkeys,
    scan_directory_links,
    sign_install_record,
    verify_plugin_package_signature,
)


class InstallFileLock:
    """Cross-process install lock stored outside deletable plugin dirs (`../.plugins-locks/`)."""

    def __init__(
        self,
        plugins_root: Path,
        plugin_id: str,
        *,
        timeout: float = 10.0,
        allow_non_package_id: bool = False,
        cancel_event: threading.Event | None = None,
    ):
        if (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError(f"Invalid install lock timeout: {timeout!r}")
        self.plugin_id = plugin_id
        resolved_root = plugins_root.resolve()
        self.root = resolved_root.parent / f".{resolved_root.name or 'plugins'}-locks"
        if PLUGIN_ID_RE.match(plugin_id):
            lock_name = f"{plugin_id}.lock"
        elif allow_non_package_id and plugin_id and "\x00" not in plugin_id:
            lock_name = f"id-{hashlib.sha256(plugin_id.encode('utf-8')).hexdigest()[:32]}.lock"
        else:
            raise ServiceError(
                "offline_package_plugin_id_invalid",
                f"插件 ID {plugin_id!r} 不合法，需为反向域名形式",
                http_status=400,
            )
        self.path = self.root / lock_name
        self.timeout = float(timeout)
        self._cancel_event = cancel_event
        self._state_lock = threading.Lock()
        self._released = False
        self._handle: Any = None

    @staticmethod
    def _unlock_and_close(handle: Any) -> None:
        if handle is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                handle.close()
            except OSError:
                pass

    def acquire(self) -> None:
        if fcntl is None:  # pragma: no cover - non-POSIX
            return
        self.root.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout
        while True:
            if self._released or (self._cancel_event is not None and self._cancel_event.is_set()):
                raise ServiceError(
                    "plugin_install_busy",
                    f"插件 {self.plugin_id!r} 的安装锁获取已取消",
                    http_status=409,
                )
            handle = open(self.path, "a+b")  # noqa: SIM115 - 句柄生命周期由 release 管理
            try:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    handle.close()
                    if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                        raise
                    if time.monotonic() >= deadline:
                        raise ServiceError(
                            "plugin_install_busy",
                            f"插件 {self.plugin_id!r} 正在被另一个安装进程处理，请稍后重试",
                            http_status=409,
                        ) from None
                    if self._cancel_event is not None:
                        if self._cancel_event.wait(0.05):
                            raise ServiceError(
                                "plugin_install_busy",
                                f"插件 {self.plugin_id!r} 的安装锁获取已取消",
                                http_status=409,
                            ) from None
                    else:
                        time.sleep(0.05)
                    continue

                fd_stat = os.fstat(handle.fileno())
                try:
                    path_stat = os.stat(self.path)
                except FileNotFoundError:
                    path_stat = None
                if (
                    path_stat is None
                    or fd_stat.st_dev != path_stat.st_dev
                    or fd_stat.st_ino != path_stat.st_ino
                ):
                    self._unlock_and_close(handle)
                    continue

                with self._state_lock:
                    if self._released or (
                        self._cancel_event is not None and self._cancel_event.is_set()
                    ):
                        self._unlock_and_close(handle)
                        raise ServiceError(
                            "plugin_install_busy",
                            f"插件 {self.plugin_id!r} 的安装锁获取已取消",
                            http_status=409,
                        )
                    self._handle = handle
                return
            except BaseException:
                if not handle.closed and self._handle is not handle:
                    self._unlock_and_close(handle)
                raise

    def release(self) -> None:
        with self._state_lock:
            self._released = True
            handle, self._handle = self._handle, None
        self._unlock_and_close(handle)


def inspect_plugin_package_id(
    plugins_root: Path,
    filename: str,
    data: bytes,
    *,
    loader: PluginLoader,
) -> str:
    """Safely extract into a private staging dir to resolve manifest.id when header peek fails.

    Never writes into plugins/<id>/ or meta.json; always removes staging_dir before returning.
    """
    name = _validate_archive_upload_header(filename, data)
    plugins_root.mkdir(parents=True, exist_ok=True)
    staging_dir = plugins_root / f".staging-{uuid4().hex[:10]}"
    try:
        extracted = staging_dir / "extracted"
        safe_extract_archive(name, data, extracted)
        try:
            plugin_src = _find_manifest_dir(extracted)
        except OSError as exc:
            raise ServiceError(
                "offline_package_corrupt_archive",
                f"读取插件包内容失败: {exc}",
                http_status=400,
            ) from exc
        manifest_path = plugin_src / "wharttest.plugin.yaml"
        if not manifest_path.is_file():
            manifest_path = plugin_src / "wharttest.plugin.yml"
        _precheck_raw_manifest(plugin_src)
        try:
            manifest: PluginManifest = loader.load_manifest_file(manifest_path)
            loader.validate_manifest(manifest)
        except (KernelError, ValueError) as exc:
            if "client.sdk" in str(exc):
                raise ServiceError(
                    "offline_package_incompatible_sdk",
                    f"插件 SDK 版本不兼容: {exc}",
                    http_status=400,
                ) from exc
            raise ServiceError(
                "offline_package_invalid_manifest",
                f"插件清单校验失败: {exc}",
                http_status=400,
            ) from exc
        if not PLUGIN_ID_RE.match(manifest.id):
            raise ServiceError(
                "offline_package_plugin_id_invalid",
                f"插件 ID {manifest.id!r} 不合法，需为反向域名形式（例如 com.customer.scanner）",
                http_status=400,
            )
        return manifest.id
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def commit_replaced_version(rollback: dict[str, Any] | None) -> None:
    """Drop the backup of a same-version replaced package after a successful activation."""
    if not rollback:
        return
    backup_dir = rollback.get("versionDir")
    if backup_dir is None:
        return
    try:
        backup_path = Path(backup_dir)
        if backup_path.exists():
            shutil.rmtree(backup_path, ignore_errors=True)
    except Exception as exc:  # noqa: BLE001 - cleanup failure must not break install
        logger.warning("清理插件版本备份目录失败 %s: %s", backup_dir, exc)


def restore_replaced_version(
    plugins_root: Path,
    plugin_id: str,
    version: str,
    rollback: dict[str, Any] | None,
) -> None:
    """Roll back a same-version re-upload: drop the new version and restore the old one.

    Never raises: every missing piece is skipped and failures are only logged so the
    caller can re-raise the original activation error.
    """
    if not rollback:
        return
    try:
        ver_dir = plugin_version_dir(plugins_root, plugin_id, version)
        backup_dir = rollback.get("versionDir")
        if backup_dir is not None:
            backup_path = Path(backup_dir)
            if backup_path.exists():
                if ver_dir.exists():
                    shutil.rmtree(ver_dir, ignore_errors=True)
                os.replace(backup_path, ver_dir)
    except Exception as exc:  # noqa: BLE001 - rollback best effort so original activation error surfaces
        logger.warning("回滚插件 %s@%s 版本目录失败: %s", plugin_id, version, exc)
        return

    try:
        meta_path = rollback.get("metaPath")
        meta_path = (
            Path(meta_path)
            if meta_path is not None
            else plugin_root_dir(plugins_root, plugin_id) / "meta.json"
        )
        meta_bytes = rollback.get("metaBytes")
        if meta_bytes is not None:
            tmp = meta_path.with_name(f".{meta_path.name}.{uuid4().hex[:8]}.tmp")
            try:
                tmp.write_bytes(meta_bytes)
                os.replace(tmp, meta_path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        # metaBytes 为空说明安装前没有 meta.json：这里什么都不要做（尤其不能 unlink，
        # 否则会删掉调用方在锁内刚写的 meta）。
    except Exception as exc:  # noqa: BLE001 - rollback best effort so original activation error surfaces
        logger.warning("回滚插件 %s 元数据失败: %s", plugin_id, exc)


def _validate_and_commit_staged_plugin(
    plugins_root: Path,
    *,
    staged_scan_root: Path,
    plugin_src: Path,
    source_name: str,
    package_sha256: str,
    loader: PluginLoader,
    builtin_plugin_ids: set[str],
    expected_plugin_id: str | None = None,
    expected_version: str | None = None,
    trusted_pubkeys: dict[str, bytes] | None = None,
    install_record_key: bytes | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate an already-staged plugin directory and atomically swap it into `versions/<ver>`."""
    try:
        early_offenders = scan_directory_links(plugin_src)
    except OSError as exc:
        raise ServiceError(
            "offline_package_corrupt_archive",
            f"读取插件包内容失败: {exc}",
            http_status=400,
        ) from exc
    if early_offenders:
        raise ServiceError(
            "offline_package_unsafe_archive",
            f"插件包目录包含符号链接 / 硬链接 / 越界条目，已拒绝: {', '.join(early_offenders[:5])}",
            http_status=400,
        )
    manifest_path = plugin_src / "wharttest.plugin.yaml"
    if not manifest_path.is_file():
        manifest_path = plugin_src / "wharttest.plugin.yml"

    raw_manifest = _precheck_raw_manifest(plugin_src)
    # signed 只来自真实验签结果：客户端的表单 / JSON 声明不再参与判定。
    verified_signed = verify_plugin_package_signature(
        plugin_src,
        raw_manifest,
        trusted_pubkeys=trusted_pubkeys,
    )
    signature_spec = raw_manifest.get("signature")
    declared_key_id = (
        str(signature_spec.get("keyId") or "").strip()
        if isinstance(signature_spec, dict)
        else ""
    )
    known_keys = load_trusted_plugin_pubkeys() if trusted_pubkeys is None else trusted_pubkeys
    unknown_key_id = (
        declared_key_id if declared_key_id and declared_key_id not in known_keys else ""
    )
    try:
        manifest: PluginManifest = loader.load_manifest_file(manifest_path)
        loader.validate_manifest(manifest)
    except (KernelError, ValueError) as exc:
        if "client.sdk" in str(exc):
            raise ServiceError(
                "offline_package_incompatible_sdk",
                f"插件 SDK 版本不兼容: {exc}",
                http_status=400,
            ) from exc
        raise ServiceError(
            "offline_package_invalid_manifest",
            f"插件清单校验失败: {exc}",
            http_status=400,
        ) from exc

    if not PLUGIN_ID_RE.match(manifest.id):
        raise ServiceError(
            "offline_package_plugin_id_invalid",
            f"插件 ID {manifest.id!r} 不合法，需为反向域名形式（例如 com.customer.scanner）",
            http_status=400,
        )
    if not VERSION_RE.match(manifest.version):
        raise ServiceError(
            "offline_package_version_invalid",
            f"插件版本号 {manifest.version!r} 不合法，需为 1.2.3 形式的版本",
            http_status=400,
        )
    if manifest.id in builtin_plugin_ids:
        raise ServiceError(
            "builtin_plugin_protected",
            f"Plugin {manifest.id!r} is built-in and cannot be installed over",
            http_status=409,
        )
    if manifest.kind == "core" or manifest.effective_data_class == "primary":
        raise ServiceError(
            "core_install_forbidden",
            "不允许安装 core 或 primary 主数据插件",
            http_status=400,
        )
    if manifest.distribution == "source" and manifest.tier == "T0":
        raise ServiceError(
            "source_in_t0_forbidden",
            "Source plugins are forbidden in T0; source distribution requires tier T1 or T2",
            http_status=400,
        )

    if manifest.distribution == "binary":
        # 所有归档格式（.whl / .zip / .tar.gz / .tgz）及目录一视同仁：binary 分发包里
        # 出现 .py/.pyi/.pyc/.map 即拒绝，不能只盯 .whl。
        try:
            clean_binary, forbidden = loader.scan_directory_no_source(staged_scan_root)
        except OSError as exc:
            raise ServiceError(
                "offline_package_corrupt_archive",
                f"读取插件包内容失败: {exc}",
                http_status=400,
            ) from exc
        if not clean_binary:
            raise ServiceError(
                "binary_contains_source",
                f"Binary 插件包检测到源码或调试映射文件: {', '.join(forbidden[:5])}",
                http_status=400,
            )

    # AGENTS §3 红线：T0 只允许官方或平台签名认证的 binary 插件。未验签包一旦落盘，
    # 进程内加载（load_from_directory / 原生扩展初始化）就会执行它的代码，所以必须在
    # 解压校验通过、换目录之前直接拒绝，而不是「先装后停用」。
    if manifest.tier == "T0" and not verified_signed:
        err = ServiceError(
            "unsigned_t0_forbidden",
            "未验签的 T0 插件包不允许安装（T0 仅限平台签名认证的 binary 插件）",
            http_status=400,
        )
        err.unknown_key_id = unknown_key_id
        err.plugin_id = manifest.id
        raise err

    if expected_plugin_id and expected_plugin_id.strip() != manifest.id:
        raise ServiceError(
            "offline_package_manifest_mismatch",
            f"指定插件 ID {expected_plugin_id!r} 与包内清单 {manifest.id!r} 不一致",
            http_status=400,
        )
    if expected_version and expected_version.strip() != manifest.version:
        raise ServiceError(
            "offline_package_manifest_mismatch",
            f"指定版本 {expected_version!r} 与包内清单版本 {manifest.version!r} 不一致",
            http_status=400,
        )

    existing_meta = load_local_package_meta(plugins_root, manifest.id) or {}
    versions = [str(v) for v in existing_meta.get("versions", []) if v]
    if manifest.version not in versions:
        versions.append(manifest.version)

    directory_sha256 = compute_directory_tree_sha256(plugin_src)
    meta: dict[str, Any] = {
        **existing_meta,
        "pluginId": manifest.id,
        "name": manifest.name,
        "nameEn": manifest.name_en,
        "description": manifest.description,
        "descEn": manifest.description_en,
        "activeVersion": manifest.version,
        "versions": versions,
        "sha256": package_sha256,
        "filename": source_name,
        "signed": verified_signed,
        "tier": manifest.tier,
        "kind": manifest.kind,
        "dataClass": manifest.effective_data_class,
        "distribution": manifest.distribution,
        "keyId": declared_key_id,
        "installedAt": datetime.now(UTC).isoformat(),
    }
    if extra_meta:
        meta.update(extra_meta)
    else:
        for bundled_key in (
            "bundled",
            "bundledSource",
            "bundledSourceKind",
            "bundledFingerprint",
        ):
            meta.pop(bundled_key, None)

    if install_record_key:
        # 平台侧锚点：tier/distribution/signed 以这条 HMAC 记录为准，manifest 与
        # meta 的未签名字段只用于交叉核对（改其一都会在启动复验时失败关闭）。
        record = sign_install_record(
            install_record_key,
            plugin_id=manifest.id,
            version=manifest.version,
            tier=manifest.tier,
            distribution=manifest.distribution,
            package_sha256=package_sha256,
            key_id=declared_key_id,
            signed=verified_signed,
            directory_sha256=directory_sha256,
        )
        existing_records = existing_meta.get(INSTALL_RECORDS_FIELD)
        records = dict(existing_records) if isinstance(existing_records, dict) else {}
        records[manifest.version] = record
        meta[INSTALL_RECORDS_FIELD] = records
        meta["installRecordKeyId"] = "platform-hmac-sha256"
        # 顶层只保留展示字段；重复的顶层 installRecord 已废弃（避免与 per-version
        # 记录不一致时被误当成权威锚点）。
        meta.pop(INSTALL_RECORD_FIELD, None)

    target_ver_dir = plugin_version_dir(plugins_root, manifest.id, manifest.version)
    target_ver_dir.parent.mkdir(parents=True, exist_ok=True)
    meta_path = plugin_root_dir(plugins_root, manifest.id) / "meta.json"
    meta_bytes = meta_path.read_bytes() if meta_path.is_file() else None
    rollback: dict[str, Any] | None = None
    if target_ver_dir.exists():
        # Same-version re-upload: keep the replaced version directory and the original
        # meta.json bytes until the caller confirms activation, so a failed activation
        # can restore both the previous working version and its metadata.
        backup_dir = target_ver_dir.with_name(f".rollback-{manifest.version}-{uuid4().hex[:6]}")
        rollback = {
            "versionDir": backup_dir,
            "metaPath": meta_path,
            "metaBytes": meta_bytes,
        }
    # Backup / swap is one atomic step: if either fails, undo in place (drop the
    # newly swapped-in directory, restore the backup) before re-raising.
    # meta.json 不在这里写：解压/验签发生在按插件锁之外的工作线程里，提前写 meta 会与
    # enable/disable/rollback 的读-改-写竞争；由调用方在持有插件锁 + 运行时锁后只写一次。
    backed_up = False
    try:
        if rollback is not None:
            os.replace(target_ver_dir, rollback["versionDir"])
            backed_up = True
        os.replace(plugin_src, target_ver_dir)
    except Exception:
        try:
            if rollback is not None and backed_up:
                restore_replaced_version(
                    plugins_root,
                    manifest.id,
                    manifest.version,
                    rollback,
                )
            elif rollback is None and target_ver_dir.exists():
                shutil.rmtree(target_ver_dir, ignore_errors=True)
        except Exception as restore_exc:  # noqa: BLE001 - never mask the original error
            logger.warning("插件包落盘失败后就地回滚失败 %s: %s", manifest.id, restore_exc)
        raise

    return {
        "manifest": manifest,
        "versionDir": target_ver_dir,
        "meta": meta,
        "signed": verified_signed,
        "unknownKeyId": unknown_key_id,
        "rollback": rollback,
    }


def extract_and_validate_plugin_package(
    plugins_root: Path,
    filename: str,
    data: bytes,
    *,
    loader: PluginLoader,
    builtin_plugin_ids: set[str],
    expected_plugin_id: str | None = None,
    expected_version: str | None = None,
    trusted_pubkeys: dict[str, bytes] | None = None,
    install_record_key: bytes | None = None,
    max_upload_bytes: int | None = None,
    max_uncompressed_bytes: int | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate, extract, enforce red lines, and atomically store a local plugin package."""
    name = _validate_archive_upload_header(
        filename,
        data,
        max_upload_bytes=max_upload_bytes,
    )

    plugins_root.mkdir(parents=True, exist_ok=True)
    staging_dir = plugins_root / f".staging-{uuid4().hex[:10]}"
    try:
        extracted = staging_dir / "extracted"
        safe_extract_archive(
            name,
            data,
            extracted,
            max_uncompressed_bytes=max_uncompressed_bytes,
        )
        try:
            plugin_src = _find_manifest_dir(extracted)
        except OSError as exc:
            raise ServiceError(
                "offline_package_corrupt_archive",
                f"读取插件包内容失败: {exc}",
                http_status=400,
            ) from exc
        package_sha256 = hashlib.sha256(data).hexdigest()
        return _validate_and_commit_staged_plugin(
            plugins_root,
            staged_scan_root=extracted,
            plugin_src=plugin_src,
            source_name=name,
            package_sha256=package_sha256,
            loader=loader,
            builtin_plugin_ids=builtin_plugin_ids,
            expected_plugin_id=expected_plugin_id,
            expected_version=expected_version,
            trusted_pubkeys=trusted_pubkeys,
            install_record_key=install_record_key,
            extra_meta=extra_meta,
        )
    finally:
        # Backups live on until the caller commits (success) or restores (failure);
        # only the staging directory is always transient.
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)


def install_staged_plugin_directory(
    plugins_root: Path,
    staged_dir: Path,
    *,
    source_name: str,
    package_sha256: str,
    loader: PluginLoader,
    builtin_plugin_ids: set[str],
    expected_plugin_id: str | None = None,
    expected_version: str | None = None,
    trusted_pubkeys: dict[str, bytes] | None = None,
    install_record_key: bytes | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a staged plugin source directory and atomically commit it under `plugins_root`."""
    try:
        early_offenders = scan_directory_links(staged_dir)
    except OSError as exc:
        raise ServiceError(
            "offline_package_corrupt_archive",
            f"读取插件包内容失败: {exc}",
            http_status=400,
        ) from exc
    if early_offenders:
        raise ServiceError(
            "offline_package_unsafe_archive",
            f"插件包目录包含符号链接 / 硬链接 / 越界条目，已拒绝: {', '.join(early_offenders[:5])}",
            http_status=400,
        )
    try:
        plugin_src = _find_manifest_dir(staged_dir)
    except OSError as exc:
        raise ServiceError(
            "offline_package_corrupt_archive",
            f"读取插件包内容失败: {exc}",
            http_status=400,
        ) from exc
    return _validate_and_commit_staged_plugin(
        plugins_root,
        staged_scan_root=staged_dir,
        plugin_src=plugin_src,
        source_name=source_name,
        package_sha256=package_sha256,
        loader=loader,
        builtin_plugin_ids=builtin_plugin_ids,
        expected_plugin_id=expected_plugin_id,
        expected_version=expected_version,
        trusted_pubkeys=trusted_pubkeys,
        install_record_key=install_record_key,
        extra_meta=extra_meta,
    )


def _staged_plugin_id(staging_dir: Path, *, max_files: int = 400) -> str | None:
    """从暂存目录里已解压出的清单反推插件 ID（用于取该插件的安装锁）。"""
    seen = 0
    for manifest_path in staging_dir.rglob("wharttest.plugin.y*ml"):
        seen += 1
        if seen > max_files:
            break
        try:
            text = manifest_path.read_text(encoding="utf-8", errors="replace")[:4096]
        except OSError:
            continue
        match = re.search(
            r"""^id:\s*["']?([A-Za-z0-9][A-Za-z0-9._-]{0,127})["']?\s*$""",
            text,
            re.MULTILINE,
        )
        if match and PLUGIN_ID_RE.fullmatch(match.group(1)):
            return match.group(1)
    return None


def cleanup_orphan_rollback_dirs(
    plugins_root: Path,
    *,
    min_age_seconds: float = 3600.0,
) -> list[str]:
    """Remove transient install directories left behind by an interrupted install.

    Same-version re-upload keeps the previous package in versions/.rollback-* and every
    install extracts into .staging-* under the plugins root; a crash between the swap and
    the commit would strand that directory forever while meta.json points at a version
    directory that no longer exists. Called once on startup: never raises, only logs a
    warning per undeletable entry, and returns the relative paths it did remove.
    """
    from . import InstallFileLock as _lock_cls

    removed: list[str] = []
    now = time.time()

    def _fresh(path: Path) -> bool:
        try:
            return (now - path.lstat().st_mtime) < min_age_seconds
        except OSError:
            return True

    def _mtime(path: Path) -> float:
        try:
            return path.lstat().st_mtime
        except OSError:
            return 0.0

    def _locked(plugin_id: str) -> InstallFileLock | None:
        """拿得到该插件的跨进程安装锁才允许清理；别的副本正在装就跳过。"""
        try:
            lock = _lock_cls(plugins_root, plugin_id, timeout=0.1)
            lock.acquire()
        except Exception:  # noqa: BLE001 - 拿不到锁 / 锁目录异常一律跳过
            return None
        return lock

    try:
        if not plugins_root.is_dir():
            return removed
        for entry in sorted(plugins_root.iterdir()):
            if entry.is_symlink() or not entry.is_dir():
                continue
            if entry.name.startswith(".staging-"):
                # 暂存目录没有插件 ID，先从已解压出的清单反推；能反推就尝试取该插件的
                # 安装文件锁（别的副本正在装 → 跳过）；1 小时内的暂存目录一律不动。
                if _fresh(entry):
                    continue
                staged_pid = _staged_plugin_id(entry)
                staging_lock = _locked(staged_pid) if staged_pid else None
                if staged_pid and staging_lock is None:
                    logger.info("插件 %s 正被其它进程安装，跳过遗留暂存目录清理", staged_pid)
                    continue
                try:
                    shutil.rmtree(entry)
                    removed.append(f"{entry.name}/")
                except Exception as exc:  # noqa: BLE001 - startup self-heal must not raise
                    logger.warning("清理遗留插件安装暂存目录失败 %s: %s", entry, exc)
                finally:
                    if staging_lock is not None:
                        staging_lock.release()
                continue
            if entry.name.startswith(".") or not PLUGIN_ID_RE.match(entry.name):
                continue
            versions_dir = entry / "versions"
            if versions_dir.is_symlink() or not versions_dir.is_dir():
                continue
            all_rollbacks = [
                orphan
                for orphan in sorted(versions_dir.iterdir())
                if not orphan.is_symlink() and orphan.is_dir() and orphan.name.startswith(".rollback-")
            ]
            if not all_rollbacks:
                continue
            meta = load_local_package_meta(plugins_root, entry.name) or {}
            meta_active = str(meta.get("activeVersion") or "").strip()
            raw_records = meta.get(INSTALL_RECORDS_FIELD)
            install_records = raw_records if isinstance(raw_records, dict) else {}

            def _expected_dir_sha(
                ver: str, records: dict[str, Any] = install_records
            ) -> str:
                rec = records.get(ver)
                if isinstance(rec, dict):
                    return str(rec.get("directorySha256") or "").strip()
                return ""

            def _target_matches_record(
                ver_dir: Path, ver: str, records: dict[str, Any] = install_records
            ) -> bool:
                expected_sha = _expected_dir_sha(ver, records)
                if not expected_sha:
                    return True
                try:
                    return compute_directory_tree_sha256(ver_dir) == expected_sha
                except OSError:
                    return False

            # 只在满足「超过 min_age_seconds」或「明确是 meta.activeVersion 且目标目录缺失/指纹受损」时取锁处理。
            candidates = [
                orphan
                for orphan in all_rollbacks
                if not _fresh(orphan)
                or (
                    meta_active
                    and orphan.name.removeprefix(".rollback-").rsplit("-", 1)[0] == meta_active
                    and (
                        not (versions_dir / meta_active).exists()
                        or not _target_matches_record(versions_dir / meta_active, meta_active)
                    )
                )
            ]
            if not candidates:
                continue
            lock = _locked(entry.name)
            if lock is None:
                logger.info("插件 %s 正被其它进程安装，跳过遗留备份清理", entry.name)
                continue
            try:
                # 同一版本可能有多个 .rollback-* 残留：优先用最新 mtime 恢复缺失/受损目录。
                by_version = sorted(candidates, key=_mtime, reverse=True)
                for orphan in by_version:
                    ver_part = orphan.name.removeprefix(".rollback-").rsplit("-", 1)[0]
                    target_ver = versions_dir / ver_part
                    if VERSION_RE.match(ver_part):
                        expected_sha = _expected_dir_sha(ver_part)
                        if not target_ver.exists():
                            if not _fresh(orphan) or ver_part == meta_active:
                                try:
                                    os.replace(orphan, target_ver)
                                    logger.info(
                                        "启动自愈：从遗留备份 %s 恢复缺失的版本目录 %s/%s",
                                        orphan.name,
                                        entry.name,
                                        ver_part,
                                    )
                                    continue
                                except Exception as exc:  # noqa: BLE001 - 还原失败时不误删唯一旧目录
                                    logger.warning(
                                        "启动自愈恢复版本目录失败，暂保留备份 %s: %s",
                                        orphan,
                                        exc,
                                    )
                                    continue
                        elif expected_sha and not _target_matches_record(target_ver, ver_part):
                            # 崩溃窗口：新目录已换入但 meta 未落盘（仍指向旧版本目录指纹）；
                            # 若 .rollback-* 仍符合安装记录指纹，则换回备份，否则保留备份不误删。
                            try:
                                orphan_matches = compute_directory_tree_sha256(orphan) == expected_sha
                            except OSError:
                                orphan_matches = False
                            if orphan_matches and (not _fresh(orphan) or ver_part == meta_active):
                                broken = versions_dir / f".broken-{ver_part}-{uuid4().hex[:6]}"
                                try:
                                    os.replace(target_ver, broken)
                                    try:
                                        os.replace(orphan, target_ver)
                                    except Exception:
                                        if broken.exists() and not target_ver.exists():
                                            os.replace(broken, target_ver)
                                        raise
                                    shutil.rmtree(broken, ignore_errors=True)
                                    logger.info(
                                        "启动自愈：版本目录 %s/%s 与安装记录指纹不符，已从备份 %s 恢复",
                                        entry.name,
                                        ver_part,
                                        orphan.name,
                                    )
                                except Exception as exc:  # noqa: BLE001 - 替换失败时保留备份供下次自愈或人工排查
                                    logger.warning(
                                        "启动自愈替换受损版本目录失败，暂保留备份 %s: %s",
                                        orphan,
                                        exc,
                                    )
                            else:
                                logger.warning(
                                    "版本目录 %s/%s 与安装记录指纹不符，暂保留备份 %s",
                                    entry.name,
                                    ver_part,
                                    orphan.name,
                                )
                            continue
                    if _fresh(orphan):
                        continue
                    try:
                        shutil.rmtree(orphan)
                        removed.append(f"{entry.name}/versions/{orphan.name}")
                    except Exception as exc:  # noqa: BLE001 - startup self-heal must not raise
                        logger.warning("清理遗留插件版本备份目录失败 %s: %s", orphan, exc)
            finally:
                lock.release()
    except Exception as exc:  # noqa: BLE001 - startup self-heal must not raise
        logger.warning("扫描插件安装遗留临时目录失败 %s: %s", plugins_root, exc)
    return removed
