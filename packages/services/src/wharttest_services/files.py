"""Unified base-platform file store (metadata in PostgreSQL, bytes under storage dir).

The base file service is the single owner of uploaded plugin / chat / UI-automation files:

- metadata rows live in ``core_files`` (created idempotently by ``CORE_SCHEMA_DDL``; never
  included in L1 pickle snapshots);
- bytes are written atomically to ``<data dir>/files/<tenant>/<file id>`` and never stored in
  JSON snapshots or responses (callers stream/download bytes explicitly);
- explicit memory-only runs (``WHARTTEST_MEMORY_ONLY=1`` / ``database_url=':memory:'``) keep
  both metadata and bytes in-process so tests never touch ``./data/``;
- when PostgreSQL is configured but unreachable, operations fail closed with
  ``ServiceError("file_store_unavailable", ..., 503)`` instead of silently falling back to memory.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from wharttest_contracts import ServiceError
from wharttest_contracts.auth import resolve_default_data_directory

from .pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.files")

FILES_TABLE = "core_files"
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_FILENAME_CHARS = 200
MAX_CONTENT_TYPE_CHARS = 120
MAX_PURPOSE_CHARS = 40
MAX_LIST_LIMIT = 500
_PG_CONNECT_TIMEOUT = 5.0
_PG_STATEMENT_TIMEOUT_MS = 5000

_COLUMNS: tuple[str, ...] = (
    "id",
    "tenant_id",
    "project_id",
    "owner_user_id",
    "purpose",
    "filename",
    "content_type",
    "size",
    "sha256",
    "storage_path",
    "created_at",
)

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CONTENT_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}$")
_PURPOSE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _safe_segment(raw: str, fallback: str) -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", str(raw or "").strip()).strip("._")
    return (cleaned or fallback)[:80]


def clean_filename(raw: Any) -> str:
    """Basename-only display filename; control characters / path tricks are stripped."""
    text = str(raw or "").strip().replace("\\", "/")
    text = text.rsplit("/", 1)[-1]
    text = "".join(ch for ch in text if ch.isprintable() and ch not in '<>:"|?*')
    text = " ".join(text.split()).strip(" .")
    return text[:MAX_FILENAME_CHARS] or "file"


def clean_content_type(raw: Any) -> str:
    essence = str(raw or "").split(";", 1)[0].strip().lower()
    if essence == "image/jpg":
        essence = "image/jpeg"
    if essence and len(essence) <= MAX_CONTENT_TYPE_CHARS and _CONTENT_TYPE_RE.match(essence):
        return essence
    return "application/octet-stream"


def clean_purpose(raw: Any, default: str = "general") -> str:
    value = str(raw or "").strip()
    if value and _PURPOSE_RE.match(value) and len(value) <= MAX_PURPOSE_CHARS:
        return value
    return default


class CoreFileService:
    """Project/user-scoped binary file store backed by ``core_files`` + disk storage."""

    def __init__(self, *, root: str | os.PathLike[str] | None = None) -> None:
        self._explicit_root = str(root) if root is not None else None
        self._dsn: str | None = None
        self._pg_error: str | None = None
        self._lock = threading.RLock()
        self._mem_files: dict[str, tuple[dict[str, Any], bytes]] = {}

    # ---------- wiring ----------

    @property
    def memory_only(self) -> bool:
        return self._dsn is None and self._pg_error is None

    def bind_persistence(self, persistence: Any) -> None:
        self._pg_error = None
        with self._lock:
            self._mem_files.clear()
            if getattr(persistence, "memory_only", False):
                self._dsn = None
                return
            dsn = getattr(persistence, "dsn", None)
            if isinstance(dsn, str) and dsn.strip():
                self._dsn = dsn.strip()
                return
            self._dsn = None
            self._pg_error = str(
                getattr(persistence, "error", None) or "PostgreSQL 持久化未就绪"
            )

    def close(self) -> None:
        return None

    def reset(self) -> None:
        with self._lock:
            self._mem_files.clear()

    def _root_dir(self) -> Path:
        if self._explicit_root:
            return Path(self._explicit_root).expanduser().resolve()
        return (Path(resolve_default_data_directory()).resolve() / "files")

    def _require_pg(self) -> PostgresWireConnection | PostgresWireConnection:
        if self._pg_error:
            raise ServiceError(
                "file_store_unavailable",
                "文件存储服务不可用，请稍后重试。",
                http_status=503,
            )
        if not self._dsn:
            raise RuntimeError("file store is in memory mode")
        return PostgresWireConnection(self._dsn, timeout=_PG_CONNECT_TIMEOUT)

    @staticmethod
    def _wrap_pg_error(exc: BaseException) -> ServiceError:
        logger.warning("文件存储 PostgreSQL 操作失败：%s: %s", type(exc).__name__, str(exc)[:200])
        return ServiceError(
            "file_store_unavailable",
            "文件存储服务暂不可用，请稍后重试。",
            http_status=503,
        )

    @staticmethod
    def public_meta(row: dict[str, Any]) -> dict[str, Any]:
        file_id = str(row.get("id") or "")
        return {
            "id": file_id,
            "projectId": str(row.get("project_id") or ""),
            "ownerUserId": str(row.get("owner_user_id") or ""),
            "purpose": str(row.get("purpose") or ""),
            "filename": str(row.get("filename") or "file"),
            "contentType": str(row.get("content_type") or "application/octet-stream"),
            "size": int(row.get("size") or 0),
            "sha256": str(row.get("sha256") or ""),
            "createdAt": str(row.get("created_at") or ""),
            "url": f"/api/v1/files/{file_id}/content",
        }

    # ---------- disk helpers ----------

    def _disk_target(self, storage_path: str) -> Path:
        root = self._root_dir()
        candidate = (root / str(storage_path or "")).resolve()
        if candidate == root or not candidate.is_relative_to(root):
            raise ServiceError("file_path_invalid", "文件存储路径无效。", http_status=500)
        return candidate

    def _write_disk(self, storage_path: str, content: bytes) -> None:
        target = self._disk_target(storage_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".{target.name}.{secrets.token_hex(6)}.tmp"
        try:
            with open(tmp, "wb") as sink:
                sink.write(content)
                sink.flush()
                try:
                    os.fsync(sink.fileno())
                except OSError:
                    pass
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _read_disk(self, storage_path: str) -> bytes | None:
        try:
            target = self._disk_target(storage_path)
        except ServiceError:
            return None
        try:
            if not target.is_file() or target.is_symlink():
                return None
            return target.read_bytes()
        except OSError:
            return None

    def _remove_disk(self, storage_path: str) -> None:
        try:
            target = self._disk_target(storage_path)
            if target.is_file() and not target.is_symlink():
                target.unlink()
        except (OSError, ServiceError):
            pass

    # ---------- store operations ----------

    def put_bytes(
        self,
        *,
        tenant_id: str,
        project_id: str = "",
        owner_user_id: str = "",
        purpose: str = "general",
        filename: str = "file",
        content_type: str = "application/octet-stream",
        content: bytes,
    ) -> dict[str, Any]:
        if not isinstance(content, (bytes, bytearray)):
            raise ServiceError("invalid_input", "文件内容格式无效。", http_status=400)
        data = bytes(content)
        if not data:
            raise ServiceError("empty_file", "文件内容不能为空。", http_status=400)
        if len(data) > MAX_FILE_BYTES:
            raise ServiceError(
                "file_too_large",
                f"文件大小不能超过 {MAX_FILE_BYTES // (1024 * 1024)} MB。",
                http_status=413,
            )
        tenant = str(tenant_id or "").strip()[:80] or "t-1"
        project = str(project_id or "").strip()[:80]
        owner = str(owner_user_id or "").strip()[:80]
        clean_name = clean_filename(filename)
        mime = clean_content_type(content_type)
        purpose_value = clean_purpose(purpose)
        file_id = f"fl-{secrets.token_hex(12)}"
        record = {
            "id": file_id,
            "tenant_id": tenant,
            "project_id": project,
            "owner_user_id": owner,
            "purpose": purpose_value,
            "filename": clean_name,
            "content_type": mime,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "storage_path": f"{_safe_segment(tenant, 't-1')}/{file_id}",
            "created_at": _now_iso(),
        }
        if self._pg_error:
            raise ServiceError(
                "file_store_unavailable",
                "文件存储服务不可用，请稍后重试。",
                http_status=503,
            )
        if not self._dsn:
            with self._lock:
                self._mem_files[file_id] = (dict(record), data)
            return self.public_meta(record)
        try:
            self._write_disk(record["storage_path"], data)
        except OSError as exc:
            logger.warning("写入文件内容失败：%s: %s", type(exc).__name__, str(exc)[:200])
            raise ServiceError(
                "file_store_unavailable",
                "文件存储服务暂不可用，请稍后重试。",
                http_status=503,
            ) from exc
        placeholders = ",".join("?" for _ in _COLUMNS)
        sql = (
            f"INSERT INTO {FILES_TABLE} ({','.join(_COLUMNS)}) VALUES ({placeholders})"
        )
        try:
            with self._require_pg() as conn:
                conn.execute(
                    f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}"
                )
                conn.execute(sql, tuple(record[col] for col in _COLUMNS))
        except Exception as exc:  # noqa: BLE001 - every PG failure maps to a stable 503
            self._remove_disk(record["storage_path"])
            raise self._wrap_pg_error(exc) from exc
        return self.public_meta(record)

    def _fetch_row(self, tenant_id: str, file_id: str) -> dict[str, Any] | None:
        if self._pg_error:
            raise ServiceError(
                "file_store_unavailable",
                "文件存储服务不可用，请稍后重试。",
                http_status=503,
            )
        if not self._dsn:
            with self._lock:
                entry = self._mem_files.get(file_id)
                row = dict(entry[0]) if entry is not None else None
            if row is None or str(row.get("tenant_id") or "") != tenant_id:
                return None
            return row
        sql = f"SELECT {','.join(_COLUMNS)} FROM {FILES_TABLE} WHERE id = ? AND tenant_id = ?"
        try:
            with self._require_pg() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(sql, (file_id, tenant_id))
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_pg_error(exc) from exc
        return dict(rows[0]) if rows else None

    def get_meta(self, file_id: str, *, tenant_id: str) -> dict[str, Any] | None:
        clean_id = str(file_id or "").strip()
        if not clean_id or len(clean_id) > 100:
            return None
        row = self._fetch_row(str(tenant_id or "").strip() or "t-1", clean_id)
        return self.public_meta(row) if row is not None else None

    def read_file(self, file_id: str, *, tenant_id: str) -> tuple[dict[str, Any], bytes] | None:
        clean_id = str(file_id or "").strip()
        if not clean_id or len(clean_id) > 100:
            return None
        row = self._fetch_row(str(tenant_id or "").strip() or "t-1", clean_id)
        if row is None:
            return None
        if not self._dsn:
            with self._lock:
                entry = self._mem_files.get(clean_id)
            if entry is None:
                return None
            return self.public_meta(row), bytes(entry[1])
        data = self._read_disk(str(row.get("storage_path") or ""))
        if data is None:
            raise ServiceError("file_not_found", "文件内容不存在或已被删除。", http_status=404)
        return self.public_meta(row), data

    def delete_file(self, file_id: str, *, tenant_id: str) -> dict[str, Any] | None:
        clean_id = str(file_id or "").strip()
        if not clean_id or len(clean_id) > 100:
            return None
        tenant = str(tenant_id or "").strip() or "t-1"
        row = self._fetch_row(tenant, clean_id)
        if row is None:
            return None
        if not self._dsn:
            with self._lock:
                entry = self._mem_files.pop(clean_id, None)
            return self.public_meta(row) if entry is not None else None
        try:
            with self._require_pg() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                deleted = conn.execute(
                    f"DELETE FROM {FILES_TABLE} WHERE id = ? AND tenant_id = ? RETURNING id",
                    (clean_id, tenant),
                )
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_pg_error(exc) from exc
        if not deleted:
            return None
        self._remove_disk(str(row.get("storage_path") or ""))
        return self.public_meta(row)

    def list_files(
        self,
        *,
        tenant_id: str,
        project_id: str | None = None,
        owner_user_id: str | None = None,
        purpose: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        tenant = str(tenant_id or "").strip() or "t-1"
        capped = max(1, min(MAX_LIST_LIMIT, int(limit or 200)))
        if self._pg_error:
            raise ServiceError(
                "file_store_unavailable",
                "文件存储服务不可用，请稍后重试。",
                http_status=503,
            )
        if not self._dsn:
            with self._lock:
                rows = [dict(entry[0]) for entry in self._mem_files.values()]
            out = [row for row in rows if str(row.get("tenant_id") or "") == tenant]
            if project_id is not None:
                out = [row for row in out if str(row.get("project_id") or "") == project_id]
            if owner_user_id is not None:
                out = [row for row in out if str(row.get("owner_user_id") or "") == owner_user_id]
            if purpose is not None:
                out = [row for row in out if str(row.get("purpose") or "") == purpose]
            out.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
            return [self.public_meta(row) for row in out[:capped]]
        clauses = ["tenant_id = ?"]
        params: list[Any] = [tenant]
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(str(project_id))
        if owner_user_id is not None:
            clauses.append("owner_user_id = ?")
            params.append(str(owner_user_id))
        if purpose is not None:
            clauses.append("purpose = ?")
            params.append(clean_purpose(purpose))
        sql = (
            f"SELECT {','.join(_COLUMNS)} FROM {FILES_TABLE} WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC LIMIT ?"
        )
        params.append(capped)
        try:
            with self._require_pg() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(sql, tuple(params))
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_pg_error(exc) from exc
        return [self.public_meta(dict(row)) for row in rows]

    def status(self) -> dict[str, Any]:
        return {
            "backend": "postgresql" if self._dsn else "memory",
            "available": self._pg_error is None,
            "storageDir": str(self._root_dir()) if self._dsn else "",
        }
