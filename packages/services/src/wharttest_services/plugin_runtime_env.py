"""Isolated shared Python virtual environment service for T1 plugins (`<storage>/plugin-venv`).

Design guarantees:
- Host `.venv` is never mutated. Plugins run in `<storage>/plugin-venv`, created with
  `--system-site-packages` so host base packages are inherited read-only while custom
  admin-installed packages live exclusively under `<storage>/plugin-venv/.../site-packages`.
- Config (`plugin_runtime_env_config`) and job history (`plugin_runtime_env_jobs`) persist
  directly to PostgreSQL (fail-closed `503` when PG is configured and unreachable; in-memory
  only when `_dsn is None`). Never enters `DatabasePersistenceManager.SERVICE_NAMES` pickle.
- Package specs and mirror URLs are strictly validated; subprocesses run via
  `create_subprocess_exec` (never `shell=True`) with a minimal environment allowlist and
  an `asyncio.Lock` preventing overlapping mutations.
- Mirror credentials (`https://user:pass@host/simple` or secret query tokens) are encrypted at rest
  with AES-256-GCM (`SecretBox`), decrypted only in memory when invoking `uv`/`pip`, transparently
  migrated from legacy plaintext rows, and masked in API responses and logs.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import logging
import os
import re
import shutil
import site
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion
from wharttest_contracts import ServiceError
from wharttest_contracts.auth import resolve_default_data_directory

from .oplogs import CoreOperationLogService, _scrub_url_secrets, is_secret_url_param
from .pg_driver import PostgresWireConnection
from .project_config.secretbox import (
    SECRET_KEY_ENV,
    SecretBox,
    SecretKeyUnavailable,
    SecretUndecryptable,
    resolve_master_key,
)

logger = logging.getLogger("wharttest.runtime_env")

CONFIG_TABLE = "plugin_runtime_env_config"
JOBS_TABLE = "plugin_runtime_env_jobs"
CONFIG_ROW_ID = "default"

MAX_PACKAGES_PER_REQUEST = 20
MAX_SPEC_LEN = 160
MAX_URL_LEN = 500
MAX_JOB_LOG_CHARS = 32 * 1024
MAX_MEMORY_JOBS = 100
INIT_TIMEOUT_SECONDS = 120.0
# WHTEST-904：原 180 秒固定预算在慢网络 / 内网镜像下载大依赖包时被掐断（504），
# 默认放宽到 10 分钟，并允许运维经环境变量调整安装超时。
INSTALL_TIMEOUT_SECONDS = 600.0
UNINSTALL_TIMEOUT_SECONDS = 90.0
INSTALL_TIMEOUT_ENV = "WHARTTEST_PLUGIN_DEP_INSTALL_TIMEOUT_SECONDS"
_MAX_INSTALL_TIMEOUT_SECONDS = 7200.0

_PG_RETRY_BACKOFF_SECONDS = 30.0
_PG_CONNECT_TIMEOUT = 3.0
_PG_STATEMENT_TIMEOUT_MS = 5000

_is_infra_error = CoreOperationLogService._is_infra_error

_PROTECTED_PACKAGES: frozenset[str] = frozenset(
    {"pip", "setuptools", "wheel", "distribute", "packaging"}
)

# PEP 508 subset: distribution name + optional extras + optional version specifiers.
# Deliberately forbids flags (`-`), URLs (`://`, `@`), local paths (`/`, `..`), and shell chars.
_PKG_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?\Z")
_PKG_SPEC_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?)"
    r"(?:\[(?P<extras>[A-Za-z0-9._-]+(?:\s*,\s*[A-Za-z0-9._-]+)*)\])?"
    r"(?:\s*(?P<spec>(?:===|==|!=|<=|>=|~=|<|>)\s*[A-Za-z0-9._*+!-]+"
    r"(?:\s*,\s*(?:===|==|!=|<=|>=|~=|<|>)\s*[A-Za-z0-9._*+!-]+)*))?\Z"
)
_PEP503_NORMALIZE_RE = re.compile(r"[-_.]+")
_FORBIDDEN_SPEC_TOKENS: tuple[str, ...] = ("://", "@", "/", "\\", "..", ";", "&", "|", "`", "$", "\n", "\r", "\x00")
_SAFE_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def resolve_install_timeout_seconds() -> float:
    """依赖安装超时预算（WHTEST-904）。

    环境变量 ``WHARTTEST_PLUGIN_DEP_INSTALL_TIMEOUT_SECONDS`` 未设置、非数字或
    超出 ``(0, 7200]`` 秒范围时一律回落默认值（fail-safe，不因配置错误拒绝安装），
    仅记警告日志；调用点每次读取，无需在进程启动前固定。
    """
    raw = os.environ.get(INSTALL_TIMEOUT_ENV, "").strip()
    if not raw:
        return INSTALL_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "环境变量 %s 的值 %r 不是数字，沿用默认安装超时 %s 秒",
            INSTALL_TIMEOUT_ENV,
            raw,
            int(INSTALL_TIMEOUT_SECONDS),
        )
        return INSTALL_TIMEOUT_SECONDS
    if not (0.0 < value <= _MAX_INSTALL_TIMEOUT_SECONDS):
        logger.warning(
            "环境变量 %s 的值 %r 无效（须为 0–%d 秒之间的数字），沿用默认安装超时 %s 秒",
            INSTALL_TIMEOUT_ENV,
            raw,
            int(_MAX_INSTALL_TIMEOUT_SECONDS),
            int(INSTALL_TIMEOUT_SECONDS),
        )
        return INSTALL_TIMEOUT_SECONDS
    return value


def normalize_package_name(name: str) -> str:
    return _PEP503_NORMALIZE_RE.sub("-", name.strip()).lower()


def validate_package_spec(raw: Any) -> tuple[str, str]:
    """Validate a single PEP 508 package requirement and return `(canonical_spec, normalized_name)`."""
    if not isinstance(raw, str):
        raise ServiceError("runtime_env_invalid_spec", "依赖包规格必须是字符串。", http_status=400)
    spec = raw.strip()
    if not spec or len(spec) > MAX_SPEC_LEN:
        raise ServiceError(
            "runtime_env_invalid_spec",
            f"依赖包规格长度必须为 1–{MAX_SPEC_LEN} 个字符。",
            http_status=400,
        )
    if spec.startswith("-") or any(tok in spec for tok in _FORBIDDEN_SPEC_TOKENS):
        raise ServiceError(
            "runtime_env_invalid_spec",
            f"非法依赖包规格 {spec!r}：仅允许标准包名与版本约束，禁止命令行参数、URL 或本地路径。",
            http_status=400,
        )
    match = _PKG_SPEC_RE.match(spec)
    if not match:
        raise ServiceError(
            "runtime_env_invalid_spec",
            f"非法依赖包规格 {spec!r}：请使用如 'openpyxl>=3.1' 或 'beautifulsoup4==4.12.3' 格式。",
            http_status=400,
        )
    try:
        Requirement(spec)
    except InvalidRequirement as exc:
        raise ServiceError(
            "runtime_env_invalid_spec",
            f"非法依赖包规格 {spec!r}：版本约束不符合 PEP 440 规范。",
            http_status=400,
        ) from exc
    norm_name = normalize_package_name(match.group("name"))
    return spec, norm_name


def _parse_requirement_specs(packages: list[Any]) -> list[tuple[str, str, Requirement]]:
    """Validate and parse PEP 508 requirement specs, preserving distinct version constraints."""
    parsed: list[tuple[str, str, Requirement]] = []
    seen: set[tuple[str, tuple[str, ...], str]] = set()
    for raw in packages:
        spec, norm = validate_package_spec(raw)
        req = Requirement(spec)
        key = (norm, tuple(sorted(e.lower() for e in req.extras)), str(req.specifier))
        if key not in seen:
            seen.add(key)
            parsed.append((spec, norm, req))
    return parsed


def _installed_distribution_map(
    custom_packages: list[dict[str, Any]],
    base_packages: list[dict[str, Any]],
) -> dict[str, dict[str, str]]:
    """Map normalized package name -> effective `{version, source}` visible in plugin-venv.

    `custom_packages` (under `<storage>/plugin-venv`) shadow `base_packages` (`--system-site-packages`),
    so custom entries overwrite base entries to mirror actual runtime import precedence.
    """
    installed: dict[str, dict[str, str]] = {}
    for item in base_packages:
        norm = str(item.get("normalizedName") or "").strip().lower()
        if norm:
            installed[norm] = {
                "version": str(item.get("version") or "").strip(),
                "source": str(item.get("source") or "base"),
            }
    for item in custom_packages:
        norm = str(item.get("normalizedName") or "").strip().lower()
        if norm:
            installed[norm] = {
                "version": str(item.get("version") or "").strip(),
                "source": str(item.get("source") or "custom"),
            }
    return installed


def _is_requirement_satisfied(req: Requirement, installed_version: str) -> bool:
    """Evaluate PEP 440 specifier against an installed distribution version (fail-closed)."""
    if not req.specifier:
        return True
    if not installed_version:
        return False
    try:
        return bool(req.specifier.contains(installed_version))
    except InvalidVersion:
        return False


def validate_package_name(raw: Any) -> str:
    """Validate a bare package name for uninstall and return its PEP 503 normalized name."""
    if not isinstance(raw, str):
        raise ServiceError("runtime_env_invalid_package", "包名必须是字符串。", http_status=400)
    name = raw.strip()
    if not name or not _PKG_NAME_RE.match(name):
        raise ServiceError(
            "runtime_env_invalid_package",
            f"非法包名 {name!r}。",
            http_status=400,
        )
    return normalize_package_name(name)


def validate_index_url(raw: Any, *, field_name: str = "indexUrl") -> str:
    """Validate an optional PyPI mirror URL (`http://` or `https://`). Empty string clears it."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ServiceError("runtime_env_invalid_url", f"{field_name} 必须是字符串。", http_status=400)
    url = raw.strip()
    if not url:
        return ""
    if len(url) > MAX_URL_LEN or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ServiceError("runtime_env_invalid_url", f"{field_name} 长度或字符不合法。", http_status=400)
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ServiceError("runtime_env_invalid_url", f"{field_name} 不是有效的 URL。", http_status=400) from exc
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ServiceError(
            "runtime_env_invalid_url",
            f"{field_name} 仅支持 http:// 或 https:// 地址。",
            http_status=400,
        )
    return url


_RUNTIME_ENV_AAD_PREFIX = "runtime-env-config"
_PROBE_SECRET_BOX = SecretBox()


def _runtime_env_aad(field: str) -> str:
    return f"{_RUNTIME_ENV_AAD_PREFIX}:{CONFIG_ROW_ID}:{field}"


def _is_encrypted_url_blob(value: str) -> bool:
    return bool(value) and _PROBE_SECRET_BOX.kid_of(value) is not None


def has_url_credentials(url: str) -> bool:
    """Return True if `url` embeds HTTP basic-auth userinfo (`user:pass@`) or secret query tokens."""
    if not url:
        return False
    if _is_encrypted_url_blob(url):
        return True
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.username is not None or parsed.password is not None:
        return True
    return any(is_secret_url_param(k) for k, _ in parse_qsl(parsed.query, keep_blank_values=True))


def mask_index_url(url: str) -> tuple[str, bool]:
    """Return `(display_url, has_credentials)` with `user:pass@` and secret query tokens masked."""
    if not url:
        return "", False
    if _is_encrypted_url_blob(url):
        return "***", True
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "***", True
    has_user = parsed.username is not None or parsed.password is not None
    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    has_secret_q = any(is_secret_url_param(k) for k, _ in query_pairs)
    if not has_user and not has_secret_q:
        return url, False
    if has_user:
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"***@{host}"
        if parsed.port is not None:
            netloc = f"{netloc}:{parsed.port}"
    else:
        netloc = parsed.netloc
    query = (
        urlencode([(k, "***" if is_secret_url_param(k) else v) for k, v in query_pairs])
        if has_secret_q
        else parsed.query
    )
    masked = urlunsplit((parsed.scheme, netloc, parsed.path, query, parsed.fragment))
    return masked, True


def _preserve_masked_url(incoming: str, existing: str) -> str:
    """If the admin submits the unchanged masked placeholder URL, keep the stored credential URL."""
    if not incoming or not existing:
        return incoming
    masked_existing, has_creds = mask_index_url(existing)
    if has_creds and incoming == masked_existing:
        return existing
    return incoming


def _json_rows(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    rows = conn.execute(f"SELECT row_to_json(x) AS payload FROM ({sql}) x", params)
    out: list[dict[str, Any]] = []
    for item in rows:
        try:
            payload = json.loads(item["payload"])
        except (ValueError, TypeError, KeyError):
            continue
        if isinstance(payload, dict):
            out.append(payload)
    return out


def _venv_python_path(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    posix_py = venv_dir / "bin" / "python"
    if posix_py.exists():
        return posix_py
    posix_py3 = venv_dir / "bin" / "python3"
    return posix_py3 if posix_py3.exists() else posix_py


def _venv_site_packages_dirs(venv_dir: Path) -> list[Path]:
    dirs: list[Path] = []
    win_sp = venv_dir / "Lib" / "site-packages"
    if win_sp.is_dir():
        dirs.append(win_sp)
    lib_dir = venv_dir / "lib"
    if lib_dir.is_dir():
        for child in sorted(lib_dir.iterdir()):
            sp = child / "site-packages"
            if sp.is_dir():
                dirs.append(sp)
    lib64_dir = venv_dir / "lib64"
    if lib64_dir.is_dir() and not lib64_dir.is_symlink():
        for child in sorted(lib64_dir.iterdir()):
            sp = child / "site-packages"
            if sp.is_dir() and sp.resolve() not in {d.resolve() for d in dirs}:
                dirs.append(sp)
    return dirs


_HOST_SITE_PACKAGES_PTH = "_wharttest_host_sitepackages.pth"


def _host_site_packages_dirs() -> list[str]:
    """Site-packages directories of the host process (the server's own .venv)."""
    dirs: list[str] = []
    try:
        entries = site.getsitepackages()
    except AttributeError:
        entries = []
    for entry in entries:
        if entry and Path(entry).is_dir() and entry not in dirs:
            dirs.append(entry)
    return dirs


def _ensure_host_site_packages_pth(venv_dir: Path) -> None:
    """Bridge the host .venv into plugin-venv so editable host packages (plugin SDK) are importable.

    A raw path line in a .pth only appends the directory: the editable-install .pth files inside
    the host site-packages are not processed, so wharttest_plugin_sdk (an editable workspace
    package) still imports as missing for T1 workers. site.addsitedir processes those nested
    .pth files. The bridge is rewritten only when its content changes.
    """
    sp_dirs = _venv_site_packages_dirs(venv_dir)
    host_dirs = _host_site_packages_dirs()
    if not sp_dirs or not host_dirs:
        return
    content = "".join(
        f"import site; site.addsitedir({host_dir!r})\n" for host_dir in host_dirs
    )
    target = sp_dirs[0] / _HOST_SITE_PACKAGES_PTH
    try:
        if target.is_file() and target.read_text(encoding="utf-8") == content:
            return
        target.write_text(content, encoding="utf-8")
    except OSError as exc:  # noqa: BLE001 - a read-only venv must not block worker startup
        logger.warning("写入插件运行环境宿主包桥接失败：%s", exc)


def _system_site_packages_dirs() -> list[str]:
    """Site-packages directories of the BASE interpreter — exactly what a plugin venv
    created with `--system-site-packages` exposes to the worker. The nested venv's
    pyvenv.cfg home points at the base prefix, so the host process's own `.venv` is
    invisible to the worker (WHTEST-895/898). Asking that interpreter itself (via
    `site.getsitepackages()`) is the only cross-distribution-correct way: Debian/Ubuntu
    patch their system interpreter to `dist-packages` layouts that a sysconfig
    `purelib` template does not yield (WHTEST-901). Failures yield an empty list —
    dependencies are then reported missing and installed on setup, the safe direction."""
    base_python = getattr(sys, "_base_executable", None) or sys.executable
    try:
        proc = subprocess.run(
            [base_python, "-I", "-c", "import json, site; print(json.dumps(site.getsitepackages()))"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    try:
        dirs = json.loads(proc.stdout.strip().splitlines()[-1])
    except ValueError:
        return []
    if not isinstance(dirs, list):
        return []
    return [str(entry) for entry in dirs if isinstance(entry, str) and entry]


def _collect_distributions(
    search_paths: list[str] | None,
    *,
    source: str,
) -> list[dict[str, Any]]:
    dists = (
        importlib.metadata.distributions(path=search_paths)
        if search_paths is not None
        else importlib.metadata.distributions()
    )
    by_norm: dict[str, dict[str, Any]] = {}
    for dist in dists:
        meta = dist.metadata
        raw_name = (meta.get("Name") or getattr(dist, "name", "") or "").strip()
        if not raw_name:
            continue
        norm = normalize_package_name(raw_name)
        if source == "custom" and norm in _PROTECTED_PACKAGES:
            continue
        if norm in by_norm:
            continue
        summary = str(meta.get("Summary") or "").strip()[:160]
        by_norm[norm] = {
            "name": raw_name,
            "normalizedName": norm,
            "version": str(dist.version or ""),
            "summary": summary,
            "source": source,
            "removable": source == "custom" and norm not in _PROTECTED_PACKAGES,
        }
    return sorted(by_norm.values(), key=lambda item: item["normalizedName"])


def _find_uv_binary() -> str | None:
    venv_uv = Path(sys.executable).parent / ("uv.exe" if os.name == "nt" else "uv")
    if venv_uv.is_file():
        return str(venv_uv)
    return shutil.which("uv")


def _build_subprocess_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        val = os.environ.get(key)
        if val:
            env[key] = val
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _scrub_log(text: str) -> str:
    cleaned = _scrub_url_secrets(text).replace("\x00", "")
    if len(cleaned) > MAX_JOB_LOG_CHARS:
        return cleaned[: MAX_JOB_LOG_CHARS - 64] + "\n... [output truncated]"
    return cleaned


def _decode_json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(v) for v in raw if str(v).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            return [str(v) for v in parsed if str(v).strip()]
    return []


def _normalize_job_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row.get("id") or ""),
        "action": str(row.get("action") or ""),
        "packages": _decode_json_list(row.get("packages_json")),
        "status": str(row.get("status") or "pending"),
        "outputLog": str(row.get("output_log") or ""),
        "errorMessage": str(row.get("error_message") or ""),
        "actor": str(row.get("actor") or ""),
        "createdAt": str(row.get("created_at") or ""),
        "finishedAt": str(row.get("finished_at") or ""),
    }


class PluginRuntimeEnvService:
    """Manages `<storage>/plugin-venv`, PyPI mirror configuration, and package install jobs."""

    def __init__(
        self,
        *,
        storage_root: Path | None = None,
        secret_box: SecretBox | None = None,
    ) -> None:
        self._storage_root: Path | None = Path(storage_root).resolve() if storage_root is not None else None
        self._ephemeral_root: Path | None = None
        self._dsn: str | None = None
        self._db_lock = threading.Lock()
        self._op_lock = asyncio.Lock()
        self._conn: PostgresWireConnection | None = None
        self._conn_dsn: str | None = None
        self._write_retry_after: float = 0.0
        self._read_retry_after: float = 0.0
        self._status_snapshot: dict[str, Any] = {"backend": "memory", "degraded": False}
        # 依赖探测会整轮扫描 base + plugin-venv 的 site-packages，并 spawn 基础解释器取目录；
        # 目录内容变化（安装 / 卸载 / 升级）会改变目录 mtime，用该签名作失效键即可在不引入
        # 额外失效协议的前提下复用上次结果，启用插件时的探测不再是数秒级固定成本。
        self._base_site_dirs_cache: list[str] | None = None
        self._distribution_cache_key: tuple[tuple[str, int], ...] | None = None
        self._distribution_cache: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None
        self._secret_box: SecretBox = secret_box if secret_box is not None else SecretBox()
        self._secret_box_injected: bool = secret_box is not None
        if not self._secret_box_injected:
            self._rebind_secret_box(dsn=None, memory_only=True)
        self._mem_config: dict[str, Any] = {
            "index_url": "",
            "extra_index_url": "",
            "custom_packages_json": "[]",
            "updated_by": "",
            "updated_at": "",
        }
        self._mem_jobs: list[dict[str, Any]] = []

    def _rebind_secret_box(self, *, dsn: str | None, memory_only: bool) -> None:
        data_dir = (
            str(self._storage_root)
            if self._storage_root is not None
            else resolve_default_data_directory()
        )
        env_value = os.environ.get(SECRET_KEY_ENV)
        self._secret_box.bind(
            lambda: resolve_master_key(
                data_dir=data_dir,
                memory_only=memory_only,
                table_empty=lambda: self._encryption_tables_empty(dsn),
                env_value=env_value,
            )
        )

    def _encryption_tables_empty(self, dsn: str | None) -> bool:
        if not dsn:
            return True
        conn = PostgresWireConnection(dsn, timeout=_PG_CONNECT_TIMEOUT)
        try:
            conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
            cfg_rows = _json_rows(
                conn,
                f"SELECT index_url, extra_index_url FROM {CONFIG_TABLE} WHERE id = ?",
                (CONFIG_ROW_ID,),
            )
            for row in cfg_rows:
                if _is_encrypted_url_blob(str(row.get("index_url") or "")) or _is_encrypted_url_blob(
                    str(row.get("extra_index_url") or "")
                ):
                    return False
            reg_rows = conn.execute("SELECT to_regclass('core_project_secrets') AS reg")
            if reg_rows and reg_rows[0].get("reg"):
                sec_rows = conn.execute("SELECT COUNT(*)::int AS cnt FROM core_project_secrets")
                if sec_rows and int(sec_rows[0].get("cnt", 0)) > 0:
                    return False
            mdl_reg = conn.execute("SELECT to_regclass('core_project_models') AS reg")
            if mdl_reg and mdl_reg[0].get("reg"):
                mdl_rows = conn.execute(
                    "SELECT COUNT(*)::int AS cnt FROM core_project_models WHERE credentials_enc <> ''"
                )
                if mdl_rows and int(mdl_rows[0].get("cnt", 0)) > 0:
                    return False
            return True
        finally:
            conn.close()

    def _seal_url(self, url: str, *, field: str) -> str:
        if not url or _is_encrypted_url_blob(url) or not has_url_credentials(url):
            return url
        try:
            return self._secret_box.encrypt(url, aad=_runtime_env_aad(field))
        except SecretKeyUnavailable as exc:
            raise ServiceError(
                "secret_key_unavailable",
                "主密钥不可用，无法加密保存镜像凭据。",
                http_status=503,
            ) from exc

    def _open_url(self, stored: str, *, field: str, strict: bool) -> tuple[str, bool]:
        if not stored:
            return "", False
        if _is_encrypted_url_blob(stored):
            try:
                return self._secret_box.decrypt(stored, aad=_runtime_env_aad(field)), False
            except SecretKeyUnavailable as exc:
                if strict:
                    raise ServiceError(
                        "secret_key_unavailable",
                        "主密钥不可用，无法读取镜像凭据。",
                        http_status=503,
                    ) from exc
                return stored, False
            except SecretUndecryptable as exc:
                if strict:
                    raise ServiceError(
                        "secret_undecryptable",
                        "镜像凭据无法使用当前主密钥解密，请重新配置镜像地址。",
                        http_status=503,
                    ) from exc
                return stored, False
        return stored, has_url_credentials(stored)

    @property
    def venv_dir(self) -> Path | None:
        base = self._storage_root or self._ephemeral_root
        if base is None:
            return None
        return base / "plugin-venv"

    def _ensure_venv_dir(self) -> Path:
        if self._storage_root is None and self._ephemeral_root is None:
            self._ephemeral_root = Path(tempfile.mkdtemp(prefix="wharttest-plugin-venv-"))
        venv_path = self.venv_dir
        assert venv_path is not None
        return venv_path

    def is_initialized(self) -> bool:
        venv_path = self.venv_dir
        return venv_path is not None and _venv_python_path(venv_path).is_file()

    def python_executable(self) -> str:
        """Return the plugin-venv Python path when initialized, falling back to host `sys.executable`."""
        venv_path = self.venv_dir
        if venv_path is not None:
            candidate = _venv_python_path(venv_path)
            if candidate.is_file():
                _ensure_host_site_packages_pth(venv_path)
                return str(candidate)
        return sys.executable

    def bind_persistence(self, manager: Any) -> None:
        dsn = getattr(manager, "dsn", None)
        memory_only = bool(getattr(manager, "memory_only", False))
        if memory_only:
            dsn = None
        dsn = dsn if isinstance(dsn, str) and dsn else None
        with self._db_lock:
            if dsn == self._dsn:
                if not self._secret_box_injected:
                    self._rebind_secret_box(dsn=dsn, memory_only=(dsn is None))
                return
            self._close_connection()
            self._dsn = dsn
            self._write_retry_after = 0.0
            self._read_retry_after = 0.0
            self._status_snapshot = {
                "backend": "postgresql" if dsn else "memory",
                "degraded": False,
            }
            if not self._secret_box_injected:
                self._rebind_secret_box(dsn=dsn, memory_only=(dsn is None))

    def status(self) -> dict[str, Any]:
        if self._db_lock.acquire(blocking=False):
            try:
                self._status_snapshot = {
                    "backend": "postgresql" if self._dsn else "memory",
                    "degraded": bool(self._dsn)
                    and time.monotonic() < max(self._write_retry_after, self._read_retry_after),
                }
            finally:
                self._db_lock.release()
        snapshot = dict(self._status_snapshot)
        snapshot["initialized"] = self.is_initialized()
        return snapshot

    def close(self) -> None:
        with self._db_lock:
            self._close_connection()
        if self._ephemeral_root is not None and self._ephemeral_root.exists():
            shutil.rmtree(self._ephemeral_root, ignore_errors=True)
            self._ephemeral_root = None

    def _close_connection(self) -> None:
        conn, self._conn, self._conn_dsn = self._conn, None, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass

    def _connection(self) -> PostgresWireConnection:
        if self._conn is not None and self._conn_dsn == self._dsn:
            return self._conn
        self._close_connection()
        if not self._dsn:
            raise ServiceError("runtime_env_store_unavailable", "运行环境存储未绑定 PostgreSQL。", http_status=503)
        conn = PostgresWireConnection(self._dsn, timeout=_PG_CONNECT_TIMEOUT)
        try:
            conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
        except Exception:
            conn.close()
            raise
        self._conn, self._conn_dsn = conn, self._dsn
        return conn

    def _run_locked(self, op: Any, *, retry: bool = True) -> Any:
        for attempt in ((1, 2) if retry else (1,)):
            conn = self._connection()
            try:
                return op(conn)
            except Exception as exc:
                self._close_connection()
                if attempt == 2 or isinstance(exc, TimeoutError) or not _is_infra_error(exc):
                    raise
        return None

    def _classify_locked(self, exc: BaseException, *, write: bool) -> None:
        if _is_infra_error(exc):
            now = time.monotonic()
            if write:
                self._write_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
            self._read_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
            logger.warning(
                "插件运行环境存储%s PostgreSQL 失败，%s 秒内不再重试：%s",
                "写入" if write else "读取",
                int(_PG_RETRY_BACKOFF_SECONDS),
                _short(exc),
            )
        else:
            logger.warning("插件运行环境存储%s失败：%s", "写入" if write else "读取", _short(exc))

    def _note_healthy_locked(self) -> None:
        self._write_retry_after = 0.0
        self._read_retry_after = 0.0

    def _read_pg(self, op: Any) -> Any:
        with self._db_lock:
            if time.monotonic() < self._read_retry_after:
                raise ServiceError(
                    "runtime_env_store_unavailable",
                    "运行环境配置存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                )
            try:
                result = self._run_locked(op)
            except ServiceError:
                raise
            except Exception as exc:
                self._classify_locked(exc, write=False)
                raise ServiceError(
                    "runtime_env_store_unavailable",
                    "运行环境配置存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                ) from exc
            self._note_healthy_locked()
            return result

    def _write_pg(self, op: Any, *, retry: bool = True) -> Any:
        with self._db_lock:
            if time.monotonic() < self._write_retry_after:
                raise ServiceError(
                    "runtime_env_store_unavailable",
                    "运行环境配置存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                )
            try:
                result = self._run_locked(op, retry=retry)
            except ServiceError:
                raise
            except Exception as exc:
                self._classify_locked(exc, write=True)
                raise ServiceError(
                    "runtime_env_store_unavailable",
                    "运行环境配置存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                ) from exc
            self._note_healthy_locked()
            return result

    def _migrate_legacy_config_sync(self, stored_row: dict[str, Any], idx_plain: str, extra_plain: str) -> None:
        try:
            sealed_idx = self._seal_url(idx_plain, field="index_url")
            sealed_extra = self._seal_url(extra_plain, field="extra_index_url")
        except ServiceError:
            logger.warning("检测到历史明文镜像凭据但主密钥暂不可用，跳过自动加密迁移")
            return
        if not self._dsn:
            with self._db_lock:
                self._mem_config["index_url"] = sealed_idx
                self._mem_config["extra_index_url"] = sealed_extra
            return

        def _op(conn: PostgresWireConnection) -> None:
            conn.execute(
                f"UPDATE {CONFIG_TABLE} SET index_url = ?, extra_index_url = ? WHERE id = ?",
                (sealed_idx, sealed_extra, CONFIG_ROW_ID),
            )

        try:
            self._write_pg(_op)
        except ServiceError:
            logger.warning("历史明文镜像凭据回写加密密文失败，将在下次读取时重试")

    def _load_config_raw(self, *, strict: bool = False) -> dict[str, Any]:
        if not self._dsn:
            with self._db_lock:
                stored_row = dict(self._mem_config)
        else:
            def _op(conn: PostgresWireConnection) -> dict[str, Any]:
                rows = _json_rows(
                    conn,
                    f"SELECT id, index_url, extra_index_url, custom_packages_json, updated_by, updated_at "
                    f"FROM {CONFIG_TABLE} WHERE id = ?",
                    (CONFIG_ROW_ID,),
                )
                if not rows:
                    return {
                        "index_url": "",
                        "extra_index_url": "",
                        "custom_packages_json": "[]",
                        "updated_by": "",
                        "updated_at": "",
                    }
                return rows[0]

            stored_row = self._read_pg(_op)

        idx_plain, mig_idx = self._open_url(
            str(stored_row.get("index_url") or ""),
            field="index_url",
            strict=strict,
        )
        extra_plain, mig_extra = self._open_url(
            str(stored_row.get("extra_index_url") or ""),
            field="extra_index_url",
            strict=strict,
        )
        if mig_idx or mig_extra:
            self._migrate_legacy_config_sync(stored_row, idx_plain, extra_plain)
        return {
            **stored_row,
            "index_url": idx_plain,
            "extra_index_url": extra_plain,
        }

    def _save_config_raw(
        self,
        *,
        index_url: str,
        extra_index_url: str,
        custom_packages: list[str],
        actor: str,
    ) -> dict[str, Any]:
        if _is_encrypted_url_blob(index_url):
            self._open_url(index_url, field="index_url", strict=True)
            sealed_idx = index_url
        else:
            sealed_idx = self._seal_url(index_url, field="index_url")
        if _is_encrypted_url_blob(extra_index_url):
            self._open_url(extra_index_url, field="extra_index_url", strict=True)
            sealed_extra = extra_index_url
        else:
            sealed_extra = self._seal_url(extra_index_url, field="extra_index_url")

        now = _now_iso()
        pkg_json = json.dumps(custom_packages, ensure_ascii=False)
        if not self._dsn:
            with self._db_lock:
                self._mem_config = {
                    "index_url": sealed_idx,
                    "extra_index_url": sealed_extra,
                    "custom_packages_json": pkg_json,
                    "updated_by": actor,
                    "updated_at": now,
                }
            return {
                "index_url": index_url,
                "extra_index_url": extra_index_url,
                "custom_packages_json": pkg_json,
                "updated_by": actor,
                "updated_at": now,
            }

        def _op(conn: PostgresWireConnection) -> dict[str, Any]:
            conn.execute(
                f"INSERT INTO {CONFIG_TABLE} "
                "(id, index_url, extra_index_url, custom_packages_json, updated_by, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (id) DO UPDATE SET "
                "index_url = EXCLUDED.index_url, "
                "extra_index_url = EXCLUDED.extra_index_url, "
                "custom_packages_json = EXCLUDED.custom_packages_json, "
                "updated_by = EXCLUDED.updated_by, "
                "updated_at = EXCLUDED.updated_at",
                (CONFIG_ROW_ID, sealed_idx, sealed_extra, pkg_json, actor, now),
            )
            return {
                "index_url": index_url,
                "extra_index_url": extra_index_url,
                "custom_packages_json": pkg_json,
                "updated_by": actor,
                "updated_at": now,
            }

        return self._write_pg(_op)

    def _create_job_sync(self, *, action: str, packages: list[str], actor: str) -> dict[str, Any]:
        job_id = f"rtenv-{uuid4().hex[:10]}"
        now = _now_iso()
        pkg_json = json.dumps(packages, ensure_ascii=False)
        row = {
            "id": job_id,
            "action": action,
            "packages_json": pkg_json,
            "status": "running",
            "output_log": "",
            "error_message": "",
            "actor": actor,
            "created_at": now,
            "finished_at": "",
        }
        if not self._dsn:
            with self._db_lock:
                self._mem_jobs.insert(0, dict(row))
                del self._mem_jobs[MAX_MEMORY_JOBS:]
            return _normalize_job_row(row)

        def _op(conn: PostgresWireConnection) -> None:
            conn.execute(
                f"INSERT INTO {JOBS_TABLE} "
                "(id, action, packages_json, status, output_log, error_message, actor, created_at, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (job_id, action, pkg_json, "running", "", "", actor, now, ""),
            )

        self._write_pg(_op)
        return _normalize_job_row(row)

    def _finish_job_sync(
        self,
        job_id: str,
        *,
        status: str,
        output_log: str,
        error_message: str,
    ) -> dict[str, Any]:
        finished = _now_iso()
        safe_log = _scrub_log(output_log)
        safe_err = _scrub_url_secrets(error_message)[:500]
        if not self._dsn:
            with self._db_lock:
                for item in self._mem_jobs:
                    if item["id"] == job_id:
                        item["status"] = status
                        item["output_log"] = safe_log
                        item["error_message"] = safe_err
                        item["finished_at"] = finished
                        return _normalize_job_row(item)
            return {
                "id": job_id,
                "action": "",
                "packages": [],
                "status": status,
                "outputLog": safe_log,
                "errorMessage": safe_err,
                "actor": "",
                "createdAt": finished,
                "finishedAt": finished,
            }

        def _op(conn: PostgresWireConnection) -> dict[str, Any]:
            conn.execute(
                f"UPDATE {JOBS_TABLE} SET status = ?, output_log = ?, error_message = ?, finished_at = ? "
                "WHERE id = ?",
                (status, safe_log, safe_err, finished, job_id),
            )
            rows = _json_rows(
                conn,
                f"SELECT id, action, packages_json, status, output_log, error_message, actor, created_at, finished_at "
                f"FROM {JOBS_TABLE} WHERE id = ?",
                (job_id,),
            )
            return _normalize_job_row(rows[0]) if rows else {"id": job_id, "status": status}

        return self._write_pg(_op)

    def _list_jobs_sync(self, limit: int = 30) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 100))
        if not self._dsn:
            with self._db_lock:
                return [_normalize_job_row(row) for row in self._mem_jobs[:capped]]

        def _op(conn: PostgresWireConnection) -> list[dict[str, Any]]:
            rows = _json_rows(
                conn,
                f"SELECT id, action, packages_json, status, output_log, error_message, actor, created_at, finished_at "
                f"FROM {JOBS_TABLE} ORDER BY created_at DESC LIMIT ?",
                (capped,),
            )
            return [_normalize_job_row(r) for r in rows]

        return self._read_pg(_op)

    def _get_job_sync(self, job_id: str) -> dict[str, Any]:
        clean_id = str(job_id or "").strip()
        if not clean_id:
            raise ServiceError("runtime_env_job_not_found", "任务 ID 不能为空。", http_status=404)
        if not self._dsn:
            with self._db_lock:
                for row in self._mem_jobs:
                    if row["id"] == clean_id:
                        return _normalize_job_row(row)
            raise ServiceError("runtime_env_job_not_found", f"未找到任务 {clean_id!r}。", http_status=404)

        def _op(conn: PostgresWireConnection) -> dict[str, Any]:
            rows = _json_rows(
                conn,
                f"SELECT id, action, packages_json, status, output_log, error_message, actor, created_at, finished_at "
                f"FROM {JOBS_TABLE} WHERE id = ?",
                (clean_id,),
            )
            if not rows:
                raise ServiceError("runtime_env_job_not_found", f"未找到任务 {clean_id!r}。", http_status=404)
            return _normalize_job_row(rows[0])

        return self._read_pg(_op)

    def _format_config_public(self, raw: dict[str, Any]) -> dict[str, Any]:
        idx_display, idx_has_creds = mask_index_url(str(raw.get("index_url") or ""))
        extra_display, extra_has_creds = mask_index_url(str(raw.get("extra_index_url") or ""))
        return {
            "indexUrl": idx_display,
            "extraIndexUrl": extra_display,
            "hasIndexCredentials": idx_has_creds,
            "hasExtraIndexCredentials": extra_has_creds,
            "updatedBy": str(raw.get("updated_by") or ""),
            "updatedAt": str(raw.get("updated_at") or ""),
        }

    def find_missing_packages_sync(self, packages: list[Any]) -> list[str]:
        """Return validated requirement specs not satisfied by base or plugin-venv versions."""
        if not packages:
            return []
        parsed = _parse_requirement_specs(packages)
        custom_packages, base_packages = self._inspect_packages_sync()
        installed = _installed_distribution_map(custom_packages, base_packages)
        missing: list[str] = []
        for spec, norm, req in parsed:
            entry = installed.get(norm)
            if entry is None or not _is_requirement_satisfied(req, entry["version"]):
                missing.append(spec)
        return missing

    async def find_missing_packages_async(self, packages: list[Any]) -> list[str]:
        """Async wrapper inspecting missing or version-mismatched Python dependencies."""
        return await asyncio.to_thread(self.find_missing_packages_sync, packages)

    def _cached_base_site_packages_dirs(self) -> list[str]:
        if self._base_site_dirs_cache is None:
            self._base_site_dirs_cache = _system_site_packages_dirs()
        return self._base_site_dirs_cache

    @staticmethod
    def _site_dirs_signature(dirs: list[str]) -> tuple[tuple[str, int], ...]:
        signature: list[tuple[str, int]] = []
        for entry in dirs:
            try:
                mtime_ns = os.stat(entry).st_mtime_ns
            except OSError:
                mtime_ns = -1
            signature.append((entry, mtime_ns))
        return tuple(signature)

    def find_package_conflicts_sync(self, packages: list[Any]) -> list[dict[str, str]]:
        """Return installed distributions whose version does not satisfy `packages` (overwrite/downgrade risk)."""
        if not packages:
            return []
        parsed = _parse_requirement_specs(packages)
        custom_packages, base_packages = self._inspect_packages_sync()
        installed = _installed_distribution_map(custom_packages, base_packages)
        conflicts: list[dict[str, str]] = []
        for spec, norm, req in parsed:
            entry = installed.get(norm)
            if entry is not None and not _is_requirement_satisfied(req, entry["version"]):
                conflicts.append(
                    {
                        "spec": spec,
                        "package": norm,
                        "installedVersion": entry["version"],
                        "source": entry["source"],
                    }
                )
        return conflicts

    async def find_package_conflicts_async(self, packages: list[Any]) -> list[dict[str, str]]:
        """Async wrapper reporting shared-venv version overwrite/downgrade conflicts."""
        return await asyncio.to_thread(self.find_package_conflicts_sync, packages)

    def _inspect_packages_sync(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        # `base` must mirror what `--system-site-packages` exposes to the worker: the
        # base interpreter's site-packages. Sampling the host process instead made every
        # host-.venv package look provisioned, so setup skipped installing it and the
        # market page reported ready while the worker's import failed (WHTEST-898).
        base_dirs = self._cached_base_site_packages_dirs()
        venv_path = self.venv_dir
        sp_dirs: list[Path] = []
        if venv_path is not None and _venv_python_path(venv_path).is_file():
            sp_dirs = _venv_site_packages_dirs(venv_path)
        signature = self._site_dirs_signature(base_dirs + [str(d) for d in sp_dirs])
        if self._distribution_cache_key == signature and self._distribution_cache is not None:
            return self._distribution_cache
        base_packages = _collect_distributions(base_dirs, source="base")
        custom_packages = (
            _collect_distributions([str(d) for d in sp_dirs], source="custom") if sp_dirs else []
        )
        self._distribution_cache_key = signature
        self._distribution_cache = (custom_packages, base_packages)
        return custom_packages, base_packages

    def _sync_custom_packages_config_sync(self, actor: str) -> None:
        custom_packages, _ = self._inspect_packages_sync()
        raw = self._load_config_raw()
        self._save_config_raw(
            index_url=str(raw.get("index_url") or ""),
            extra_index_url=str(raw.get("extra_index_url") or ""),
            custom_packages=[f"{p['name']}=={p['version']}" for p in custom_packages],
            actor=actor,
        )

    async def _run_command(
        self, argv: list[str], *, timeout: float, timeout_hint: str = ""
    ) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=_build_subprocess_env(),
        )
        try:
            stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise ServiceError(
                "runtime_env_timeout",
                f"环境操作超时（>{int(timeout)} 秒），已中止执行。{timeout_hint}",
                http_status=504,
            ) from None
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        output = (stdout_bytes or b"").decode("utf-8", errors="replace")
        return int(proc.returncode or 0), output

    async def _create_venv_if_needed(self) -> tuple[Path, str]:
        venv_dir = self._ensure_venv_dir()
        venv_python = _venv_python_path(venv_dir)
        if venv_python.is_file():
            _ensure_host_site_packages_pth(venv_dir)
            return venv_dir, f"Virtual environment already initialized at {venv_dir}\n"
        venv_dir.parent.mkdir(parents=True, exist_ok=True)
        uv_bin = _find_uv_binary()
        if uv_bin:
            argv = [uv_bin, "venv", "--system-site-packages", "--python", sys.executable, str(venv_dir)]
        else:
            argv = [sys.executable, "-m", "venv", "--system-site-packages", str(venv_dir)]
        rc, output = await self._run_command(argv, timeout=INIT_TIMEOUT_SECONDS)
        if rc != 0 or not _venv_python_path(venv_dir).is_file():
            raise ServiceError(
                "runtime_env_init_failed",
                f"初始化插件隔离虚拟环境失败（exit={rc}）。",
                data={"outputLog": _scrub_log(output)},
                http_status=500,
            )
        _ensure_host_site_packages_pth(venv_dir)
        return venv_dir, output

    def _overview_sync(self) -> dict[str, Any]:
        raw_cfg = self._load_config_raw()
        custom_packages, base_packages = self._inspect_packages_sync()
        recent_jobs = self._list_jobs_sync(limit=15)
        venv_path = self.venv_dir
        initialized = self.is_initialized()
        uv_bin = _find_uv_binary()
        return {
            "initialized": initialized,
            "venvPath": str(venv_path) if venv_path is not None else "",
            "pythonExecutable": self.python_executable(),
            "hostPythonExecutable": sys.executable,
            "pythonVersion": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "installer": "uv" if uv_bin else "pip",
            "busy": self._op_lock.locked(),
            "backend": self.status()["backend"],
            "config": self._format_config_public(raw_cfg),
            "customPackages": custom_packages,
            "basePackages": base_packages,
            "customCount": len(custom_packages),
            "baseCount": len(base_packages),
            "recentJobs": recent_jobs,
        }

    async def get_overview_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._overview_sync)

    async def update_config_async(
        self,
        *,
        index_url: Any,
        extra_index_url: Any,
        actor: str,
    ) -> dict[str, Any]:
        clean_idx = validate_index_url(index_url, field_name="indexUrl")
        clean_extra = validate_index_url(extra_index_url, field_name="extraIndexUrl")

        def _update() -> dict[str, Any]:
            existing = self._load_config_raw()
            final_idx = _preserve_masked_url(clean_idx, str(existing.get("index_url") or ""))
            final_extra = _preserve_masked_url(clean_extra, str(existing.get("extra_index_url") or ""))
            saved = self._save_config_raw(
                index_url=final_idx,
                extra_index_url=final_extra,
                custom_packages=_decode_json_list(existing.get("custom_packages_json")),
                actor=actor,
            )
            return self._format_config_public(saved)

        return await asyncio.to_thread(_update)

    async def init_venv_async(self, *, actor: str) -> dict[str, Any]:
        if self._op_lock.locked():
            raise ServiceError(
                "runtime_env_busy",
                "已有环境依赖变更任务正在执行，请等待完成后重试。",
                http_status=409,
            )
        async with self._op_lock:
            job = await asyncio.to_thread(
                self._create_job_sync,
                action="init",
                packages=[],
                actor=actor,
            )
            try:
                _venv_dir, output = await self._create_venv_if_needed()
                finished = await asyncio.to_thread(
                    self._finish_job_sync,
                    job["id"],
                    status="succeeded",
                    output_log=output,
                    error_message="",
                )
            except ServiceError as exc:
                await asyncio.to_thread(
                    self._finish_job_sync,
                    job["id"],
                    status="failed",
                    output_log=str(exc.data.get("outputLog") or ""),
                    error_message=exc.message,
                )
                raise
            except Exception as exc:  # noqa: BLE001 - ensure job record always closes
                await asyncio.to_thread(
                    self._finish_job_sync,
                    job["id"],
                    status="failed",
                    output_log="",
                    error_message=_short(exc),
                )
                raise ServiceError(
                    "runtime_env_init_failed",
                    f"初始化虚拟环境失败：{_short(exc)}",
                    http_status=500,
                ) from exc
        # 概况必须在释放锁后读取：busy 按 _op_lock 状态计算，持锁读取恒为 true，
        # 前端会一直停留在「任务执行中」而无法继续操作（WHTEST-755）。
        return {
            "job": finished,
            "overview": await self.get_overview_async(),
        }

    async def install_packages_async(
        self,
        *,
        packages: list[Any],
        actor: str,
    ) -> dict[str, Any]:
        if not isinstance(packages, list) or not packages:
            raise ServiceError("runtime_env_empty_packages", "请至少指定一个要安装的依赖包。", http_status=400)
        if len(packages) > MAX_PACKAGES_PER_REQUEST:
            raise ServiceError(
                "runtime_env_too_many_packages",
                f"单次最多安装 {MAX_PACKAGES_PER_REQUEST} 个依赖包。",
                http_status=400,
            )
        validated_specs: list[str] = []
        seen: set[str] = set()
        for raw in packages:
            spec, norm = validate_package_spec(raw)
            if norm not in seen:
                seen.add(norm)
                validated_specs.append(spec)

        if self._op_lock.locked():
            raise ServiceError(
                "runtime_env_busy",
                "已有环境依赖变更任务正在执行，请等待完成后重试。",
                http_status=409,
            )

        async with self._op_lock:
            raw_cfg = await asyncio.to_thread(lambda: self._load_config_raw(strict=True))
            job = await asyncio.to_thread(
                self._create_job_sync,
                action="install",
                packages=validated_specs,
                actor=actor,
            )
            logs: list[str] = []
            try:
                venv_dir, init_log = await self._create_venv_if_needed()
                if init_log:
                    logs.append(init_log)
                venv_python = _venv_python_path(venv_dir)
                uv_bin = _find_uv_binary()
                if uv_bin:
                    argv = [uv_bin, "pip", "install", "--python", str(venv_python)]
                else:
                    argv = [
                        str(venv_python),
                        "-m",
                        "pip",
                        "install",
                        "--disable-pip-version-check",
                        "--no-input",
                    ]
                index_url = str(raw_cfg.get("index_url") or "").strip()
                extra_index_url = str(raw_cfg.get("extra_index_url") or "").strip()
                if index_url:
                    argv.extend(["--index-url", index_url])
                if extra_index_url:
                    argv.extend(["--extra-index-url", extra_index_url])
                argv.extend(validated_specs)

                rc, output = await self._run_command(
                    argv,
                    # WHTEST-904：安装预算可经环境变量调大，慢网络下载大依赖包不再被固定时长掐断。
                    timeout=resolve_install_timeout_seconds(),
                    timeout_hint=(
                        f"下载大依赖包或网络较慢时，可经环境变量 {INSTALL_TIMEOUT_ENV}"
                        "（单位秒，上限 7200）调大安装超时后重试。"
                    ),
                )
                logs.append(output)
                combined_log = "\n".join(part for part in logs if part)
                if rc != 0:
                    err_msg = f"安装依赖失败（exit={rc}），请查看任务日志排查网络或包名版本。"
                    finished = await asyncio.to_thread(
                        self._finish_job_sync,
                        job["id"],
                        status="failed",
                        output_log=combined_log,
                        error_message=err_msg,
                    )
                    raise ServiceError(
                        "runtime_env_install_failed",
                        err_msg,
                        data={"jobId": finished["id"], "outputLog": finished.get("outputLog", "")},
                        http_status=400,
                    )
                await asyncio.to_thread(self._sync_custom_packages_config_sync, actor)
                finished = await asyncio.to_thread(
                    self._finish_job_sync,
                    job["id"],
                    status="succeeded",
                    output_log=combined_log,
                    error_message="",
                )
            except ServiceError as exc:
                if exc.code != "runtime_env_install_failed":
                    await asyncio.to_thread(
                        self._finish_job_sync,
                        job["id"],
                        status="failed",
                        output_log="\n".join(logs),
                        error_message=exc.message,
                    )
                raise
            except Exception as exc:  # noqa: BLE001
                await asyncio.to_thread(
                    self._finish_job_sync,
                    job["id"],
                    status="failed",
                    output_log="\n".join(logs),
                    error_message=_short(exc),
                )
                raise ServiceError(
                    "runtime_env_install_failed",
                    f"安装依赖异常：{_short(exc)}",
                    http_status=500,
                ) from exc
        # 概况必须在释放锁后读取：busy 按 _op_lock 状态计算，持锁读取恒为 true，
        # 前端安装完成后按钮会一直置灰无法继续安装（WHTEST-755）。
        return {
            "job": finished,
            "overview": await self.get_overview_async(),
        }

    async def uninstall_package_async(self, *, package_name: str, actor: str) -> dict[str, Any]:
        norm_name = validate_package_name(package_name)
        if norm_name in _PROTECTED_PACKAGES:
            raise ServiceError(
                "runtime_env_protected_package",
                f"核心工具包 {norm_name!r} 受保护，不允许卸载。",
                http_status=400,
            )

        if self._op_lock.locked():
            raise ServiceError(
                "runtime_env_busy",
                "已有环境依赖变更任务正在执行，请等待完成后重试。",
                http_status=409,
            )

        async with self._op_lock:
            if not self.is_initialized():
                raise ServiceError(
                    "runtime_env_not_initialized",
                    "插件隔离环境尚未初始化，无可卸载的自定义包。",
                    http_status=400,
                )
            custom_packages, _ = await asyncio.to_thread(self._inspect_packages_sync)
            custom_names = {p["normalizedName"] for p in custom_packages}
            if norm_name not in custom_names:
                raise ServiceError(
                    "runtime_env_package_not_custom",
                    f"包 {norm_name!r} 不在插件自定义依赖中（宿主基础依赖受保护，不可卸载）。",
                    http_status=404,
                )

            job = await asyncio.to_thread(
                self._create_job_sync,
                action="uninstall",
                packages=[norm_name],
                actor=actor,
            )
            venv_dir = self.venv_dir
            assert venv_dir is not None
            venv_python = _venv_python_path(venv_dir)
            uv_bin = _find_uv_binary()
            if uv_bin:
                argv = [uv_bin, "pip", "uninstall", "--python", str(venv_python), norm_name]
            else:
                argv = [str(venv_python), "-m", "pip", "uninstall", "-y", "--no-input", norm_name]
            try:
                rc, output = await self._run_command(argv, timeout=UNINSTALL_TIMEOUT_SECONDS)
                if rc != 0:
                    err_msg = f"卸载依赖 {norm_name!r} 失败（exit={rc}）。"
                    finished = await asyncio.to_thread(
                        self._finish_job_sync,
                        job["id"],
                        status="failed",
                        output_log=output,
                        error_message=err_msg,
                    )
                    raise ServiceError(
                        "runtime_env_uninstall_failed",
                        err_msg,
                        data={"jobId": finished["id"], "outputLog": finished.get("outputLog", "")},
                        http_status=400,
                    )
                await asyncio.to_thread(self._sync_custom_packages_config_sync, actor)
                finished = await asyncio.to_thread(
                    self._finish_job_sync,
                    job["id"],
                    status="succeeded",
                    output_log=output,
                    error_message="",
                )
            except ServiceError as exc:
                if exc.code != "runtime_env_uninstall_failed":
                    await asyncio.to_thread(
                        self._finish_job_sync,
                        job["id"],
                        status="failed",
                        output_log="",
                        error_message=exc.message,
                    )
                raise
            except Exception as exc:  # noqa: BLE001
                await asyncio.to_thread(
                    self._finish_job_sync,
                    job["id"],
                    status="failed",
                    output_log="",
                    error_message=_short(exc),
                )
                raise ServiceError(
                    "runtime_env_uninstall_failed",
                    f"卸载依赖异常：{_short(exc)}",
                    http_status=500,
                ) from exc
        # 概况必须在释放锁后读取：busy 按 _op_lock 状态计算，持锁读取恒为 true，
        # 前端会一直停留在「任务执行中」而无法继续操作（WHTEST-755）。
        return {
            "job": finished,
            "overview": await self.get_overview_async(),
        }

    async def list_jobs_async(self, *, limit: int = 30) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_jobs_sync, limit)

    async def get_job_async(self, job_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._get_job_sync, job_id)
