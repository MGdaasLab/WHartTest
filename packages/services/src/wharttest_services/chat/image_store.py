"""Externalized chat image binary storage so base64 blobs never bloat sessions, SSE, or L1 snapshots."""

from __future__ import annotations

import base64
import logging
import os
import re
import shutil
import threading
import weakref
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from wharttest_contracts import ServiceError
from wharttest_contracts.auth import resolve_default_data_directory

from .common import (
    _CHAT_IMAGE_DATA_URL_RE,
    _has_valid_image_magic,
    canonicalize_chat_image_id,
    is_canonical_chat_image_id,
)

logger = logging.getLogger(__name__)
MAX_SESSION_IMAGES_TOTAL_BYTES = 64 * 1024 * 1024
MAX_EPHEMERAL_STORE_BYTES = 64 * 1024 * 1024

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MEDIA_TYPE_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_EXT_TO_MEDIA_TYPE: dict[str, str] = {v: k for k, v in _MEDIA_TYPE_TO_EXT.items()}

# Ephemeral fallback for pure `WHARTTEST_MEMORY_ONLY=1` tests without `WHARTTEST_STORAGE_DIR`:
# kept outside `CoreChatService.__dict__` so L1 pickle snapshots never include binary image data
# and tests never pollute the repository's `./data/storage` directory.
_EPHEMERAL_LOCK = threading.Lock()
_EPHEMERAL_IMAGES: weakref.WeakKeyDictionary[
    object, OrderedDict[tuple[str, str, str], tuple[str, bytes]]
] = weakref.WeakKeyDictionary()


def _safe_segment(raw: str, fallback: str) -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", str(raw or "").strip()).strip("._")
    return (cleaned or fallback)[:80]


def _resolve_disk_root() -> Path | None:
    explicit_dir = os.environ.get("WHARTTEST_STORAGE_DIR", "").strip()
    if explicit_dir:
        return Path(explicit_dir).expanduser().resolve() / "chat-images"
    mem_flag = os.environ.get("WHARTTEST_MEMORY_ONLY", "").strip().lower()
    if mem_flag in ("1", "true", "yes", "on"):
        return None
    return Path(resolve_default_data_directory()).resolve() / "chat-images"


def _session_dir(root: Path, tenant_id: str, session_id: str) -> Path:
    t_seg = _safe_segment(tenant_id, "t-1")
    s_seg = _safe_segment(session_id, "session")
    target = (root / t_seg / s_seg).resolve()
    if not target.is_relative_to(root):
        raise ServiceError("invalid_chat_images", "图片存储路径无效", http_status=400)
    return target


def _write_blob(
    service: object,
    *,
    tenant_id: str,
    session_id: str,
    image_id: str,
    media_type: str,
    raw_bytes: bytes,
) -> None:
    ext = _MEDIA_TYPE_TO_EXT.get(media_type, ".bin")
    root = _resolve_disk_root()
    if root is not None:
        s_dir = _session_dir(root, tenant_id, session_id)
        s_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{_safe_segment(image_id, 'img')}{ext}"
        file_path = (s_dir / fname).resolve()
        if not file_path.is_relative_to(s_dir):
            raise ServiceError("invalid_chat_images", "图片标识不合法", http_status=400)
        tmp_path = s_dir / f".{fname}.tmp"
        tmp_path.write_bytes(raw_bytes)
        os.replace(tmp_path, file_path)
        return

    key = (_safe_segment(tenant_id, "t-1"), _safe_segment(session_id, "session"), _safe_segment(image_id, "img"))
    with _EPHEMERAL_LOCK:
        bucket = _EPHEMERAL_IMAGES.get(service)
        if bucket is None:
            bucket = OrderedDict()
            _EPHEMERAL_IMAGES[service] = bucket
        bucket[key] = (media_type, raw_bytes)
        bucket.move_to_end(key)
        total = sum(len(v[1]) for v in bucket.values())
        while total > MAX_EPHEMERAL_STORE_BYTES and len(bucket) > 1:
            _, evicted = bucket.popitem(last=False)
            total -= len(evicted[1])


def _read_blob(
    service: object,
    *,
    tenant_id: str,
    session_id: str,
    image_id: str,
    allow_legacy_segment: bool = False,
) -> tuple[str, bytes] | None:
    raw_id = str(image_id or "").strip()
    if not raw_id or raw_id in {".", ".."}:
        return None
    if is_canonical_chat_image_id(raw_id):
        candidate_stems = [raw_id]
    elif allow_legacy_segment:
        canon = canonicalize_chat_image_id(raw_id)
        legacy_seg = _safe_segment(raw_id, "")
        candidate_stems = [s for s in dict.fromkeys([canon, legacy_seg]) if s]
    else:
        return None

    root = _resolve_disk_root()
    if root is not None:
        s_dir = _session_dir(root, tenant_id, session_id)
        if s_dir.is_dir():
            for stem in candidate_stems:
                for ext, mtype in _EXT_TO_MEDIA_TYPE.items():
                    cand = (s_dir / f"{stem}{ext}").resolve()
                    if cand.is_relative_to(s_dir) and cand.is_file() and not cand.is_symlink():
                        return mtype, cand.read_bytes()
    t_seg = _safe_segment(tenant_id, "t-1")
    s_seg = _safe_segment(session_id, "session")
    with _EPHEMERAL_LOCK:
        bucket = _EPHEMERAL_IMAGES.get(service)
        if bucket is not None:
            for stem in candidate_stems:
                key = (t_seg, s_seg, stem)
                if key in bucket:
                    return bucket[key]
    return None


def _quote_url_segment(segment: str) -> str:
    encoded = quote(str(segment), safe="")
    if encoded in {".", ".."} or encoded.startswith(".") or encoded.endswith("."):
        encoded = encoded.replace(".", "%2E")
    return encoded


def build_chat_image_url(session_id: str, image_id: str) -> str:
    return (
        f"/api/v1/chat/sessions/{_quote_url_segment(session_id)}"
        f"/images/{_quote_url_segment(image_id)}"
    )


def session_stored_image_bytes(messages: list[dict[str, Any]]) -> int:
    total = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        imgs = msg.get("images")
        if not isinstance(imgs, list):
            continue
        for item in imgs:
            if isinstance(item, dict):
                raw_b = item.get("bytes")
                if isinstance(raw_b, int) and not isinstance(raw_b, bool) and raw_b > 0:
                    total += raw_b
    return total


def store_session_images(
    service: object,
    *,
    tenant_id: str | None,
    session_id: str,
    existing_messages: list[dict[str, Any]],
    parsed_images: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Persist validated image bytes externally and return `(lightweight_refs, hydrated_turn_images)`."""
    if not parsed_images:
        return [], []
    eff_tenant = str(tenant_id or "t-1").strip() or "t-1"
    existing_total = session_stored_image_bytes(existing_messages)
    added_total = sum(int(item["bytes"]) for item in parsed_images)
    if existing_total + added_total > MAX_SESSION_IMAGES_TOTAL_BYTES:
        raise ServiceError(
            "session_image_quota_exceeded",
            f"当前会话累计图片总大小不能超过 {MAX_SESSION_IMAGES_TOTAL_BYTES // (1024 * 1024)} MB，请新建对话后再发送图片",
            http_status=400,
        )

    used_ids: set[str] = set()
    used_segments: set[str] = set()
    for msg in existing_messages:
        if not isinstance(msg, dict):
            continue
        imgs = msg.get("images")
        if not isinstance(imgs, list):
            continue
        for ex_item in imgs:
            if isinstance(ex_item, dict):
                ex_id = str(ex_item.get("id") or "").strip()
                if ex_id:
                    used_ids.add(ex_id)
                    used_segments.add(_safe_segment(ex_id, "img"))

    refs: list[dict[str, Any]] = []
    turn_imgs: list[dict[str, Any]] = []
    for item in parsed_images:
        img_id = canonicalize_chat_image_id(item.get("id")) or f"img-{uuid4().hex[:10]}"
        while img_id in used_ids or _safe_segment(img_id, "img") in used_segments:
            img_id = f"{img_id[:36]}-{uuid4().hex[:6]}"
        used_ids.add(img_id)
        used_segments.add(_safe_segment(img_id, "img"))
        media_type = str(item["mediaType"])
        raw_bytes: bytes = item["rawBytes"]
        name = str(item["name"])
        url = build_chat_image_url(session_id, img_id)
        _write_blob(
            service,
            tenant_id=eff_tenant,
            session_id=session_id,
            image_id=img_id,
            media_type=media_type,
            raw_bytes=raw_bytes,
        )
        ref = {
            "id": img_id,
            "name": name,
            "mediaType": media_type,
            "bytes": len(raw_bytes),
            "url": url,
        }
        refs.append(ref)
        turn_imgs.append({**ref, "dataUrl": str(item["dataUrl"])})
    return refs, turn_imgs


def hydrate_history_images(
    service: object,
    *,
    tenant_id: str | None,
    session_id: str,
    raw_images: list[Any],
    remaining_budget: int,
) -> tuple[list[dict[str, Any]], int]:
    """Hydrate `dataUrl` on demand for recent multimodal history turns within `remaining_budget` bytes."""
    eff_tenant = str(tenant_id or "t-1").strip() or "t-1"
    hydrated: list[dict[str, Any]] = []
    budget = remaining_budget
    for item in raw_images:
        if not isinstance(item, dict):
            continue
        inline_data_url = str(item.get("dataUrl") or "").strip()
        if inline_data_url.startswith("data:"):
            est = max(1, (len(inline_data_url) * 3) // 4)
            if est > budget:
                continue
            budget -= est
            hydrated.append(dict(item))
            continue
        img_id = str(item.get("id") or "").strip()
        if not img_id:
            continue
        loaded = _read_blob(
            service,
            tenant_id=eff_tenant,
            session_id=session_id,
            image_id=img_id,
            allow_legacy_segment=True,
        )
        if loaded is None:
            continue
        media_type, raw_bytes = loaded
        if len(raw_bytes) > budget:
            continue
        budget -= len(raw_bytes)
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        hydrated.append(
            {
                "id": img_id,
                "name": str(item.get("name") or img_id),
                "mediaType": media_type,
                "dataUrl": f"data:{media_type};base64,{b64}",
            }
        )
    return hydrated, budget


def _resolve_legacy_image_id(
    item: dict[str, Any],
    msg_idx: int,
    img_idx: int,
    seen_ids: set[str],
) -> str:
    base_id = canonicalize_chat_image_id(item.get("id")) or f"img-legacy-{msg_idx + 1}-{img_idx + 1}"
    img_id = base_id
    if img_id in seen_ids:
        suffix = f"-m{msg_idx + 1}-{img_idx + 1}"
        prefix_limit = max(1, 48 - len(suffix))
        prefix = base_id[:prefix_limit].rstrip("._-") or "img"
        img_id = f"{prefix}{suffix}"
        attempt = 2
        while img_id in seen_ids:
            numbered_suffix = f"{suffix}-{attempt}"
            num_prefix_limit = max(1, 48 - len(numbered_suffix))
            num_prefix = base_id[:num_prefix_limit].rstrip("._-") or "img"
            img_id = f"{num_prefix}{numbered_suffix}"
            attempt += 1
    seen_ids.add(img_id)
    return img_id


def _resolve_legacy_migration_tenant(
    sess: dict[str, Any],
    *,
    fallback_tenant_id: str | None = None,
    caller_user_id: str | None = None,
    owner_tenant_resolver: Callable[[str], str | None] | None = None,
) -> str | None:
    """Determine the safe storage/backfill tenant for legacy image migration.

    - Existing `sess['tenantId']` is always authoritative.
    - Unowned legacy sessions (empty `ownerUserId`, WHTEST-605) fall back to `fallback_tenant_id` or `'t-1'`.
    - Owned tenantless sessions (WHTEST-650) are only migrated/backfilled when the owner's tenant is
      confirmed via `owner_tenant_resolver` (matching caller tenant if provided) or when the caller IS
      the owner (`caller_user_id == ownerUserId`) with an explicit `fallback_tenant_id`.
      Cross-tenant/admin reads return `None` so inline `dataUrl` stays intact and `sess['tenantId']`
      is never hijacked.
    """
    existing_tenant = str(sess.get("tenantId") or "").strip()
    if existing_tenant:
        return existing_tenant
    sess_owner = str(sess.get("ownerUserId") or "").strip()
    if not sess_owner:
        return str(fallback_tenant_id or "t-1").strip() or "t-1"
    fallback = str(fallback_tenant_id or "").strip()
    if owner_tenant_resolver is not None:
        resolved = str(owner_tenant_resolver(sess_owner) or "").strip()
        if resolved:
            if not fallback or resolved == fallback:
                return resolved
            return None
    caller_uid = str(caller_user_id or "").strip()
    if caller_uid and caller_uid == sess_owner and fallback:
        return fallback
    return None


def read_session_image(
    service: object,
    *,
    tenant_id: str | None,
    session_id: str,
    image_id: str,
    messages: list[dict[str, Any]],
) -> tuple[str, bytes]:
    """Read raw binary bytes for an image attached to `session_id`, migrating legacy inline `dataUrl` if needed."""
    raw_id = str(image_id or "").strip()
    if not raw_id or raw_id in {".", ".."}:
        raise ServiceError("chat_image_not_found", f"图片附件 {image_id!r} 不存在", http_status=404)
    eff_tenant = str(tenant_id or "t-1").strip() or "t-1"
    recorded_in_messages = any(
        isinstance(msg, dict)
        and isinstance(msg.get("images"), list)
        and any(isinstance(it, dict) and str(it.get("id") or "") == raw_id for it in msg["images"])
        for msg in messages
    )
    loaded = _read_blob(
        service,
        tenant_id=eff_tenant,
        session_id=session_id,
        image_id=raw_id,
        allow_legacy_segment=recorded_in_messages,
    )
    if loaded is not None:
        return loaded

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        imgs = msg.get("images")
        if not isinstance(imgs, list):
            continue
        for item in imgs:
            if isinstance(item, dict) and str(item.get("id") or "") == raw_id:
                raw_url = str(item.get("dataUrl") or "").strip()
                m = _CHAT_IMAGE_DATA_URL_RE.match(raw_url)
                if m:
                    media_type = m.group(1).lower()
                    if media_type == "image/jpg":
                        media_type = "image/jpeg"
                    raw_bytes = base64.b64decode(re.sub(r"\s+", "", m.group(2)))
                    if _has_valid_image_magic(raw_bytes, media_type):
                        return media_type, raw_bytes
    raise ServiceError("chat_image_not_found", f"图片附件 {image_id!r} 不存在", http_status=404)


def migrate_legacy_message_images(
    service: object,
    sess: dict[str, Any],
    *,
    fallback_tenant_id: str | None = None,
    caller_user_id: str | None = None,
    owner_tenant_resolver: Callable[[str], str | None] | None = None,
) -> None:
    """Lazily externalize legacy inline `dataUrl` images when storage is healthy and verified.

    Safety invariants (WHTEST-601 / WHTEST-602 / WHTEST-605 / WHTEST-623 / WHTEST-650):
    - Never raise on storage `OSError` / permission errors during session reads.
    - Never delete `dataUrl` unless `_write_blob` succeeded AND `_read_blob` verified the exact
      byte length, so legacy SVG / corrupt / unwritable attachments never degrade to broken 404s.
    - Fallback IDs include `(msg_idx, img_idx)` with deterministic collision resolution so multi-message
      legacy images never overwrite one another.
    - Only backfill `sess["tenantId"]` when the target tenant is authoritative or verified against
      the session owner so cross-tenant reads never hijack ownership.
    """
    session_id = str(sess.get("id") or "").strip()
    if not session_id:
        return
    eff_tenant = _resolve_legacy_migration_tenant(
        sess,
        fallback_tenant_id=fallback_tenant_id,
        caller_user_id=caller_user_id,
        owner_tenant_resolver=owner_tenant_resolver,
    )
    if eff_tenant is None:
        return
    messages = sess.get("messages")
    if not isinstance(messages, list):
        return
    seen_ids: set[str] = set()
    migrated_any = False
    for msg_idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        imgs = msg.get("images")
        if not isinstance(imgs, list) or not imgs:
            continue
        cleaned_imgs: list[dict[str, Any]] = []
        for idx, item in enumerate(imgs):
            if not isinstance(item, dict):
                continue
            raw_item_id = str(item.get("id") or "").strip()
            img_id = _resolve_legacy_image_id(item, msg_idx, idx, seen_ids)
            media_type = str(item.get("mediaType") or "image/png").strip().lower()
            if media_type == "image/jpg":
                media_type = "image/jpeg"
            name = str(item.get("name") or f"image-{idx + 1}").strip()[:120]
            raw_url = str(item.get("dataUrl") or "").strip()
            byte_len = int(item.get("bytes") or 0) if isinstance(item.get("bytes"), int) else 0
            if not raw_url:
                preserved_id = raw_item_id or img_id
                cleaned_imgs.append(
                    {
                        "id": preserved_id,
                        "name": name,
                        "mediaType": media_type,
                        "bytes": byte_len,
                        "url": str(item.get("url") or build_chat_image_url(session_id, preserved_id)),
                    }
                )
                continue

            m = _CHAT_IMAGE_DATA_URL_RE.match(raw_url)
            if not m:
                # Unsupported legacy inline MIME (e.g. image/svg+xml): keep original dataUrl intact.
                preserved = dict(item)
                preserved.setdefault("id", img_id)
                preserved.setdefault("name", name)
                cleaned_imgs.append(preserved)
                continue

            m_type = m.group(1).lower()
            media_type = "image/jpeg" if m_type == "image/jpg" else m_type
            try:
                decoded = base64.b64decode(re.sub(r"\s+", "", m.group(2)), validate=True)
            except Exception:  # noqa: BLE001 - 损坏 base64 保留原始项不丢弃
                decoded = b""

            if not decoded or not _has_valid_image_magic(decoded, media_type):
                preserved = dict(item)
                preserved.setdefault("id", img_id)
                preserved.setdefault("name", name)
                cleaned_imgs.append(preserved)
                continue

            migrated_ok = False
            try:
                _write_blob(
                    service,
                    tenant_id=eff_tenant,
                    session_id=session_id,
                    image_id=img_id,
                    media_type=media_type,
                    raw_bytes=decoded,
                )
                verified = _read_blob(
                    service,
                    tenant_id=eff_tenant,
                    session_id=session_id,
                    image_id=img_id,
                )
                migrated_ok = verified is not None and len(verified[1]) == len(decoded)
            except (OSError, ServiceError) as exc:
                logger.warning(
                    "外置迁移历史会话图片失败，已保留内联 dataUrl（session=%s, image=%s, err=%s）",
                    session_id,
                    img_id,
                    type(exc).__name__,
                )
                migrated_ok = False

            if migrated_ok:
                migrated_any = True
                resolved_url = (
                    str(item["url"])
                    if raw_item_id == img_id and item.get("url")
                    else build_chat_image_url(session_id, img_id)
                )
                cleaned_imgs.append(
                    {
                        "id": img_id,
                        "name": name,
                        "mediaType": media_type,
                        "bytes": len(decoded),
                        "url": resolved_url,
                    }
                )
            else:
                preserved = dict(item)
                preserved.setdefault("id", img_id)
                preserved.setdefault("name", name)
                cleaned_imgs.append(preserved)
        msg["images"] = cleaned_imgs
    if migrated_any and not str(sess.get("tenantId") or "").strip():
        sess["tenantId"] = eff_tenant


def hydrate_message_images_in_place(
    service: object,
    msg: dict[str, Any],
    *,
    tenant_id: str | None,
    session_id: str,
) -> None:
    """Populate `dataUrl` on a detached message copy for external/legacy clients (`includeImageData`)."""
    imgs = msg.get("images")
    if not isinstance(imgs, list) or not imgs:
        return
    eff_tenant = str(tenant_id or "t-1").strip() or "t-1"
    for item in imgs:
        if not isinstance(item, dict) or item.get("dataUrl"):
            continue
        img_id = str(item.get("id") or "").strip()
        if not img_id:
            continue
        try:
            loaded = _read_blob(
                service,
                tenant_id=eff_tenant,
                session_id=session_id,
                image_id=img_id,
                allow_legacy_segment=True,
            )
        except OSError:
            loaded = None
        if loaded is not None:
            mtype, raw_bytes = loaded
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            item["dataUrl"] = f"data:{mtype};base64,{b64}"


def collect_legacy_image_migration_jobs(
    sessions: list[dict[str, Any]],
    *,
    fallback_tenant_id: str | None = None,
    caller_user_id: str | None = None,
    owner_tenant_resolver: Callable[[str], str | None] | None = None,
) -> list[tuple[str, str, str, str]]:
    """Collect `(eff_tenant, session_id, img_id, raw_data_url)` descriptors on the event loop."""
    jobs: list[tuple[str, str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for sess in sessions:
        session_id = str(sess.get("id") or "").strip()
        if not session_id:
            continue
        eff_tenant = _resolve_legacy_migration_tenant(
            sess,
            fallback_tenant_id=fallback_tenant_id,
            caller_user_id=caller_user_id,
            owner_tenant_resolver=owner_tenant_resolver,
        )
        if eff_tenant is None:
            continue
        messages = sess.get("messages")
        if not isinstance(messages, list):
            continue
        seen_ids: set[str] = set()
        for msg_idx, msg in enumerate(messages):
            if not isinstance(msg, dict):
                continue
            imgs = msg.get("images")
            if not isinstance(imgs, list):
                continue
            for idx, item in enumerate(imgs):
                if not isinstance(item, dict):
                    continue
                img_id = _resolve_legacy_image_id(item, msg_idx, idx, seen_ids)
                raw_url = str(item.get("dataUrl") or "").strip()
                if not raw_url or not _CHAT_IMAGE_DATA_URL_RE.match(raw_url):
                    continue
                key = (eff_tenant, session_id, img_id)
                if key not in seen:
                    seen.add(key)
                    jobs.append((eff_tenant, session_id, img_id, raw_url))
    return jobs


def prepare_legacy_image_migrations(
    service: object,
    jobs: list[tuple[str, str, str, str]],
) -> dict[tuple[str, str, str], tuple[str, int]]:
    """Worker-thread helper: persist & verify legacy inline blobs without touching session dicts."""
    migrated: dict[tuple[str, str, str], tuple[str, int]] = {}
    for eff_tenant, session_id, img_id, raw_url in jobs:
        m = _CHAT_IMAGE_DATA_URL_RE.match(raw_url)
        if not m:
            continue
        m_type = m.group(1).lower()
        media_type = "image/jpeg" if m_type == "image/jpg" else m_type
        try:
            decoded = base64.b64decode(re.sub(r"\s+", "", m.group(2)), validate=True)
        except Exception:  # noqa: BLE001 - 损坏 base64 保持内联不迁移
            continue
        if not decoded or not _has_valid_image_magic(decoded, media_type):
            continue
        try:
            _write_blob(
                service,
                tenant_id=eff_tenant,
                session_id=session_id,
                image_id=img_id,
                media_type=media_type,
                raw_bytes=decoded,
            )
            verified = _read_blob(
                service,
                tenant_id=eff_tenant,
                session_id=session_id,
                image_id=img_id,
            )
            if verified is not None and len(verified[1]) == len(decoded):
                migrated[(eff_tenant, session_id, img_id)] = (media_type, len(decoded))
        except (OSError, ServiceError) as exc:
            logger.warning(
                "外置迁移历史会话图片失败，已保留内联 dataUrl（session=%s, image=%s, err=%s）",
                session_id,
                img_id,
                type(exc).__name__,
            )
    return migrated


def apply_legacy_image_migrations_on_loop(
    sess: dict[str, Any],
    migrated: dict[tuple[str, str, str], tuple[str, int]],
    *,
    fallback_tenant_id: str | None = None,
    caller_user_id: str | None = None,
    owner_tenant_resolver: Callable[[str], str | None] | None = None,
) -> None:
    """Event-loop helper: apply verified image externalizations in-place without performing disk IO."""
    session_id = str(sess.get("id") or "").strip()
    if not session_id:
        return
    eff_tenant = _resolve_legacy_migration_tenant(
        sess,
        fallback_tenant_id=fallback_tenant_id,
        caller_user_id=caller_user_id,
        owner_tenant_resolver=owner_tenant_resolver,
    )
    if eff_tenant is None:
        return
    messages = sess.get("messages")
    if not isinstance(messages, list):
        return
    seen_ids: set[str] = set()
    migrated_any = False
    for msg_idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        imgs = msg.get("images")
        if not isinstance(imgs, list) or not imgs:
            continue
        cleaned_imgs: list[dict[str, Any]] = []
        for idx, item in enumerate(imgs):
            if not isinstance(item, dict):
                continue
            raw_item_id = str(item.get("id") or "").strip()
            img_id = _resolve_legacy_image_id(item, msg_idx, idx, seen_ids)
            media_type = str(item.get("mediaType") or "image/png").strip().lower()
            if media_type == "image/jpg":
                media_type = "image/jpeg"
            name = str(item.get("name") or f"image-{idx + 1}").strip()[:120]
            raw_url = str(item.get("dataUrl") or "").strip()
            byte_len = int(item.get("bytes") or 0) if isinstance(item.get("bytes"), int) else 0
            if not raw_url:
                preserved_id = raw_item_id or img_id
                cleaned_imgs.append(
                    {
                        "id": preserved_id,
                        "name": name,
                        "mediaType": media_type,
                        "bytes": byte_len,
                        "url": str(item.get("url") or build_chat_image_url(session_id, preserved_id)),
                    }
                )
                continue
            hit = migrated.get((eff_tenant, session_id, img_id))
            if hit is not None:
                migrated_any = True
                mig_media_type, mig_bytes = hit
                resolved_url = (
                    str(item["url"])
                    if raw_item_id == img_id and item.get("url")
                    else build_chat_image_url(session_id, img_id)
                )
                cleaned_imgs.append(
                    {
                        "id": img_id,
                        "name": name,
                        "mediaType": mig_media_type,
                        "bytes": mig_bytes,
                        "url": resolved_url,
                    }
                )
            else:
                preserved = dict(item)
                preserved.setdefault("id", img_id)
                preserved.setdefault("name", name)
                cleaned_imgs.append(preserved)
        msg["images"] = cleaned_imgs
    if migrated_any and not str(sess.get("tenantId") or "").strip():
        sess["tenantId"] = eff_tenant


def hydrate_sessions_list_in_place(
    service: object,
    items: list[dict[str, Any]],
    *,
    fallback_tenant_id: str | None = None,
) -> None:
    """Worker-thread helper: populate `dataUrl` across detached session copies."""
    for s_copy in items:
        hydrate_session_images_in_place(service, s_copy, fallback_tenant_id=fallback_tenant_id)


def hydrate_session_images_in_place(
    service: object,
    sess_copy: dict[str, Any],
    *,
    fallback_tenant_id: str | None = None,
) -> None:
    """Populate `dataUrl` across all messages of a detached session copy without mutating stored state."""
    session_id = str(sess_copy.get("id") or "").strip()
    if not session_id:
        return
    eff_tenant = str(sess_copy.get("tenantId") or fallback_tenant_id or "t-1").strip() or "t-1"
    messages = sess_copy.get("messages")
    if not isinstance(messages, list):
        return
    for msg in messages:
        if isinstance(msg, dict):
            hydrate_message_images_in_place(
                service, msg, tenant_id=eff_tenant, session_id=session_id
            )


def purge_session_images(
    service: object,
    *,
    tenant_id: str | None,
    session_id: str,
) -> None:
    eff_tenant = _safe_segment(str(tenant_id or "t-1"), "t-1")
    safe_sess = _safe_segment(session_id, "session")
    root = _resolve_disk_root()
    if root is not None:
        s_dir = _session_dir(root, eff_tenant, safe_sess)
        if s_dir.exists():
            shutil.rmtree(s_dir, ignore_errors=True)
    with _EPHEMERAL_LOCK:
        bucket = _EPHEMERAL_IMAGES.get(service)
        if bucket is not None:
            for k in [k for k in bucket if k[0] == eff_tenant and k[1] == safe_sess]:
                bucket.pop(k, None)
