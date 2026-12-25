"""Normalized PostgreSQL store and resolver for plugin navigation scope & placement.

Persists admin overrides for plugin layer scope (`platform` | `project`) and sidebar menu
placement (`standalone` | `group` + `groupKey`) in dedicated table `plugin_nav_placements`:
- Never enters `core_domain_snapshots` pickle snapshots or `meta.json`.
- Fail-closed with `ServiceError("plugin_nav_store_unavailable", ..., 503)` when PostgreSQL
  is configured and unreachable; memory-only solely when `_dsn is None` (`WHARTTEST_MEMORY_ONLY=1`).
- Provides the single source of truth for allowed platform/project sidebar group keys and
  manifest-to-placement derivation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from wharttest_contracts import ServiceError

from .oplogs import CoreOperationLogService
from .pg_driver import PostgresWireConnection

if TYPE_CHECKING:
    from wharttest_contracts import PluginManifest

logger = logging.getLogger("wharttest.plugin_nav")

PLUGIN_NAV_TABLE = "plugin_nav_placements"

_PG_RETRY_BACKOFF_SECONDS = 30.0
_PG_CONNECT_TIMEOUT = 3.0
_PG_STATEMENT_TIMEOUT_MS = 5000
_TENANT_CACHE_TTL_SECONDS = 15.0
_ICON_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}\Z")
_MAX_LABEL_LEN = 40
_MIN_SORT_ORDER = -1000
_MAX_SORT_ORDER = 10000

_is_infra_error = CoreOperationLogService._is_infra_error

PLATFORM_NAV_GROUPS_CATALOG: tuple[dict[str, str], ...] = (
    {"key": "plugins", "labelZh": "插件", "labelEn": "Plugins"},
    {"key": "system", "labelZh": "系统管理", "labelEn": "System"},
    {"key": "ai", "labelZh": "智能中心", "labelEn": "AI Hub"},
    {"key": "permissions", "labelZh": "用户管理", "labelEn": "Users & groups"},
    {"key": "dashboard", "labelZh": "仪表盘", "labelEn": "Dashboard"},
    {"key": "workspace", "labelZh": "项目管理", "labelEn": "Projects"},
    {"key": "nodes", "labelZh": "执行节点", "labelEn": "Nodes"},
    {"key": "notifications", "labelZh": "通知管理", "labelEn": "Notifications"},
    {"key": "plugin-market", "labelZh": "插件市场", "labelEn": "Plugin market"},
)

PROJECT_NAV_GROUPS_CATALOG: tuple[dict[str, str], ...] = (
    {"key": "project-config", "labelZh": "项目配置", "labelEn": "Settings"},
    {"key": "project-plugins", "labelZh": "插件", "labelEn": "Plugins"},
    {"key": "project-overview", "labelZh": "项目概览", "labelEn": "Overview"},
)

PLATFORM_NAV_GROUP_KEYS: frozenset[str] = frozenset(g["key"] for g in PLATFORM_NAV_GROUPS_CATALOG)
PROJECT_NAV_GROUP_KEYS: frozenset[str] = frozenset(g["key"] for g in PROJECT_NAV_GROUPS_CATALOG)

VALID_SCOPES: frozenset[str] = frozenset({"platform", "project"})
VALID_MODES: frozenset[str] = frozenset({"standalone", "group"})


def available_nav_groups() -> dict[str, list[dict[str, str]]]:
    """Return available sidebar groups per layer for admin placement pickers."""
    return {
        "platform": [dict(g) for g in PLATFORM_NAV_GROUPS_CATALOG],
        "project": [dict(g) for g in PROJECT_NAV_GROUPS_CATALOG],
    }


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _default_group_for_scope(scope: str) -> str:
    return "project-plugins" if scope == "project" else "plugins"


def _allowed_groups_for_scope(scope: str) -> frozenset[str]:
    return PROJECT_NAV_GROUP_KEYS if scope == "project" else PLATFORM_NAV_GROUP_KEYS


def normalize_plugin_slug(raw: str | None, fallback: str) -> str:
    """Produce a safe URL slug for `/projects/:projectId/p/<slug>`."""
    candidate = str(raw or "").strip()
    if candidate:
        candidate = candidate.split("?", 1)[0].split("#", 1)[0].strip("/")
        if candidate.startswith("projects/"):
            parts = [p for p in candidate.split("/") if p]
            if len(parts) >= 4 and parts[2] == "p":
                candidate = parts[3]
            elif parts:
                candidate = parts[-1]
        elif "/" in candidate:
            candidate = candidate.rsplit("/", 1)[-1]
    clean = re.sub(r"[^a-z0-9._-]+", "-", candidate.lower()).strip(".-")
    if clean and clean not in (".", ".."):
        return clean[:64]
    fb = re.sub(r"[^a-z0-9._-]+", "-", str(fallback or "plugin").lower()).strip(".-")
    return (fb or "plugin")[:64]


def derive_manifest_nav_placement(manifest: PluginManifest | None) -> dict[str, Any]:
    """Derive canonical default navigation scope & placement from a plugin manifest."""
    if manifest is None or manifest.client is None:
        return {
            "scope": "platform",
            "mode": "group",
            "groupKey": "plugins",
            "label": "",
            "icon": "",
            "order": None,
        }

    client = manifest.client
    slots = list(client.slots or [])
    has_project_slot = any(
        s.scope == "project" or s.slot.startswith("project.")
        for s in slots
    )
    if client.scope in VALID_SCOPES:
        scope = client.scope
    elif has_project_slot:
        scope = "project"
    else:
        scope = "platform"

    nav_slot = next(
        (s for s in slots if s.slot in ("project.nav.item", "nav.item")),
        None,
    )
    client_place = client.placement

    raw_mode: str | None = None
    if client_place is not None and client_place.mode in VALID_MODES:
        raw_mode = client_place.mode
    elif nav_slot is not None and nav_slot.placement in VALID_MODES:
        raw_mode = nav_slot.placement

    if raw_mode is None:
        mode = "standalone" if scope == "project" else "group"
    else:
        mode = raw_mode

    allowed_groups = _allowed_groups_for_scope(scope)
    raw_group = (
        (client_place.group_key if client_place is not None else None)
        or (nav_slot.group_key if nav_slot is not None else None)
        or ""
    ).strip()
    if mode == "group":
        group_key = raw_group if raw_group in allowed_groups else _default_group_for_scope(scope)
    else:
        group_key = ""

    raw_label = (
        (client_place.label if client_place is not None else None)
        or ""
    ).strip()
    raw_icon = (
        (client_place.icon if client_place is not None else None)
        or (nav_slot.icon if nav_slot is not None else None)
        or ""
    ).strip().lower()
    if raw_icon and not _ICON_RE.match(raw_icon):
        raw_icon = ""

    raw_order = client_place.order if client_place is not None else None
    order: int | None = None
    if isinstance(raw_order, int) and not isinstance(raw_order, bool):
        order = max(_MIN_SORT_ORDER, min(_MAX_SORT_ORDER, raw_order))

    return {
        "scope": scope,
        "mode": mode,
        "groupKey": group_key,
        "label": raw_label[:_MAX_LABEL_LEN],
        "icon": raw_icon,
        "order": order,
    }


def validate_nav_placement(
    payload: dict[str, Any],
    *,
    default_scope: str = "platform",
) -> dict[str, Any]:
    """Validate and normalize an admin placement override payload."""
    if not isinstance(payload, dict):
        raise ServiceError("invalid_plugin_placement", "菜单位置配置必须是对象。", http_status=400)

    scope = str(payload.get("scope") or default_scope).strip().lower()
    if scope not in VALID_SCOPES:
        raise ServiceError(
            "invalid_plugin_placement",
            f"不支持的插件层级 scope={scope!r}，仅允许 platform 或 project。",
            http_status=400,
        )

    mode = str(payload.get("mode") or ("standalone" if scope == "project" else "group")).strip().lower()
    if mode not in VALID_MODES:
        raise ServiceError(
            "invalid_plugin_placement",
            f"不支持的菜单模式 mode={mode!r}，仅允许 standalone 或 group。",
            http_status=400,
        )

    raw_group = str(payload.get("groupKey") if "groupKey" in payload else payload.get("group_key") or "").strip()
    allowed_groups = _allowed_groups_for_scope(scope)
    if mode == "group":
        group_key = raw_group or _default_group_for_scope(scope)
        if group_key not in allowed_groups:
            raise ServiceError(
                "invalid_plugin_placement",
                f"分组 {group_key!r} 不属于 {scope} 层级，可选：{', '.join(sorted(allowed_groups))}。",
                http_status=400,
            )
    else:
        group_key = ""

    label = str(payload.get("label") or "").strip()
    if len(label) > _MAX_LABEL_LEN or "\x00" in label:
        raise ServiceError(
            "invalid_plugin_placement",
            f"自定义菜单名称不能超过 {_MAX_LABEL_LEN} 个字符。",
            http_status=400,
        )

    icon = str(payload.get("icon") or "").strip().lower()
    if icon and not _ICON_RE.match(icon):
        raise ServiceError(
            "invalid_plugin_placement",
            f"非法菜单图标标识：{icon!r}。",
            http_status=400,
        )

    raw_order = payload.get("order") if "order" in payload else payload.get("sort_order")
    order: int | None = None
    if raw_order is not None and raw_order != "":
        if isinstance(raw_order, bool) or not isinstance(raw_order, int):
            raise ServiceError("invalid_plugin_placement", "菜单排序权重必须为整数。", http_status=400)
        if raw_order < _MIN_SORT_ORDER or raw_order > _MAX_SORT_ORDER:
            raise ServiceError(
                "invalid_plugin_placement",
                f"菜单排序权重必须在 {_MIN_SORT_ORDER} 到 {_MAX_SORT_ORDER} 之间。",
                http_status=400,
            )
        order = raw_order

    return {
        "scope": scope,
        "mode": mode,
        "groupKey": group_key,
        "label": label,
        "icon": icon,
        "order": order,
    }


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


def _normalize_row(row: dict[str, Any]) -> dict[str, Any]:
    raw_order = row.get("sort_order")
    order = int(raw_order) if isinstance(raw_order, int) and not isinstance(raw_order, bool) else None
    scope = str(row.get("scope") or "platform")
    mode = str(row.get("mode") or "group")
    group_key = str(row.get("group_key") or "")
    if mode == "group" and group_key not in _allowed_groups_for_scope(scope):
        group_key = _default_group_for_scope(scope)
    if mode == "standalone":
        group_key = ""
    return {
        "pluginId": str(row.get("plugin_id") or ""),
        "scope": scope if scope in VALID_SCOPES else "platform",
        "mode": mode if mode in VALID_MODES else "group",
        "groupKey": group_key,
        "label": str(row.get("label") or ""),
        "icon": str(row.get("icon") or ""),
        "order": order,
        "updatedBy": str(row.get("updated_by") or ""),
        "updatedAt": str(row.get("updated_at") or ""),
    }


class PgPluginNavPlacementStore:
    """Thread-safe, fail-closed PostgreSQL store for plugin navigation placements.

    固定锁序（`_lock -> _cache_lock`，严禁反向嵌套）：
    - `_lock`（IO 锁）：仅在工作线程内串行化常驻 `PostgresWireConnection` 读写与关闭，
      事件循环协程绝不直接获取 `_lock`；持有 `_lock` 时允许短持 `_cache_lock` 二次核对或更新
      退避窗口与代数，确保排队线程在故障瞬间立即熔断而不继续连库；
    - `_cache_lock`：仅保护进程内短临界区字典/标量状态（`_dsn`、`_mem`、`_tenant_cache`、
      `_last_good_by_tenant`、`*_retry_after`、代数计数器），永不跨越任何网络/磁盘 IO，
      且持有 `_cache_lock` 时绝不获取 `_lock`。
    """

    def __init__(self) -> None:
        self._dsn: str | None = None
        self._cache_lock = threading.Lock()
        self._lock = threading.Lock()
        self._conn: PostgresWireConnection | None = None
        self._conn_dsn: str | None = None
        self._epoch: int = 0
        self._write_seq: int = 0
        self._write_retry_after: float = 0.0
        self._read_retry_after: float = 0.0
        self._mem: dict[tuple[str, str], dict[str, Any]] = {}
        self._tenant_cache: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}
        self._last_good_by_tenant: dict[str, dict[str, dict[str, Any]]] = {}

    @property
    def memory_only(self) -> bool:
        with self._cache_lock:
            return not self._dsn

    def bind_persistence(self, manager: Any) -> None:
        dsn = getattr(manager, "dsn", None)
        if getattr(manager, "memory_only", False):
            dsn = None
        dsn = dsn if isinstance(dsn, str) and dsn else None
        with self._cache_lock:
            if dsn == self._dsn:
                return
        with self._lock:
            with self._cache_lock:
                if dsn == self._dsn:
                    return
                self._dsn = dsn
                self._epoch += 1
                self._write_retry_after = 0.0
                self._read_retry_after = 0.0
                self._mem.clear()
                self._tenant_cache.clear()
                self._last_good_by_tenant.clear()
            self._close_connection()

    def close(self) -> None:
        with self._lock:
            self._close_connection()

    def _close_connection(self) -> None:
        conn, self._conn, self._conn_dsn = self._conn, None, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - 关闭失效连接时的底层套接字异常可安全忽略
                pass

    def _connection(self, dsn: str | None) -> PostgresWireConnection:
        if not dsn:
            self._close_connection()
            raise ServiceError(
                "plugin_nav_store_unavailable",
                "插件菜单位置存储未绑定 PostgreSQL。",
                http_status=503,
            )
        if self._conn is not None and self._conn_dsn == dsn:
            return self._conn
        self._close_connection()
        conn = PostgresWireConnection(dsn, timeout=_PG_CONNECT_TIMEOUT)
        try:
            conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
        except Exception:
            conn.close()
            raise
        self._conn, self._conn_dsn = conn, dsn
        return conn

    def _run_io_locked(self, dsn: str | None, op: Any, *, retry: bool = True) -> Any:
        for attempt in ((1, 2) if retry else (1,)):
            conn = self._connection(dsn)
            try:
                return op(conn)
            except Exception as exc:
                self._close_connection()
                if attempt == 2 or isinstance(exc, TimeoutError) or not _is_infra_error(exc):
                    raise
        return None

    def _record_failure(self, exc: BaseException, *, epoch: int, write: bool) -> None:
        if _is_infra_error(exc):
            now = time.monotonic()
            with self._cache_lock:
                if self._epoch == epoch:
                    if write:
                        self._write_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
                    self._read_retry_after = now + _PG_RETRY_BACKOFF_SECONDS
        logger.warning("插件菜单位置存储%s失败：%s", "写入" if write else "读取", _short(exc))

    def _note_healthy(self, *, epoch: int) -> None:
        with self._cache_lock:
            if self._epoch == epoch and (self._write_retry_after or self._read_retry_after):
                self._write_retry_after = 0.0
                self._read_retry_after = 0.0

    def _read_pg(self, op: Any) -> Any:
        with self._cache_lock:
            retry_after = self._read_retry_after
        if time.monotonic() < retry_after:
            raise ServiceError(
                "plugin_nav_store_unavailable",
                "插件菜单位置存储（PostgreSQL）暂不可用。",
                http_status=503,
            )
        with self._lock:
            with self._cache_lock:
                dsn = self._dsn
                epoch = self._epoch
                retry_after = self._read_retry_after
            if time.monotonic() < retry_after:
                raise ServiceError(
                    "plugin_nav_store_unavailable",
                    "插件菜单位置存储（PostgreSQL）暂不可用。",
                    http_status=503,
                )
            try:
                result = self._run_io_locked(dsn, op, retry=True)
            except ServiceError:
                raise
            except Exception as exc:  # noqa: BLE001 - 底层 PG 连接或查询异常统一计入退避并映射 503
                self._record_failure(exc, epoch=epoch, write=False)
                raise ServiceError(
                    "plugin_nav_store_unavailable",
                    "插件菜单位置存储（PostgreSQL）暂不可用。",
                    http_status=503,
                ) from exc
            self._note_healthy(epoch=epoch)
            return result

    def _write_pg(self, op: Any) -> Any:
        with self._cache_lock:
            retry_after = self._write_retry_after
        if time.monotonic() < retry_after:
            raise ServiceError(
                "plugin_nav_store_unavailable",
                "插件菜单位置存储（PostgreSQL）暂不可用。",
                http_status=503,
            )
        with self._lock:
            with self._cache_lock:
                dsn = self._dsn
                epoch = self._epoch
                retry_after = self._write_retry_after
            if time.monotonic() < retry_after:
                raise ServiceError(
                    "plugin_nav_store_unavailable",
                    "插件菜单位置存储（PostgreSQL）暂不可用。",
                    http_status=503,
                )
            try:
                result = self._run_io_locked(dsn, op, retry=True)
            except ServiceError:
                raise
            except Exception as exc:  # noqa: BLE001 - 底层 PG 连接或写入异常统一计入退避并映射 503
                self._record_failure(exc, epoch=epoch, write=True)
                raise ServiceError(
                    "plugin_nav_store_unavailable",
                    "插件菜单位置存储（PostgreSQL）暂不可用。",
                    http_status=503,
                ) from exc
            self._note_healthy(epoch=epoch)
            return result

    def get_cached(self, tenant_id: str, plugin_id: str) -> tuple[bool, dict[str, Any] | None]:
        """Non-blocking cache lookup for hot paths; returns `(hit, record)` without PG IO."""
        tid = str(tenant_id or "t-1").strip() or "t-1"
        pid = str(plugin_id or "").strip()
        if not pid:
            return True, None
        with self._cache_lock:
            if self._dsn is None:
                rec = self._mem.get((tid, pid))
                return True, (dict(rec) if rec is not None else None)
            cached = self._tenant_cache.get(tid)
            if cached is not None and cached[0] > time.monotonic():
                rec = cached[1].get(pid)
                return True, (dict(rec) if rec is not None else None)
        return False, None

    def _get_tenant_cached(self, tid: str) -> tuple[bool, dict[str, dict[str, Any]]]:
        with self._cache_lock:
            if self._dsn is None:
                return True, {
                    pid: dict(rec)
                    for (t_key, pid), rec in self._mem.items()
                    if t_key == tid
                }
            cached = self._tenant_cache.get(tid)
            if cached is not None and cached[0] > time.monotonic():
                return True, {k: dict(v) for k, v in cached[1].items()}
        return False, {}

    def get(self, tenant_id: str, plugin_id: str) -> dict[str, Any] | None:
        tid = str(tenant_id or "t-1").strip() or "t-1"
        pid = str(plugin_id or "").strip()
        if not pid:
            return None
        hit, cached_rec = self.get_cached(tid, pid)
        if hit:
            return cached_rec

        rows_map = self.list_for_tenant(tid)
        rec = rows_map.get(pid)
        return dict(rec) if rec is not None else None

    def list_for_tenant(self, tenant_id: str) -> dict[str, dict[str, Any]]:
        tid = str(tenant_id or "t-1").strip() or "t-1"
        with self._cache_lock:
            if self._dsn is None:
                return {
                    pid: dict(rec)
                    for (t_key, pid), rec in self._mem.items()
                    if t_key == tid
                }
            cached = self._tenant_cache.get(tid)
            if cached is not None and cached[0] > time.monotonic():
                return {k: dict(v) for k, v in cached[1].items()}
            read_epoch = self._epoch
            read_write_seq = self._write_seq

        def _op(conn: Any) -> dict[str, dict[str, Any]]:
            rows = _json_rows(
                conn,
                f"SELECT tenant_id, plugin_id, scope, mode, group_key, label, icon, sort_order, "
                f"updated_by, updated_at FROM {PLUGIN_NAV_TABLE} WHERE tenant_id = ? "
                f"ORDER BY plugin_id ASC",
                (tid,),
            )
            return {
                norm["pluginId"]: norm
                for norm in (_normalize_row(r) for r in rows)
                if norm["pluginId"]
            }

        loaded = self._read_pg(_op)
        snapshot = {k: dict(v) for k, v in loaded.items()}
        with self._cache_lock:
            if self._epoch == read_epoch and self._write_seq == read_write_seq:
                self._tenant_cache[tid] = (time.monotonic() + _TENANT_CACHE_TTL_SECONDS, snapshot)
                self._last_good_by_tenant[tid] = {k: dict(v) for k, v in snapshot.items()}
        return {k: dict(v) for k, v in snapshot.items()}

    def list_for_tenant_or_fallback(self, tenant_id: str) -> dict[str, dict[str, Any]]:
        """Read-path helper: fall back to last-known-good snapshot or manifest defaults on PG outage."""
        tid = str(tenant_id or "t-1").strip() or "t-1"
        try:
            return self.list_for_tenant(tid)
        except ServiceError as exc:
            if exc.code != "plugin_nav_store_unavailable":
                raise
            with self._cache_lock:
                last_good = self._last_good_by_tenant.get(tid)
                if last_good is not None:
                    logger.warning("插件菜单存储暂不可用，已回退使用租户 %s 最近一次快照缓存", tid)
                    return {k: dict(v) for k, v in last_good.items()}
            logger.warning("插件菜单存储暂不可用且无历史快照，读路径已降级使用插件清单默认位置（tenant=%s）", tid)
            return {}

    def get_or_fallback(self, tenant_id: str, plugin_id: str) -> dict[str, Any] | None:
        tid = str(tenant_id or "t-1").strip() or "t-1"
        pid = str(plugin_id or "").strip()
        if not pid:
            return None
        overrides = self.list_for_tenant_or_fallback(tid)
        rec = overrides.get(pid)
        return dict(rec) if rec is not None else None

    def list_for_tenant_authoritative(self, tenant_id: str) -> dict[str, dict[str, Any]]:
        """Security-boundary helper: return live or last-good snapshot; re-raise if unverified."""
        tid = str(tenant_id or "t-1").strip() or "t-1"
        try:
            return self.list_for_tenant(tid)
        except ServiceError as exc:
            if exc.code != "plugin_nav_store_unavailable":
                raise
            with self._cache_lock:
                last_good = self._last_good_by_tenant.get(tid)
                if last_good is not None:
                    logger.warning("插件作用域策略读取遇到 PG 异常，使用租户 %s 最近一次可信快照", tid)
                    return {k: dict(v) for k, v in last_good.items()}
            raise

    def upsert(
        self,
        tenant_id: str,
        plugin_id: str,
        placement: dict[str, Any],
        *,
        updated_by: str = "",
    ) -> dict[str, Any]:
        tid = str(tenant_id or "t-1").strip() or "t-1"
        pid = str(plugin_id or "").strip()
        if not pid:
            raise ServiceError("invalid_plugin_id", "插件 ID 不能为空。", http_status=400)
        clean = validate_nav_placement(placement)
        now = _now_iso()
        record = {
            "pluginId": pid,
            "scope": clean["scope"],
            "mode": clean["mode"],
            "groupKey": clean["groupKey"],
            "label": clean["label"],
            "icon": clean["icon"],
            "order": clean["order"],
            "updatedBy": str(updated_by or "").strip(),
            "updatedAt": now,
        }
        with self._cache_lock:
            if self._dsn is None:
                self._mem[(tid, pid)] = dict(record)
                return dict(record)
            write_epoch = self._epoch
            self._write_seq += 1

        def _op(conn: Any) -> dict[str, Any]:
            conn.execute(
                f"INSERT INTO {PLUGIN_NAV_TABLE} "
                f"(tenant_id, plugin_id, scope, mode, group_key, label, icon, sort_order, updated_by, updated_at) "
                f"VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                f"ON CONFLICT (tenant_id, plugin_id) DO UPDATE SET "
                f"scope = EXCLUDED.scope, mode = EXCLUDED.mode, group_key = EXCLUDED.group_key, "
                f"label = EXCLUDED.label, icon = EXCLUDED.icon, sort_order = EXCLUDED.sort_order, "
                f"updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at",
                (
                    tid,
                    pid,
                    record["scope"],
                    record["mode"],
                    record["groupKey"],
                    record["label"],
                    record["icon"],
                    record["order"],
                    record["updatedBy"],
                    now,
                ),
            )
            return dict(record)

        saved = self._write_pg(_op)
        with self._cache_lock:
            if self._epoch == write_epoch:
                self._write_seq += 1
                self._tenant_cache.pop(tid, None)
                if tid in self._last_good_by_tenant:
                    self._last_good_by_tenant[tid][pid] = dict(saved)
        return saved

    def delete(self, tenant_id: str, plugin_id: str) -> bool:
        tid = str(tenant_id or "t-1").strip() or "t-1"
        pid = str(plugin_id or "").strip()
        if not pid:
            return False
        with self._cache_lock:
            if self._dsn is None:
                return self._mem.pop((tid, pid), None) is not None
            write_epoch = self._epoch
            self._write_seq += 1

        def _op(conn: Any) -> bool:
            rows = conn.execute(
                f"WITH deleted AS ("
                f"DELETE FROM {PLUGIN_NAV_TABLE} WHERE tenant_id = ? AND plugin_id = ? RETURNING 1"
                f") SELECT COUNT(*)::int AS cnt FROM deleted",
                (tid, pid),
            )
            return bool(rows and int(rows[0].get("cnt") or 0) > 0)

        deleted = bool(self._write_pg(_op))
        with self._cache_lock:
            if self._epoch == write_epoch:
                self._write_seq += 1
                self._tenant_cache.pop(tid, None)
                if tid in self._last_good_by_tenant:
                    self._last_good_by_tenant[tid].pop(pid, None)
        return deleted

    def delete_plugin_all_tenants(self, plugin_id: str) -> None:
        pid = str(plugin_id or "").strip()
        if not pid:
            return
        with self._cache_lock:
            if self._dsn is None:
                for key in [k for k in self._mem if k[1] == pid]:
                    self._mem.pop(key, None)
                return
            write_epoch = self._epoch
            self._write_seq += 1

        def _op(conn: Any) -> None:
            conn.execute(f"DELETE FROM {PLUGIN_NAV_TABLE} WHERE plugin_id = ?", (pid,))

        self._write_pg(_op)
        with self._cache_lock:
            if self._epoch == write_epoch:
                self._write_seq += 1
                self._tenant_cache.clear()
                for bucket in self._last_good_by_tenant.values():
                    bucket.pop(pid, None)

    def clear_all(self) -> None:
        with self._cache_lock:
            if self._dsn is None:
                self._mem.clear()
                self._tenant_cache.clear()
                self._last_good_by_tenant.clear()
                return
            self._write_seq += 1
        try:
            self._write_pg(lambda conn: conn.execute(f"DELETE FROM {PLUGIN_NAV_TABLE}"))
        except ServiceError:
            logger.warning("reset_to_clean_state 清理 plugin_nav_placements 失败（PG 不可用）")
        with self._cache_lock:
            self._write_seq += 1
            self._tenant_cache.clear()
            self._last_good_by_tenant.clear()

    @staticmethod
    def fingerprint(overrides: dict[str, dict[str, Any]]) -> str:
        if not overrides:
            return "default"
        parts = [
            f"{pid}:{r.get('scope')}:{r.get('mode')}:{r.get('groupKey')}:{r.get('label')}:{r.get('icon')}:{r.get('order')}"
            for pid, r in sorted(overrides.items())
        ]
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]

    async def get_async(self, tenant_id: str, plugin_id: str) -> dict[str, Any] | None:
        hit, cached_rec = self.get_cached(tenant_id, plugin_id)
        if hit:
            return cached_rec
        return await asyncio.to_thread(self.get, tenant_id, plugin_id)

    async def get_or_fallback_async(self, tenant_id: str, plugin_id: str) -> dict[str, Any] | None:
        hit, cached_rec = self.get_cached(tenant_id, plugin_id)
        if hit:
            return cached_rec
        return await asyncio.to_thread(self.get_or_fallback, tenant_id, plugin_id)

    async def list_for_tenant_async(self, tenant_id: str) -> dict[str, dict[str, Any]]:
        tid = str(tenant_id or "t-1").strip() or "t-1"
        hit, cached = self._get_tenant_cached(tid)
        if hit:
            return cached
        return await asyncio.to_thread(self.list_for_tenant, tid)

    async def list_for_tenant_or_fallback_async(self, tenant_id: str) -> dict[str, dict[str, Any]]:
        tid = str(tenant_id or "t-1").strip() or "t-1"
        hit, cached = self._get_tenant_cached(tid)
        if hit:
            return cached
        return await asyncio.to_thread(self.list_for_tenant_or_fallback, tid)

    async def upsert_async(
        self,
        tenant_id: str,
        plugin_id: str,
        placement: dict[str, Any],
        *,
        updated_by: str = "",
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.upsert,
            tenant_id,
            plugin_id,
            placement,
            updated_by=updated_by,
        )

    async def delete_async(self, tenant_id: str, plugin_id: str) -> bool:
        return await asyncio.to_thread(self.delete, tenant_id, plugin_id)

    async def delete_plugin_all_tenants_async(self, plugin_id: str) -> None:
        await asyncio.to_thread(self.delete_plugin_all_tenants, plugin_id)


def _slot_item_owner(slot_item: Any) -> str:
    data = getattr(slot_item, "data", None)
    if isinstance(data, dict):
        raw = str(data.get("pluginId") or "").strip()
        if raw:
            return raw
    item_id = str(getattr(slot_item, "id", "") or "").strip()
    if "." in item_id:
        return item_id.split(".", 1)[0].strip()
    return item_id


def apply_nav_placements_to_composition(
    comp: Any,
    *,
    resolve_placement: Any,
    is_core_plugin: Any,
    owner_lookup: dict[tuple[str, str], str] | None = None,
) -> Any:
    """Normalize composition slots/routes/menu according to effective plugin scope & placement.

    Pure post-processor over `CompositionResponse`:
    - Moves nav/route/card contributions between platform and project slots if an admin changed
      a plugin's effective scope (`platform` <-> `project`).
    - Stamps `data.placement` (`scope`, `mode`, `groupKey`, optional `label`/`icon`/`order`) and
      project `data.slug` so the frontend sidebar remains purely declarative (CONTRACTS-v1 C1).
    - Removes project-scoped plugins from platform `routes` / `menu` so they never leak into
      the platform layer.
    """
    from wharttest_contracts import MenuItem, RouteItem, SlotItem

    def _owner_of(slot_name: str, item: Any) -> str:
        if owner_lookup is not None:
            found = owner_lookup.get((slot_name, str(getattr(item, "id", "") or "")))
            if found:
                return found
        return _slot_item_owner(item)

    nav_slot_counts: dict[str, int] = {}
    route_slot_counts: dict[str, int] = {}
    owner_route_paths: dict[str, list[str]] = {}
    owner_explicit_slugs: dict[str, list[str]] = {}
    for slot_name, items in (comp.slots or {}).items():
        for item in items:
            pid = _owner_of(slot_name, item)
            if not pid or is_core_plugin(pid):
                continue
            item_data = getattr(item, "data", None)
            if isinstance(item_data, dict):
                raw_explicit_slug = item_data.get("slug")
                if isinstance(raw_explicit_slug, str) and raw_explicit_slug.strip():
                    slug_bucket = owner_explicit_slugs.setdefault(pid, [])
                    if raw_explicit_slug.strip() not in slug_bucket:
                        slug_bucket.append(raw_explicit_slug.strip())
            if slot_name in ("nav.item", "project.nav.item"):
                nav_slot_counts[pid] = nav_slot_counts.get(pid, 0) + 1
            elif slot_name in ("page.route", "project.page.route"):
                route_slot_counts[pid] = route_slot_counts.get(pid, 0) + 1
                candidate_path = (
                    getattr(item, "path", None)
                    or (item_data.get("path") if isinstance(item_data, dict) else None)
                    or ""
                )
                if isinstance(candidate_path, str) and candidate_path.strip():
                    owner_route_paths.setdefault(pid, []).append(candidate_path.strip())
    for r in comp.routes or []:
        r_page = str(getattr(r, "page", "") or "")
        r_path = str(getattr(r, "path", "") or "").strip()
        if not r_page or not r_path:
            continue
        r_owner = (
            (owner_lookup.get(("page.route", r_page)) if owner_lookup is not None else None)
            or (r_page.split(".", 1)[0] if "." in r_page else r_page)
        )
        if r_owner and not is_core_plugin(r_owner):
            bucket = owner_route_paths.setdefault(r_owner, [])
            if r_path not in bucket:
                bucket.append(r_path)

    new_slots: dict[str, list[SlotItem]] = {}
    project_page_ids: set[str] = set()
    project_owners: set[str] = set()
    migrated_platform_routes: list[SlotItem] = []
    used_project_slugs: dict[str, str] = {}
    assigned_owner_slugs: dict[tuple[str, str], str] = {}

    def _allocate_unique_project_slug(owner_pid: str, base_slug: str) -> str:
        cached_slug = assigned_owner_slugs.get((owner_pid, base_slug))
        if cached_slug:
            return cached_slug
        existing_owner = used_project_slugs.get(base_slug)
        if existing_owner is None or existing_owner == owner_pid:
            final_slug = base_slug
        else:
            short_owner = normalize_plugin_slug(owner_pid.rsplit(".", 1)[-1], owner_pid)
            prefixed = normalize_plugin_slug(f"{short_owner}-{base_slug}", owner_pid)
            if prefixed not in used_project_slugs or used_project_slugs.get(prefixed) == owner_pid:
                final_slug = prefixed
            else:
                digest = hashlib.sha256(f"{owner_pid}:{base_slug}".encode()).hexdigest()[:6]
                final_slug = normalize_plugin_slug(f"{base_slug[:55]}-{digest}", owner_pid)
        used_project_slugs[final_slug] = owner_pid
        assigned_owner_slugs[(owner_pid, base_slug)] = final_slug
        return final_slug

    # Pre-sort slot items by plugin ID when allocating project slugs so collisions resolve deterministically.
    ordered_slot_entries: list[tuple[str, Any, str]] = []
    for slot_name, items in (comp.slots or {}).items():
        for item in items:
            ordered_slot_entries.append((slot_name, item, _owner_of(slot_name, item)))

    for slot_name, item, pid in sorted(
        ordered_slot_entries,
        key=lambda entry: (0 if not entry[2] or is_core_plugin(entry[2]) else 1, entry[2], entry[0], str(getattr(entry[1], "id", "") or "")),
    ):
        if not pid or is_core_plugin(pid):
            new_slots.setdefault(slot_name, []).append(item)
            continue

        eff, override = resolve_placement(pid)
        eff_scope = str(eff.get("scope") or "platform")
        data = dict(item.data) if isinstance(item.data, dict) else {}
        slot_place = data.pop("slotPlacement", None)

        item_mode = str(eff.get("mode") or ("standalone" if eff_scope == "project" else "group"))
        item_group = str(eff.get("groupKey") or "")
        item_icon = str(eff.get("icon") or "")
        item_label_override = str(eff.get("label") or "")
        item_order_override = eff.get("order")

        # Respect per-slot placement metadata from manifest when admin has NOT set an override.
        if override is None and isinstance(slot_place, dict):
            raw_slot_mode = str(slot_place.get("mode") or "").strip().lower()
            if raw_slot_mode in VALID_MODES:
                item_mode = raw_slot_mode
            raw_slot_group = str(slot_place.get("groupKey") or "").strip()
            if item_mode == "group":
                if raw_slot_group in _allowed_groups_for_scope(eff_scope):
                    item_group = raw_slot_group
                elif item_group not in _allowed_groups_for_scope(eff_scope):
                    item_group = _default_group_for_scope(eff_scope)
            else:
                item_group = ""
            raw_slot_icon = str(slot_place.get("icon") or "").strip().lower()
            if raw_slot_icon and _ICON_RE.match(raw_slot_icon):
                item_icon = raw_slot_icon

        target_slot = slot_name
        if eff_scope == "project":
            project_owners.add(pid)
            if slot_name == "nav.item":
                target_slot = "project.nav.item"
            elif slot_name == "page.route":
                target_slot = "project.page.route"
            elif slot_name in ("dashboard.card", "project.overview.card"):
                # 项目概览不再有插件卡（project.overview.card 已下线，前端插件契约 §4.2 / §9）：
                # 旧的平台概览卡跨层映射与插件自己声明的该槽位贡献一并丢弃，不再下发。
                continue
        else:
            if slot_name == "project.nav.item":
                target_slot = "nav.item"
            elif slot_name == "project.page.route":
                target_slot = "page.route"
            elif slot_name == "project.overview.card":
                continue

        contract = f"{target_slot}@1" if target_slot != slot_name else item.contract
        new_order = (
            int(item_order_override)
            if isinstance(item_order_override, int) and not isinstance(item_order_override, bool)
            else item.order
        )
        new_label = item.label
        new_path = item.path

        if target_slot in ("nav.item", "page.route", "project.nav.item", "project.page.route"):
            is_single_entry = (
                nav_slot_counts.get(pid, 0) <= 1 and route_slot_counts.get(pid, 0) <= 1
            )
            if item_label_override and is_single_entry:
                new_label = item_label_override

            placement_meta: dict[str, Any] = {
                "scope": eff_scope,
                "mode": item_mode,
                "groupKey": item_group,
            }
            if item_label_override:
                placement_meta["label"] = item_label_override
            if item_icon:
                placement_meta["icon"] = item_icon
            if isinstance(item_order_override, int) and not isinstance(item_order_override, bool):
                placement_meta["order"] = item_order_override
            data["placement"] = placement_meta

            raw_explicit_slug = (
                data.get("slug").strip()
                if isinstance(data.get("slug"), str) and data.get("slug").strip()
                else ""
            )
            slug_candidates = owner_explicit_slugs.get(pid) or []
            inherited_explicit_slug = (
                slug_candidates[0] if is_single_entry and len(slug_candidates) == 1 else ""
            )
            raw_path = item.path or (data.get("path") if isinstance(data.get("path"), str) else "")
            route_candidates = owner_route_paths.get(pid) or []
            inherited_route_path = route_candidates[0] if len(route_candidates) == 1 else ""
            if eff_scope == "project":
                effective_raw = (
                    raw_explicit_slug
                    or inherited_explicit_slug
                    or raw_path
                    or inherited_route_path
                )
                base_slug = normalize_plugin_slug(
                    effective_raw or None,
                    pid if not effective_raw else item.id,
                )
                slug = _allocate_unique_project_slug(pid, base_slug)
                data["slug"] = slug
                new_path = f"/{slug}"
                data["path"] = new_path
                if target_slot == "project.page.route":
                    project_page_ids.add(item.id)
            elif target_slot == "nav.item" and not raw_path:
                # 原生平台层 nav.item 省略 path 时必须保持 path=None（不伪造 /<id>.nav），
                # 让前端 buildPluginNavEntries 按 owner 绑定到同插件的 page.route；
                # 若由 project.nav.item 跨层迁移而来且插件有唯一路由，则继承该路由路径。
                if slot_name == "project.nav.item" and inherited_route_path:
                    norm = (
                        inherited_route_path
                        if inherited_route_path.startswith("/")
                        else f"/{inherited_route_path}"
                    )
                    new_path = norm
                    data["path"] = norm
                else:
                    new_path = None
                    data.pop("path", None)
            else:
                if not raw_path:
                    raw_path = inherited_route_path or f"/{normalize_plugin_slug(None, item.id)}"
                if not raw_path.startswith("/"):
                    raw_path = f"/{raw_path}"
                new_path = raw_path
                data["path"] = new_path

        updated = SlotItem(
            id=item.id,
            label=new_label,
            order=new_order,
            contract=contract,
            path=new_path,
            data=data if data else None,
        )
        new_slots.setdefault(target_slot, []).append(updated)
        if target_slot == "page.route" and slot_name == "project.page.route":
            migrated_platform_routes.append(updated)

    for slot_key, bucket in new_slots.items():
        new_slots[slot_key] = sorted(bucket, key=lambda s: (s.order, s.id))

    def _is_project_page_ref(page_id: str) -> bool:
        if page_id in project_page_ids:
            return True
        if owner_lookup is not None:
            owner = owner_lookup.get(("page.route", page_id)) or owner_lookup.get(
                ("project.page.route", page_id)
            )
            if owner and owner in project_owners:
                return True
        if "." in page_id and page_id.split(".", 1)[0] in project_owners:
            return True
        return page_id in project_owners

    routes = [r for r in (comp.routes or []) if not _is_project_page_ref(r.page)]
    menu = [m for m in (comp.menu or []) if not _is_project_page_ref(m.id)]
    existing_route_pages = {r.page for r in routes}
    existing_menu_ids = {m.id for m in menu}

    # Update order/label on existing platform menu items if admin overrode them.
    platform_route_by_id = {s.id: s for s in new_slots.get("page.route", [])}
    menu = [
        MenuItem(
            id=m.id,
            label=platform_route_by_id[m.id].label or m.label if m.id in platform_route_by_id else m.label,
            path=platform_route_by_id[m.id].path or m.path if m.id in platform_route_by_id else m.path,
            order=platform_route_by_id[m.id].order if m.id in platform_route_by_id else m.order,
        )
        for m in menu
    ]

    for migrated in migrated_platform_routes:
        rpath = migrated.path or f"/{normalize_plugin_slug(None, migrated.id)}"
        if migrated.id not in existing_route_pages:
            routes.append(RouteItem(path=rpath, page=migrated.id, contract=migrated.contract))
            existing_route_pages.add(migrated.id)
        if migrated.id not in existing_menu_ids:
            menu.append(
                MenuItem(
                    id=migrated.id,
                    label=migrated.label or migrated.id,
                    path=rpath,
                    order=migrated.order,
                )
            )
            existing_menu_ids.add(migrated.id)

    comp.slots = new_slots
    comp.routes = routes
    comp.menu = sorted(menu, key=lambda m: (m.order, m.id))
    return comp

