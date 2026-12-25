"""Dedicated FastAPI router for controlled T2/T1 plugin host bridge APIs (`/api/v1/plugins/{id}/bridge/*`).

Provides:
- Isolated per-user / per-plugin PostgreSQL KV store (`plugin.store.get/list/put/delete`) with
  read-only fallback to legacy/T1 shared namespaces (`WHTEST-582`) and 64-char namespace hashing (`WHTEST-580`)
- Opt-in cross-plugin shared KV (`WHTEST-772`): `shared:*` namespaces route to the reserved
  `__shared__` owner (tenant-scoped, not user-scoped) and require the exact `data:store:shared`
  capability declaration; undeclared plugins are denied fail-closed. Declared plugins get a
  read-only fallback to their own pre-upgrade `u2:`/`u:`/raw private copies (`WHTEST-797`,
  flagged `legacyFallback: true` so callers can re-put and migrate); a shared-scope put purges
  the caller's own legacy copies of that key once the pool write lands (`WHTEST-993`, symmetric
  with delete), and deletes purge the caller's copies and write a pool-level tombstone that stops
  every user's fallback (`WHTEST-991`)
- Rate-limited in-app notification delivery (`host.notify`)
- Rate-limited AgentScope LLM completion via platform default chat model (`host.ai.complete`)

Every route enforces authentication, active plugin verification, mandatory `X-Wharttest-T2-Bridge`
anti-replay token validation, `client.apiAllowlist` exact-method or `<domain>:read|write` capability
scope checks (`WHTEST-583`, aligned 1:1 with `@wharttest/ui-plugin-sdk` `isT2MethodAllowed`),
project plugin policy checks, and operation log auditing.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Collection
from typing import TYPE_CHECKING, Any

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from wharttest_ai import plugin_tool_host_context
from wharttest_contracts import ServiceError, TurnInput
from wharttest_services.files import MAX_FILE_BYTES as FILE_UPLOAD_MAX_BYTES
from wharttest_services.plugin_kv_sharing import SHARED_NS_PREFIX, resolve_shared_owner
from wharttest_services.plugin_kv_store import MAX_NAMESPACE_LEN

# The turn preparation / execution core moved to `plugin_ai_service` (shared with the durable job
# runner). The old names stay importable from this module (plugin_studio_routes, install_dispatch,
# tests import them here).
from .plugin_ai_service import (  # noqa: F401 - re-exported for existing importers
    _CHARS_PER_TOKEN_ESTIMATE,
    _DEFAULT_AI_CONCURRENCY,
    _DEFAULT_CONTEXT_WINDOW_TOKENS,
    _DEFAULT_HARD_PROMPT_CAP_CHARS,
    _MAX_AI_CONCURRENCY,
    _MAX_AI_SYSTEM_CHARS,
    _MIN_PROMPT_CHARS,
    BridgeAiLimits,
    _is_abnormal_turn_finished,
    _resolve_hard_prompt_cap,
    _turn_finished_error,
    prepare_plugin_ai_turn,
    resolve_bridge_ai_limits,
    resolve_bridge_read_tools,
    run_plugin_ai_turn,
)

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

logger = logging.getLogger("wharttest_server.plugin_bridge")

_NOTIFY_RATE_LIMIT = 10  # per minute per (tenant, plugin, user)
_CHAT_HANDOFF_RATE_LIMIT = 10  # per minute per (tenant, plugin, user)：转交对话是低频动作
_FILE_UPLOAD_RATE_LIMIT = 30  # per minute per (tenant, plugin, user)：插件文件上传（对话 / 测试素材）
# `host.ai.complete` quotas are platform-wide: one set of values for EVERY active plugin, never per
# plugin. They were deliberately raised 12→30 / 20→45 / 4096→8192 to sustain multi-dimension concurrent
# document reviews (WHTEST-806); the trade-off is that AI cost and latency headroom double for all
# plugins alike. Changing them is a product decision: update the `host.ai.complete` clause in
# docs/FRONTEND-PLUGIN-CONTRACT.md in the same change (tests/test_plugin_bridge_ai_limits.py pins it).
_AI_RATE_LIMIT = 30  # per minute per (tenant, plugin, user)
_AI_USER_GLOBAL_LIMIT = 45  # per minute per (tenant, user) across all plugins
_RATE_WINDOW_SECONDS = 60.0

_T2_READ_ACTIONS = frozenset(
    {
        "list",
        "get",
        "count",
        "read",
        "query",
        "search",
        "summary",
        "stats",
        "status",
        "health",
        "context",
        "detail",
        "describe",
        "info",
        "export",
    }
)


def is_t2_bridge_method_allowed(
    bridge_method: str,
    api_allowlist: Collection[str],
    *,
    http_method: str = "POST",
) -> bool:
    """Check whether a T2 bridge RPC method is permitted by `client.apiAllowlist`.

    Matches `packages/ui-plugin-sdk/src/iframe-bridge.ts` (`isT2MethodAllowed`) 1:1:
    accepts exact method names (e.g. `plugin.store.put`, `host.notify`) and documented
    capability scopes (`store:read`, `store:write`, `data:store:read`, `data:store:write`,
    `plugin:read`, `plugin:write`, `host:write`, `ai:write`, `host:ai`); rejects wildcards (`*`).
    """
    if not bridge_method or "*" in bridge_method:
        return False
    allowed = {str(item).strip() for item in api_allowlist if str(item).strip() and "*" not in str(item)}
    if bridge_method in allowed:
        return True

    dot_idx = bridge_method.find(".")
    if dot_idx <= 0 or dot_idx == len(bridge_method) - 1:
        return False

    domain = bridge_method[:dot_idx]
    action = bridge_method[dot_idx + 1 :]
    leaf_action = action.rsplit(".", 1)[-1] if "." in action else action
    required_scope = "write"

    if bridge_method == "plugin.invoke":
        required_scope = "read" if http_method.upper() in ("GET", "HEAD") else "write"
    elif bridge_method.startswith("plugin.store."):
        required_scope = "read" if leaf_action in ("get", "list") else "write"
        if f"store:{required_scope}" in allowed or f"data:store:{required_scope}" in allowed:
            return True
    elif bridge_method in ("host.ai.complete", "host.ai.cancel"):
        required_scope = "write"
        if "ai:write" in allowed or "host:ai" in allowed:
            return True
    elif bridge_method in ("host.audio.start", "host.audio.stop", "host.audio.cancel"):
        # Microphone access is fail-closed: host:read must never grant audio capture.
        return "audio:read" in allowed or "host:audio" in allowed
    elif bridge_method in ("host.plugin.setup", "host.plugin.retrySetup"):
        # Exact-match only: host:read/write must never grant setup inspection/retry.
        return False
    elif bridge_method in ("host.openChat", "host.openChatSession"):
        # Exact-match only (fail-closed), same as the SDK: handing a prompt over to the host chat
        # (t-915) or focusing the session a handoff created (t-990, pure host-page dispatch without
        # a dedicated server route) must be declared explicitly — host:read / host:write and any
        # other scope must never implicitly grant them.
        return False
    elif bridge_method == "host.navigate":
        # Exact-match only (fail-closed), same as the SDK: plugin page deep links are rewritten into
        # the host route (and re-published via host.context) entirely on the host page, and no scope
        # (host:read / host:write / plugin:read / plugin:write) implicitly grants them
        # (docs/FRONTEND-PLUGIN-CONTRACT.md §5).
        return False
    elif bridge_method == "host.download":
        # Exact-match only (fail-closed), same as the SDK: exporting a file writes plugin-supplied bytes to
        # the user's disk through the host page, so no scope (`host:read` / `host:write` / anything else) implies it.
        return False
    elif bridge_method in ("host.files.upload", "host.files.delete"):
        # Exact-match only (fail-closed), same as the SDK: writing/removing project files through the
        # base file service must be declared explicitly; host:read / host:write imply neither.
        return False
    elif bridge_method in ("host.plugin.call", "host.plugin.listAvailable"):
        # Exact-match only (fail-closed), same as the SDK: cross-plugin invocation and availability probing
        # must be declared explicitly; host:read/write and plugin:read/write must never imply them.
        return False
    elif bridge_method in (
        "host.project.changeset",
        "host.project.changeDoc",
        "host.project.environments",
    ):
        # Exact-match only (fail-closed), same as the SDK: reading project version Git changesets /
        # AI change docs / environment options requires explicit opt-in in client.apiAllowlist.
        # `host.project.changeset` dispatches on the host page: without `commitSha` it proxies the version
        # changeset, with `commitSha` (+ `repoId`, pagination) it proxies the per-commit changes endpoint
        # (docs/PROJECT-CONFIG.md §12) — the allowlist entry itself never changes.
        return False
    elif domain == "x":
        required_scope = "write"
    elif action in _T2_READ_ACTIONS or leaf_action in _T2_READ_ACTIONS:
        required_scope = "read"

    return f"{domain}:{required_scope}" in allowed


def _encode_kv_ns_segment(segment: str) -> str:
    """Reversibly percent-encode delimiters so `:` / `_` / `%` / `~` never collide."""
    return (
        segment.replace("%", "%25")
        .replace(":", "%3A")
        .replace("_", "%5F")
        .replace("~", "%7E")
    )


def _legacy_user_kv_namespace(user_id: str, raw_clean: str) -> str:
    """Compute the pre-WHTEST-581 `replace(':', '_')` physical namespace for read/delete fallback."""
    safe_uid = (str(user_id or "u-admin").strip() or "u-admin").replace(":", "_")
    clean_token = raw_clean.replace(":", "_")
    candidate = f"u:{safe_uid}:{clean_token}"
    if len(candidate) <= MAX_NAMESPACE_LEN:
        return candidate
    digest = hashlib.sha256(f"{user_id}\x00{raw_clean}".encode()).hexdigest()[:16]
    prefix_budget = MAX_NAMESPACE_LEN - 17
    return f"{candidate[:prefix_budget]}~{digest}"


def _scope_user_kv_namespace(user_id: str, raw_namespace: str) -> tuple[str, str]:
    """Isolate T2 browser-bridge KV writes per user while staying within `MAX_NAMESPACE_LEN` (64).

    Returns `(raw_clean_ns, scoped_user_ns)`:
    - `raw_clean_ns` (`1..64` chars) is preserved as the display namespace and read-only fallback
      key for pre-upgrade / T1 shared namespaces (`WHTEST-582`, blocked when starting with `u:`/`u2:`).
    - `scoped_user_ns` (`<= 64` chars) uses reversible percent-encoding under `u2:` whenever `user_id`
      or `raw_clean_ns` contains `:`, `_`, `%`, or `~` so `'a:b'` and `'a_b'` map to distinct physical
      namespaces disjoint from legacy `u:` keys (`WHTEST-581`), and compacts >64-char combinations
      deterministically with a 16-hex SHA-256 suffix (`WHTEST-580`).
    """
    raw_clean = str(raw_namespace or "default").strip() or "default"
    if "\x00" in raw_clean or len(raw_clean) > MAX_NAMESPACE_LEN:
        raise ServiceError(
            "plugin_kv_invalid_namespace",
            f"插件存储 namespace 必须为 1–{MAX_NAMESPACE_LEN} 个非空字符。",
            http_status=400,
        )
    uid_clean = str(user_id or "u-admin").strip() or "u-admin"
    needs_v2 = any(ch in uid_clean or ch in raw_clean for ch in (":", "_", "%", "~"))
    if needs_v2:
        candidate = f"u2:{_encode_kv_ns_segment(uid_clean)}:{_encode_kv_ns_segment(raw_clean)}"
        hash_seed = f"{uid_clean}\x00{raw_clean}"
    else:
        candidate = f"u:{uid_clean}:{raw_clean}"
        hash_seed = f"{user_id}\x00{raw_clean}"
    if len(candidate) <= MAX_NAMESPACE_LEN:
        return raw_clean, candidate
    digest = hashlib.sha256(hash_seed.encode("utf-8")).hexdigest()[:16]
    prefix_budget = MAX_NAMESPACE_LEN - 17  # 47 chars + '~' + 16 hex chars == 64 chars
    return raw_clean, f"{candidate[:prefix_budget]}~{digest}"


def _resolve_kv_namespaces(user_id: str, raw_namespace: str) -> tuple[str, str, str | None, str | None]:
    """Return `(clean_ns, scoped_ns, legacy_scoped_ns, shared_ns)` in lookup precedence order."""
    clean_ns, scoped_ns = _scope_user_kv_namespace(user_id, raw_namespace)
    raw_legacy_scoped = _legacy_user_kv_namespace(user_id, clean_ns)
    legacy_scoped_ns = raw_legacy_scoped if raw_legacy_scoped != scoped_ns else None
    shared_ns = (
        clean_ns
        if clean_ns not in (scoped_ns, raw_legacy_scoped) and not clean_ns.startswith(("u:", "u2:"))
        else None
    )
    return clean_ns, scoped_ns, legacy_scoped_ns, shared_ns


class _SlidingWindowLimiter:
    def __init__(self, limit: int, window_seconds: float = _RATE_WINDOW_SECONDS) -> None:
        self._limit = limit
        self._window = window_seconds
        self._buckets: dict[tuple[str, str, str], deque[float]] = {}

    def check_or_raise(self, key: tuple[str, str, str], *, code: str, message: str) -> None:
        now = time.monotonic()
        bucket = self._buckets.setdefault(key, deque())
        cutoff = now - self._window
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self._limit:
            raise ServiceError(code, message, http_status=429)
        bucket.append(now)


def build_plugin_bridge_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    """Create `/api/v1/plugins/{plugin_id}/bridge/*` routes for active plugins."""
    router = APIRouter()
    notify_limiter = _SlidingWindowLimiter(_NOTIFY_RATE_LIMIT)
    chat_handoff_limiter = _SlidingWindowLimiter(_CHAT_HANDOFF_RATE_LIMIT)
    file_upload_limiter = _SlidingWindowLimiter(_FILE_UPLOAD_RATE_LIMIT)
    ai_limiter = _SlidingWindowLimiter(_AI_RATE_LIMIT)
    user_ai_limiter = _SlidingWindowLimiter(_AI_USER_GLOBAL_LIMIT)

    async def _authorize_plugin_bridge(
        plugin_id: str,
        request: Request,
        *,
        method: str,
        bridge_method: str,
        require_store_cap: bool = False,
    ) -> tuple[str, str, str, str]:
        require_permission("project.view")
        pid = rt.resolve_plugin_id(plugin_id)
        entry = next((e for e in (rt.host.entries if rt.host else []) if e.id == pid), None)
        if entry is None or entry.state != "active":
            raise ServiceError("plugin_not_active", f"插件 {pid!r} 未启用。", http_status=404)

        raw_bridge_token = (request.headers.get("x-wharttest-t2-bridge") or "").strip()
        if not raw_bridge_token:
            raise ServiceError(
                "missing_t2_bridge_token",
                "插件桥接请求必须携带有效的 X-Wharttest-T2-Bridge 令牌。",
                http_status=403,
            )
        claims = await rt.verify_t2_bridge_token_async(
            raw_bridge_token,
            plugin_id=pid,
            method=method,
        )
        bridge_project_id = str(claims.get("projectId") or "").strip()

        manifest = getattr(entry, "manifest", None)
        client_spec = getattr(manifest, "client", None) if manifest is not None else None
        allowlist = list(getattr(client_spec, "api_allowlist", None) or [])
        if not is_t2_bridge_method_allowed(bridge_method, allowlist, http_method=method):
            raise ServiceError(
                "plugin_bridge_method_denied",
                f"插件 {pid!r} 未在 client.apiAllowlist 中声明 {bridge_method!r} 或对应作用域。",
                http_status=403,
            )
        if require_store_cap:
            caps = list(getattr(manifest, "capabilities", None) or [])
            if not any(str(cap).startswith("data:store:") for cap in caps):
                raise ServiceError(
                    "plugin_store_capability_denied",
                    f"插件 {pid!r} 未声明 data:store:* 能力位，禁止访问 KV 存储。",
                    http_status=403,
                )

        tenant_id = rt.core.identity.current_tenant_id or "t-1"
        user_id = rt.core.identity.current_user_id or "u-admin"
        return pid, tenant_id, user_id, bridge_project_id

    def _shared_store_owner(pid: str, clean_ns: str) -> str | None:
        """Owner id for cross-plugin `shared:*` namespaces; None for private ones.

        The declaration check lives in `plugin_kv_sharing.resolve_shared_owner` (single
        decision point); it raises 403 fail-closed when the plugin has not declared
        `data:store:shared` in its manifest capabilities.
        """
        if not clean_ns.startswith(SHARED_NS_PREFIX):
            return None
        entry = next((e for e in (rt.host.entries if rt.host else []) if e.id == pid), None)
        caps = getattr(getattr(entry, "manifest", None), "capabilities", None)
        return resolve_shared_owner(caps, clean_ns)

    _KV_TOMBSTONE_KEY = "__wharttest_kv_deleted__"

    def _is_kv_tombstone(val: Any) -> bool:
        return isinstance(val, dict) and val.get(_KV_TOMBSTONE_KEY) is True

    def _shared_legacy_namespaces(
        scoped_ns: str, legacy_scoped_ns: str | None, shared_ns: str | None
    ) -> list[str]:
        """Pre-upgrade physical namespaces of a `shared:*` key, in lookup precedence order (WHTEST-797).

        Before WHTEST-772, `shared:<name>` was an ordinary private namespace: writes landed in the
        per-user scoped namespace (`u2:`/`u:`) and reads fell back to the raw namespace
        (`(tenant, plugin, shared:<name>)`). Data written back then never moved into the `__shared__`
        pool, so declared plugins read it through these locations.
        """
        return [ns for ns in (scoped_ns, legacy_scoped_ns, shared_ns) if ns]

    async def _legacy_shared_lookup(
        tenant_id: str, pid: str, key: str, legacy_namespaces: list[str]
    ) -> dict[str, Any] | None:
        """First pre-upgrade copy of `key`, mirroring the pre-WHTEST-772 read chain.

        A tombstone stops the chain (returns None): a pre-upgrade delete must keep shadowing
        older copies in outer namespaces.
        """
        for ns in legacy_namespaces:
            legacy_val = await rt.core.data_store.get_async(tenant_id, pid, ns, key)
            if legacy_val is None:
                continue
            return None if _is_kv_tombstone(legacy_val) else legacy_val
        return None

    async def _batch_list_items(tenant_id: str, pid: str, ns: str) -> dict[str, dict[str, Any]]:
        store = rt.core.data_store
        if hasattr(store, "list_items_async"):
            return await store.list_items_async(tenant_id, pid, ns)
        if hasattr(store, "list_items"):
            return await asyncio.to_thread(store.list_items, tenant_id, pid, ns)
        keys = await store.list_keys_async(tenant_id, pid, ns)
        out: dict[str, dict[str, Any]] = {}
        for item_key in keys:
            val = await store.get_async(tenant_id, pid, ns, item_key)
            if isinstance(val, dict):
                out[item_key] = val
        return out

    @router.get("/api/v1/plugins/{plugin_id}/bridge/store/keys")
    async def plugin_store_list_keys(
        plugin_id: str,
        request: Request,
        namespace: str = "default",
    ) -> dict[str, Any]:
        pid, tenant_id, uid, _proj_id = await _authorize_plugin_bridge(
            plugin_id,
            request,
            method="GET",
            bridge_method="plugin.store.list",
            require_store_cap=True,
        )
        clean_ns, scoped_ns, legacy_scoped_ns, shared_ns = _resolve_kv_namespaces(uid, namespace)
        shared_owner = _shared_store_owner(pid, clean_ns)
        if shared_owner is not None:
            # Cross-plugin shared scope: tenant-level pool keys first, then this plugin's own
            # pre-upgrade private copies merged in read-only (WHTEST-797). Pool-level delete
            # tombstones (WHTEST-991) hide the key for EVERY user and shadow all legacy copies.
            pool_items = await _batch_list_items(tenant_id, shared_owner, clean_ns)
            keys = {k for k, v in pool_items.items() if not _is_kv_tombstone(v)}
            deleted_keys: set[str] = {k for k, v in pool_items.items() if _is_kv_tombstone(v)}
            for legacy_ns in (scoped_ns, legacy_scoped_ns):
                if not legacy_ns:
                    continue
                for k, lsv in (await _batch_list_items(tenant_id, pid, legacy_ns)).items():
                    if k in keys or k in deleted_keys:
                        continue
                    if _is_kv_tombstone(lsv):
                        deleted_keys.add(k)
                    else:
                        keys.add(k)
            if shared_ns and shared_ns not in (scoped_ns, legacy_scoped_ns):
                # Raw pre-upgrade rows ((tenant, pid, shared:<name>)); a pre-upgrade delete
                # (tombstone) keeps shadowing them.
                for k in await rt.core.data_store.list_keys_async(tenant_id, pid, shared_ns):
                    if k not in deleted_keys:
                        keys.add(k)
            return {"pluginId": pid, "namespace": clean_ns, "keys": sorted(keys)}
        scoped_items = await _batch_list_items(tenant_id, pid, scoped_ns)
        deleted_keys: set[str] = set()
        live_keys: set[str] = set()
        for k, sv in scoped_items.items():
            if _is_kv_tombstone(sv):
                deleted_keys.add(k)
            else:
                live_keys.add(k)

        if legacy_scoped_ns is not None:
            legacy_scoped_items = await _batch_list_items(tenant_id, pid, legacy_scoped_ns)
            for k, lsv in legacy_scoped_items.items():
                if k in live_keys or k in deleted_keys:
                    continue
                if _is_kv_tombstone(lsv):
                    deleted_keys.add(k)
                else:
                    live_keys.add(k)

        if shared_ns is not None:
            shared_keys = await rt.core.data_store.list_keys_async(tenant_id, pid, shared_ns)
            for k in shared_keys:
                if k not in deleted_keys:
                    live_keys.add(k)

        return {"pluginId": pid, "namespace": clean_ns, "keys": sorted(live_keys)}

    @router.get("/api/v1/plugins/{plugin_id}/bridge/store/item")
    async def plugin_store_get_item(
        plugin_id: str,
        request: Request,
        key: str,
        namespace: str = "default",
    ) -> dict[str, Any]:
        pid, tenant_id, uid, _proj_id = await _authorize_plugin_bridge(
            plugin_id,
            request,
            method="GET",
            bridge_method="plugin.store.get",
            require_store_cap=True,
        )
        clean_ns, scoped_ns, legacy_scoped_ns, shared_ns = _resolve_kv_namespaces(uid, namespace)
        shared_owner = _shared_store_owner(pid, clean_ns)
        if shared_owner is not None:
            value = await rt.core.data_store.get_async(tenant_id, shared_owner, clean_ns, key)
            legacy_fallback = False
            if _is_kv_tombstone(value):
                # WHTEST-991: pool-level delete marker — stops the fallback for every user in
                # the tenant, so other users' pre-upgrade copies cannot resurrect the key.
                value = None
            elif value is None:
                # WHTEST-797 read-only fallback: the shared pool has no such entry, so serve this
                # plugin's own pre-upgrade per-user/raw copies and flag them for migration — the
                # plugin should re-put the value to move it into the shared pool.
                legacy_val = await _legacy_shared_lookup(
                    tenant_id,
                    pid,
                    key,
                    _shared_legacy_namespaces(scoped_ns, legacy_scoped_ns, shared_ns),
                )
                if legacy_val is not None:
                    value, legacy_fallback = legacy_val, True
            return {
                "pluginId": pid,
                "namespace": clean_ns,
                "key": key,
                "found": value is not None,
                "value": value,
                "legacyFallback": legacy_fallback,
            }
        scoped_val = await rt.core.data_store.get_async(tenant_id, pid, scoped_ns, key)
        if _is_kv_tombstone(scoped_val):
            value = None
        elif scoped_val is not None:
            value = scoped_val
        else:
            legacy_scoped_val = (
                await rt.core.data_store.get_async(tenant_id, pid, legacy_scoped_ns, key)
                if legacy_scoped_ns is not None
                else None
            )
            if _is_kv_tombstone(legacy_scoped_val):
                value = None
            elif legacy_scoped_val is not None:
                value = legacy_scoped_val
            elif shared_ns is not None:
                # Backward-compatible read fallback for pre-upgrade preferences and T1 shared namespaces.
                shared_val = await rt.core.data_store.get_async(tenant_id, pid, shared_ns, key)
                value = None if _is_kv_tombstone(shared_val) else shared_val
            else:
                value = None
        return {
            "pluginId": pid,
            "namespace": clean_ns,
            "key": key,
            "found": value is not None,
            "value": value,
        }

    @router.put("/api/v1/plugins/{plugin_id}/bridge/store/item")
    async def plugin_store_put_item(
        plugin_id: str,
        request: Request,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        pid, tenant_id, uid, _proj_id = await _authorize_plugin_bridge(
            plugin_id,
            request,
            method="PUT",
            bridge_method="plugin.store.put",
            require_store_cap=True,
        )
        clean_ns, scoped_ns, legacy_scoped_ns, shared_ns = _resolve_kv_namespaces(
            uid, str(body.get("namespace") or "default")
        )
        key = str(body.get("key") or "")
        raw_val = body.get("value")
        val = raw_val if isinstance(raw_val, dict) else {"value": raw_val}
        shared_owner = _shared_store_owner(pid, clean_ns)
        if shared_owner is not None:
            await rt.core.data_store.put_async(tenant_id, shared_owner, clean_ns, key, val)
            # WHTEST-993: 与 delete 路径对称——值写入共享池后顺带清理调用方自己的升级前
            # 旧副本（u2:/u:/raw），否则旧行永久占用每插件键配额与存储，且插件移除
            # data:store:shared 声明后双重不可达。只清调用方自己的行，不物理删除他人数据。
            for legacy_ns in _shared_legacy_namespaces(scoped_ns, legacy_scoped_ns, shared_ns):
                await rt.core.data_store.delete_async(tenant_id, pid, legacy_ns, key)
        else:
            await rt.core.data_store.put_async(tenant_id, pid, scoped_ns, key, val)
        return {"ok": True, "pluginId": pid, "namespace": clean_ns, "key": key}

    @router.delete("/api/v1/plugins/{plugin_id}/bridge/store/item")
    async def plugin_store_delete_item(
        plugin_id: str,
        request: Request,
        key: str,
        namespace: str = "default",
    ) -> dict[str, Any]:
        pid, tenant_id, uid, _proj_id = await _authorize_plugin_bridge(
            plugin_id,
            request,
            method="DELETE",
            bridge_method="plugin.store.delete",
            require_store_cap=True,
        )
        clean_ns, scoped_ns, legacy_scoped_ns, shared_ns = _resolve_kv_namespaces(uid, namespace)
        shared_owner = _shared_store_owner(pid, clean_ns)
        if shared_owner is not None:
            # WHTEST-991: the caller's purge cannot reach OTHER users' per-user legacy copies, and
            # those copies cannot be enumerated — so the pool-level delete marker (same tombstone
            # mechanism as the private branch) is written unconditionally, whether or not this caller
            # deleted anything: it stops every user's fallback chain; an explicit put re-overwrites it.
            # WHTEST-1153: the marker is the tenant-wide authority of this delete, so it lands FIRST
            # and replaces the pool entry in the same write. The previous order (delete the pool entry
            # and the caller's own copies, then write the marker) left a half-deleted state whenever
            # the marker write failed (PG blip → 503): the caller's copies were already gone, no
            # marker was in place, and other users' legacy fallback resurrected the key. Failing
            # before anything is mutated keeps the delete atomic for every reader.
            pool_value = await rt.core.data_store.get_async(tenant_id, shared_owner, clean_ns, key)
            # Same rule as the private branch: replacing nothing but an existing marker is no delete.
            deleted = pool_value is not None and not _is_kv_tombstone(pool_value)
            await rt.core.data_store.put_async(
                tenant_id, shared_owner, clean_ns, key, {_KV_TOMBSTONE_KEY: True}
            )
            # WHTEST-797: also purge this plugin's own pre-upgrade private copies of the key, so the
            # read-only legacy fallback cannot resurrect a deleted entry. It runs after the marker on
            # purpose: if it fails, the marker already hides the key for the whole tenant, so the
            # error simply surfaces (the retry is idempotent) instead of reopening the fallback.
            for legacy_ns in _shared_legacy_namespaces(scoped_ns, legacy_scoped_ns, shared_ns):
                if await rt.core.data_store.delete_async(tenant_id, pid, legacy_ns, key):
                    deleted = True
            return {"ok": True, "pluginId": pid, "namespace": clean_ns, "key": key, "deleted": deleted}
        scoped_existing = await rt.core.data_store.get_async(tenant_id, pid, scoped_ns, key)
        legacy_scoped_existing = (
            await rt.core.data_store.get_async(tenant_id, pid, legacy_scoped_ns, key)
            if legacy_scoped_ns is not None
            else None
        )
        if scoped_existing is not None:
            was_tombstone = _is_kv_tombstone(scoped_existing)
        elif legacy_scoped_existing is not None:
            was_tombstone = _is_kv_tombstone(legacy_scoped_existing)
        else:
            was_tombstone = False

        has_shared = False
        if shared_ns is not None:
            has_shared = (await rt.core.data_store.get_async(tenant_id, pid, shared_ns, key)) is not None

        if has_shared:
            # 跨插件共享数据的整条删除只留给插件管理者（plugin.edit）；其余调用方只能给自己留墓碑。
            if rt.allowed("plugin.edit"):
                await rt.core.data_store.delete_async(tenant_id, pid, scoped_ns, key)
                if legacy_scoped_ns is not None and legacy_scoped_existing is not None:
                    await rt.core.data_store.delete_async(tenant_id, pid, legacy_scoped_ns, key)
                if shared_ns is not None:
                    await rt.core.data_store.delete_async(tenant_id, pid, shared_ns, key)
                deleted = True
            elif was_tombstone:
                deleted = False
            else:
                if legacy_scoped_ns is not None and legacy_scoped_existing is not None:
                    await rt.core.data_store.delete_async(tenant_id, pid, legacy_scoped_ns, key)
                await rt.core.data_store.put_async(
                    tenant_id, pid, scoped_ns, key, {_KV_TOMBSTONE_KEY: True}
                )
                deleted = True
        elif was_tombstone:
            deleted = False
        else:
            del_scoped = await rt.core.data_store.delete_async(tenant_id, pid, scoped_ns, key)
            del_legacy = False
            if (
                legacy_scoped_ns is not None
                and legacy_scoped_existing is not None
                and not _is_kv_tombstone(legacy_scoped_existing)
            ):
                del_legacy = await rt.core.data_store.delete_async(tenant_id, pid, legacy_scoped_ns, key)
            deleted = del_scoped or del_legacy
        return {"ok": True, "pluginId": pid, "namespace": clean_ns, "key": key, "deleted": deleted}

    @router.post("/api/v1/plugins/{plugin_id}/bridge/notify")
    async def plugin_bridge_notify(
        plugin_id: str,
        request: Request,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        pid, tenant_id, user_id, _proj_id = await _authorize_plugin_bridge(
            plugin_id,
            request,
            method="POST",
            bridge_method="host.notify",
        )
        notify_limiter.check_or_raise(
            (tenant_id, pid, user_id),
            code="plugin_notify_rate_limited",
            message=f"插件 {pid} 通知发送过于频繁，请稍后重试。",
        )
        title = str(body.get("title") or "").strip()[:120]
        content = str(body.get("body") or body.get("message") or "").strip()[:1000]
        level = str(body.get("level") or "info").strip().lower()
        if level not in ("info", "warning", "error", "success"):
            level = "info"
        if not title:
            raise ServiceError("invalid_notification", "通知标题不能为空。", http_status=400)
        delivered = await rt.core.notifications.deliver_plugin_in_app_async(
            tenant_id=tenant_id,
            user_id=user_id,
            plugin_id=pid,
            title=title,
            body=content,
            level=level,
        )
        return {"ok": True, "pluginId": pid, "delivery": delivered}



    @router.post("/api/v1/plugins/{plugin_id}/bridge/chat-handoff")
    async def plugin_bridge_chat_handoff(
        plugin_id: str,
        request: Request,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        """插件请求把一条预填指令转交宿主对话页（``host.openChat``）。

        只做三件事：桥接令牌 + apiAllowlist 校验（``_authorize_plugin_bridge``，fail-closed）、
        prompt 清洗限长、操作日志留痕（记录元信息，绝不落 prompt 正文）。真正的导航与自动发送
        由宿主前端执行：校验通过后前端才把 handoff 放进待发队列并跳 /app/chat。
        """
        pid, tenant_id, user_id, bridge_project_id = await _authorize_plugin_bridge(
            plugin_id,
            request,
            method="POST",
            bridge_method="host.openChat",
        )
        chat_handoff_limiter.check_or_raise(
            (tenant_id, pid, user_id),
            code="plugin_chat_handoff_rate_limited",
            message=f"插件 {pid} 转交对话过于频繁，请稍后重试。",
        )
        raw_prompt = str(body.get("prompt") or "")
        # 控制字符清洗（保留换行 / 制表），限长 8000：转交指令是给助手的一段话，不是文件传输。
        cleaned_chars = []
        for char in raw_prompt:
            code = ord(char)
            if (code in (9, 10) or (32 <= code != 127)) and not (128 <= code <= 159):
                cleaned_chars.append(char)
        prompt = "".join(cleaned_chars).strip()[:8000]
        if not prompt:
            raise ServiceError("invalid_chat_handoff", "转交对话的指令内容不能为空。", http_status=400)
        auto_send = body.get("autoSend") is not False
        # 任务范围（系统会话标题 + 工具白名单）：只清洗 / 限长并记元信息；会话创建时由
        # chat 服务再次归一化，运行时按白名单严格挂工具（SOP / 技能 / 记忆 / 子智能体均不注入）。
        raw_title = str(body.get("title") or "")
        clean_title = "".join(
            ch
            for ch in raw_title
            if ord(ch) >= 32 and ord(ch) != 127 and not (128 <= ord(ch) <= 159)
        )
        handoff_title = " ".join(clean_title.split())[:80]
        handoff_tools: list[str] = []
        raw_tools = body.get("tools")
        if isinstance(raw_tools, list):
            for item in raw_tools:
                if len(handoff_tools) >= 64:
                    break
                if not isinstance(item, str):
                    continue
                name = item.strip()
                if (
                    not name
                    or not re.fullmatch(r"[A-Za-z0-9_.:\-]{1,128}", name)
                    or name in handoff_tools
                ):
                    continue
                handoff_tools.append(name)
        try:
            await rt.core.oplogs.record_async(
                tenant_id=tenant_id,
                actor=user_id,
                module="plugins",
                action="POST /api/v1/plugins/{plugin_id}/bridge/chat-handoff",
                path="/api/v1/plugins/{pid}/bridge/chat-handoff",
                status="success",
                detail={
                    "pluginId": pid,
                    "projectId": bridge_project_id,
                    "promptChars": len(prompt),
                    "autoSend": auto_send,
                    "titleChars": len(handoff_title),
                    "toolsCount": len(handoff_tools),
                },
            )
        except Exception as exc:  # noqa: BLE001 - 留痕失败绝不能影响业务响应
            logger.warning("chat-handoff 操作日志留痕失败，已丢弃（%s）", type(exc).__name__)
        return {
            "ok": True,
            "pluginId": pid,
            "projectId": bridge_project_id,
            "promptChars": len(prompt),
            "autoSend": auto_send,
            "toolsCount": len(handoff_tools),
        }

    @router.post("/api/v1/plugins/{plugin_id}/bridge/files/upload")
    async def plugin_bridge_files_upload(
        plugin_id: str,
        request: Request,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        """Store one plugin-uploaded file in the base file service (``host.files.upload``).

        Exact-match apiAllowlist + bridge token + active plugin + project plugin policy are
        enforced by ``_authorize_plugin_bridge``. Bytes go to the unified base store scoped to
        the bridge token's project; the response carries metadata only (never the bytes).
        """
        pid, tenant_id, user_id, bridge_project_id = await _authorize_plugin_bridge(
            plugin_id,
            request,
            method="POST",
            bridge_method="host.files.upload",
        )
        file_upload_limiter.check_or_raise(
            (tenant_id, pid, user_id),
            code="plugin_file_rate_limited",
            message=f"插件 {pid} 文件上传过于频繁，请稍后重试。",
        )
        filename = str(body.get("filename") or "file").strip()[:200] or "file"
        content_type = str(body.get("mimeType") or body.get("contentType") or "application/octet-stream")
        raw_b64 = body.get("contentBase64")
        if not isinstance(raw_b64, str) or not raw_b64.strip():
            raise ServiceError("file_content_invalid", "缺少文件内容。", http_status=400)
        cleaned = "".join(raw_b64.split())
        if len(cleaned) > (FILE_UPLOAD_MAX_BYTES // 3 + 1) * 4 + 16:
            raise ServiceError(
                "file_too_large",
                f"文件大小不能超过 {FILE_UPLOAD_MAX_BYTES // (1024 * 1024)} MB。",
                http_status=413,
            )
        try:
            content = base64.b64decode(cleaned, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ServiceError("file_content_invalid", "文件内容不是合法的 base64 编码。", http_status=400) from exc
        if len(content) > FILE_UPLOAD_MAX_BYTES:
            raise ServiceError(
                "file_too_large",
                f"文件大小不能超过 {FILE_UPLOAD_MAX_BYTES // (1024 * 1024)} MB。",
                http_status=413,
            )
        project_id = bridge_project_id or rt.effective_project_id()
        if not project_id:
            raise ServiceError("project_required", "缺少项目上下文，无法上传文件。", http_status=400)
        project = rt.core.identity.get_project(project_id)
        if project.status == "archived":
            raise ServiceError("project_archived", "项目已归档，恢复后才能修改", http_status=400)
        meta = await asyncio.to_thread(
            rt.core.files.put_bytes,
            tenant_id=tenant_id,
            project_id=project_id,
            owner_user_id=user_id,
            purpose=str(body.get("purpose") or "plugin"),
            filename=filename,
            content_type=content_type,
            content=content,
        )
        try:
            await rt.core.oplogs.record_async(
                tenant_id=tenant_id,
                actor=user_id,
                module="plugins",
                action="plugin.files.uploaded",
                path="/api/v1/plugins/{plugin_id}/bridge/files/upload",
                status="success",
                detail={
                    "pluginId": pid,
                    "projectId": project_id,
                    "fileId": meta["id"],
                    "filename": meta["filename"],
                    "size": meta["size"],
                },
            )
        except Exception as exc:  # noqa: BLE001 - audit write failure must not lose the upload
            logger.warning("插件文件上传留痕失败，已忽略（%s）", type(exc).__name__)
        return {"ok": True, "item": meta}

    @router.post("/api/v1/plugins/{plugin_id}/bridge/files/delete")
    async def plugin_bridge_files_delete(
        plugin_id: str,
        request: Request,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        pid, tenant_id, user_id, bridge_project_id = await _authorize_plugin_bridge(
            plugin_id,
            request,
            method="POST",
            bridge_method="host.files.delete",
        )
        file_id = str(body.get("fileId") or body.get("id") or "").strip()
        if not file_id:
            raise ServiceError("invalid_input", "缺少 fileId。", http_status=400)
        project_id = bridge_project_id or rt.effective_project_id()
        if not project_id:
            raise ServiceError("project_required", "缺少项目上下文，无法删除文件。", http_status=400)
        meta = await asyncio.to_thread(rt.core.files.get_meta, file_id, tenant_id=tenant_id)
        if meta is None or str(meta.get("projectId") or "") != project_id:
            raise ServiceError("file_not_found", "文件不存在或已被删除。", http_status=404)
        if str(meta.get("ownerUserId") or "") != user_id:
            raise ServiceError("permission_denied", "只能删除自己上传的文件。", http_status=403)
        deleted = await asyncio.to_thread(rt.core.files.delete_file, file_id, tenant_id=tenant_id)
        try:
            await rt.core.oplogs.record_async(
                tenant_id=tenant_id,
                actor=user_id,
                module="plugins",
                action="plugin.files.deleted",
                path="/api/v1/plugins/{plugin_id}/bridge/files/delete",
                status="success",
                detail={
                    "pluginId": pid,
                    "projectId": project_id,
                    "fileId": file_id,
                    "deleted": deleted is not None,
                },
            )
        except Exception as exc:  # noqa: BLE001 - audit write failure must not mask the delete result
            logger.warning("插件文件删除留痕失败，已忽略（%s）", type(exc).__name__)
        return {"ok": True, "deleted": deleted is not None}

    @router.post("/api/v1/plugins/{plugin_id}/bridge/ai/complete")
    async def plugin_bridge_ai_complete(
        plugin_id: str,
        request: Request,
        body: dict[str, Any],
    ) -> Any:
        pid, tenant_id, user_id, bridge_project_id = await _authorize_plugin_bridge(
            plugin_id,
            request,
            method="POST",
            bridge_method="host.ai.complete",
        )
        ai_limiter.check_or_raise(
            (tenant_id, pid, user_id),
            code="plugin_ai_rate_limited",
            message=f"插件 {pid} 调用大模型过于频繁，请稍后重试。",
        )
        user_ai_limiter.check_or_raise(
            (tenant_id, "*", user_id),
            code="plugin_ai_rate_limited",
            message="当前账号通过插件调用大模型过于频繁，请稍后重试。",
        )
        setup = await prepare_plugin_ai_turn(
            rt,
            plugin_id=pid,
            tenant_id=tenant_id,
            user_id=user_id,
            project_id=bridge_project_id or rt.effective_project_id(),
            # Only the token's explicit project may filter the model pool; the effective-project
            # fallback above is for policy / chat scoping, not model resolution (WHTEST-1286).
            model_project_id=bridge_project_id or None,
            body=body,
        )
        active_project_id = setup.project_id
        prompt = setup.prompt
        effective_cfg = setup.effective_cfg
        session_input = setup.session_input
        model_display = setup.model_display
        target_model_id = setup.target_model_id
        host_tool_scope = setup.host_tool_scope
        owner_display_name = setup.owner_display_name
        record_to_chat = setup.record_to_chat
        chat_svc = getattr(rt.core, "chat", None)
        session_title = setup.session_title
        raw_user_msg = setup.raw_user_msg
        req_session_id = setup.req_session_id

        accept_header = (request.headers.get("accept") or "").lower()
        wants_sse = "text/event-stream" in accept_header or body.get("stream") is True

        if wants_sse:
            started_turn: dict[str, Any] | None = None
            chat_session_id: str | None = None
            assistant_msg_id = ""
            if record_to_chat and chat_svc is not None and hasattr(chat_svc, "begin_plugin_ai_turn"):
                started_turn = chat_svc.begin_plugin_ai_turn(
                    title=session_title,
                    user_content=raw_user_msg or prompt,
                    plugin_id=pid,
                    owner_user_id=user_id,
                    owner_display_name=owner_display_name,
                    tenant_id=tenant_id,
                    project_id=active_project_id or None,
                    layer="project" if active_project_id else "platform",
                    model_name=model_display,
                    model_id=target_model_id,
                    session_id=req_session_id,
                )
                chat_session_id = str(started_turn["session"].get("id") or "") or None
                assistant_msg_id = str(started_turn["assistantMessage"].get("id") or "")
                if chat_session_id:
                    session_input.metadata["chatSessionId"] = chat_session_id
                    session_input.metadata.setdefault("callSource", "ai_call")

            # WHTEST-989: 断连收尾的清理告警要带请求级 trace（中间件已写入 request state），
            # 与操作日志、响应头共用同一个 trace id，便于把「会话没落盘」对到具体请求。
            trace_id = str(getattr(request.state, "oplog_trace_id", "") or "")

            async def _sse_stream() -> AsyncIterator[str]:
                session = None
                text_parts: list[str] = []
                thinking_parts: list[str] = []
                executed_cards: list[dict[str, Any]] = []
                usage_data: dict[str, Any] = {}
                input_tokens = 0
                output_tokens = 0
                cache_read_tokens = 0
                cache_write_tokens = 0
                total_tokens = 0
                finalized = False

                def _emit(payload: dict[str, Any]) -> str:
                    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

                try:
                    start_evt: dict[str, Any] = {
                        "type": "start",
                        "pluginId": pid,
                        "model": model_display,
                        "chatSessionId": chat_session_id,
                    }
                    if started_turn is not None:
                        start_evt["session"] = started_turn["session"]
                        start_evt["userMessage"] = started_turn["userMessage"]
                        start_evt["assistantMessage"] = started_turn["assistantMessage"]
                    yield _emit(start_evt)

                    if chat_session_id:
                        if hasattr(rt, "persist_state_async"):
                            await rt.persist_state_async(only="chat")
                        else:
                            rt.persist_state(only="chat")

                    session = await rt.agent_runner.create_session(session_input)

                    with plugin_tool_host_context(host_tool_scope):
                        async for evt in session.run_turn(TurnInput(prompt=prompt)):
                            if evt.type == "text.delta":
                                delta = str(evt.data.get("delta") or evt.data.get("text") or "")
                                if delta:
                                    text_parts.append(delta)
                                    yield _emit({"type": "delta", "content": delta, "thinking": ""})
                            elif evt.type == "thinking.delta":
                                t_delta = str(evt.data.get("delta") or evt.data.get("text") or "")
                                if t_delta:
                                    thinking_parts.append(t_delta)
                                    yield _emit({"type": "delta", "content": "", "thinking": t_delta})
                            elif evt.type == "tool.start":
                                call_id = str(evt.data.get("toolCallId") or evt.data.get("callId") or "")
                                t_name = str(evt.data.get("displayName") or evt.data.get("tool") or "tool")
                                start_card: dict[str, Any] = {
                                    "name": t_name,
                                    "badge": "执行中",
                                    "status": "running",
                                }
                                if call_id:
                                    start_card["toolCallId"] = call_id
                                if evt.data.get("tool"):
                                    start_card["tool"] = str(evt.data["tool"])
                                yield _emit({"type": "tool_call", "toolCall": start_card})
                            elif evt.type == "tool.result":
                                status = str(evt.data.get("status") or "done")
                                default_badge = (
                                    "已完成"
                                    if status == "done"
                                    else ("已拒绝" if status == "denied" else "异常")
                                )
                                card: dict[str, Any] = {
                                    "name": str(evt.data.get("displayName") or evt.data.get("tool") or "tool"),
                                    "badge": str(evt.data.get("badge") or default_badge),
                                    "status": status,
                                    "output": str(evt.data.get("output") or "")[:4000],
                                }
                                call_id = str(evt.data.get("toolCallId") or evt.data.get("callId") or "")
                                if call_id:
                                    card["toolCallId"] = call_id
                                if evt.data.get("tool"):
                                    card["tool"] = str(evt.data["tool"])
                                executed_cards.append(card)
                                yield _emit({"type": "tool_call", "toolCall": card})
                            elif evt.type == "usage":
                                usage_data = dict(evt.data)
                                in_t = max(0, int(evt.data.get("inputTokens") or 0))
                                out_t = max(0, int(evt.data.get("outputTokens") or 0))
                                cr_t = max(0, int(evt.data.get("cacheReadTokens") or 0))
                                cw_t = max(0, int(evt.data.get("cacheWriteTokens") or 0))
                                raw_tot = evt.data.get("totalTokens")
                                step_t = max(0, int(raw_tot)) if raw_tot is not None else (in_t + out_t)
                                input_tokens += in_t
                                output_tokens += out_t
                                cache_read_tokens += cr_t
                                cache_write_tokens += cw_t
                                total_tokens += step_t
                            elif evt.type == "error":
                                err_msg = str(evt.data.get("message") or "大模型调用失败")
                                finished_err = None
                                if (
                                    chat_session_id
                                    and chat_svc is not None
                                    and hasattr(chat_svc, "finish_plugin_ai_turn")
                                ):
                                    finished_err = chat_svc.finish_plugin_ai_turn(
                                        chat_session_id,
                                        assistant_msg_id=assistant_msg_id,
                                        assistant_content="".join(text_parts),
                                        thinking="".join(thinking_parts).strip() or None,
                                        owner_user_id=user_id,
                                        tenant_id=tenant_id,
                                        project_id=active_project_id or None,
                                        model_name=model_display,
                                        model_id=target_model_id,
                                        input_tokens=input_tokens,
                                        output_tokens=output_tokens,
                                        cache_read_tokens=cache_read_tokens,
                                        cache_write_tokens=cache_write_tokens,
                                        total_tokens=max(total_tokens, input_tokens + output_tokens),
                                        tool_calls=executed_cards,
                                        status="error",
                                        error_message=err_msg,
                                    )
                                finalized = True
                                yield _emit(
                                    {
                                        "type": "error",
                                        "code": "plugin_ai_failed",
                                        "message": err_msg,
                                        "chatSessionId": chat_session_id,
                                        "session": finished_err["session"] if finished_err else None,
                                    }
                                )
                                return
                            elif evt.type == "turn.finished" and _is_abnormal_turn_finished(
                                dict(evt.data)
                            ):
                                # 步数上限 / 超时 / 被打断以正常事件流收尾：不拦下会被当成
                                # 完整完成并落成 done（WHTEST-2348，与任务 runner 同一口径）。
                                raise _turn_finished_error(dict(evt.data))

                    output_text = "".join(text_parts)
                    reasoning_text = "".join(thinking_parts).strip() or None
                    effective_total = max(total_tokens, input_tokens + output_tokens)
                    if hasattr(rt.core.ai_gateway, "record_ai_usage"):
                        rt.core.ai_gateway.record_ai_usage(
                            module=f"plugin:{pid}",
                            model_id=str(effective_cfg.get("id") or effective_cfg.get("name") or ""),
                            model_name=model_display,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            total_tokens=effective_total,
                        )
                    finished = None
                    if (
                        chat_session_id
                        and chat_svc is not None
                        and hasattr(chat_svc, "finish_plugin_ai_turn")
                    ):
                        finished = chat_svc.finish_plugin_ai_turn(
                            chat_session_id,
                            assistant_msg_id=assistant_msg_id,
                            assistant_content=output_text,
                            thinking=reasoning_text,
                            owner_user_id=user_id,
                            tenant_id=tenant_id,
                            project_id=active_project_id or None,
                            model_name=model_display,
                            model_id=target_model_id,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            cache_read_tokens=cache_read_tokens,
                            cache_write_tokens=cache_write_tokens,
                            total_tokens=effective_total,
                            tool_calls=executed_cards,
                            status="done",
                        )
                    finalized = True
                    yield _emit(
                        {
                            "type": "done",
                            "ok": True,
                            "pluginId": pid,
                            "model": model_display,
                            "text": output_text,
                            "usage": usage_data,
                            "toolCalls": executed_cards,
                            "chatSessionId": chat_session_id,
                            "session": finished["session"] if finished else None,
                            "assistantMessage": finished["assistantMessage"] if finished else None,
                        }
                    )
                except (asyncio.CancelledError, GeneratorExit):
                    # WHTEST-805: 客户端断连时 Starlette 以 GeneratorExit / CancelledError
                    # （BaseException）收尾生成器，不会进入 except Exception；必须在这里把
                    # 已生成的部分回复以「已停止」落盘并记账已消耗 token（对齐主对话
                    # turns.py 的 _persist_stopped_reply），否则会话只留提问、token 不记账。
                    # 即使一字未出也要落一条「已停止」占位：留白提问会让会话变成没有回复的记录。
                    # 全程同步调用：在已取消的作用域内不允许再 await。
                    if not finalized and chat_session_id and chat_svc is not None and hasattr(
                        chat_svc, "finish_plugin_ai_turn"
                    ):
                        stopped_text = "".join(text_parts)
                        stopped_thinking = "".join(thinking_parts).strip() or None
                        chat_svc.finish_plugin_ai_turn(
                            chat_session_id,
                            assistant_msg_id=assistant_msg_id,
                            assistant_content=stopped_text,
                            thinking=stopped_thinking,
                            owner_user_id=user_id,
                            tenant_id=tenant_id,
                            project_id=active_project_id or None,
                            model_name=model_display,
                            model_id=target_model_id,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            cache_read_tokens=cache_read_tokens,
                            cache_write_tokens=cache_write_tokens,
                            total_tokens=max(total_tokens, input_tokens + output_tokens),
                            tool_calls=executed_cards,
                            status="stopped",
                        )
                    # WHTEST-988: 记账与落盘同受 not finalized 守卫——done 路径已记账并置
                    # finalized=True 后才 yield done，error 事件收尾同样先置位；在这两个 yield 上
                    # 断连时不得重复记账（done）或给本不记账的失败回合补记（error）。
                    if (
                        not finalized
                        and (input_tokens or output_tokens or total_tokens)
                        and hasattr(rt.core.ai_gateway, "record_ai_usage")
                    ):
                        rt.core.ai_gateway.record_ai_usage(
                            module=f"plugin:{pid}",
                            model_id=str(effective_cfg.get("id") or effective_cfg.get("name") or ""),
                            model_name=model_display,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            total_tokens=max(total_tokens, input_tokens + output_tokens),
                        )
                    raise
                except Exception as exc:  # noqa: BLE001
                    err_msg = getattr(exc, "message", None) or str(exc) or "大模型调用失败"
                    finished_err = None
                    if (
                        not finalized
                        and chat_session_id
                        and chat_svc is not None
                        and hasattr(chat_svc, "finish_plugin_ai_turn")
                    ):
                        stopped = getattr(exc, "code", None) == "plugin_ai_turn_stopped"
                        stop_reason = str(getattr(exc, "stop_reason", "") or "")
                        stop_detail = str(getattr(exc, "stop_detail", "") or "")
                        finished_err = chat_svc.finish_plugin_ai_turn(
                            chat_session_id,
                            assistant_msg_id=assistant_msg_id,
                            assistant_content="".join(text_parts),
                            thinking="".join(thinking_parts).strip() or None,
                            owner_user_id=user_id,
                            tenant_id=tenant_id,
                            project_id=active_project_id or None,
                            model_name=model_display,
                            model_id=target_model_id,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            cache_read_tokens=cache_read_tokens,
                            cache_write_tokens=cache_write_tokens,
                            total_tokens=max(total_tokens, input_tokens + output_tokens),
                            tool_calls=executed_cards,
                            status="stopped" if (stopped or stop_reason) else "error",
                            error_message=err_msg,
                            stop_reason=stop_reason or None,
                            stop_detail=stop_detail or None,
                        )
                    yield _emit(
                        {
                            "type": "error",
                            "code": getattr(exc, "code", None) or "plugin_ai_failed",
                            "message": err_msg,
                            "chatSessionId": chat_session_id,
                            "session": finished_err["session"] if finished_err else None,
                        }
                    )
                finally:
                    # WHTEST-805: 断连后 finally 跑在已取消的 anyio 作用域里，不 shield 的
                    # 话 close()/persist_state_async() 会被再次取消，收尾永远完不成。
                    with anyio.CancelScope(shield=True):
                        if session is not None:
                            try:
                                await session.close()
                            except Exception as exc:  # noqa: BLE001 - 清理失败不可掩盖流的原始收尾
                                # WHTEST-989: close 失败只记结构化日志（tenant/trace/会话），
                                # 不得重抛——否则会替换正在传播的 GeneratorExit/CancelledError，
                                # 并跳过下面的整份落盘，断连收尾成果静默丢失。
                                logger.warning(
                                    "插件 AI 流关闭 agent 会话失败 plugin=%s tenant_id=%s trace_id=%s chat_session=%s: %s",
                                    pid,
                                    tenant_id,
                                    trace_id or "-",
                                    chat_session_id or "-",
                                    exc,
                                )
                        # WHTEST-1001: 兜底落盘失败（如 PG 瞬断抛 ServiceError 503）只降级为
                        # warning，不得在生成器 finally 里向上传播打断流收尾（对齐 chat_routes）。
                        try:
                            if hasattr(rt, "persist_state_async"):
                                await rt.persist_state_async()
                            else:
                                rt.persist_state()
                        except Exception as exc:  # noqa: BLE001 - SSE 流结束后的兜底落盘不可打断流收尾
                            logger.warning(
                                "插件 AI 流结束后持久化状态失败 plugin=%s tenant_id=%s trace_id=%s: %s",
                                pid,
                                tenant_id,
                                trace_id or "-",
                                exc,
                            )

            return StreamingResponse(
                _sse_stream(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        return await run_plugin_ai_turn(rt, setup)

    return router
