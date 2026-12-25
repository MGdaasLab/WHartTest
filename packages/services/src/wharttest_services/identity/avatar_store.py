"""Externalized binary storage for uploaded user avatars.

Follows the same fail-closed isolation model as ``chat/image_store.py``:
- Binary bytes live under ``<WHARTTEST_STORAGE_DIR>/user-avatars/<tenant>/<user>.<ext>``
  (or ``<resolve_default_data_directory()>/user-avatars``), never in L1 pickle snapshots.
- In explicit ``WHARTTEST_MEMORY_ONLY=1`` test runs without ``WHARTTEST_STORAGE_DIR``,
  falls back to an in-process ``WeakKeyDictionary`` bound to the identity service instance
  so tests never pollute ``./data/``.
- Only safe raster formats (PNG, JPEG, WebP, GIF) verified by file magic bytes are accepted;
  SVG uploads are rejected to prevent stored XSS.
"""

from __future__ import annotations

import os
import re
import threading
import weakref
from collections import OrderedDict
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from wharttest_contracts import ServiceError
from wharttest_contracts.auth import resolve_default_data_directory

MAX_USER_AVATAR_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_EPHEMERAL_AVATARS_BYTES = 32 * 1024 * 1024

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MEDIA_TYPE_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_EXT_TO_MEDIA_TYPE: dict[str, str] = {ext: mime for mime, ext in _MEDIA_TYPE_TO_EXT.items()}

_EPHEMERAL_LOCK = threading.Lock()
_EPHEMERAL_AVATARS: weakref.WeakKeyDictionary[
    object, OrderedDict[tuple[str, str], tuple[str, bytes]]
] = weakref.WeakKeyDictionary()


def user_avatar_seed(raw: dict[str, Any] | None) -> str:
    """Return a stable non-empty avatar seed for a user record (backwards-compatible with legacy snapshots)."""
    if not raw:
        return ""
    seed = str(raw.get("avatarSeed") or "").strip()
    if seed:
        return seed
    return str(raw.get("id") or "")


def user_avatar_url(raw: dict[str, Any] | None) -> str | None:
    """Derive cache-busted relative avatar URL from stored ``avatarRev`` metadata."""
    if not raw:
        return None
    uid = str(raw.get("id") or "").strip()
    rev = str(raw.get("avatarRev") or "").strip()
    if not uid or not rev:
        return None
    return f"/api/v1/users/{quote(uid, safe='')}/avatar?v={quote(rev, safe='')}"


def _safe_segment(raw: str, fallback: str) -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", str(raw or "").strip()).strip("._")
    return (cleaned or fallback)[:80]


def _resolve_disk_root() -> Path | None:
    explicit_dir = os.environ.get("WHARTTEST_STORAGE_DIR", "").strip()
    if explicit_dir:
        return Path(explicit_dir).expanduser().resolve() / "user-avatars"
    mem_flag = os.environ.get("WHARTTEST_MEMORY_ONLY", "").strip().lower()
    if mem_flag in ("1", "true", "yes", "on"):
        return None
    return Path(resolve_default_data_directory()).resolve() / "user-avatars"


def _tenant_dir(root: Path, tenant_id: str) -> Path:
    t_seg = _safe_segment(tenant_id, "t-1")
    target = (root / t_seg).resolve()
    if not target.is_relative_to(root):
        raise ServiceError("invalid_avatar", "头像存储路径无效", http_status=400)
    return target


def detect_avatar_media_type(raw_bytes: bytes, declared_content_type: str | None = None) -> str:
    """Validate avatar size and raster magic bytes, returning canonical MIME type."""
    if not raw_bytes:
        raise ServiceError("invalid_avatar", "头像文件不能为空", http_status=400)
    if len(raw_bytes) > MAX_USER_AVATAR_BYTES:
        raise ServiceError("avatar_too_large", "头像图片大小不能超过 2 MB", http_status=400)

    detected: str | None = None
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        detected = "image/png"
    elif raw_bytes.startswith(b"\xff\xd8\xff"):
        detected = "image/jpeg"
    elif raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        detected = "image/gif"
    elif len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        detected = "image/webp"

    if detected is None:
        raise ServiceError(
            "invalid_avatar_type",
            "仅支持 PNG、JPEG、WebP 或 GIF 格式的图片",
            http_status=400,
        )

    declared = (declared_content_type or "").split(";", 1)[0].strip().lower()
    if declared == "image/jpg":
        declared = "image/jpeg"
    if declared and declared != "application/octet-stream":
        if declared not in _MEDIA_TYPE_TO_EXT:
            raise ServiceError(
                "invalid_avatar_type",
                "仅支持 PNG、JPEG、WebP 或 GIF 格式的图片",
                http_status=400,
            )
        if declared != detected:
            raise ServiceError(
                "invalid_avatar_type",
                "图片内容与声明的格式不匹配",
                http_status=400,
            )

    return detected


def _remove_disk_files(t_dir: Path, user_seg: str) -> None:
    if not t_dir.is_dir():
        return
    for ext in _EXT_TO_MEDIA_TYPE:
        cand = (t_dir / f"{user_seg}{ext}").resolve()
        if cand.is_relative_to(t_dir) and cand.is_file() and not cand.is_symlink():
            try:
                cand.unlink()
            except OSError:
                pass


_DISK_WRITE_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_DISK_WRITE_LOCKS_GUARD = threading.Lock()


def _disk_write_lock(tenant_seg: str, user_seg: str) -> threading.Lock:
    """Return the per-(tenant, user) mutex serializing avatar replace + stale cleanup.

    Without it, one writer's stale-extension cleanup can unlink another writer's
    freshly replaced file (both requests succeed yet no avatar remains on disk).
    """
    key = (tenant_seg, user_seg)
    with _DISK_WRITE_LOCKS_GUARD:
        lock = _DISK_WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DISK_WRITE_LOCKS[key] = lock
        return lock


def write_user_avatar(
    service: object,
    *,
    tenant_id: str,
    user_id: str,
    media_type: str,
    raw_bytes: bytes,
) -> None:
    """Persist user avatar bytes atomically, replacing any previous extension."""
    ext = _MEDIA_TYPE_TO_EXT.get(media_type)
    if ext is None:
        raise ServiceError(
            "invalid_avatar_type",
            "仅支持 PNG、JPEG、WebP 或 GIF 格式的图片",
            http_status=400,
        )
    user_seg = _safe_segment(user_id, "user")
    root = _resolve_disk_root()
    if root is not None:
        t_dir = _tenant_dir(root, tenant_id)
        t_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{user_seg}{ext}"
        file_path = (t_dir / fname).resolve()
        if not file_path.is_relative_to(t_dir):
            raise ServiceError("invalid_avatar", "头像存储路径无效", http_status=400)
        # 同一 (tenant, user) 的「替换 + 清理旧扩展名」收口为原子区，锁内清理不会
        # 误删并发写入刚落盘的新文件。
        with _disk_write_lock(_safe_segment(tenant_id, "t-1"), user_seg):
            # 临时名必须含 uuid：仅 pid 时同进程多线程共用同一路径，交错会互踩。
            tmp_path = t_dir / f".{fname}.{os.getpid()}.{uuid4().hex}.tmp"
            try:
                tmp_path.write_bytes(raw_bytes)
                os.replace(tmp_path, file_path)
                for other_ext in _EXT_TO_MEDIA_TYPE:
                    if other_ext == ext:
                        continue
                    stale = (t_dir / f"{user_seg}{other_ext}").resolve()
                    if stale.is_relative_to(t_dir) and stale.is_file() and not stale.is_symlink():
                        try:
                            stale.unlink()
                        except OSError:
                            pass
            finally:
                tmp_path.unlink(missing_ok=True)
        return

    key = (_safe_segment(tenant_id, "t-1"), user_seg)
    with _EPHEMERAL_LOCK:
        bucket = _EPHEMERAL_AVATARS.get(service)
        if bucket is None:
            bucket = OrderedDict()
            _EPHEMERAL_AVATARS[service] = bucket
        bucket[key] = (media_type, raw_bytes)
        bucket.move_to_end(key)
        total = sum(len(v[1]) for v in bucket.values())
        while total > MAX_EPHEMERAL_AVATARS_BYTES and len(bucket) > 1:
            _, evicted = bucket.popitem(last=False)
            total -= len(evicted[1])


def read_user_avatar(
    service: object,
    *,
    tenant_id: str,
    user_id: str,
) -> tuple[str, bytes] | None:
    """Read stored avatar bytes and MIME type for ``(tenant_id, user_id)``."""
    user_seg = _safe_segment(user_id, "")
    if not user_seg:
        return None
    root = _resolve_disk_root()
    if root is not None:
        t_dir = _tenant_dir(root, tenant_id)
        if t_dir.is_dir():
            for ext, mtype in _EXT_TO_MEDIA_TYPE.items():
                cand = (t_dir / f"{user_seg}{ext}").resolve()
                if cand.is_relative_to(t_dir) and cand.is_file() and not cand.is_symlink():
                    return mtype, cand.read_bytes()
        return None

    key = (_safe_segment(tenant_id, "t-1"), user_seg)
    with _EPHEMERAL_LOCK:
        bucket = _EPHEMERAL_AVATARS.get(service)
        if bucket is None:
            return None
        return bucket.get(key)


def delete_user_avatar(
    service: object,
    *,
    tenant_id: str,
    user_id: str,
) -> None:
    """Remove any stored avatar bytes for ``(tenant_id, user_id)``."""
    user_seg = _safe_segment(user_id, "")
    if not user_seg:
        return
    root = _resolve_disk_root()
    if root is not None:
        t_dir = _tenant_dir(root, tenant_id)
        _remove_disk_files(t_dir, user_seg)
        return

    key = (_safe_segment(tenant_id, "t-1"), user_seg)
    with _EPHEMERAL_LOCK:
        bucket = _EPHEMERAL_AVATARS.get(service)
        if bucket is not None:
            bucket.pop(key, None)
