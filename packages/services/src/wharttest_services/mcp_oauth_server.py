"""Platform MCP OAuth 2.1 Authorization Server & Grant Store.

Implements RFC 9728 / RFC 8414 / RFC 7591 / RFC 7636 (PKCE S256) / RFC 7009 for the
platform MCP server (`/mcp`):
- PostgreSQL 16 direct-write tables (`core_mcp_oauth_clients`, `core_mcp_oauth_codes`,
  `core_mcp_oauth_grants`) declared in `CORE_SCHEMA_DDL`; never enters L1 pickle snapshots.
- Authorization codes, access tokens, refresh tokens, and optional client secrets are stored
  strictly as SHA-256 hashes (never plaintext).
- Supports explicit memory-only fallback (`WHARTTEST_MEMORY_ONLY=1` / `_dsn is None`). When
  PostgreSQL is configured, connectivity or query failures fail closed with 503.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlparse, urlunparse

from wharttest_contracts import ServiceError

from .node_store import _json_rows, _json_write
from .oplogs import CoreOperationLogService
from .pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.mcp_oauth_server")

CLIENTS_TABLE = "core_mcp_oauth_clients"
CODES_TABLE = "core_mcp_oauth_codes"
GRANTS_TABLE = "core_mcp_oauth_grants"

SUPPORTED_SCOPES: tuple[str, ...] = ("mcp:tools", "mcp:read")
# 未传 scope 的客户端（主流 MCP 客户端写法）按最小权限默认只读，放宽到 mcp:tools 须由用户在同意页显式选择。
DEFAULT_SCOPE = "mcp:read"
ALLOWED_TTL_DAYS: frozenset[int] = frozenset({7, 30, 90, 365})
DEFAULT_TTL_DAYS = 30
ACCESS_TOKEN_TTL_SECONDS = 7200  # 2 hours
AUTH_CODE_TTL_SECONDS = 300  # 5 minutes
LAST_USED_THROTTLE_SECONDS = 60.0

_PG_RETRY_BACKOFF_SECONDS = 30.0
_PG_CONNECT_TIMEOUT = 3.0
_PG_STATEMENT_TIMEOUT_MS = 5000
_DCR_WINDOW_SECONDS = 600.0
_DCR_MAX_PER_WINDOW = 30
# WHTEST-1012: /oauth/authorize 是人类浏览器授权流程，办公 NAT/公司代理共享同一出口 IP，
# 机器注册的 DCR 阈值（30/10 分钟）会误限批量 MCP 客户端接入；独立放宽到 120/10 分钟/IP。
# 仍是纯内存滑动窗口判定（无 IO），窗口长度与过期清扫与 DCR 共用。
_AUTHORIZE_MAX_PER_WINDOW = 120
# 限流字典按来源 IP 只增不删会随见过的 IP 数单调增长：至多每这么久扫一次，整窗都过期的 IP 直接丢掉。
_DCR_SWEEP_INTERVAL_SECONDS = 60.0
# 无效令牌负向缓存（WHTEST-808）：TTL 内重复校验同一哈希直接拒绝、不再持锁查 PG；
# 上限防止攻击者高频变换伪造令牌把字典撑爆，超限时清过期、仍满则整体清空。
_INVALID_TOKEN_CACHE_TTL_SECONDS = 30.0
_INVALID_TOKEN_CACHE_MAX_ENTRIES = 4096
_INVALID_TOKEN_CACHE_SWEEP_INTERVAL_SECONDS = 60.0
_MAX_REDIRECT_URIS = 10
_MAX_REDIRECT_URI_LEN = 512
# 过期授权码清理：签发 / 消费路径上节流顺带删一批，start() 时分批清一次历史存量；
# 过期后再多留一个授权码 TTL，刚过期就被重放的码仍能命中重放检测、撤销其关联授权（RFC 6749 §4.1.2）。
_CODE_PURGE_INTERVAL_SECONDS = 60.0
_CODE_PURGE_GRACE_SECONDS = AUTH_CODE_TTL_SECONDS
_CODE_PURGE_BATCH_SIZE = 5000
_CODE_PURGE_MAX_BATCHES = 50

_CUSTOM_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]{1,31}$")
_FORBIDDEN_SCHEMES = frozenset(
    {"javascript", "data", "vbscript", "file", "blob", "about", "ftp", "ws", "wss"}
)
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9\-_]{43,128}$")

_is_infra_error = CoreOperationLogService._is_infra_error


def _now() -> datetime:
    return datetime.now(UTC)


def _now_iso() -> str:
    return _now().isoformat()


def _parse_iso(raw: str | None) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _delete_expired_codes_batch(conn: PostgresWireConnection, cutoff_iso: str) -> int:
    """删一批 `expires_at` 早于 cutoff 的授权码（走 `idx_mcp_oauth_codes_expires`），返回删除行数。

    分批是为了不撞上常驻连接的 statement_timeout：历史存量再大，单批也只是毫秒级。
    """
    rows = conn.execute(
        f"WITH gone AS (DELETE FROM {CODES_TABLE} WHERE ctid IN "
        f"(SELECT ctid FROM {CODES_TABLE} WHERE expires_at < ? LIMIT ?) RETURNING 1) "
        "SELECT COUNT(*) AS cnt FROM gone",
        (cutoff_iso, _CODE_PURGE_BATCH_SIZE),
    )
    return int(rows[0]["cnt"]) if rows else 0


def _no_nul(label: str, value: str) -> str:
    if "\x00" in value:
        raise ServiceError("invalid_request", f"{label} 包含非法字符", http_status=400)
    return value


def _validate_redirect_uri(uri: str) -> str:
    clean = _no_nul("redirect_uri", str(uri or "").strip())
    if not clean or len(clean) > _MAX_REDIRECT_URI_LEN:
        raise ServiceError("invalid_redirect_uri", "redirect_uri 不能为空且长度不得超过 512 字符", http_status=400)
    if any(ch.isspace() or ord(ch) < 32 for ch in clean):
        raise ServiceError("invalid_redirect_uri", "redirect_uri 不能包含空白或控制字符", http_status=400)
    parsed = urlparse(clean)
    if parsed.fragment:
        raise ServiceError("invalid_redirect_uri", "redirect_uri 不能包含 # 片段", http_status=400)
    scheme = (parsed.scheme or "").lower()
    if not scheme or scheme in _FORBIDDEN_SCHEMES:
        raise ServiceError("invalid_redirect_uri", f"不支持的 redirect_uri 协议：{scheme or '空'}", http_status=400)
    if scheme == "https":
        if not parsed.hostname:
            raise ServiceError("invalid_redirect_uri", "https redirect_uri 必须包含主机名", http_status=400)
        return clean
    if scheme == "http":
        host = (parsed.hostname or "").lower()
        if host not in _LOOPBACK_HOSTS:
            raise ServiceError(
                "invalid_redirect_uri",
                "http redirect_uri 仅允许本机回环地址（localhost / 127.0.0.1 / [::1]）",
                http_status=400,
            )
        return clean
    if not _CUSTOM_SCHEME_RE.match(scheme):
        raise ServiceError("invalid_redirect_uri", f"非法的自定义回调协议：{scheme}", http_status=400)
    if not (parsed.netloc or parsed.path):
        raise ServiceError("invalid_redirect_uri", "自定义协议 redirect_uri 缺少回调路径", http_status=400)
    return clean


def _redirect_uri_matches(registered: list[str], candidate: str) -> bool:
    if candidate in registered:
        return True
    # RFC 8252 §7.3: loopback redirect URIs may vary ephemeral port on /authorize
    cand = urlparse(candidate)
    if (cand.scheme or "").lower() != "http" or (cand.hostname or "").lower() not in _LOOPBACK_HOSTS:
        return False
    for reg_raw in registered:
        reg = urlparse(reg_raw)
        if (
            (reg.scheme or "").lower() == "http"
            and (reg.hostname or "").lower() == (cand.hostname or "").lower()
            and reg.path == cand.path
            and reg.query == cand.query
        ):
            return True
    return False


def normalize_mcp_scope(raw_scope: str | None) -> str:
    """Normalize requested OAuth scope to one of the supported MCP server scopes."""
    parts = [token.strip() for token in str(raw_scope or "").split() if token.strip()]
    if not parts:
        return DEFAULT_SCOPE
    # Respect mcp:read when explicitly narrowed; mcp:tools grants full access to exposed tools.
    if "mcp:tools" in parts:
        return "mcp:tools"
    if "mcp:read" in parts:
        return "mcp:read"
    # Unknown third-party scopes fall back to least-privilege mcp:read only if unknown-only,
    # unless client sent standard MCP wildcard/default. Keep fail-closed to mcp:read on unknown scopes.
    return "mcp:read"


def normalize_resource_url(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    parsed = urlparse(text)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    clean_path = (parsed.path or "").rstrip("/") or "/mcp"
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), clean_path, "", "", ""))


def append_query_params(base_uri: str, params: dict[str, str]) -> str:
    parsed = urlparse(base_uri)
    existing = parsed.query
    extra = urlencode([(k, v) for k, v in params.items() if v != ""])
    merged = f"{existing}&{extra}" if existing and extra else (existing or extra)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, merged, ""))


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


def _decode_allowed_tools(raw: Any) -> list[str]:
    return list(dict.fromkeys(str(v).strip() for v in _decode_json_list(raw) if str(v).strip()))


def _encode_allowed_tools(values: list[str] | None) -> str:
    clean = list(dict.fromkeys(str(v).strip() for v in (values or []) if str(v).strip()))
    return json.dumps(clean, ensure_ascii=False)


def _effective_grant_status(row: dict[str, Any], *, now_dt: datetime | None = None) -> str:
    status = str(row.get("status") or "active")
    if status == "revoked":
        return "revoked"
    ref_exp = _parse_iso(row.get("refresh_expires_at"))
    acc_exp = _parse_iso(row.get("access_expires_at"))
    check = now_dt or _now()
    if ref_exp is not None and ref_exp <= check:
        return "expired"
    if ref_exp is None and acc_exp is not None and acc_exp <= check:
        return "expired"
    return "active"


def _serialize_grant(row: dict[str, Any], *, now_dt: datetime | None = None) -> dict[str, Any]:
    effective = _effective_grant_status(row, now_dt=now_dt)
    return {
        "id": str(row.get("id") or ""),
        "clientId": str(row.get("client_id") or ""),
        "clientName": str(row.get("client_name") or row.get("client_id") or ""),
        "authType": str(row.get("auth_type") or "oauth"),
        "scope": str(row.get("scope") or DEFAULT_SCOPE),
        "allowedTools": _decode_allowed_tools(row.get("allowed_tools_json")),
        "userId": str(row.get("user_id") or ""),
        "userName": str(row.get("user_name") or ""),
        "userEmail": str(row.get("user_email") or ""),
        "tokenPrefix": str(row.get("access_token_prefix") or ""),
        "status": effective,
        "createdAt": str(row.get("created_at") or ""),
        "lastUsedAt": str(row.get("last_used_at") or ""),
        "expiresAt": str(row.get("refresh_expires_at") or row.get("access_expires_at") or ""),
        "revokedAt": str(row.get("revoked_at") or ""),
        "revokedBy": str(row.get("revoked_by") or ""),
    }


class CoreMcpOAuthServerService:
    """Thread-safe OAuth 2.1 authorization server & grant store for Platform MCP."""

    def __init__(self) -> None:
        self._dsn: str | None = None
        self._lock = threading.Lock()
        self._conn: PostgresWireConnection | None = None
        self._conn_dsn: str | None = None
        self._write_retry_after: float = 0.0
        self._read_retry_after: float = 0.0
        self._mem_clients: dict[str, dict[str, Any]] = {}
        self._mem_codes: dict[str, dict[str, Any]] = {}
        self._mem_grants: dict[str, dict[str, Any]] = {}
        self._dcr_windows: dict[str, list[float]] = {}
        self._last_used_touch: dict[str, float] = {}
        self._invalid_token_cache: dict[str, float] = {}
        self._invalid_token_sweep_at: float = float("-inf")
        self._dcr_sweep_at: float = float("-inf")
        self._last_code_purge_at: float = float("-inf")

    @property
    def needs_io(self) -> bool:
        return bool(self._dsn)

    @property
    def memory_only(self) -> bool:
        return not self._dsn

    def bind_persistence(self, manager: Any) -> None:
        dsn = getattr(manager, "dsn", None)
        if getattr(manager, "memory_only", False):
            dsn = None
        dsn = dsn if isinstance(dsn, str) and dsn else None
        with self._lock:
            if dsn == self._dsn:
                return
            self._close_connection()
            self._dsn = dsn
            self._write_retry_after = 0.0
            self._read_retry_after = 0.0
            self._last_code_purge_at = float("-inf")
            self._mem_clients.clear()
            self._mem_codes.clear()
            self._mem_grants.clear()
            self._last_used_touch.clear()
            self._invalid_token_cache.clear()
            self._invalid_token_sweep_at = float("-inf")

    def reset(self) -> None:
        with self._lock:
            self._mem_clients.clear()
            self._mem_codes.clear()
            self._mem_grants.clear()
            self._dcr_windows.clear()
            self._last_used_touch.clear()
            self._invalid_token_cache.clear()
            self._invalid_token_sweep_at = float("-inf")
            self._dcr_sweep_at = float("-inf")
            self._last_code_purge_at = float("-inf")

    def close(self) -> None:
        with self._lock:
            self._close_connection()

    def _close_connection(self) -> None:
        conn, self._conn, self._conn_dsn = self._conn, None, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _connection(self) -> PostgresWireConnection:
        if self._conn is not None and self._conn_dsn == self._dsn:
            return self._conn
        self._close_connection()
        if not self._dsn:
            raise ServiceError(
                "mcp_oauth_store_unavailable",
                "MCP OAuth 存储未绑定 PostgreSQL。",
                http_status=503,
            )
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
            except ServiceError:
                raise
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
                "MCP OAuth 存储%s PostgreSQL 失败，%s 秒内不再重试：%s",
                "写入" if write else "读取",
                int(_PG_RETRY_BACKOFF_SECONDS),
                _short(exc),
            )
        else:
            logger.warning("MCP OAuth 存储%s失败：%s", "写入" if write else "读取", _short(exc))

    def _note_healthy_locked(self) -> None:
        self._write_retry_after = 0.0
        self._read_retry_after = 0.0

    def _read_pg(self, op: Any) -> Any:
        with self._lock:
            if time.monotonic() < self._read_retry_after:
                raise ServiceError(
                    "mcp_oauth_store_unavailable",
                    "MCP 授权存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                )
            try:
                result = self._run_locked(op)
            except ServiceError:
                raise
            except Exception as exc:
                self._classify_locked(exc, write=False)
                raise ServiceError(
                    "mcp_oauth_store_unavailable",
                    "MCP 授权存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                ) from exc
            self._note_healthy_locked()
            return result

    def _write_pg(self, op: Any, *, retry: bool = True) -> Any:
        with self._lock:
            if time.monotonic() < self._write_retry_after:
                raise ServiceError(
                    "mcp_oauth_store_unavailable",
                    "MCP 授权存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                )
            try:
                result = self._run_locked(op, retry=retry)
            except ServiceError:
                raise
            except Exception as exc:
                self._classify_locked(exc, write=True)
                raise ServiceError(
                    "mcp_oauth_store_unavailable",
                    "MCP 授权存储（PostgreSQL）当前不可用，请稍后重试。",
                    http_status=503,
                ) from exc
            self._note_healthy_locked()
            return result

    # ------------------------------------------------------------------
    # Expired Authorization Code Cleanup
    # ------------------------------------------------------------------
    def _expired_code_cutoff(self) -> datetime:
        return _now() - timedelta(seconds=_CODE_PURGE_GRACE_SECONDS)

    def _maybe_purge_expired_codes_locked(self, conn: PostgresWireConnection | None) -> None:
        """签发 / 消费授权码时节流顺带清一批过期码（PG 与内存同口径）。

        清理失败只记日志：主语句已经成功，不能让一次尽力而为的清理把签发 / 消费变成失败。
        """
        now_mono = time.monotonic()
        if now_mono - self._last_code_purge_at < _CODE_PURGE_INTERVAL_SECONDS:
            return
        self._last_code_purge_at = now_mono
        cutoff = self._expired_code_cutoff()
        if conn is None:
            for code_hash in [
                h
                for h, rec in self._mem_codes.items()
                if (_parse_iso(rec.get("expires_at")) or cutoff) <= cutoff
            ]:
                del self._mem_codes[code_hash]
            return
        try:
            _delete_expired_codes_batch(conn, cutoff.isoformat())
        except Exception as exc:  # noqa: BLE001 - 清理尽力而为，不影响已成功的主语句
            logger.debug("MCP OAuth 过期授权码清理跳过：%s", _short(exc))

    def _with_code_purge(self, op: Any) -> Any:
        """包一层 PG 写操作：主语句成功后再在同一连接上顺带做过期码清理。"""

        def _run(conn: PostgresWireConnection) -> Any:
            result = op(conn)
            self._maybe_purge_expired_codes_locked(conn)
            return result

        return _run

    def purge_expired_codes(self) -> int:
        """删除已过期的授权码（PG 直写、分批），返回删除行数；内存模式返回 0。失败只告警、不抛出。"""
        if not self._dsn:
            return 0
        cutoff_iso = self._expired_code_cutoff().isoformat()
        deleted = 0

        def _purge(conn: PostgresWireConnection) -> None:
            nonlocal deleted
            for _ in range(_CODE_PURGE_MAX_BATCHES):
                batch = _delete_expired_codes_batch(conn, cutoff_iso)
                deleted += batch
                if batch < _CODE_PURGE_BATCH_SIZE:
                    break

        try:
            self._write_pg(_purge)
        except Exception as exc:  # noqa: BLE001 - 清理是尽力而为，不能影响授权流程
            logger.warning("MCP OAuth 过期授权码清理失败（不影响授权流程）：%s", _short(exc))
        return deleted

    async def start(self) -> None:
        """启动时清一次过期授权码（含历史存量）；之后的清理由签发 / 消费路径节流顺带完成。"""
        if not self.needs_io:
            return
        await asyncio.to_thread(self.purge_expired_codes)

    # ------------------------------------------------------------------
    # RFC 7591 Dynamic Client Registration
    # ------------------------------------------------------------------
    def _sweep_stale_dcr_windows_locked(self, now: float, cutoff: float) -> None:
        """整窗都已过期的来源 IP 直接丢掉（时间戳按单调递增追加，末尾即最新一条）。"""
        if now - self._dcr_sweep_at < _DCR_SWEEP_INTERVAL_SECONDS:
            return
        self._dcr_sweep_at = now
        stale = [k for k, stamps in self._dcr_windows.items() if not stamps or stamps[-1] <= cutoff]
        for key in stale:
            del self._dcr_windows[key]

    def _enforce_ip_rate_limit(
        self,
        client_ip: str,
        *,
        key_prefix: str = "",
        message: str,
        max_per_window: int = _DCR_MAX_PER_WINDOW,
    ) -> None:
        """按来源 IP 的滑动窗口限流：与 DCR 共用 `_dcr_windows` 字典、窗口与过期清扫，
        `key_prefix` 区分入口，`max_per_window` 按入口独立设阈值（WHTEST-1012）。"""
        key = f"{key_prefix}{(client_ip or 'unknown').strip()[:64]}"
        now = time.monotonic()
        cutoff = now - _DCR_WINDOW_SECONDS
        with self._lock:
            self._sweep_stale_dcr_windows_locked(now, cutoff)
            window = [ts for ts in self._dcr_windows.get(key, []) if ts > cutoff]
            if len(window) >= max_per_window:
                self._dcr_windows[key] = window
                raise ServiceError("rate_limited", message, http_status=429)
            window.append(now)
            self._dcr_windows[key] = window

    def _enforce_dcr_rate_limit(self, client_ip: str) -> None:
        self._enforce_ip_rate_limit(client_ip, message="客户端注册请求过于频繁，请稍后再试。")

    def enforce_authorize_rate_limit(self, client_ip: str) -> None:
        """`/oauth/authorize` 公开入口按来源 IP 限流（WHTEST-808）：匿名刷 client 查询在进 PG 前被 429 拦下。
        阈值独立于 DCR（WHTEST-1012）：浏览器授权流程按 120/10 分钟/IP，共享出口 IP 的批量接入不被误限。"""
        self._enforce_ip_rate_limit(
            client_ip,
            key_prefix="authorize:",
            message="授权请求过于频繁，请稍后再试。",
            max_per_window=_AUTHORIZE_MAX_PER_WINDOW,
        )

    def _remember_invalid_token(self, token_hash: str, now_mono: float) -> None:
        """负向缓存刚确认无效的令牌哈希：TTL 内重复校验直接拒绝，不持锁查 PG。"""
        with self._lock:
            self._sweep_invalid_token_cache_locked(now_mono)
            self._invalid_token_cache[token_hash] = now_mono + _INVALID_TOKEN_CACHE_TTL_SECONDS

    def _sweep_invalid_token_cache_locked(self, now_mono: float) -> None:
        """负向缓存有界化：节流间隔内只清过期项；攻击者高频变换伪造令牌导致仍满时整体清空，字典大小有界。"""
        if now_mono - self._invalid_token_sweep_at >= _INVALID_TOKEN_CACHE_SWEEP_INTERVAL_SECONDS:
            self._invalid_token_sweep_at = now_mono
            stale = [
                key for key, deadline in self._invalid_token_cache.items() if deadline <= now_mono
            ]
            for key in stale:
                del self._invalid_token_cache[key]
        if len(self._invalid_token_cache) >= _INVALID_TOKEN_CACHE_MAX_ENTRIES:
            self._invalid_token_cache.clear()

    def register_client(
        self,
        payload: dict[str, Any],
        *,
        client_ip: str = "",
    ) -> dict[str, Any]:
        self._enforce_dcr_rate_limit(client_ip)
        raw_uris = payload.get("redirect_uris")
        if not isinstance(raw_uris, list) or not raw_uris:
            raise ServiceError("invalid_redirect_uri", "redirect_uris 必须是非空数组", http_status=400)
        if len(raw_uris) > _MAX_REDIRECT_URIS:
            raise ServiceError(
                "invalid_redirect_uri",
                f"redirect_uris 最多允许 {_MAX_REDIRECT_URIS} 条",
                http_status=400,
            )
        redirect_uris: list[str] = []
        seen: set[str] = set()
        for entry in raw_uris:
            if not isinstance(entry, str):
                raise ServiceError("invalid_redirect_uri", "redirect_uris 每一项必须是字符串", http_status=400)
            valid = _validate_redirect_uri(entry)
            if valid not in seen:
                seen.add(valid)
                redirect_uris.append(valid)

        raw_name = _no_nul("client_name", str(payload.get("client_name") or "").strip())
        client_name = (raw_name or "MCP Client")[:120]
        client_uri = _no_nul("client_uri", str(payload.get("client_uri") or "").strip())[:300]
        software_id = _no_nul("software_id", str(payload.get("software_id") or "").strip())[:120]

        auth_method = str(payload.get("token_endpoint_auth_method") or "none").strip() or "none"
        if auth_method not in {"none", "client_secret_post"}:
            raise ServiceError(
                "invalid_client_metadata",
                "仅支持 token_endpoint_auth_method=none 或 client_secret_post",
                http_status=400,
            )

        raw_grants = payload.get("grant_types")
        if raw_grants is None:
            grant_types = ["authorization_code", "refresh_token"]
        elif isinstance(raw_grants, list) and raw_grants:
            grant_types = [str(g).strip() for g in raw_grants if str(g).strip()]
            allowed_grants = {"authorization_code", "refresh_token"}
            if "authorization_code" not in grant_types or any(g not in allowed_grants for g in grant_types):
                raise ServiceError(
                    "invalid_client_metadata",
                    "grant_types 仅支持 authorization_code 与 refresh_token",
                    http_status=400,
                )
        else:
            raise ServiceError("invalid_client_metadata", "grant_types 格式不正确", http_status=400)

        client_id = f"mcpc_{secrets.token_hex(12)}"
        raw_secret = f"mcps_{secrets.token_hex(24)}" if auth_method == "client_secret_post" else ""
        secret_hash = _sha256_hex(raw_secret) if raw_secret else ""
        now_dt = _now()
        now_iso = now_dt.isoformat()
        row = {
            "client_id": client_id,
            "client_name": client_name,
            "redirect_uris_json": json.dumps(redirect_uris, ensure_ascii=False),
            "grant_types_json": json.dumps(grant_types, ensure_ascii=False),
            "token_endpoint_auth_method": auth_method,
            "client_secret_hash": secret_hash,
            "client_uri": client_uri,
            "software_id": software_id,
            "created_at": now_iso,
            "last_used_at": "",
        }
        if not self._dsn:
            with self._lock:
                self._mem_clients[client_id] = dict(row)
        else:
            sql = (
                f"INSERT INTO {CLIENTS_TABLE} "
                "(client_id, client_name, redirect_uris_json, grant_types_json, "
                "token_endpoint_auth_method, client_secret_hash, client_uri, software_id, created_at, last_used_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            params = (
                row["client_id"],
                row["client_name"],
                row["redirect_uris_json"],
                row["grant_types_json"],
                row["token_endpoint_auth_method"],
                row["client_secret_hash"],
                row["client_uri"],
                row["software_id"],
                row["created_at"],
                row["last_used_at"],
            )
            self._write_pg(lambda conn: conn.execute(sql, params))

        resp: dict[str, Any] = {
            "client_id": client_id,
            "client_name": client_name,
            "redirect_uris": redirect_uris,
            "grant_types": grant_types,
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
            "client_id_issued_at": int(now_dt.timestamp()),
        }
        if raw_secret:
            resp["client_secret"] = raw_secret
            resp["client_secret_expires_at"] = 0
        if client_uri:
            resp["client_uri"] = client_uri
        if software_id:
            resp["software_id"] = software_id
        return resp

    def _get_client(self, client_id: str) -> dict[str, Any] | None:
        clean = _no_nul("client_id", str(client_id or "").strip())
        if not clean:
            return None
        if not self._dsn:
            with self._lock:
                found = self._mem_clients.get(clean)
                return dict(found) if found is not None else None
        rows = self._read_pg(
            lambda conn: _json_rows(
                conn,
                f"SELECT * FROM {CLIENTS_TABLE} WHERE client_id = ?",
                (clean,),
            )
        )
        return rows[0] if rows else None

    # ------------------------------------------------------------------
    # Authorization Request Validation & Decision (Code Issuance)
    # ------------------------------------------------------------------
    def validate_authorize_trust(self, *, client_id: str, redirect_uri: str) -> dict[str, Any]:
        """只校验授权请求的可信前提：client_id 已注册且 redirect_uri 与其注册地址匹配。

        任一失败都抛 `ServiceError`，调用方绝不能把请求重定向到该 redirect_uri；
        通过则返回 `{"client", "redirectUri"}`，供需要回调 `error` 的路径复用。
        """
        client = self._get_client(client_id)
        if not client:
            raise ServiceError("invalid_client", "未注册的 OAuth 客户端（client_id 无效）", http_status=400)
        clean_redirect = _validate_redirect_uri(redirect_uri)
        registered = _decode_json_list(client.get("redirect_uris_json"))
        if not _redirect_uri_matches(registered, clean_redirect):
            raise ServiceError("invalid_redirect_uri", "redirect_uri 与客户端注册地址不匹配", http_status=400)
        return {"client": client, "redirectUri": clean_redirect}

    def validate_authorize_request(
        self,
        *,
        response_type: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str = "",
        state: str = "",
        resource: str = "",
    ) -> dict[str, Any]:
        # RFC 6749 §4.1.2.1：client_id / redirect_uri 必须先于其它参数校验——这两项任一不可信都
        # 不得重定向（防开放重定向），只有二者可信后才允许把参数错误以 `error` 回调告知客户端。
        trusted = self.validate_authorize_trust(client_id=client_id, redirect_uri=redirect_uri)
        client = trusted["client"]
        if str(response_type or "").strip() != "code":
            raise ServiceError("unsupported_response_type", "仅支持 response_type=code", http_status=400)

        method = str(code_challenge_method or "").strip()
        challenge = _no_nul("code_challenge", str(code_challenge or "").strip())
        if method != "S256" or not _PKCE_CHALLENGE_RE.match(challenge):
            raise ServiceError(
                "invalid_request",
                "OAuth 2.1 强制要求 PKCE S256（code_challenge / code_challenge_method=S256）",
                http_status=400,
            )

        clean_state = _no_nul("state", str(state or "").strip())[:512]
        clean_resource = normalize_resource_url(resource)
        normalized_scope = normalize_mcp_scope(scope)
        return {
            "clientId": str(client["client_id"]),
            "clientName": str(client["client_name"]),
            "clientUri": str(client.get("client_uri") or ""),
            "redirectUri": trusted["redirectUri"],
            "scope": normalized_scope,
            "state": clean_state,
            "resource": clean_resource,
            "codeChallenge": challenge,
            "codeChallengeMethod": "S256",
        }

    def issue_authorization_code(
        self,
        *,
        request_meta: dict[str, Any],
        tenant_id: str,
        user_id: str,
        user_name: str,
        user_email: str,
        approved_scope: str | None = None,
        allowed_tools: list[str] | None = None,
        ttl_days: int = DEFAULT_TTL_DAYS,
    ) -> dict[str, Any]:
        scope = normalize_mcp_scope(approved_scope or request_meta["scope"])
        allowed_tools_json = _encode_allowed_tools(allowed_tools)
        days = int(ttl_days) if int(ttl_days) in ALLOWED_TTL_DAYS else DEFAULT_TTL_DAYS
        raw_code = f"wht_mcp_code_{secrets.token_urlsafe(32)}"
        code_hash = _sha256_hex(raw_code)
        now_dt = _now()
        expires_at = (now_dt + timedelta(seconds=AUTH_CODE_TTL_SECONDS)).isoformat()
        row = {
            "code_hash": code_hash,
            "client_id": str(request_meta["clientId"]),
            "tenant_id": str(tenant_id or "t-1"),
            "user_id": str(user_id),
            "user_name": str(user_name or "")[:120],
            "user_email": str(user_email or "")[:200],
            "redirect_uri": str(request_meta["redirectUri"]),
            "scope": scope,
            "allowed_tools_json": allowed_tools_json,
            "resource": str(request_meta.get("resource") or ""),
            "code_challenge": str(request_meta["codeChallenge"]),
            "code_challenge_method": "S256",
            "grant_ttl_days": days,
            "grant_id": "",
            "expires_at": expires_at,
            "used_at": "",
            "created_at": now_dt.isoformat(),
        }
        if not self._dsn:
            with self._lock:
                self._maybe_purge_expired_codes_locked(None)
                self._mem_codes[code_hash] = dict(row)
        else:
            sql = (
                f"INSERT INTO {CODES_TABLE} "
                "(code_hash, client_id, tenant_id, user_id, user_name, user_email, redirect_uri, "
                "scope, allowed_tools_json, resource, code_challenge, code_challenge_method, "
                "grant_ttl_days, grant_id, expires_at, used_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            params = (
                row["code_hash"],
                row["client_id"],
                row["tenant_id"],
                row["user_id"],
                row["user_name"],
                row["user_email"],
                row["redirect_uri"],
                row["scope"],
                row["allowed_tools_json"],
                row["resource"],
                row["code_challenge"],
                row["code_challenge_method"],
                row["grant_ttl_days"],
                row["grant_id"],
                row["expires_at"],
                row["used_at"],
                row["created_at"],
            )
            self._write_pg(self._with_code_purge(lambda conn: conn.execute(sql, params)))

        redirect_to = append_query_params(
            str(request_meta["redirectUri"]),
            {"code": raw_code, "state": str(request_meta.get("state") or "")},
        )
        return {
            "redirectTo": redirect_to,
            "scope": scope,
            "ttlDays": days,
            "clientId": row["client_id"],
            "clientName": str(request_meta["clientName"]),
        }

    # ------------------------------------------------------------------
    # Token Exchange & Refresh Rotation (OAuth 2.1)
    # ------------------------------------------------------------------
    def _verify_client_auth(
        self, client: dict[str, Any], *, client_secret: str | None
    ) -> None:
        method = str(client.get("token_endpoint_auth_method") or "none")
        if method == "none":
            return
        expected_hash = str(client.get("client_secret_hash") or "")
        provided = str(client_secret or "").strip()
        if not expected_hash or not provided or not hmac.compare_digest(_sha256_hex(provided), expected_hash):
            raise ServiceError("invalid_client", "客户端密钥校验失败", http_status=401)

    def _revoke_grant_by_id_unlocked_or_pg(self, grant_id: str, *, revoked_by: str) -> None:
        if not grant_id:
            return
        now_iso = _now_iso()
        if not self._dsn:
            with self._lock:
                row = self._mem_grants.get(grant_id)
                if row and row.get("status") != "revoked":
                    row["status"] = "revoked"
                    row["access_token_hash"] = ""
                    row["refresh_token_hash"] = ""
                    row["revoked_at"] = now_iso
                    row["revoked_by"] = revoked_by
            return
        self._write_pg(
            lambda conn: conn.execute(
                f"UPDATE {GRANTS_TABLE} "
                "SET status = 'revoked', access_token_hash = '', refresh_token_hash = '', "
                "revoked_at = ?, revoked_by = ? WHERE id = ? AND status != 'revoked'",
                (now_iso, revoked_by, grant_id),
            )
        )

    def exchange_authorization_code(
        self,
        *,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
        client_secret: str | None = None,
        resource: str = "",
        user_agent: str = "",
        client_ip: str = "",
    ) -> dict[str, Any]:
        raw_code = _no_nul("code", str(code or "").strip())
        clean_client_id = _no_nul("client_id", str(client_id or "").strip())
        clean_redirect = _no_nul("redirect_uri", str(redirect_uri or "").strip())
        verifier = _no_nul("code_verifier", str(code_verifier or "").strip())
        if not raw_code or not clean_client_id or not clean_redirect or not verifier:
            raise ServiceError("invalid_request", "缺少 code / client_id / redirect_uri / code_verifier", http_status=400)
        if not _PKCE_VERIFIER_RE.match(verifier):
            raise ServiceError("invalid_grant", "code_verifier 格式不合法", http_status=400)

        client = self._get_client(clean_client_id)
        if not client:
            raise ServiceError("invalid_client", "无效的 client_id", http_status=401)
        self._verify_client_auth(client, client_secret=client_secret)

        code_hash = _sha256_hex(raw_code)
        now_dt = _now()
        now_iso = now_dt.isoformat()
        grant_id = f"mcpg_{secrets.token_hex(12)}"

        # Atomic single-use consumption with replay detection.
        consumed: dict[str, Any] | None = None
        replay_grant_id = ""
        if not self._dsn:
            with self._lock:
                self._maybe_purge_expired_codes_locked(None)
                rec = self._mem_codes.get(code_hash)
                if rec is None:
                    raise ServiceError("invalid_grant", "授权码无效或已过期", http_status=400)
                if rec.get("used_at"):
                    replay_grant_id = str(rec.get("grant_id") or "")
                else:
                    rec["used_at"] = now_iso
                    rec["grant_id"] = grant_id
                    consumed = dict(rec)
        else:
            def _consume(conn: PostgresWireConnection) -> tuple[dict[str, Any] | None, str]:
                rows = _json_write(
                    conn,
                    f"UPDATE {CODES_TABLE} SET used_at = ?, grant_id = ? "
                    "WHERE code_hash = ? AND used_at = '' RETURNING *",
                    (now_iso, grant_id, code_hash),
                )
                if rows:
                    return rows[0], ""
                existing = _json_rows(
                    conn,
                    f"SELECT grant_id, used_at FROM {CODES_TABLE} WHERE code_hash = ?",
                    (code_hash,),
                )
                if existing and existing[0].get("used_at"):
                    return None, str(existing[0].get("grant_id") or "")
                return None, ""

            consumed, replay_grant_id = self._write_pg(self._with_code_purge(_consume), retry=False)

        if replay_grant_id:
            # RFC 6749 §4.1.2: code replay MUST revoke previously issued tokens for that code.
            self._revoke_grant_by_id_unlocked_or_pg(replay_grant_id, revoked_by="system:code_replay")
            raise ServiceError("invalid_grant", "授权码已被重复使用，关联授权已自动撤销", http_status=400)
        if consumed is None:
            raise ServiceError("invalid_grant", "授权码无效或已过期", http_status=400)

        exp = _parse_iso(consumed.get("expires_at"))
        if exp is None or exp <= now_dt:
            raise ServiceError("invalid_grant", "授权码已过期", http_status=400)
        if str(consumed.get("client_id") or "") != clean_client_id:
            raise ServiceError("invalid_grant", "client_id 与授权码不匹配", http_status=400)
        if str(consumed.get("redirect_uri") or "") != clean_redirect:
            raise ServiceError("invalid_grant", "redirect_uri 与授权码不匹配", http_status=400)

        expected_challenge = str(consumed.get("code_challenge") or "")
        computed_challenge = _pkce_s256(verifier)
        if not expected_challenge or not hmac.compare_digest(computed_challenge, expected_challenge):
            raise ServiceError("invalid_grant", "PKCE code_verifier 校验失败", http_status=400)

        code_resource = str(consumed.get("resource") or "")
        req_resource = normalize_resource_url(resource)
        if code_resource and req_resource and code_resource != req_resource:
            raise ServiceError("invalid_target", "resource 与授权请求不匹配", http_status=400)

        raw_access = f"wht_mcp_at_{secrets.token_hex(24)}"
        raw_refresh = f"wht_mcp_rt_{secrets.token_hex(24)}"
        ttl_days = int(consumed.get("grant_ttl_days") or DEFAULT_TTL_DAYS)
        if ttl_days not in ALLOWED_TTL_DAYS:
            ttl_days = DEFAULT_TTL_DAYS
        access_expires_at = (now_dt + timedelta(seconds=ACCESS_TOKEN_TTL_SECONDS)).isoformat()
        refresh_expires_at = (now_dt + timedelta(days=ttl_days)).isoformat()
        grant_row = {
            "id": grant_id,
            "tenant_id": str(consumed.get("tenant_id") or "t-1"),
            "client_id": clean_client_id,
            "client_name": str(client.get("client_name") or clean_client_id),
            "user_id": str(consumed.get("user_id") or ""),
            "user_name": str(consumed.get("user_name") or ""),
            "user_email": str(consumed.get("user_email") or ""),
            "auth_type": "oauth",
            "scope": str(consumed.get("scope") or DEFAULT_SCOPE),
            "allowed_tools_json": str(consumed.get("allowed_tools_json") or "[]"),
            "resource": code_resource or req_resource,
            "access_token_hash": _sha256_hex(raw_access),
            "access_token_prefix": raw_access[:15],
            "access_expires_at": access_expires_at,
            "refresh_token_hash": _sha256_hex(raw_refresh),
            "previous_refresh_token_hash": "",
            "refresh_expires_at": refresh_expires_at,
            "status": "active",
            "created_at": now_iso,
            "last_used_at": "",
            "revoked_at": "",
            "revoked_by": "",
            "user_agent": _no_nul("user_agent", str(user_agent or ""))[:240],
            "client_ip": _no_nul("client_ip", str(client_ip or ""))[:64],
        }
        if not self._dsn:
            with self._lock:
                self._mem_grants[grant_id] = dict(grant_row)
                if clean_client_id in self._mem_clients:
                    self._mem_clients[clean_client_id]["last_used_at"] = now_iso
        else:
            def _insert_grant(conn: PostgresWireConnection) -> None:
                conn.execute(
                    f"INSERT INTO {GRANTS_TABLE} "
                    "(id, tenant_id, client_id, client_name, user_id, user_name, user_email, auth_type, "
                    "scope, allowed_tools_json, resource, access_token_hash, access_token_prefix, "
                    "access_expires_at, refresh_token_hash, refresh_expires_at, status, created_at, "
                    "last_used_at, revoked_at, revoked_by, user_agent, client_ip) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        grant_row["id"],
                        grant_row["tenant_id"],
                        grant_row["client_id"],
                        grant_row["client_name"],
                        grant_row["user_id"],
                        grant_row["user_name"],
                        grant_row["user_email"],
                        grant_row["auth_type"],
                        grant_row["scope"],
                        grant_row["allowed_tools_json"],
                        grant_row["resource"],
                        grant_row["access_token_hash"],
                        grant_row["access_token_prefix"],
                        grant_row["access_expires_at"],
                        grant_row["refresh_token_hash"],
                        grant_row["refresh_expires_at"],
                        grant_row["status"],
                        grant_row["created_at"],
                        grant_row["last_used_at"],
                        grant_row["revoked_at"],
                        grant_row["revoked_by"],
                        grant_row["user_agent"],
                        grant_row["client_ip"],
                    ),
                )
                conn.execute(
                    f"UPDATE {CLIENTS_TABLE} SET last_used_at = ? WHERE client_id = ?",
                    (now_iso, clean_client_id),
                )

            self._write_pg(_insert_grant)

        return {
            "access_token": raw_access,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SECONDS,
            "refresh_token": raw_refresh,
            "scope": grant_row["scope"],
            "allowedTools": _decode_allowed_tools(grant_row.get("allowed_tools_json")),
        }

    def refresh_access_token(
        self,
        *,
        refresh_token: str,
        client_id: str,
        client_secret: str | None = None,
    ) -> dict[str, Any]:
        raw_rt = _no_nul("refresh_token", str(refresh_token or "").strip())
        clean_client_id = _no_nul("client_id", str(client_id or "").strip())
        if not raw_rt or not clean_client_id:
            raise ServiceError("invalid_request", "缺少 refresh_token 或 client_id", http_status=400)
        client = self._get_client(clean_client_id)
        if not client:
            raise ServiceError("invalid_client", "无效的 client_id", http_status=401)
        self._verify_client_auth(client, client_secret=client_secret)

        old_rt_hash = _sha256_hex(raw_rt)
        now_dt = _now()
        now_iso = now_dt.isoformat()
        new_access = f"wht_mcp_at_{secrets.token_hex(24)}"
        new_refresh = f"wht_mcp_rt_{secrets.token_hex(24)}"
        new_access_hash = _sha256_hex(new_access)
        new_refresh_hash = _sha256_hex(new_refresh)
        new_access_prefix = new_access[:15]
        new_access_exp = (now_dt + timedelta(seconds=ACCESS_TOKEN_TTL_SECONDS)).isoformat()

        # 轮换时保留前一代 refresh_token 哈希：已被轮换掉的令牌再次出现 = 泄露重用，
        # 必须像授权码重放一样撤销整个 grant，而不是只当作一次未命中。
        updated: dict[str, Any] | None = None
        reuse_grant_id = ""
        if not self._dsn:
            with self._lock:
                for row in self._mem_grants.values():
                    if (
                        str(row.get("client_id") or "") != clean_client_id
                        or str(row.get("status") or "") != "active"
                    ):
                        continue
                    current_hash = str(row.get("refresh_token_hash") or "")
                    if current_hash and hmac.compare_digest(current_hash, old_rt_hash):
                        ref_exp = _parse_iso(row.get("refresh_expires_at"))
                        if ref_exp is None or ref_exp <= now_dt:
                            break
                        row["previous_refresh_token_hash"] = current_hash
                        row["access_token_hash"] = new_access_hash
                        row["access_token_prefix"] = new_access_prefix
                        row["access_expires_at"] = new_access_exp
                        row["refresh_token_hash"] = new_refresh_hash
                        row["last_used_at"] = now_iso
                        updated = dict(row)
                        break
                    previous_hash = str(row.get("previous_refresh_token_hash") or "")
                    if previous_hash and hmac.compare_digest(previous_hash, old_rt_hash):
                        reuse_grant_id = str(row.get("id") or "")
                        break
        else:
            def _rotate(conn: PostgresWireConnection) -> tuple[dict[str, Any] | None, str]:
                rows = _json_write(
                    conn,
                    f"UPDATE {GRANTS_TABLE} "
                    "SET access_token_hash = ?, access_token_prefix = ?, access_expires_at = ?, "
                    "previous_refresh_token_hash = refresh_token_hash, "
                    "refresh_token_hash = ?, last_used_at = ? "
                    "WHERE refresh_token_hash = ? AND client_id = ? AND status = 'active' "
                    "AND refresh_expires_at > ? RETURNING *",
                    (
                        new_access_hash,
                        new_access_prefix,
                        new_access_exp,
                        new_refresh_hash,
                        now_iso,
                        old_rt_hash,
                        clean_client_id,
                        now_iso,
                    ),
                )
                if rows:
                    return rows[0], ""
                reused = _json_rows(
                    conn,
                    f"SELECT id FROM {GRANTS_TABLE} "
                    "WHERE previous_refresh_token_hash = ? AND client_id = ? AND status = 'active' "
                    "LIMIT 1",
                    (old_rt_hash, clean_client_id),
                )
                return None, (str(reused[0].get("id") or "") if reused else "")

            updated, reuse_grant_id = self._write_pg(_rotate, retry=False)

        if reuse_grant_id:
            # RFC 8693 §5.4.2 / OAuth 2.1：已轮换的 refresh_token 再次被使用说明令牌已泄露，
            # 后一代令牌同样不可信，整个授权一并撤销（与上方授权码重放处理一致）。
            self._revoke_grant_by_id_unlocked_or_pg(reuse_grant_id, revoked_by="system:refresh_reuse")
            raise ServiceError("invalid_grant", "refresh_token 已被重复使用，关联授权已自动撤销", http_status=400)
        if updated is None:
            raise ServiceError("invalid_grant", "refresh_token 无效、已过期或已撤销", http_status=400)

        return {
            "access_token": new_access,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SECONDS,
            "refresh_token": new_refresh,
            "scope": str(updated.get("scope") or DEFAULT_SCOPE),
            "allowedTools": _decode_allowed_tools(updated.get("allowed_tools_json")),
        }

    # ------------------------------------------------------------------
    # Bearer Access Token Verification on /mcp
    # ------------------------------------------------------------------
    def verify_access_token(self, raw_token: str) -> dict[str, Any] | None:
        """Verify an OAuth access token (`wht_mcp_at_*`). Returns grant metadata or None."""
        token = str(raw_token or "").strip()
        if not token.startswith("wht_mcp_at_") or "\x00" in token:
            return None
        token_hash = _sha256_hex(token)
        now_dt = _now()
        now_iso = now_dt.isoformat()
        now_mono = time.monotonic()
        # WHTEST-808 负向缓存：刚查过确认无效的令牌哈希在 TTL 内直接拒绝，避免伪造令牌风暴持全局锁查 PG。
        with self._lock:
            if self._invalid_token_cache.get(token_hash, 0.0) > now_mono:
                return None
        row: dict[str, Any] | None = None
        if not self._dsn:
            with self._lock:
                for candidate in self._mem_grants.values():
                    if candidate.get("access_token_hash") and hmac.compare_digest(
                        str(candidate["access_token_hash"]), token_hash
                    ):
                        row = dict(candidate)
                        break
        else:
            rows = self._read_pg(
                lambda conn: _json_rows(
                    conn,
                    f"SELECT * FROM {GRANTS_TABLE} WHERE access_token_hash = ? LIMIT 1",
                    (token_hash,),
                )
            )
            row = rows[0] if rows else None

        if row is None or str(row.get("status") or "") != "active":
            self._remember_invalid_token(token_hash, now_mono)
            return None
        acc_exp = _parse_iso(row.get("access_expires_at"))
        ref_exp = _parse_iso(row.get("refresh_expires_at"))
        if acc_exp is None or acc_exp <= now_dt:
            self._remember_invalid_token(token_hash, now_mono)
            return None
        if ref_exp is not None and ref_exp <= now_dt:
            self._remember_invalid_token(token_hash, now_mono)
            return None

        grant_id = str(row["id"])
        self._touch_last_used(grant_id, now_iso)
        return {
            "grantId": grant_id,
            "clientId": str(row.get("client_id") or ""),
            "clientName": str(row.get("client_name") or ""),
            "tenantId": str(row.get("tenant_id") or "t-1"),
            "userId": str(row.get("user_id") or ""),
            "userName": str(row.get("user_name") or ""),
            "scope": str(row.get("scope") or DEFAULT_SCOPE),
            "allowedTools": _decode_allowed_tools(row.get("allowed_tools_json")),
        }

    def _touch_last_used(self, grant_id: str, now_iso: str) -> None:
        now_mono = time.monotonic()
        with self._lock:
            last = self._last_used_touch.get(grant_id, 0.0)
            if now_mono - last < LAST_USED_THROTTLE_SECONDS:
                return
            self._last_used_touch[grant_id] = now_mono
            if not self._dsn:
                rec = self._mem_grants.get(grant_id)
                if rec is not None:
                    rec["last_used_at"] = now_iso
                return
        try:
            self._write_pg(
                lambda conn: conn.execute(
                    f"UPDATE {GRANTS_TABLE} SET last_used_at = ? WHERE id = ?",
                    (now_iso, grant_id),
                )
            )
        except Exception:  # noqa: BLE001 - best-effort timestamp update
            pass

    # ------------------------------------------------------------------
    # Grant List & Revocation (UI + RFC 7009)
    # ------------------------------------------------------------------
    def list_grants(
        self,
        *,
        tenant_id: str,
        user_id: str,
        include_all: bool = False,
    ) -> list[dict[str, Any]]:
        clean_tenant = _no_nul("tenant_id", str(tenant_id or "t-1"))
        clean_user = _no_nul("user_id", str(user_id or ""))
        now_dt = _now()
        if not self._dsn:
            with self._lock:
                rows = [
                    dict(r)
                    for r in self._mem_grants.values()
                    if str(r.get("tenant_id") or "t-1") == clean_tenant
                    and (include_all or str(r.get("user_id") or "") == clean_user)
                ]
            rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        else:
            if include_all:
                rows = self._read_pg(
                    lambda conn: _json_rows(
                        conn,
                        f"SELECT * FROM {GRANTS_TABLE} WHERE tenant_id = ? "
                        "ORDER BY created_at DESC LIMIT 200",
                        (clean_tenant,),
                    )
                )
            else:
                rows = self._read_pg(
                    lambda conn: _json_rows(
                        conn,
                        f"SELECT * FROM {GRANTS_TABLE} WHERE tenant_id = ? AND user_id = ? "
                        "ORDER BY created_at DESC LIMIT 200",
                        (clean_tenant, clean_user),
                    )
                )
        return [_serialize_grant(row, now_dt=now_dt) for row in rows]

    def revoke_grant(
        self,
        *,
        grant_id: str,
        tenant_id: str,
        actor_user_id: str,
        can_manage_all: bool,
    ) -> dict[str, Any]:
        clean_id = _no_nul("grant_id", str(grant_id or "").strip())
        clean_tenant = _no_nul("tenant_id", str(tenant_id or "t-1"))
        if not clean_id:
            raise ServiceError("grant_not_found", "授权记录不存在", http_status=404)
        now_iso = _now_iso()

        if not self._dsn:
            with self._lock:
                row = self._mem_grants.get(clean_id)
                if row is None or str(row.get("tenant_id") or "t-1") != clean_tenant:
                    raise ServiceError("grant_not_found", "授权记录不存在", http_status=404)
                if not can_manage_all and str(row.get("user_id") or "") != str(actor_user_id):
                    raise ServiceError("forbidden", "无权撤销他人的授权记录", http_status=403)
                if row.get("status") != "revoked":
                    row["status"] = "revoked"
                    row["access_token_hash"] = ""
                    row["refresh_token_hash"] = ""
                    row["revoked_at"] = now_iso
                    row["revoked_by"] = str(actor_user_id)
                return _serialize_grant(dict(row))

        def _revoke(conn: PostgresWireConnection) -> dict[str, Any]:
            rows = _json_rows(
                conn,
                f"SELECT * FROM {GRANTS_TABLE} WHERE id = ? AND tenant_id = ? LIMIT 1",
                (clean_id, clean_tenant),
            )
            if not rows:
                raise ServiceError("grant_not_found", "授权记录不存在", http_status=404)
            target = rows[0]
            if not can_manage_all and str(target.get("user_id") or "") != str(actor_user_id):
                raise ServiceError("forbidden", "无权撤销他人的授权记录", http_status=403)
            if str(target.get("status") or "") == "revoked":
                return target
            updated = _json_write(
                conn,
                f"UPDATE {GRANTS_TABLE} "
                "SET status = 'revoked', access_token_hash = '', refresh_token_hash = '', "
                "revoked_at = ?, revoked_by = ? WHERE id = ? AND tenant_id = ? RETURNING *",
                (now_iso, str(actor_user_id), clean_id, clean_tenant),
            )
            return updated[0] if updated else target

        return _serialize_grant(self._write_pg(_revoke))

    def update_grant_permissions(
        self,
        *,
        grant_id: str,
        tenant_id: str,
        actor_user_id: str,
        can_manage_all: bool,
        scope: str,
        allowed_tools: list[str],
    ) -> dict[str, Any]:
        """修改有效授权的 scope 与工具白名单；下发给该客户端的后续调用立即按新权限生效。"""
        clean_id = _no_nul("grant_id", str(grant_id or "").strip())
        clean_tenant = _no_nul("tenant_id", str(tenant_id or "t-1"))
        if not clean_id:
            raise ServiceError("grant_not_found", "授权记录不存在", http_status=404)
        clean_scope = normalize_mcp_scope(scope)
        allowed_tools_json = _encode_allowed_tools(allowed_tools)
        if not self._dsn:
            with self._lock:
                row = self._mem_grants.get(clean_id)
                if row is None or str(row.get("tenant_id") or "t-1") != clean_tenant:
                    raise ServiceError("grant_not_found", "授权记录不存在", http_status=404)
                if not can_manage_all and str(row.get("user_id") or "") != str(actor_user_id):
                    raise ServiceError("forbidden", "无权修改他人的授权记录", http_status=403)
                if _effective_grant_status(row) != "active":
                    raise ServiceError("grant_not_active", "仅有效授权可以修改工具权限", http_status=409)
                row["scope"] = clean_scope
                row["allowed_tools_json"] = allowed_tools_json
                return _serialize_grant(dict(row))

        def _update(conn: PostgresWireConnection) -> dict[str, Any]:
            rows = _json_rows(
                conn,
                f"SELECT * FROM {GRANTS_TABLE} WHERE id = ? AND tenant_id = ? LIMIT 1",
                (clean_id, clean_tenant),
            )
            if not rows:
                raise ServiceError("grant_not_found", "授权记录不存在", http_status=404)
            target = rows[0]
            if not can_manage_all and str(target.get("user_id") or "") != str(actor_user_id):
                raise ServiceError("forbidden", "无权修改他人的授权记录", http_status=403)
            if _effective_grant_status(target) != "active":
                raise ServiceError("grant_not_active", "仅有效授权可以修改工具权限", http_status=409)
            updated = _json_write(
                conn,
                f"UPDATE {GRANTS_TABLE} SET scope = ?, allowed_tools_json = ? "
                "WHERE id = ? AND tenant_id = ? RETURNING *",
                (clean_scope, allowed_tools_json, clean_id, clean_tenant),
            )
            if not updated:
                raise ServiceError("grant_not_found", "授权记录不存在", http_status=404)
            return _serialize_grant(updated[0])

        return self._write_pg(_update)

    def delete_grant(
        self,
        *,
        grant_id: str,
        tenant_id: str,
        actor_user_id: str,
        can_manage_all: bool,
    ) -> dict[str, Any]:
        """永久删除授权记录：仅本人或持有 ai.mcp.delete 可管他人；删除后令牌/刷新记录一并移除。"""
        clean_id = _no_nul("grant_id", str(grant_id or "").strip())
        clean_tenant = _no_nul("tenant_id", str(tenant_id or "t-1"))
        if not clean_id:
            raise ServiceError("grant_not_found", "授权记录不存在", http_status=404)
        if not self._dsn:
            with self._lock:
                row = self._mem_grants.get(clean_id)
                if row is None or str(row.get("tenant_id") or "t-1") != clean_tenant:
                    raise ServiceError("grant_not_found", "授权记录不存在", http_status=404)
                if not can_manage_all and str(row.get("user_id") or "") != str(actor_user_id):
                    raise ServiceError("forbidden", "无权删除他人的授权记录", http_status=403)
                removed = self._mem_grants.pop(clean_id, row)
                self._last_used_touch.pop(clean_id, None)
                return {"deleted": clean_id, "item": _serialize_grant(dict(removed))}

        def _delete(conn: PostgresWireConnection) -> dict[str, Any]:
            rows = _json_rows(
                conn,
                f"SELECT * FROM {GRANTS_TABLE} WHERE id = ? AND tenant_id = ? LIMIT 1",
                (clean_id, clean_tenant),
            )
            if not rows:
                raise ServiceError("grant_not_found", "授权记录不存在", http_status=404)
            target = rows[0]
            if not can_manage_all and str(target.get("user_id") or "") != str(actor_user_id):
                raise ServiceError("forbidden", "无权删除他人的授权记录", http_status=403)
            _json_write(
                conn,
                f"DELETE FROM {GRANTS_TABLE} WHERE id = ? AND tenant_id = ? RETURNING *",
                (clean_id, clean_tenant),
            )
            return {"deleted": clean_id, "item": _serialize_grant(target)}

        return self._write_pg(_delete)

    def revoke_by_token(self, raw_token: str) -> bool:
        """RFC 7009 token revocation by access or refresh token. Silent no-op if unknown."""
        token = str(raw_token or "").strip()
        if not token or "\x00" in token:
            return False
        tok_hash = _sha256_hex(token)
        now_iso = _now_iso()
        if not self._dsn:
            with self._lock:
                for row in self._mem_grants.values():
                    if (
                        row.get("access_token_hash") == tok_hash
                        or row.get("refresh_token_hash") == tok_hash
                    ):
                        row["status"] = "revoked"
                        row["access_token_hash"] = ""
                        row["refresh_token_hash"] = ""
                        row["revoked_at"] = now_iso
                        row["revoked_by"] = "oauth:revoke"
                        return True
            return False

        def _revoke(conn: PostgresWireConnection) -> bool:
            rows = _json_write(
                conn,
                f"UPDATE {GRANTS_TABLE} "
                "SET status = 'revoked', access_token_hash = '', refresh_token_hash = '', "
                "revoked_at = ?, revoked_by = 'oauth:revoke' "
                "WHERE (access_token_hash = ? OR refresh_token_hash = ?) AND status != 'revoked' RETURNING id",
                (now_iso, tok_hash, tok_hash),
            )
            return bool(rows)

        return bool(self._write_pg(_revoke))

    # ------------------------------------------------------------------
    # Async wrappers (offload sync PG IO off the FastAPI event loop)
    # ------------------------------------------------------------------
    async def register_client_async(
        self, payload: dict[str, Any], *, client_ip: str = ""
    ) -> dict[str, Any]:
        if not self.needs_io:
            return self.register_client(payload, client_ip=client_ip)
        return await asyncio.to_thread(self.register_client, payload, client_ip=client_ip)

    async def validate_authorize_trust_async(self, **kwargs: Any) -> dict[str, Any]:
        if not self.needs_io:
            return self.validate_authorize_trust(**kwargs)
        return await asyncio.to_thread(self.validate_authorize_trust, **kwargs)

    async def validate_authorize_request_async(self, **kwargs: Any) -> dict[str, Any]:
        if not self.needs_io:
            return self.validate_authorize_request(**kwargs)
        return await asyncio.to_thread(self.validate_authorize_request, **kwargs)

    async def issue_authorization_code_async(self, **kwargs: Any) -> dict[str, Any]:
        if not self.needs_io:
            return self.issue_authorization_code(**kwargs)
        return await asyncio.to_thread(self.issue_authorization_code, **kwargs)

    async def exchange_authorization_code_async(self, **kwargs: Any) -> dict[str, Any]:
        if not self.needs_io:
            return self.exchange_authorization_code(**kwargs)
        return await asyncio.to_thread(self.exchange_authorization_code, **kwargs)

    async def refresh_access_token_async(self, **kwargs: Any) -> dict[str, Any]:
        if not self.needs_io:
            return self.refresh_access_token(**kwargs)
        return await asyncio.to_thread(self.refresh_access_token, **kwargs)

    async def verify_access_token_async(self, raw_token: str) -> dict[str, Any] | None:
        if not self.needs_io:
            return self.verify_access_token(raw_token)
        return await asyncio.to_thread(self.verify_access_token, raw_token)

    async def list_grants_async(
        self, *, tenant_id: str, user_id: str, include_all: bool = False
    ) -> list[dict[str, Any]]:
        if not self.needs_io:
            return self.list_grants(tenant_id=tenant_id, user_id=user_id, include_all=include_all)
        return await asyncio.to_thread(
            self.list_grants, tenant_id=tenant_id, user_id=user_id, include_all=include_all
        )

    async def revoke_grant_async(
        self,
        *,
        grant_id: str,
        tenant_id: str,
        actor_user_id: str,
        can_manage_all: bool,
    ) -> dict[str, Any]:
        if not self.needs_io:
            return self.revoke_grant(
                grant_id=grant_id,
                tenant_id=tenant_id,
                actor_user_id=actor_user_id,
                can_manage_all=can_manage_all,
            )
        return await asyncio.to_thread(
            self.revoke_grant,
            grant_id=grant_id,
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            can_manage_all=can_manage_all,
        )

    async def update_grant_permissions_async(
        self,
        *,
        grant_id: str,
        tenant_id: str,
        actor_user_id: str,
        can_manage_all: bool,
        scope: str,
        allowed_tools: list[str],
    ) -> dict[str, Any]:
        if not self.needs_io:
            return self.update_grant_permissions(
                grant_id=grant_id,
                tenant_id=tenant_id,
                actor_user_id=actor_user_id,
                can_manage_all=can_manage_all,
                scope=scope,
                allowed_tools=allowed_tools,
            )
        return await asyncio.to_thread(
            self.update_grant_permissions,
            grant_id=grant_id,
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            can_manage_all=can_manage_all,
            scope=scope,
            allowed_tools=allowed_tools,
        )

    async def delete_grant_async(
        self,
        *,
        grant_id: str,
        tenant_id: str,
        actor_user_id: str,
        can_manage_all: bool,
    ) -> dict[str, Any]:
        if not self.needs_io:
            return self.delete_grant(
                grant_id=grant_id,
                tenant_id=tenant_id,
                actor_user_id=actor_user_id,
                can_manage_all=can_manage_all,
            )
        return await asyncio.to_thread(
            self.delete_grant,
            grant_id=grant_id,
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            can_manage_all=can_manage_all,
        )

    async def revoke_by_token_async(self, raw_token: str) -> bool:
        if not self.needs_io:
            return self.revoke_by_token(raw_token)
        return await asyncio.to_thread(self.revoke_by_token, raw_token)
