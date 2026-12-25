"""Shared constants, YAML safe loader, and local plugin directory/meta.json helpers."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml
from wharttest_contracts import ServiceError

logger = logging.getLogger("wharttest_server.plugin_packages")

MAX_PLUGIN_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB default
MAX_PLUGIN_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MB default
MAX_PLUGIN_UPLOAD_BYTES_CAP = 1024 * 1024 * 1024  # 1 GB hard ceiling when overridden
MAX_MANIFEST_BYTES = 256 * 1024  # 256 KB
MAX_PLUGIN_PACKAGE_FILES = 2000
MAX_PLUGIN_ZIP_RATIO = 200  # 压缩后:解压后 超过该比例且解压总量 >10MB 视为解压炸弹
SUPPORTED_ARCHIVE_SUFFIXES = (".whl", ".zip", ".tar.gz", ".tgz")


def effective_max_plugin_upload_bytes() -> int:
    """Resolve upload byte limit (defaults to MAX_PLUGIN_UPLOAD_BYTES; supports WHARTTEST_MAX_PLUGIN_UPLOAD_MB)."""
    raw = os.environ.get("WHARTTEST_MAX_PLUGIN_UPLOAD_MB", "").strip()
    if not raw:
        return MAX_PLUGIN_UPLOAD_BYTES
    try:
        mb = int(raw)
    except ValueError:
        return MAX_PLUGIN_UPLOAD_BYTES
    if mb <= 0:
        return MAX_PLUGIN_UPLOAD_BYTES
    return max(MAX_PLUGIN_UPLOAD_BYTES, min(MAX_PLUGIN_UPLOAD_BYTES_CAP, mb * 1024 * 1024))

PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)+\Z")
VERSION_RE = re.compile(r"^\d+(\.\d+)*([-+][0-9A-Za-z.-]+)?\Z")
_EXP_RE = re.compile(r"^[0-9]{1,18}\Z")
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+\Z")
_B64_STD_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}\Z")
_B64_URL_PAD_RE = re.compile(r"^[A-Za-z0-9_-]+={0,2}\Z")

ALLOWED_STATIC_ASSET_EXTS = frozenset(
    {
        ".html",
        ".htm",
        ".js",
        ".mjs",
        ".css",
        ".svg",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".woff",
        ".woff2",
        ".json",
        ".ico",
        ".txt",
    }
)


class _NoAliasSafeLoader(yaml.SafeLoader):
    """YAML loader that forbids alias expansion to block alias bombs."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            event = self.get_event()
            raise yaml.YAMLError(
                f"YAML aliases (*{event.anchor}) are not allowed in plugin manifests"
            )
        return super().compose_node(parent, index)


def default_plugins_dir() -> Path:
    """Resolve the persistent plugin installation root (<storage>/plugins)."""
    from . import resolve_default_data_directory

    return Path(resolve_default_data_directory()) / "plugins"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def plugin_root_dir(plugins_root: Path, plugin_id: str) -> Path:
    if not PLUGIN_ID_RE.match(plugin_id):
        raise ServiceError(
            "offline_package_plugin_id_invalid",
            f"插件 ID {plugin_id!r} 不合法，需为反向域名形式",
            http_status=400,
        )
    return plugins_root / plugin_id


def plugin_version_dir(plugins_root: Path, plugin_id: str, version: str) -> Path:
    if not VERSION_RE.match(version):
        raise ServiceError(
            "offline_package_version_invalid",
            f"版本号 {version!r} 不合法",
            http_status=400,
        )
    return plugin_root_dir(plugins_root, plugin_id) / "versions" / version


def load_local_package_meta(plugins_root: Path, plugin_id: str) -> dict[str, Any] | None:
    if not PLUGIN_ID_RE.match(plugin_id):
        return None
    meta_path = plugins_root / plugin_id / "meta.json"
    if not meta_path.is_file():
        return None
    try:
        parsed = json.loads(meta_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:  # noqa: BLE001 - 损坏或不可读的本地 meta.json 视为缺失，交由上层复验关闭
        return None


def list_local_package_metas(plugins_root: Path) -> list[dict[str, Any]]:
    if not plugins_root.is_dir():
        return []
    metas: list[dict[str, Any]] = []
    for entry in sorted(plugins_root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        meta = load_local_package_meta(plugins_root, entry.name)
        if meta is not None:
            metas.append(meta)
    return metas


def update_local_package_meta(
    plugins_root: Path, plugin_id: str, **updates: Any
) -> dict[str, Any] | None:
    meta = load_local_package_meta(plugins_root, plugin_id)
    if meta is None:
        return None
    meta.update(updates)
    _atomic_write_json(plugins_root / plugin_id / "meta.json", meta)
    return meta


def remove_local_package_files(plugins_root: Path, plugin_id: str) -> None:
    target = plugin_root_dir(plugins_root, plugin_id)
    if target.exists():
        shutil.rmtree(target)
