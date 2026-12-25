"""Safe plugin archive extraction, zip-bomb/symlink guards, and raw manifest prechecks."""

from __future__ import annotations

import gzip
import io
import os
import posixpath
import stat
import tarfile
import zipfile
import zlib
from pathlib import Path
from typing import Any

import yaml
from wharttest_contracts import ServiceError

from .common import (
    MAX_MANIFEST_BYTES,
    MAX_PLUGIN_PACKAGE_FILES,
    MAX_PLUGIN_ZIP_RATIO,
    SUPPORTED_ARCHIVE_SUFFIXES,
    _NoAliasSafeLoader,
    effective_max_plugin_upload_bytes,
)


def _effective_max_uncompressed_bytes() -> int:
    from . import MAX_PLUGIN_UNCOMPRESSED_BYTES

    base = int(MAX_PLUGIN_UNCOMPRESSED_BYTES)
    upload_limit = effective_max_plugin_upload_bytes()
    if upload_limit * 2 > base and os.environ.get("WHARTTEST_MAX_PLUGIN_UPLOAD_MB", "").strip():
        return upload_limit * 2
    return base


def _package_too_large_error(max_bytes: int | None = None) -> ServiceError:
    limit = _effective_max_uncompressed_bytes() if max_bytes is None else max_bytes
    return ServiceError(
        "offline_package_unsafe_archive",
        f"插件包解压体积超过限制（{limit // (1024 * 1024)}MB）",
        http_status=400,
    )


class _BoundedStream:
    """Stream wrapper enforcing uncompressed size and compression-ratio limits on gzip input."""

    def __init__(
        self,
        raw: Any,
        *,
        compressed_size: int,
        max_bytes: int | None = None,
        max_ratio: int = MAX_PLUGIN_ZIP_RATIO,
    ) -> None:
        self._raw = raw
        self._compressed_size = max(int(compressed_size), 1)
        self._max_bytes = _effective_max_uncompressed_bytes() if max_bytes is None else max_bytes
        self._max_ratio = max_ratio
        self.total_read = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._raw.read(size)
        if chunk:
            self.total_read += len(chunk)
            if self.total_read > self._max_bytes:
                raise _package_too_large_error(self._max_bytes)
            if (
                self.total_read > 10 * 1024 * 1024
                and self.total_read / self._compressed_size > self._max_ratio
            ):
                raise ServiceError(
                    "offline_package_suspicious_compression",
                    (
                        "插件包压缩比异常（"
                        f"{self.total_read / self._compressed_size:.0f}:1），疑似解压炸弹，已拒绝"
                    ),
                    http_status=400,
                )
        return chunk

    def close(self) -> None:
        self._raw.close()


def _validate_archive_member_path(raw_name: str, dest_root: Path) -> Path | None:
    if not raw_name or "\x00" in raw_name:
        raise ServiceError(
            "offline_package_unsafe_archive",
            "插件压缩包包含非法空路径或空字符",
            http_status=400,
        )
    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise ServiceError(
            "offline_package_unsafe_archive",
            f"插件压缩包禁止包含绝对路径: {raw_name!r}",
            http_status=400,
        )
    clean_parts = [p for p in normalized.split("/") if p and p != "."]
    if any(part == ".." for part in clean_parts):
        raise ServiceError(
            "offline_package_unsafe_archive",
            f"插件压缩包禁止路径穿越 (..): {raw_name!r}",
            http_status=400,
        )
    if not clean_parts:
        return None
    target = (dest_root / Path(*clean_parts)).resolve()
    if not target.is_relative_to(dest_root):
        raise ServiceError(
            "offline_package_unsafe_archive",
            f"插件压缩包条目越界: {raw_name!r}",
            http_status=400,
        )
    return target


def safe_extract_archive(
    filename: str,
    data: bytes,
    dest_dir: Path,
    *,
    max_uncompressed_bytes: int | None = None,
) -> None:
    """Safely extract .zip/.whl/.tar.gz/.tgz into dest_dir (blocks traversal, symlinks, zip bombs).

    Two-stage guard: each member's declared size is pre-checked before anything is
    written, and payload bytes are streamed against the running total. The tar branch
    walks members with tf.next() so a high-ratio tgz is never inflated to the end just
    to read the member table (extraction-amplification guard). On overflow the partially
    written file is removed and a 400 is raised; the caller drops the staging directory.
    """
    max_uncompressed = (
        _effective_max_uncompressed_bytes()
        if max_uncompressed_bytes is None
        else max(int(max_uncompressed_bytes), 1)
    )
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_root = dest_dir.resolve()
    lower = filename.lower()
    file_count = 0
    total_bytes = 0
    declared_bytes = 0

    if lower.endswith((".zip", ".whl")):
        try:
            with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
                infos = zf.infolist()
                # 解压前预检：条目总数（目录也算）与压缩比，先拒绝解压炸弹再看细节。
                if len(infos) > MAX_PLUGIN_PACKAGE_FILES * 2:
                    raise ServiceError(
                        "offline_package_unsafe_archive",
                        f"插件包内条目数超过限制（{MAX_PLUGIN_PACKAGE_FILES * 2}）",
                        http_status=400,
                    )
                declared_total = sum(max(int(info.file_size), 0) for info in infos)
                compressed_total = sum(max(int(info.compress_size), 1) for info in infos)
                if (
                    declared_total > 10 * 1024 * 1024
                    and declared_total / compressed_total > MAX_PLUGIN_ZIP_RATIO
                ):
                    raise ServiceError(
                        "offline_package_suspicious_compression",
                        (
                            "插件包压缩比异常（"
                            f"{declared_total / compressed_total:.0f}:1），疑似解压炸弹，已拒绝"
                        ),
                        http_status=400,
                    )
                for info in infos:
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == stat.S_IFLNK:
                        raise ServiceError(
                            "offline_package_unsafe_archive",
                            f"插件压缩包禁止包含符号链接: {info.filename!r}",
                            http_status=400,
                        )
                    target = _validate_archive_member_path(info.filename, dest_root)
                    if target is None or info.is_dir():
                        if target is not None:
                            target.mkdir(parents=True, exist_ok=True)
                        continue
                    file_count += 1
                    if file_count > MAX_PLUGIN_PACKAGE_FILES:
                        raise ServiceError(
                            "offline_package_unsafe_archive",
                            f"插件包内文件数超过限制（{MAX_PLUGIN_PACKAGE_FILES}）",
                            http_status=400,
                        )
                    declared_bytes += info.file_size
                    if declared_bytes > max_uncompressed or info.file_size > max_uncompressed:
                        raise _package_too_large_error(max_uncompressed)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        with zf.open(info, "r") as src, target.open("wb") as dst:
                            while True:
                                chunk = src.read(65536)
                                if not chunk:
                                    break
                                total_bytes += len(chunk)
                                if total_bytes > max_uncompressed:
                                    raise _package_too_large_error(max_uncompressed)
                                dst.write(chunk)
                    except ServiceError:
                        target.unlink(missing_ok=True)
                        raise
        except ServiceError:
            raise
        except (
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
            zlib.error,
            EOFError,
            RuntimeError,
            OSError,
            ValueError,
        ) as exc:
            raise ServiceError(
                "offline_package_corrupt_archive",
                f"无效或损坏的压缩包 {filename!r}: {exc}",
                http_status=400,
            ) from exc
        return

    if lower.endswith((".tar.gz", ".tgz")):
        entry_count = 0
        try:
            with (
                gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz,
                tarfile.open(
                    fileobj=_BoundedStream(gz, compressed_size=len(data), max_bytes=max_uncompressed),
                    mode="r|",
                ) as tf,
            ):
                while True:
                    member = tf.next()
                    if member is None:
                        break
                    entry_count += 1
                    if entry_count > MAX_PLUGIN_PACKAGE_FILES * 2:
                        raise ServiceError(
                            "offline_package_unsafe_archive",
                            f"插件包内条目数超过限制（{MAX_PLUGIN_PACKAGE_FILES * 2}）",
                            http_status=400,
                        )
                    if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                        raise ServiceError(
                            "offline_package_unsafe_archive",
                            f"插件压缩包禁止包含符号链接或特殊文件: {member.name!r}",
                            http_status=400,
                        )
                    target = _validate_archive_member_path(member.name, dest_root)
                    if target is None or member.isdir():
                        if target is not None:
                            target.mkdir(parents=True, exist_ok=True)
                        continue
                    file_count += 1
                    if file_count > MAX_PLUGIN_PACKAGE_FILES:
                        raise ServiceError(
                            "offline_package_unsafe_archive",
                            f"插件包内文件数超过限制（{MAX_PLUGIN_PACKAGE_FILES}）",
                            http_status=400,
                        )
                    declared_bytes += member.size
                    if declared_bytes > max_uncompressed or member.size > max_uncompressed:
                        raise _package_too_large_error(max_uncompressed)
                    src = tf.extractfile(member)
                    if src is None:
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        with src, target.open("wb") as dst:
                            while True:
                                chunk = src.read(65536)
                                if not chunk:
                                    break
                                total_bytes += len(chunk)
                                if total_bytes > max_uncompressed:
                                    raise _package_too_large_error(max_uncompressed)
                                dst.write(chunk)
                    except ServiceError:
                        target.unlink(missing_ok=True)
                        raise
        except ServiceError:
            raise
        except (tarfile.TarError, EOFError, OSError, zlib.error, ValueError) as exc:
            raise ServiceError(
                "offline_package_corrupt_archive",
                f"无效或损坏的压缩包 {filename!r}: {exc}",
                http_status=400,
            ) from exc
        return

    raise ServiceError(
        "offline_package_unsupported_format",
        f"离线安装包 {filename!r} 格式不受支持，仅支持 .whl / .tar.gz / .tgz / .zip",
        http_status=400,
    )


def _find_manifest_dir(extracted_dir: Path) -> Path:
    candidates: list[Path] = []
    for name in ("wharttest.plugin.yaml", "wharttest.plugin.yml"):
        candidates.extend(extracted_dir.rglob(name))
    candidates = [p for p in candidates if p.is_file()]
    if not candidates:
        raise ServiceError(
            "offline_package_missing_manifest",
            "插件包内缺少清单文件 wharttest.plugin.yaml",
            http_status=400,
        )
    candidates.sort(key=lambda p: (len(p.relative_to(extracted_dir).parts), str(p)))
    return candidates[0].parent


def _validate_archive_upload_header(
    filename: str,
    data: bytes,
    *,
    max_upload_bytes: int | None = None,
) -> str:
    name = str(filename or "").strip()
    if not name:
        raise ServiceError(
            "offline_package_name_required",
            "离线安装包缺少文件名（filename）",
            http_status=400,
        )
    if name != Path(name).name:
        raise ServiceError(
            "offline_package_name_invalid",
            f"离线安装包文件名 {name!r} 不合法：不允许包含路径",
            http_status=400,
        )
    if not name.lower().endswith(SUPPORTED_ARCHIVE_SUFFIXES):
        raise ServiceError(
            "offline_package_unsupported_format",
            f"离线安装包 {name!r} 格式不受支持，仅支持 .whl / .tar.gz / .tgz / .zip",
            http_status=400,
        )
    if not data:
        raise ServiceError("offline_package_empty", "上传的插件包为空", http_status=400)
    limit_bytes = (
        effective_max_plugin_upload_bytes()
        if max_upload_bytes is None
        else max(int(max_upload_bytes), 1)
    )
    if len(data) > limit_bytes:
        raise ServiceError(
            "offline_package_too_large",
            f"插件包体积超过 {limit_bytes // (1024 * 1024)}MB 上限",
            http_status=400,
        )
    return name


def _precheck_raw_manifest(manifest_dir: Path) -> dict[str, Any]:
    manifest_file = manifest_dir / "wharttest.plugin.yaml"
    if not manifest_file.exists() and not manifest_file.is_symlink():
        manifest_file = manifest_dir / "wharttest.plugin.yml"
    try:
        info = manifest_file.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ServiceError(
                "offline_package_unsafe_archive",
                "插件清单文件必须为常规文件，禁止符号链接或特殊文件",
                http_status=400,
            )
        if info.st_size > MAX_MANIFEST_BYTES:
            raise ServiceError(
                "offline_package_invalid_manifest",
                f"插件清单文件超过 {MAX_MANIFEST_BYTES // 1024}KB 大小上限",
                http_status=400,
            )
    except ServiceError:
        raise
    except OSError as exc:
        raise ServiceError(
            "offline_package_invalid_manifest",
            f"读取插件清单失败: {exc}",
            http_status=400,
        ) from exc
    try:
        raw = yaml.load(manifest_file.read_text(encoding="utf-8"), Loader=_NoAliasSafeLoader)
    except Exception as exc:  # noqa: BLE001 - YAML/UTF-8 解析失败统一映射为 400 清单错误
        raise ServiceError(
            "offline_package_invalid_manifest",
            f"插件清单解析失败: {exc}",
            http_status=400,
        ) from exc
    if not isinstance(raw, dict):
        raise ServiceError(
            "offline_package_invalid_manifest",
            "插件清单顶层必须为 YAML 对象",
            http_status=400,
        )
    tier = str(raw.get("tier") or "T0").strip()
    distribution = str(raw.get("distribution") or "binary").strip()
    kind = str(raw.get("kind") or "module").strip()
    data_spec = raw.get("data")
    data_class = (
        str(data_spec.get("class") or data_spec.get("data_class") or "").strip()
        if isinstance(data_spec, dict)
        else ""
    )
    if distribution == "source" and tier == "T0":
        raise ServiceError(
            "source_in_t0_forbidden",
            "T0 信任域禁止源码分发插件（distribution=source 需要 T1 或 T2）",
            http_status=400,
        )
    if kind == "core" or data_class == "primary":
        raise ServiceError(
            "core_install_forbidden",
            "不允许通过离线包安装 kind=core 或 data.class=primary 的核心插件",
            http_status=400,
        )
    return raw


def peek_plugin_package_id(filename: str, data: bytes) -> str:
    """Read manifest.id straight out of the archive (no extraction).

    The per-plugin install lock has to be taken *before* anything is written, and the
    archive name is attacker-controlled — so the id is peeked from the packaged manifest
    instead. A failure just means "unknown id": the caller falls back to the global lock
    and the extractor reports the real (400-level) error.
    """
    lower = str(filename or "").lower()
    raw: bytes | None = None
    try:
        if lower.endswith((".zip", ".whl")):
            with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_PLUGIN_PACKAGE_FILES * 2:
                    return ""
                declared_total = sum(max(int(info.file_size), 0) for info in infos)
                compressed_total = sum(max(int(info.compress_size), 1) for info in infos)
                if (
                    declared_total > 10 * 1024 * 1024
                    and declared_total / compressed_total > MAX_PLUGIN_ZIP_RATIO
                ):
                    return ""
                names = sorted(
                    (
                        info.filename
                        for info in infos
                        if posixpath.basename(info.filename)
                        in ("wharttest.plugin.yaml", "wharttest.plugin.yml")
                    ),
                    key=lambda name: (name.count("/"), name),
                )
                if names:
                    with zf.open(names[0], "r") as handle:
                        raw = handle.read(MAX_MANIFEST_BYTES + 1)
                        if len(raw) > MAX_MANIFEST_BYTES:
                            return ""
        elif lower.endswith((".tar.gz", ".tgz")):
            best: tuple[int, str, bytes] | None = None
            entries_seen = 0
            with (
                gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz,
                tarfile.open(
                    fileobj=_BoundedStream(gz, compressed_size=len(data)),
                    mode="r|",
                ) as tf,
            ):
                while True:
                    member = tf.next()
                    if member is None:
                        break
                    entries_seen += 1
                    if entries_seen > MAX_PLUGIN_PACKAGE_FILES * 2:
                        return ""
                    if member.isfile() and posixpath.basename(member.name) in (
                        "wharttest.plugin.yaml",
                        "wharttest.plugin.yml",
                    ):
                        if member.size > MAX_MANIFEST_BYTES:
                            return ""
                        handle = tf.extractfile(member)
                        if handle is None:
                            continue
                        with handle:
                            candidate = handle.read(MAX_MANIFEST_BYTES + 1)
                        if len(candidate) > MAX_MANIFEST_BYTES:
                            return ""
                        rank = (member.name.count("/"), member.name)
                        if best is None or rank < (best[0], best[1]):
                            best = (rank[0], rank[1], candidate)
            if best is not None:
                raw = best[2]
    except Exception:  # noqa: BLE001 - peek 只用于选锁，任何异常都退化为未知 ID
        return ""
    if not raw:
        return ""
    try:
        parsed = yaml.load(raw.decode("utf-8", errors="replace"), Loader=_NoAliasSafeLoader)
    except Exception:  # noqa: BLE001 - peek 阶段清单解析异常退化为未知 ID，由正式解压报告 400
        return ""
    if not isinstance(parsed, dict):
        return ""
    return str(parsed.get("id") or "").strip()
