"""Skill package extraction, folder staging, and jailed file inspection helpers."""

from __future__ import annotations

import copy
import gzip
import io
import os
import re
import shutil
import stat
import tarfile
import zipfile
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from uuid import uuid4

import yaml
from wharttest_contracts import ServiceError

from .skillhub import MAX_SKILL_ID_LENGTH, RESERVED_SKILL_IDS, require_slug

MAX_SKILL_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_SKILL_PACKAGE_FILES = 2000
MAX_SKILL_PACKAGE_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_SKILL_COMPRESSION_RATIO = 100
MAX_SKILL_PREVIEW_BYTES = 256 * 1024

SUPPORTED_SKILL_ARCHIVE_SUFFIXES: tuple[str, ...] = (".zip", ".tar.gz", ".tgz")

_IGNORED_DIR_PARTS: frozenset[str] = frozenset({"__pycache__", "__MACOSX", ".git", ".svn", ".hg"})
_IGNORED_FILE_NAMES: frozenset[str] = frozenset({".DS_Store", "Thumbs.db"})
_IGNORED_SUFFIXES: frozenset[str] = frozenset({".pyc", ".pyo"})

_SCRIPT_SUFFIXES: frozenset[str] = frozenset(
    {".py", ".sh", ".bash", ".zsh", ".ps1", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".bat", ".cmd"}
)
_TEXT_SUFFIXES: frozenset[str] = frozenset(
    {
        *_SCRIPT_SUFFIXES,
        ".md",
        ".markdown",
        ".txt",
        ".rst",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".csv",
        ".tsv",
        ".xml",
        ".html",
        ".htm",
        ".css",
        ".sql",
        ".env",
        ".gitignore",
    }
)
_SLUG_CLEAN_RE = re.compile(r"[^A-Za-z0-9._-]+")

SkillFileKind = Literal["skill_md", "script", "reference", "asset"]

# 导入的技能包里没有 SKILL.md。与其它「包结构不合法」分开，前端才能给出准确的中英提示（WHTEST-1216）。
MISSING_SKILL_MD_CODE = "skill_package_missing_skill_md"


@dataclass(frozen=True)
class SkillPackageMeta:
    """Parsed metadata from a validated SKILL.md inside a staged skill directory."""

    name: str
    description: str
    version: str
    category: str
    tags: list[str]
    markdown: str


def replace_dir_atomically(staging: Path, target: Path) -> None:
    """Atomically swap `staging` into `target`, rolling back from backup on error."""
    backup: Path | None = None
    try:
        if target.exists():
            backup = target.parent / f".bak-{target.name}-{uuid4().hex[:8]}"
            target.rename(backup)
        try:
            staging.rename(target)
        except BaseException:
            if backup is not None and backup.exists() and not target.exists():
                backup.rename(target)
            raise
    except OSError as exc:
        raise ServiceError(
            "skill_storage_error",
            "技能目录落盘失败，请检查技能 ID 与存储空间。",
            http_status=400,
        ) from exc
    if backup is not None and backup.exists():
        shutil.rmtree(backup, ignore_errors=True)


class _SkillPathConflictTracker:
    """Detect file-vs-directory collisions (`foo` and `foo/bar.txt`) before OS write errors."""

    def __init__(self) -> None:
        self._files: set[PurePosixPath] = set()
        self._dirs: set[PurePosixPath] = set()

    def register_dir(self, pure: PurePosixPath) -> None:
        if pure in self._files or any(parent in self._files for parent in pure.parents if parent.parts):
            raise ServiceError(
                "skill_package_invalid",
                f"技能包内存在同名文件与目录冲突（{pure.as_posix()}），已拒绝导入。",
                http_status=400,
            )
        self._dirs.add(pure)
        for parent in pure.parents:
            if parent.parts:
                self._dirs.add(parent)

    def register_file(self, pure: PurePosixPath) -> None:
        if pure in self._dirs or any(parent in self._files for parent in pure.parents if parent.parts):
            raise ServiceError(
                "skill_package_invalid",
                f"技能包内存在同名文件与目录冲突（{pure.as_posix()}），已拒绝导入。",
                http_status=400,
            )
        self._files.add(pure)
        for parent in pure.parents:
            if parent.parts:
                self._dirs.add(parent)


def validate_skill_rel_path(raw_path: str) -> PurePosixPath:
    """Validate and normalize an intra-package relative path (fail-closed against traversal)."""
    cleaned = str(raw_path or "").replace("\\", "/").strip()
    if not cleaned or any(ord(ch) < 32 for ch in cleaned) or len(cleaned) > 240:
        raise ServiceError("skill_package_unsafe", "技能包内文件路径非法。", http_status=400)
    pure = PurePosixPath(cleaned)
    if (
        not pure.parts
        or pure.is_absolute()
        or ".." in pure.parts
        or "." in pure.parts
        or ":" in pure.parts[0]
        or len(pure.parts) > 16
    ):
        raise ServiceError("skill_package_unsafe", "技能包内包含越界或非法路径，已拒绝处理。", http_status=400)
    return pure


def is_ignored_skill_entry(pure: PurePosixPath) -> bool:
    """Return True for OS metadata and bytecode caches that should never be stored."""
    if any(part in _IGNORED_DIR_PARTS for part in pure.parts[:-1]):
        return True
    if pure.parts[-1] in _IGNORED_DIR_PARTS or pure.name in _IGNORED_FILE_NAMES:
        return True
    return pure.suffix.lower() in _IGNORED_SUFFIXES


def classify_skill_file(rel_posix: str) -> SkillFileKind:
    """Classify a relative path inside a skill directory for UI & runtime hints."""
    pure = PurePosixPath(rel_posix)
    if len(pure.parts) == 1 and pure.name.lower() == "skill.md":
        return "skill_md"
    top = pure.parts[0].lower() if len(pure.parts) > 1 else ""
    suffix = pure.suffix.lower()
    if top in {"scripts", "script", "bin"} or suffix in _SCRIPT_SUFFIXES:
        return "script"
    if top in {"references", "reference", "docs", "doc", "examples"} or suffix in {
        ".md",
        ".markdown",
        ".txt",
        ".rst",
    }:
        return "reference"
    return "asset"


class _BoundedGzipStream(io.RawIOBase):
    """Streaming gzip reader enforcing uncompressed byte cap & compression ratio."""

    def __init__(
        self,
        raw_bytes: bytes,
        *,
        max_uncompressed_bytes: int,
        max_ratio: int = MAX_SKILL_COMPRESSION_RATIO,
    ) -> None:
        super().__init__()
        self._compressed_len = max(len(raw_bytes), 1)
        self._gz = gzip.GzipFile(fileobj=io.BytesIO(raw_bytes), mode="rb")
        self._max_bytes = max_uncompressed_bytes
        self._max_ratio = max_ratio
        self._read_bytes = 0

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        chunk = self._gz.read(len(b))
        if not chunk:
            return 0
        self._read_bytes += len(chunk)
        if self._read_bytes > self._max_bytes:
            raise ServiceError(
                "skill_package_too_large",
                "技能包解压后体积超过 100MB 上限，已拒绝导入。",
                http_status=400,
            )
        if (
            self._read_bytes > 1024 * 1024
            and (self._read_bytes / self._compressed_len) > self._max_ratio
        ):
            raise ServiceError(
                "skill_package_too_large",
                "技能包压缩比异常，已拒绝导入。",
                http_status=400,
            )
        n = len(chunk)
        b[:n] = chunk
        return n

    def close(self) -> None:
        try:
            self._gz.close()
        finally:
            super().close()


def extract_skill_archive(
    filename: str,
    package: bytes,
    dest: Path,
    *,
    max_files: int = MAX_SKILL_PACKAGE_FILES,
    max_uncompressed_bytes: int = MAX_SKILL_PACKAGE_UNCOMPRESSED_BYTES,
) -> None:
    """Safely extract `.zip` / `.tar.gz` / `.tgz` into `dest` without symlinks or traversal."""
    lower = str(filename or "").strip().lower()
    if not package:
        raise ServiceError("skill_package_invalid", "上传的技能包文件为空。", http_status=400)

    if lower.endswith(".zip"):
        _extract_zip_bytes(
            package,
            dest,
            max_files=max_files,
            max_uncompressed_bytes=max_uncompressed_bytes,
        )
        return

    if lower.endswith((".tar.gz", ".tgz")):
        _extract_targz_bytes(
            package,
            dest,
            max_files=max_files,
            max_uncompressed_bytes=max_uncompressed_bytes,
        )
        return

    raise ServiceError(
        "skill_package_unsupported_format",
        "技能包格式不受支持，仅支持 .zip / .tar.gz / .tgz。",
        http_status=400,
    )


def _extract_zip_bytes(
    package: bytes,
    dest: Path,
    *,
    max_files: int,
    max_uncompressed_bytes: int,
) -> None:
    try:
        archive = zipfile.ZipFile(io.BytesIO(package))
    except (zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise ServiceError(
            "skill_package_invalid",
            "技能包不是有效的 .zip 压缩文件。",
            http_status=400,
        ) from exc

    total_bytes = 0
    file_count = 0
    tracker = _SkillPathConflictTracker()
    try:
        with archive:
            infos = archive.infolist()
            if len(infos) > max_files:
                raise ServiceError(
                    "skill_package_too_large",
                    "技能包内文件数超过上限，已拒绝导入。",
                    http_status=400,
                )
            for info in infos:
                raw_name = info.filename.replace("\\", "/").rstrip("/")
                if not raw_name:
                    continue
                pure = validate_skill_rel_path(raw_name)
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ServiceError(
                        "skill_package_unsafe",
                        "技能包内包含符号链接，已拒绝导入。",
                        http_status=400,
                    )
                if is_ignored_skill_entry(pure):
                    continue
                if info.is_dir():
                    tracker.register_dir(pure)
                    continue
                tracker.register_file(pure)
                file_count += 1
                if file_count > max_files:
                    raise ServiceError(
                        "skill_package_too_large",
                        "技能包内文件数超过上限，已拒绝导入。",
                        http_status=400,
                    )
                comp_size = max(info.compress_size, 1)
                if info.file_size > 1024 * 1024 and (info.file_size / comp_size) > MAX_SKILL_COMPRESSION_RATIO:
                    raise ServiceError(
                        "skill_package_too_large",
                        "技能包压缩比异常，已拒绝导入。",
                        http_status=400,
                    )
                if total_bytes + max(info.file_size, 0) > max_uncompressed_bytes:
                    raise ServiceError(
                        "skill_package_too_large",
                        "技能包解压后体积超过 100MB 上限，已拒绝导入。",
                        http_status=400,
                    )
                out = dest.joinpath(*pure.parts)
                try:
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out_handle = out.open("wb")
                except OSError as exc:
                    raise ServiceError(
                        "skill_package_write_failed",
                        "技能包解压写入失败，请检查包内目录结构冲突后重试。",
                        http_status=400,
                    ) from exc
                with out_handle as handle, archive.open(info) as src:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > max_uncompressed_bytes:
                            raise ServiceError(
                                "skill_package_too_large",
                                "技能包解压后体积超过 100MB 上限，已拒绝导入。",
                                http_status=400,
                            )
                        try:
                            handle.write(chunk)
                        except OSError as exc:
                            raise ServiceError(
                                "skill_package_write_failed",
                                "技能包解压写入失败，请检查存储空间后重试。",
                                http_status=400,
                            ) from exc
    except ServiceError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        EOFError,
        RuntimeError,
        NotImplementedError,
        zlib.error,
    ) as exc:
        raise ServiceError(
            "skill_package_invalid",
            "技能包压缩文件已损坏或包含不受支持的加密/压缩格式。",
            http_status=400,
        ) from exc
    except OSError as exc:
        raise ServiceError(
            "skill_package_write_failed",
            "技能包解压失败，请确认压缩包结构有效后重试。",
            http_status=400,
        ) from exc


def _extract_targz_bytes(
    package: bytes,
    dest: Path,
    *,
    max_files: int,
    max_uncompressed_bytes: int,
) -> None:
    bounded_gz = _BoundedGzipStream(package, max_uncompressed_bytes=max_uncompressed_bytes)
    BufferedReader = io.BufferedReader
    total_bytes = 0
    file_count = 0
    tracker = _SkillPathConflictTracker()
    try:
        with BufferedReader(bounded_gz) as buffered, tarfile.open(fileobj=buffered, mode="r|") as tf:
            for member in tf:
                raw_name = member.name.replace("\\", "/").strip("/")
                if not raw_name or raw_name == ".":
                    continue
                pure = validate_skill_rel_path(raw_name)
                if member.issym() or member.islnk() or member.isfifo() or member.isdev():
                    raise ServiceError(
                        "skill_package_unsafe",
                        "技能包内包含符号链接或特殊设备文件，已拒绝导入。",
                        http_status=400,
                    )
                if is_ignored_skill_entry(pure):
                    continue
                if member.isdir():
                    tracker.register_dir(pure)
                    continue
                if not member.isfile():
                    raise ServiceError(
                        "skill_package_unsafe",
                        "技能包内包含不受支持的文件条目，已拒绝导入。",
                        http_status=400,
                    )
                tracker.register_file(pure)
                file_count += 1
                if file_count > max_files:
                    raise ServiceError(
                        "skill_package_too_large",
                        "技能包内文件数超过上限，已拒绝导入。",
                        http_status=400,
                    )
                if total_bytes + max(member.size, 0) > max_uncompressed_bytes:
                    raise ServiceError(
                        "skill_package_too_large",
                        "技能包解压后体积超过 100MB 上限，已拒绝导入。",
                        http_status=400,
                    )
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                out = dest.joinpath(*pure.parts)
                try:
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out_handle = out.open("wb")
                except OSError as exc:
                    raise ServiceError(
                        "skill_package_write_failed",
                        "技能包解压写入失败，请检查包内目录结构冲突后重试。",
                        http_status=400,
                    ) from exc
                with extracted, out_handle as handle:
                    while True:
                        chunk = extracted.read(65536)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > max_uncompressed_bytes:
                            raise ServiceError(
                                "skill_package_too_large",
                                "技能包解压后体积超过 100MB 上限，已拒绝导入。",
                                http_status=400,
                            )
                        try:
                            handle.write(chunk)
                        except OSError as exc:
                            raise ServiceError(
                                "skill_package_write_failed",
                                "技能包解压写入失败，请检查存储空间后重试。",
                                http_status=400,
                            ) from exc
    except ServiceError:
        raise
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, zlib.error, OSError) as exc:
        raise ServiceError(
            "skill_package_invalid",
            "技能包不是有效的 .tar.gz / .tgz 压缩文件。",
            http_status=400,
        ) from exc


def write_skill_entries(
    entries: Sequence[tuple[str, bytes]],
    dest: Path,
    *,
    max_files: int = MAX_SKILL_PACKAGE_FILES,
    max_uncompressed_bytes: int = MAX_SKILL_PACKAGE_UNCOMPRESSED_BYTES,
) -> None:
    """Write uploaded multi-file skill folder entries into `dest` after strict path validation."""
    if not entries:
        raise ServiceError("skill_package_invalid", "未选择任何技能文件。", http_status=400)
    if len(entries) > max_files:
        raise ServiceError(
            "skill_package_too_many_files",
            f"技能文件夹内文件数超过 {max_files} 个上限，已拒绝导入。",
            http_status=400,
        )
    total_bytes = 0
    written = 0
    tracker = _SkillPathConflictTracker()
    for rel_raw, data in entries:
        pure = validate_skill_rel_path(rel_raw)
        if is_ignored_skill_entry(pure):
            continue
        tracker.register_file(pure)
        total_bytes += len(data)
        if total_bytes > max_uncompressed_bytes:
            raise ServiceError(
                "skill_package_too_large",
                "技能文件夹总体积超过 100MB 上限，已拒绝导入。",
                http_status=400,
            )
        out = dest.joinpath(*pure.parts)
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data)
        except OSError as exc:
            raise ServiceError(
                "skill_package_write_failed",
                "技能文件夹写入失败，请检查目录路径冲突后重试。",
                http_status=400,
            ) from exc
        written += 1
    if written == 0:
        raise ServiceError("skill_package_invalid", "技能文件夹内没有有效文件。", http_status=400)


def find_skill_markdown(root: Path) -> Path | None:
    """Find the shallowest SKILL.md inside `root` (case-insensitive)."""
    candidates = [
        p
        for p in root.rglob("*")
        if p.is_file() and not p.is_symlink() and p.name.lower() == "skill.md"
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (len(p.relative_to(root).parts), str(p)))
    return candidates[0]


def parse_skill_package_markdown(text: str, path: Path) -> SkillPackageMeta:
    """Validate SKILL.md via wharttest_ai.parse_skill_markdown and extract extended frontmatter."""
    from wharttest_ai import parse_skill_markdown

    normalized = text.lstrip("\ufeff")
    try:
        spec = parse_skill_markdown(normalized, path=path)
    except Exception as exc:
        raise ServiceError(
            "invalid_skill_markdown",
            f"SKILL.md 格式校验失败：{exc}",
            http_status=400,
        ) from exc

    stripped = normalized.lstrip()
    parts = stripped.split("---", 2)
    raw_meta = yaml.safe_load(parts[1]) if len(parts) >= 3 else {}
    meta = raw_meta if isinstance(raw_meta, dict) else {}

    version = str(meta.get("version") or "1.0.0").strip() or "1.0.0"
    category = str(meta.get("category") or "").strip()
    raw_tags = meta.get("tags")
    tags: list[str] = []
    if isinstance(raw_tags, list):
        tags = [str(item).strip() for item in raw_tags if str(item).strip()]
    elif isinstance(raw_tags, str) and raw_tags.strip():
        tags = [item.strip() for item in raw_tags.split(",") if item.strip()]

    name = str(spec.name).strip()
    description = str(spec.description or "").strip() or f"{name}技能包"
    if not str(spec.instructions or "").strip():
        raise ServiceError(
            "invalid_skill_markdown",
            "SKILL.md 缺少正文说明内容。",
            http_status=400,
        )

    final_md = normalized if normalized.endswith("\n") else f"{normalized}\n"
    return SkillPackageMeta(
        name=name,
        description=description,
        version=version,
        category=category,
        tags=tags,
        markdown=final_md,
    )


def finalize_staged_skill_dir(staging: Path, target: Path) -> tuple[Path, SkillPackageMeta]:
    """Validate staged skill tree, normalize `SKILL.md` casing/root, and swap into `target`.

    只做校验与落盘；导入记录、ID 占用判定与归属判权在调用方（`_commit_staged_skill_import`）。
    """
    skill_md = find_skill_markdown(staging)
    if skill_md is None:
        # 单独一个错误码：这是最常见的打包错误，前端据此给出「SKILL.md 该放哪」的中英提示（WHTEST-1216）。
        raise ServiceError(
            MISSING_SKILL_MD_CODE,
            "技能包内未找到 SKILL.md。",
            http_status=400,
        )
    try:
        raw_text = skill_md.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ServiceError(
            "invalid_skill_markdown",
            "SKILL.md 无法按 UTF-8 读取。",
            http_status=400,
        ) from exc

    meta = parse_skill_package_markdown(raw_text, skill_md)
    skill_root = skill_md.parent
    canonical_md = skill_root / "SKILL.md"
    if skill_md.name != "SKILL.md":
        temp_md = skill_root / f".SKILL.md.{uuid4().hex[:6]}"
        skill_md.rename(temp_md)
        temp_md.rename(canonical_md)
    canonical_md.write_text(meta.markdown, encoding="utf-8")

    target.parent.mkdir(parents=True, exist_ok=True)
    replace_dir_atomically(skill_root, target)
    return target, meta


def derive_skill_id(
    explicit_id: str | None = None,
    *,
    source_hint: str = "",
    skill_name: str = "",
) -> str:
    """Resolve a safe skill slug from explicit id, archive/folder name, or skill name."""
    raw_id = str(explicit_id or "").strip()
    if raw_id:
        if raw_id in {".", ".."}:
            raise ServiceError("invalid_skill_id", "非法的 Skill ID。", http_status=400)
        return require_slug(raw_id)

    for candidate in (_strip_archive_suffix(source_hint), skill_name):
        cleaned = _SLUG_CLEAN_RE.sub("-", candidate.strip()).strip(".-_").lower()
        if cleaned and cleaned not in {".", ".."} and any(ch.isalnum() for ch in cleaned):
            trimmed = cleaned[:MAX_SKILL_ID_LENGTH]
            if trimmed in RESERVED_SKILL_IDS:
                raise ServiceError(
                    "invalid_skill_id",
                    "推导出的技能 ID 与系统保留路由段重名，请显式指定其它技能 ID。",
                    http_status=400,
                )
            return require_slug(trimmed)

    return f"skill-{uuid4().hex[:6]}"


def _strip_archive_suffix(filename: str) -> str:
    base = PurePosixPath(str(filename or "").replace("\\", "/")).name
    lower = base.lower()
    for suffix in (".tar.gz", ".tgz", ".zip", ".markdown", ".md"):
        if lower.endswith(suffix):
            stem = base[: -len(suffix)]
            return "" if stem.lower() == "skill" else stem
    return "" if lower == "skill" else base


def resolve_skill_bundle_dir(storage_root: Path, rec: Mapping[str, Any]) -> tuple[Path | None, Path | None]:
    """Safely resolve `(skill_dir, skill_md_path)` inside `storage_root` without escaping."""
    raw_path = str(rec.get("path") or "").strip()
    if not raw_path:
        return None, None
    try:
        root_resolved = storage_root.resolve()
        candidate = Path(raw_path)
        if candidate.is_symlink():
            return None, None
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root_resolved) or resolved == root_resolved:
            return None, None
    except OSError:
        return None, None

    if resolved.is_dir():
        found = find_skill_markdown(resolved)
        if found is None:
            return resolved, None
        return found.parent, found
    if resolved.is_file():
        return resolved.parent, resolved
    return None, None


def _looks_like_text(path: Path) -> bool:
    if path.suffix.lower() in _TEXT_SUFFIXES or path.name.lower() in {"skill.md", "makefile", "dockerfile"}:
        return True
    try:
        with path.open("rb") as handle:
            sample = handle.read(4096)
    except OSError:
        return False
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


_SKILL_SUMMARY_CACHE: dict[tuple[str, int, int, bool, int], dict[str, Any]] = {}
_SKILL_SUMMARY_CACHE_MAX = 256


def summarize_skill_files(
    storage_root: Path,
    rec: Mapping[str, Any],
    *,
    include_markdown: bool = True,
    max_markdown_bytes: int = MAX_SKILL_PREVIEW_BYTES,
) -> dict[str, Any]:
    """Inspect companion files of an installed skill under `storage_root` (mtime-cached & bounded)."""
    skill_dir, skill_md = resolve_skill_bundle_dir(storage_root, rec)
    if skill_dir is None or not skill_dir.is_dir():
        return {
            "files": [],
            "fileCount": 0,
            "scriptCount": 0,
            "referenceCount": 0,
            "totalBytes": 0,
            "markdown": "",
            "markdownTruncated": False,
        }

    root_resolved = storage_root.resolve()
    skill_dir_resolved = skill_dir.resolve()
    try:
        dir_mtime_ns = int(skill_dir_resolved.stat().st_mtime_ns)
        md_mtime_ns = (
            int(skill_md.stat().st_mtime_ns)
            if skill_md is not None and skill_md.is_file() and not skill_md.is_symlink()
            else 0
        )
    except OSError:
        dir_mtime_ns = 0
        md_mtime_ns = 0

    cache_key = (
        str(skill_dir_resolved),
        dir_mtime_ns,
        md_mtime_ns,
        bool(include_markdown),
        int(max_markdown_bytes),
    )
    cached = _SKILL_SUMMARY_CACHE.get(cache_key)
    if cached is not None:
        return copy.deepcopy(cached)

    files: list[dict[str, Any]] = []
    script_count = 0
    ref_count = 0
    total_bytes = 0

    for cur_root, dirnames, filenames in os.walk(skill_dir_resolved, followlinks=False):
        cur_path = Path(cur_root)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _IGNORED_DIR_PARTS and not (cur_path / d).is_symlink()
        )
        for fname in sorted(filenames):
            fpath = cur_path / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            try:
                f_resolved = fpath.resolve()
                if not f_resolved.is_relative_to(root_resolved) or not f_resolved.is_relative_to(skill_dir_resolved):
                    continue
                rel_posix = f_resolved.relative_to(skill_dir_resolved).as_posix()
                pure = PurePosixPath(rel_posix)
                if is_ignored_skill_entry(pure):
                    continue
                size_bytes = int(f_resolved.stat().st_size)
            except OSError:
                continue

            kind = classify_skill_file(rel_posix)
            if kind == "script":
                script_count += 1
            elif kind == "reference":
                ref_count += 1
            total_bytes += size_bytes
            files.append(
                {
                    "path": rel_posix,
                    "sizeBytes": size_bytes,
                    "kind": kind,
                    "isText": _looks_like_text(f_resolved),
                }
            )

    files.sort(key=lambda item: (0 if item["kind"] == "skill_md" else 1, str(item["path"])))
    markdown_text = ""
    markdown_truncated = False
    if include_markdown and skill_md is not None and skill_md.is_file() and not skill_md.is_symlink():
        try:
            with skill_md.open("rb") as md_handle:
                raw_md = md_handle.read(max_markdown_bytes + 1)
            markdown_truncated = len(raw_md) > max_markdown_bytes
            markdown_text = raw_md[:max_markdown_bytes].decode("utf-8-sig", errors="replace")
        except OSError:
            markdown_text = ""

    result = {
        "files": files,
        "fileCount": len(files),
        "scriptCount": script_count,
        "referenceCount": ref_count,
        "totalBytes": total_bytes,
        "markdown": markdown_text,
        "markdownTruncated": markdown_truncated,
    }
    if dir_mtime_ns > 0:
        if len(_SKILL_SUMMARY_CACHE) >= _SKILL_SUMMARY_CACHE_MAX:
            _SKILL_SUMMARY_CACHE.pop(next(iter(_SKILL_SUMMARY_CACHE)), None)
        _SKILL_SUMMARY_CACHE[cache_key] = copy.deepcopy(result)
    return result


def read_skill_package_file(
    storage_root: Path,
    rec: Mapping[str, Any],
    rel_path: str,
    *,
    max_bytes: int = MAX_SKILL_PREVIEW_BYTES,
) -> dict[str, Any]:
    """Read a single file inside an installed skill's directory with strict symlink & jail checks."""
    pure = validate_skill_rel_path(rel_path)
    skill_dir, _ = resolve_skill_bundle_dir(storage_root, rec)
    if skill_dir is None or not skill_dir.is_dir():
        raise ServiceError("skill_file_not_found", "技能目录不存在或尚未落盘。", http_status=404)

    root_resolved = storage_root.resolve()
    skill_dir_resolved = skill_dir.resolve()
    if not skill_dir_resolved.is_relative_to(root_resolved):
        raise ServiceError("skill_package_unsafe", "技能目录路径越界。", http_status=400)

    cursor = skill_dir_resolved
    for part in pure.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ServiceError("skill_package_unsafe", "拒绝读取符号链接文件。", http_status=400)

    try:
        target = cursor.resolve()
    except OSError as exc:
        raise ServiceError("skill_file_not_found", "目标技能文件不存在。", http_status=404) from exc

    if (
        not target.is_relative_to(skill_dir_resolved)
        or target == skill_dir_resolved
        or not target.is_file()
    ):
        raise ServiceError("skill_file_not_found", "目标技能文件不存在。", http_status=404)

    size_bytes = int(target.stat().st_size)
    rel_posix = target.relative_to(skill_dir_resolved).as_posix()
    kind = classify_skill_file(rel_posix)

    try:
        with target.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        raise ServiceError("skill_file_not_found", "读取技能文件失败。", http_status=404) from exc

    truncated = len(raw) > max_bytes
    sample = raw[:max_bytes]
    if b"\x00" in sample[:4096]:
        return {
            "path": rel_posix,
            "sizeBytes": size_bytes,
            "kind": kind,
            "isBinary": True,
            "truncated": False,
            "content": "",
        }
    try:
        content = sample.decode("utf-8-sig")
    except UnicodeDecodeError:
        return {
            "path": rel_posix,
            "sizeBytes": size_bytes,
            "kind": kind,
            "isBinary": True,
            "truncated": False,
            "content": "",
        }

    return {
        "path": rel_posix,
        "sizeBytes": size_bytes,
        "kind": kind,
        "isBinary": False,
        "truncated": truncated,
        "content": content,
    }


def read_skill_bundle_bytes_for_sync(
    storage_root: Path,
    rec: Mapping[str, Any],
    *,
    max_files: int = 120,
    max_total_bytes: int = 10 * 1024 * 1024,
) -> list[tuple[str, bytes]]:
    """Collect validated `(rel_posix_path, bytes)` entries from an active skill for node workspace staging."""
    skill_dir, _ = resolve_skill_bundle_dir(storage_root, rec)
    if skill_dir is None or not skill_dir.is_dir():
        raise ServiceError("skill_file_not_found", "技能目录不存在或无文件可同步。", http_status=404)

    root_resolved = storage_root.resolve()
    skill_dir_resolved = skill_dir.resolve()
    collected: list[tuple[str, bytes]] = []
    total_bytes = 0

    for cur_root, dirnames, filenames in os.walk(skill_dir_resolved, followlinks=False):
        cur_path = Path(cur_root)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _IGNORED_DIR_PARTS and not (cur_path / d).is_symlink()
        )
        for fname in sorted(filenames):
            fpath = cur_path / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            f_resolved = fpath.resolve()
            if not f_resolved.is_relative_to(root_resolved) or not f_resolved.is_relative_to(skill_dir_resolved):
                continue
            rel_posix = f_resolved.relative_to(skill_dir_resolved).as_posix()
            pure = PurePosixPath(rel_posix)
            if is_ignored_skill_entry(pure):
                continue
            if len(collected) >= max_files:
                raise ServiceError(
                    "skill_sync_too_large",
                    f"技能包文件数超过节点单次同步上限（{max_files} 个）。",
                    http_status=400,
                )
            data = f_resolved.read_bytes()
            total_bytes += len(data)
            if total_bytes > max_total_bytes:
                raise ServiceError(
                    "skill_sync_too_large",
                    "技能包总体积超过节点单次同步上限（10MB）。",
                    http_status=400,
                )
            collected.append((rel_posix, data))

    return collected
