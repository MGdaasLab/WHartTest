"""Dedicated FastAPI router for cross-plugin declared API interoperability.

Implements `docs/PLUGIN-INTEROP-CONTRACT.md` (v2) §3:
- `GET  /api/v1/plugins/{plugin_id}/bridge/available`
- `POST /api/v1/plugins/{plugin_id}/bridge/call`
- `GET  /api/v1/plugin-studio/drafts/{draft_id}/bridge/available`
- `POST /api/v1/plugin-studio/drafts/{draft_id}/bridge/call`
- `POST /api/v1/plugin-studio/drafts/{draft_id}/bridge/preview-token`

Security invariants (6-gate fail-closed):
1. Bridge token verified via `method="GET"` first (never falsely blocking `readonly` callers on read exports)
   and exact-match `client.apiAllowlist` (`host.plugin.call` / `host.plugin.listAvailable`).
2. Bidirectional contract match (`consumes`/`optionalConsumes` <-> active target `exports`) + mode lock
   (caller `read` rejected with `403 plugin_interop_mode_mismatch` if target upgraded to `write`).
3. Authoritative scope via `rt.is_project_scoped_plugin(caller)` (never checking whether `bridgeToken`
   happens to carry a `projectId`); project callers trust ONLY `bridgeToken.projectId` (never fallback
   to `rt.effective_project_id()`); archived projects reject writes; bilateral `ProjectPolicy` checked
   with `logical_method = GET|POST`; target commercial `.lic` `read_only` checked on writes.
4. Current user RBAC double-checked against BOTH `export.permission` AND `entry.actionPermissions[action]`
   (anti-Confused Deputy), plus runtime `inputSchema` validation (`400 plugin_interop_invalid_payload`).
5. Draft preview rejects all `mode="write"` (`403 draft_write_interop_forbidden`) and defaults to
   deterministic `outputSchema` mock responses; live read-only preview requires an explicit admin-selected
   `previewProjectId` signed into the draft bridge token with tighter rate (10/min) & size (256 KiB) caps.
6. Server-side `ContextVar` cycle guard (`callDepth <= 3`, never trusting client headers), per-target
   concurrency `asyncio.Semaphore(3)` (protecting single-worker `_lock`; a saturated target queues the
   caller FIFO instead of rejecting it, and the wait shares the call's timeout budget), sliding-window
   rate limiter with idle-bucket eviction, response size cap (`1 MiB`), `min(12s, target.timeout)`, T1
   `{"ok": false}` normalized to `422 plugin_interop_target_error`, and sanitized `annotate_operation`
   audit metadata (raw payload omitted via `oplogs._BODY_OMITTED_PATTERNS`).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body, Request
from wharttest_contracts import (
    PluginConsumeSpec,
    PluginExportSpec,
    ServiceError,
    generate_mock_from_schema,
    validate_payload_against_schema,
)
from wharttest_kernel import CapabilityDeniedError, KernelError
from wharttest_services import annotate_operation

from .plugin_bridge_routes import is_t2_bridge_method_allowed

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

INTEROP_MAX_CALL_DEPTH = 3
INTEROP_MAX_PAYLOAD_BYTES = 256 * 1024
INTEROP_MAX_RESPONSE_BYTES = 1024 * 1024  # 1 MiB (paired with 4 MiB T1 StreamReader limit)
INTEROP_DRAFT_MAX_RESPONSE_BYTES = 256 * 1024
INTEROP_MAX_TIMEOUT_SECONDS = 12.0  # < 15s SDK default RPC timeout
# Queueing for a target slot may eat into the call's timeout budget, never below this much left to run.
INTEROP_MIN_EXEC_SECONDS = 1.0
INTEROP_TARGET_CONCURRENCY = 3
INTEROP_READ_RATE_LIMIT = 60
INTEROP_WRITE_RATE_LIMIT = 20
INTEROP_DRAFT_READ_RATE_LIMIT = 10
_RATE_WINDOW_SECONDS = 60.0

# Server-side call chain tracking (NEVER populated from client headers or body)
_INTEROP_CALL_STACK: ContextVar[tuple[str, ...]] = ContextVar(
    "wharttest_plugin_interop_call_stack",
    default=(),
)


@contextmanager
def enter_interop_call_frame(caller_id: str, target_id: str):
    """Server-side cycle & depth guard using ContextVar (reusable by future T1->T1 callbacks)."""
    current_stack = _INTEROP_CALL_STACK.get()
    next_stack = current_stack if current_stack else (caller_id,)
    if target_id == caller_id or target_id in next_stack:
        raise ServiceError(
            "plugin_interop_cycle_detected",
            "检测到跨插件循环调用链，已拒绝执行。",
            http_status=409,
        )
    if len(next_stack) >= INTEROP_MAX_CALL_DEPTH:
        raise ServiceError(
            "plugin_interop_cycle_detected",
            f"跨插件调用链深度超过上限（{INTEROP_MAX_CALL_DEPTH}），已拒绝执行。",
            http_status=409,
        )
    token = _INTEROP_CALL_STACK.set((*next_stack, target_id))
    try:
        yield
    finally:
        _INTEROP_CALL_STACK.reset(token)


class _EvictingRateLimiter:
    """Per-process sliding-window rate limiter with lazy idle-bucket eviction.

    Note: single control-plane instance assumption (matches `plugin_bridge_routes._SlidingWindowLimiter`).
    """

    def __init__(self, limit: int, window_seconds: float = _RATE_WINDOW_SECONDS) -> None:
        self._limit = limit
        self._window = window_seconds
        self._hits: dict[tuple[str, ...], deque[float]] = {}
        self._ops = 0

    def check_or_raise(self, key: tuple[str, ...], *, message: str) -> None:
        now = time.monotonic()
        cutoff = now - self._window
        self._ops += 1
        if self._ops % 128 == 0:
            stale = [k for k, dq in self._hits.items() if not dq or dq[-1] < cutoff]
            for k in stale:
                self._hits.pop(k, None)
        bucket = self._hits.setdefault(key, deque())
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self._limit:
            raise ServiceError("plugin_interop_rate_limited", message, http_status=429)
        bucket.append(now)


async def _acquire_target_slot(sem: asyncio.Semaphore, *, wait_seconds: float) -> bool:
    """Take a per-target slot, queueing behind the calls already in flight.

    Returns False only when the target stays saturated for the whole `wait_seconds`. The queue is
    FIFO like the T1 client's worker lock one layer down, so a burst wider than the gate is served
    in arrival order instead of being cut off at the gate (WHTEST-2557).
    """
    try:
        async with asyncio.timeout(wait_seconds):
            await sem.acquire()
    except TimeoutError:
        return False
    return True


def _find_export(manifest: Any, export_name: str) -> PluginExportSpec | None:
    if manifest is None:
        return None
    for exp in getattr(manifest, "exports", None) or ():
        if getattr(exp, "name", "") == export_name:
            return exp
    return None


def _all_consumes(manifest: Any) -> list[tuple[PluginConsumeSpec, bool]]:
    """Return `[(consume_spec, is_optional), ...]` from a manifest."""
    if manifest is None:
        return []
    out: list[tuple[PluginConsumeSpec, bool]] = []
    for item in getattr(manifest, "consumes", None) or ():
        out.append((item, False))
    for item in getattr(manifest, "optional_consumes", None) or ():
        out.append((item, True))
    return out


def _resolve_target_action_permission(target_entry: Any, action: str) -> str:
    manifest = getattr(target_entry, "manifest", None)
    entry_spec = getattr(manifest, "entry", None)
    action_perms = getattr(entry_spec, "action_permissions", None) or {}
    if isinstance(action_perms, dict) and action_perms:
        norm = {
            str(k).strip().strip("/").lower(): str(v).strip()
            for k, v in action_perms.items()
            if str(v).strip()
        }
        key = action.strip().strip("/").lower()
        if key in norm:
            return norm[key]
        if "*" in norm:
            return norm["*"]
    return "plugin.manage"


def _check_target_license_writable(rt: PlatformRuntime, target_pid: str) -> None:
    mgr = getattr(rt, "plugin_license_managers", {}).get(target_pid)
    if mgr is None:
        return
    try:
        st = mgr.evaluate_status()
    except Exception as exc:  # noqa: BLE001 - fail-closed on license evaluation error
        raise ServiceError(
            "plugin_interop_permission_denied",
            "目标商业插件授权状态不可用，禁止写操作。",
            http_status=403,
        ) from exc
    if getattr(st, "read_only", False) or getattr(st, "state", "") not in ("active", "grace"):
        raise ServiceError(
            "plugin_interop_permission_denied",
            "目标商业插件当前处于只读或未授权状态，禁止写操作。",
            http_status=403,
        )


def _check_user_rbac_for_export(
    rt: PlatformRuntime,
    target_entry: Any,
    export_spec: PluginExportSpec,
) -> tuple[bool, str]:
    """Return `(allowed, missing_permission)` checking BOTH export.permission AND actionPermissions."""
    act_perm = _resolve_target_action_permission(target_entry, export_spec.action)
    required_perms = [act_perm]
    if export_spec.permission and export_spec.permission not in required_perms:
        required_perms.append(export_spec.permission)
    for perm in required_perms:
        if not rt.allowed(perm):
            return False, perm
    return True, ""


def _evaluate_bilateral_project_policy(
    rt: PlatformRuntime,
    *,
    caller_pid: str | None,
    target_pid: str,
    project_id: str,
    logical_method: str,
    nav_overrides: dict[str, dict[str, Any]],
) -> None:
    """Enforce bilateral ProjectPolicy (`full | readonly | deny`) using logical GET/POST verb."""
    checks: list[tuple[str, bool]] = []
    if caller_pid is not None:
        checks.append((caller_pid, True))
    checks.append((target_pid, False))
    for pid, is_caller in checks:
        try:
            rt.check_project_plugin_access(
                pid,
                method=logical_method,
                project_id=project_id,
                nav_overrides=nav_overrides,
            )
        except ServiceError as exc:
            if exc.code == "plugin_readonly_in_project":
                who = "调用方" if is_caller else "目标"
                raise ServiceError(
                    "plugin_interop_readonly_in_project",
                    f"{who}插件在当前项目中仅允许只读访问，禁止调用写接口。",
                    http_status=403,
                ) from exc
            if exc.code == "plugin_denied_by_project":
                raise ServiceError(
                    "plugin_interop_target_unavailable",
                    "目标插件或调用方在当前项目中未授权使用。",
                    http_status=503,
                ) from exc
            raise


def build_plugin_interop_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    router = APIRouter()
    read_limiter = _EvictingRateLimiter(INTEROP_READ_RATE_LIMIT)
    write_limiter = _EvictingRateLimiter(INTEROP_WRITE_RATE_LIMIT)
    draft_read_limiter = _EvictingRateLimiter(INTEROP_DRAFT_READ_RATE_LIMIT)
    target_semaphores: dict[str, asyncio.Semaphore] = {}

    def _target_semaphore(target_pid: str) -> asyncio.Semaphore:
        sem = target_semaphores.get(target_pid)
        if sem is None:
            sem = asyncio.Semaphore(INTEROP_TARGET_CONCURRENCY)
            target_semaphores[target_pid] = sem
        return sem

    async def _authorize_installed_caller(
        plugin_id: str,
        request: Request,
        *,
        bridge_method: str,
    ) -> tuple[str, Any, str, str, str | None]:
        """Gate 1: verify user session, active caller, bridge token (method='GET'!), and exact apiAllowlist."""
        if not rt.host:
            raise ServiceError("runtime_not_ready", "Runtime is not ready", http_status=409)
        if not rt.core.identity.current_user_id:
            raise ServiceError("unauthorized", "请先登录后再调用插件桥接接口。", http_status=401)
        pid = rt.resolve_plugin_id(plugin_id)
        entry = next((e for e in rt.host.entries if e.id == pid), None)
        if entry is None or entry.state != "active":
            raise ServiceError("plugin_not_active", f"插件 {pid!r} 未启用", http_status=404)

        raw_token = (request.headers.get("x-wharttest-t2-bridge") or "").strip()
        if not raw_token:
            raise ServiceError(
                "missing_t2_bridge_token",
                "插件桥接请求必须携带有效的 X-Wharttest-T2-Bridge 令牌。",
                http_status=403,
            )
        # Always verify token with method="GET" here so readonly callers are NOT rejected before we inspect export.mode!
        claims = await rt.verify_t2_bridge_token_async(
            raw_token,
            plugin_id=pid,
            method="GET",
        )
        bridge_project_id = str(claims.get("projectId") or "").strip() or None
        manifest = getattr(entry, "manifest", None)
        allowlist = list(manifest.client.api_allowlist) if manifest and manifest.client else []
        if not is_t2_bridge_method_allowed(bridge_method, allowlist, http_method="GET"):
            raise ServiceError(
                "plugin_interop_not_declared",
                f"插件 {pid!r} 未在 client.apiAllowlist 中精确声明 {bridge_method}。",
                http_status=403,
            )
        tenant_id = rt.core.identity.current_tenant_id or "t-1"
        user_id = rt.core.identity.current_user_id or "u-admin"
        return pid, entry, tenant_id, user_id, bridge_project_id

    async def _compute_available_items(
        *,
        caller_pid: str | None,
        consumes_list: list[tuple[PluginConsumeSpec, bool]],
        tenant_id: str,
        caller_is_project: bool,
        tok_project: str | None,
        is_draft: bool,
        filter_plugin_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Evaluate availability strictly for caller-declared consumes, collapsing topology reasons."""
        nav_overrides = await rt.plugin_nav_store.list_for_tenant_async(tenant_id)
        project_archived = False
        if tok_project:
            try:
                proj = rt.core.identity.get_project(tok_project)
                project_archived = proj.status == "archived"
            except ServiceError:
                tok_project = None

        items: list[dict[str, Any]] = []
        for spec, _is_optional in consumes_list:
            if filter_plugin_id and spec.plugin_id != filter_plugin_id:
                continue
            target_entry = (
                next((e for e in rt.host.entries if e.id == spec.plugin_id), None)
                if rt.host
                else None
            )
            target_manifest = getattr(target_entry, "manifest", None) if target_entry else None
            export_spec = _find_export(target_manifest, spec.export)

            available = False
            reason: str | None = "unavailable"
            kind = export_spec.kind if export_spec else ("action" if spec.mode == "write" else "data")
            mode = spec.mode

            if (
                target_entry is not None
                and target_entry.state == "active"
                and export_spec is not None
                and not (spec.mode == "read" and export_spec.mode == "write")
            ):
                mode = export_spec.mode
                if is_draft and export_spec.mode == "write":
                    reason = "readonly_restricted"
                elif is_draft and not tok_project:
                    # Default draft mock mode is always available for read exports
                    available = True
                    reason = None
                elif export_spec.scope == "project" and (not caller_is_project or not tok_project):
                    reason = "unavailable"
                else:
                    # Check bilateral ProjectPolicy + archived + license + RBAC
                    policy_ok = True
                    if export_spec.scope == "project" and tok_project:
                        if export_spec.mode == "write" and project_archived:
                            policy_ok = False
                            reason = "readonly_restricted"
                        else:
                            logical_method = "GET" if export_spec.mode == "read" else "POST"
                            try:
                                _evaluate_bilateral_project_policy(
                                    rt,
                                    caller_pid=caller_pid,
                                    target_pid=spec.plugin_id,
                                    project_id=tok_project,
                                    logical_method=logical_method,
                                    nav_overrides=nav_overrides,
                                )
                            except ServiceError as exc:
                                policy_ok = False
                                reason = (
                                    "readonly_restricted"
                                    if exc.code == "plugin_interop_readonly_in_project"
                                    else "unavailable"
                                )
                    if policy_ok and export_spec.mode == "write":
                        try:
                            _check_target_license_writable(rt, spec.plugin_id)
                        except ServiceError:
                            policy_ok = False
                            reason = "readonly_restricted"
                    if policy_ok:
                        rbac_ok, _missing = _check_user_rbac_for_export(rt, target_entry, export_spec)
                        if rbac_ok:
                            available = True
                            reason = None
                        else:
                            reason = "permission_denied"

            items.append(
                {
                    "pluginId": spec.plugin_id,
                    "export": spec.export,
                    "kind": kind,
                    "mode": mode,
                    "available": available,
                    "reason": reason,
                }
            )
        return items

    async def _dispatch_to_target_worker(
        *,
        caller_pid: str,
        target_pid: str,
        target_entry: Any,
        export_spec: PluginExportSpec,
        payload: dict[str, Any],
        tenant_id: str,
        user_id: str,
        resolved_project_id: str,
        max_response_bytes: int,
    ) -> dict[str, Any]:
        """Execute Gate 6: cycle guard, concurrency semaphore, timeout, _host injection, and error/size normalization."""
        if not rt.host:
            raise ServiceError("runtime_not_ready", "Runtime is not ready", http_status=409)
        t1_contrib = next(
            (c for c in rt.host.contributions if c.plugin_id == target_pid and c.point == "t1.client"),
            None,
        )
        if t1_contrib is None or t1_contrib.value is None:
            raise ServiceError(
                "plugin_interop_target_unavailable",
                f"目标插件 {target_pid!r} 后端工作进程不可用。",
                http_status=503,
            )

        client = t1_contrib.value
        target_entry_spec = getattr(getattr(target_entry, "manifest", None), "entry", None)
        raw_timeout = getattr(target_entry_spec, "timeout", None)
        target_timeout = float(raw_timeout) if isinstance(raw_timeout, (int, float)) else 5.0
        rpc_timeout = max(1.0, min(INTEROP_MAX_TIMEOUT_SECONDS, target_timeout))

        # Strip any client-supplied _host and inject authoritative server context
        clean_payload = dict(payload)
        clean_payload.pop("_host", None)
        user_rec = rt.core.identity._users.get(user_id)
        display_name = (
            str(user_rec.get("displayName") or "").strip() if isinstance(user_rec, dict) else ""
        ) or user_id
        clean_payload["_host"] = {
            "tenantId": tenant_id,
            "projectId": resolved_project_id,
            "userId": user_id,
            "userDisplayName": display_name,
            "callerPluginId": caller_pid,
            "interopExport": export_spec.name,
        }

        sem = _target_semaphore(target_pid)
        # Queueing shares the call's timeout budget, as the T1 client's lock wait already does, so a
        # bridge call stays under the front-end SDK's 15s request timeout whether it queued or not.
        deadline = time.monotonic() + rpc_timeout
        with enter_interop_call_frame(caller_pid, target_pid):
            queued = await _acquire_target_slot(
                sem, wait_seconds=rpc_timeout - INTEROP_MIN_EXEC_SECONDS
            )
            if not queued:
                raise ServiceError(
                    "plugin_interop_rate_limited",
                    f"目标插件 {target_pid!r} 跨插件并发调用已达上限，请稍后重试。",
                    http_status=429,
                )
            try:
                result = await client.invoke(
                    export_spec.action,
                    clean_payload,
                    tenant=tenant_id,
                    timeout=deadline - time.monotonic(),
                )
            except CapabilityDeniedError as exc:
                raise ServiceError(
                    "plugin_interop_permission_denied",
                    exc.message,
                    http_status=403,
                ) from exc
            except KernelError as exc:
                if exc.code in ("rpc_-32004", "timeout") or "timed out" in exc.message.lower():
                    raise ServiceError(
                        "plugin_interop_timeout",
                        f"目标插件 {target_pid!r} 接口 {export_spec.name!r} 执行超时。",
                        http_status=504,
                    ) from exc
                raise ServiceError(
                    "plugin_interop_target_unavailable",
                    f"目标插件 {target_pid!r} 调用失败：{exc.message}",
                    http_status=503,
                ) from exc
            finally:
                sem.release()

        if not isinstance(result, dict):
            result = {"ok": True, "value": result}

        # Normalize `{"ok": False, "code": ..., "message": ...}` to HTTP 422 (forbid `200 + {ok: false}`!)
        if result.get("ok") is False:
            target_code = str(result.get("code") or "target_error")[:80]
            target_msg = str(result.get("message") or "目标插件接口返回失败。")[:300]
            raise ServiceError(
                "plugin_interop_target_error",
                target_msg,
                http_status=422,
                data={"targetCode": target_code},
            )

        try:
            encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ServiceError(
                "plugin_interop_target_error",
                "目标插件返回了不可序列化的响应对象。",
                http_status=502,
            ) from exc
        if len(encoded) > max_response_bytes:
            raise ServiceError(
                "plugin_interop_payload_too_large",
                f"目标插件响应超过 {max_response_bytes // 1024} KiB 上限，请缩小分页范围。",
                http_status=413,
            )
        return result

    def _parse_call_body(body: Any) -> tuple[str, str, dict[str, Any], int]:
        if not isinstance(body, dict):
            raise ServiceError("plugin_interop_invalid_payload", "请求体必须是 JSON 对象。", http_status=400)
        target_pid = str(body.get("pluginId") or "").strip()
        export_name = str(body.get("export") or "").strip()
        raw_payload = body.get("payload")
        if raw_payload is None:
            payload: dict[str, Any] = {}
        elif isinstance(raw_payload, dict):
            payload = dict(raw_payload)
        else:
            raise ServiceError("plugin_interop_invalid_payload", "payload 必须是 JSON 对象。", http_status=400)
        if not target_pid or not export_name:
            raise ServiceError(
                "plugin_interop_invalid_payload",
                "必须提供目标 pluginId 与 export 契约名。",
                http_status=400,
            )
        try:
            payload_bytes = len(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
        except (TypeError, ValueError) as exc:
            raise ServiceError(
                "plugin_interop_invalid_payload",
                "payload 包含不可序列化的字段。",
                http_status=400,
            ) from exc
        if payload_bytes > INTEROP_MAX_PAYLOAD_BYTES:
            raise ServiceError(
                "plugin_interop_payload_too_large",
                f"入参 payload 超过 {INTEROP_MAX_PAYLOAD_BYTES // 1024} KiB 上限。",
                http_status=413,
            )
        return target_pid, export_name, payload, payload_bytes

    # ------------------------------------------------------------------
    # Installed plugin interop routes
    # ------------------------------------------------------------------
    @router.get("/api/v1/plugins/{plugin_id}/bridge/available")
    async def plugin_interop_list_available(
        plugin_id: str,
        request: Request,
        target_plugin_id: str | None = None,
    ) -> dict[str, Any]:
        caller_pid, caller_entry, tenant_id, _uid, bridge_project_id = await _authorize_installed_caller(
            plugin_id,
            request,
            bridge_method="host.plugin.listAvailable",
        )
        filter_pid = str(request.query_params.get("pluginId") or target_plugin_id or "").strip() or None
        nav_overrides = await rt.plugin_nav_store.list_for_tenant_async(tenant_id)
        caller_is_project = rt.is_project_scoped_plugin(
            caller_pid,
            tenant_id=tenant_id,
            overrides=nav_overrides,
        )
        tok_project = (
            str(bridge_project_id or "").strip() or None if caller_is_project else None
        )
        items = await _compute_available_items(
            caller_pid=caller_pid,
            consumes_list=_all_consumes(getattr(caller_entry, "manifest", None)),
            tenant_id=tenant_id,
            caller_is_project=caller_is_project,
            tok_project=tok_project,
            is_draft=False,
            filter_plugin_id=filter_pid,
        )
        return {"pluginId": caller_pid, "items": items}

    @router.post("/api/v1/plugins/{plugin_id}/bridge/call")
    async def plugin_interop_call(
        plugin_id: str,
        request: Request,
        body: Any = Body(...),
    ) -> dict[str, Any]:
        # Gate 1: Caller auth & exact apiAllowlist (verified with method="GET"!)
        caller_pid, caller_entry, tenant_id, user_id, bridge_project_id = await _authorize_installed_caller(
            plugin_id,
            request,
            bridge_method="host.plugin.call",
        )
        target_pid_raw, export_name, payload, payload_bytes = _parse_call_body(body)
        target_pid = rt.resolve_plugin_id(target_pid_raw)

        # Always attach sanitized audit metadata even if subsequent gates reject
        annotate_operation(
            request.scope,
            callerPluginId=caller_pid,
            targetPluginId=target_pid,
            export=export_name,
            payloadBytes=payload_bytes,
        )

        # Gate 2: Bidirectional contract match + self-call block + mode lock
        if target_pid == caller_pid:
            raise ServiceError(
                "plugin_interop_cycle_detected",
                "插件禁止经跨插件网关自调，请使用 plugin.invoke。",
                http_status=409,
            )
        caller_consumes = _all_consumes(getattr(caller_entry, "manifest", None))
        matched_consume = next(
            (spec for spec, _opt in caller_consumes if spec.plugin_id == target_pid and spec.export == export_name),
            None,
        )
        if matched_consume is None:
            raise ServiceError(
                "plugin_interop_not_declared",
                f"插件 {caller_pid!r} 未在 consumes/optionalConsumes 中声明消费 ({target_pid!r}, {export_name!r})。",
                http_status=403,
            )

        assert rt.host is not None
        target_entry = next((e for e in rt.host.entries if e.id == target_pid), None)
        if target_entry is None or target_entry.state != "active":
            raise ServiceError(
                "plugin_interop_target_unavailable",
                f"目标插件 {target_pid!r} 未安装或未启用。",
                http_status=503,
            )
        export_spec = _find_export(getattr(target_entry, "manifest", None), export_name)
        if export_spec is None:
            raise ServiceError(
                "plugin_interop_export_not_found",
                f"目标插件 {target_pid!r} 未暴露接口 {export_name!r}。",
                http_status=404,
            )
        annotate_operation(request.scope, mode=export_spec.mode, kind=export_spec.kind)

        if matched_consume.mode == "read" and export_spec.mode == "write":
            raise ServiceError(
                "plugin_interop_mode_mismatch",
                f"消费方声明按 read 消费 {export_name!r}，但目标接口当前为 write 模式，已拦截。",
                http_status=403,
            )

        # Gate 3: Authoritative scope, strict project lock, archived check, bilateral ProjectPolicy, commercial license
        nav_overrides = await rt.plugin_nav_store.list_for_tenant_async(tenant_id)
        caller_is_project = rt.is_project_scoped_plugin(
            caller_pid,
            tenant_id=tenant_id,
            overrides=nav_overrides,
        )
        resolved_project_id = ""
        if export_spec.scope == "project":
            if not caller_is_project:
                raise ServiceError(
                    "plugin_interop_scope_mismatch",
                    "平台层插件禁止调用项目级开放接口。",
                    http_status=400,
                )
            tok_project = str(bridge_project_id or "").strip()
            if not tok_project:
                raise ServiceError(
                    "plugin_interop_scope_mismatch",
                    "缺少已签名的项目上下文，禁止调用项目级开放接口。",
                    http_status=400,
                )
            project = rt.core.identity.get_project(tok_project)
            if export_spec.mode == "write" and project.status == "archived":
                raise ServiceError(
                    "plugin_interop_permission_denied",
                    "目标项目已归档，禁止跨插件写操作。",
                    http_status=403,
                )
            resolved_project_id = tok_project
            annotate_operation(request.scope, projectId=resolved_project_id)
            logical_method = "GET" if export_spec.mode == "read" else "POST"
            _evaluate_bilateral_project_policy(
                rt,
                caller_pid=caller_pid,
                target_pid=target_pid,
                project_id=resolved_project_id,
                logical_method=logical_method,
                nav_overrides=nav_overrides,
            )

        if export_spec.mode == "write":
            _check_target_license_writable(rt, target_pid)

        # Gate 4: Current user RBAC double-check + runtime inputSchema validation
        rbac_ok, missing_perm = _check_user_rbac_for_export(rt, target_entry, export_spec)
        if not rbac_ok:
            raise ServiceError(
                "plugin_interop_permission_denied",
                f"当前用户缺少目标接口所需权限 {missing_perm!r}。",
                http_status=403,
            )
        schema_errors = validate_payload_against_schema(payload, export_spec.input_schema)
        if schema_errors:
            raise ServiceError(
                "plugin_interop_invalid_payload",
                f"入参不符合 {export_name} Schema：{schema_errors[0]}",
                http_status=400,
                data={"errors": schema_errors[:8]},
            )

        # Rate limit (read vs write)
        if export_spec.mode == "write":
            write_limiter.check_or_raise(
                (tenant_id, caller_pid, user_id),
                message=f"插件 {caller_pid!r} 跨插件写调用过于频繁，请稍后重试。",
            )
        else:
            read_limiter.check_or_raise(
                (tenant_id, caller_pid, user_id),
                message=f"插件 {caller_pid!r} 跨插件读调用过于频繁，请稍后重试。",
            )

        return await _dispatch_to_target_worker(
            caller_pid=caller_pid,
            target_pid=target_pid,
            target_entry=target_entry,
            export_spec=export_spec,
            payload=payload,
            tenant_id=tenant_id,
            user_id=user_id,
            resolved_project_id=resolved_project_id,
            max_response_bytes=INTEROP_MAX_RESPONSE_BYTES,
        )

    # ------------------------------------------------------------------
    # Plugin Studio Draft Preview interop routes (Gate 5)
    # ------------------------------------------------------------------
    @router.post("/api/v1/plugin-studio/drafts/{draft_id}/bridge/preview-token")
    async def draft_issue_preview_project_token(
        draft_id: str,
        body: Any = Body(...),
    ) -> dict[str, Any]:
        """Admin opt-in: bind an explicitly selected test projectId into a signed draft bridge token."""
        require_permission("plugin.edit")
        if not isinstance(body, dict):
            raise ServiceError("invalid_request", "请求体必须是 JSON 对象。", http_status=400)
        preview_pid = str(body.get("previewProjectId") or "").strip() or None
        tenant_id = rt.core.identity.current_tenant_id or "t-1"
        user_id = rt.core.identity.current_user_id or "u-admin"
        if preview_pid is not None:
            # Verify the admin truly has visibility to this explicit test project
            rt.core.identity.get_project(preview_pid)
        token = rt.plugin_studio.issue_draft_bridge_token(
            draft_id,
            user_id=user_id,
            tenant_id=tenant_id,
            preview_project_id=preview_pid,
        )
        return {
            "ok": True,
            "draftId": draft_id,
            "previewProjectId": preview_pid,
            "bridgeToken": token,
        }

    @router.get("/api/v1/plugin-studio/drafts/{draft_id}/bridge/available")
    async def draft_interop_list_available(
        draft_id: str,
        request: Request,
    ) -> dict[str, Any]:
        require_permission("plugin.edit")
        tenant_id = rt.core.identity.current_tenant_id or "t-1"
        user_id = rt.core.identity.current_user_id or "u-admin"
        ctx = await rt.plugin_studio.authorize_draft_bridge_async(
            draft_id,
            tenant_id=tenant_id,
            user_id=user_id,
            raw_bridge_token=(request.headers.get("x-wharttest-t2-bridge") or "").strip(),
            http_method="GET",
            bridge_method="host.plugin.listAvailable",
        )
        filter_pid = str(request.query_params.get("pluginId") or "").strip() or None
        consumes_list: list[tuple[PluginConsumeSpec, bool]] = [
            *[(c, False) for c in (ctx.get("consumes") or ())],
            *[(c, True) for c in (ctx.get("optionalConsumes") or ())],
        ]
        preview_project_id = str(ctx.get("previewProjectId") or "").strip() or None
        items = await _compute_available_items(
            caller_pid=None,
            consumes_list=consumes_list,
            tenant_id=tenant_id,
            caller_is_project=bool(preview_project_id),
            tok_project=preview_project_id,
            is_draft=True,
            filter_plugin_id=filter_pid,
        )
        return {"draftId": ctx["draftId"], "previewProjectId": preview_project_id, "items": items}

    @router.post("/api/v1/plugin-studio/drafts/{draft_id}/bridge/call")
    async def draft_interop_call(
        draft_id: str,
        request: Request,
        body: Any = Body(...),
    ) -> dict[str, Any]:
        require_permission("plugin.edit")
        tenant_id = rt.core.identity.current_tenant_id or "t-1"
        user_id = rt.core.identity.current_user_id or "u-admin"
        ctx = await rt.plugin_studio.authorize_draft_bridge_async(
            draft_id,
            tenant_id=tenant_id,
            user_id=user_id,
            raw_bridge_token=(request.headers.get("x-wharttest-t2-bridge") or "").strip(),
            http_method="GET",
            bridge_method="host.plugin.call",
        )
        target_pid_raw, export_name, payload, payload_bytes = _parse_call_body(body)
        target_pid = rt.resolve_plugin_id(target_pid_raw)
        preview_project_id = str(ctx.get("previewProjectId") or "").strip() or None

        annotate_operation(
            request.scope,
            draftId=ctx["draftId"],
            callerPluginId=ctx["scopePluginId"],
            targetPluginId=target_pid,
            export=export_name,
            projectId=preview_project_id or "",
            payloadBytes=payload_bytes,
        )

        consumes_list = [*(ctx.get("consumes") or ()), *(ctx.get("optionalConsumes") or ())]
        matched_consume = next(
            (spec for spec in consumes_list if spec.plugin_id == target_pid and spec.export == export_name),
            None,
        )
        if matched_consume is None:
            raise ServiceError(
                "plugin_interop_not_declared",
                f"草稿未在 consumes/optionalConsumes 中声明消费 ({target_pid!r}, {export_name!r})。",
                http_status=403,
            )

        assert rt.host is not None
        target_entry = next((e for e in rt.host.entries if e.id == target_pid), None)
        if target_entry is None or target_entry.state != "active":
            raise ServiceError(
                "plugin_interop_target_unavailable",
                f"目标插件 {target_pid!r} 未安装或未启用。",
                http_status=503,
            )
        export_spec = _find_export(getattr(target_entry, "manifest", None), export_name)
        if export_spec is None:
            raise ServiceError(
                "plugin_interop_export_not_found",
                f"目标插件 {target_pid!r} 未暴露接口 {export_name!r}。",
                http_status=404,
            )
        annotate_operation(request.scope, mode=export_spec.mode, kind=export_spec.kind)

        # Gate 5: Draft preview unconditionally blocks ALL write interop calls!
        if export_spec.mode == "write" or matched_consume.mode == "write":
            raise ServiceError(
                "draft_write_interop_forbidden",
                "插件工坊草稿预览禁止调用外部写操作接口。",
                http_status=403,
            )

        # Validate inputSchema even in mock mode so draft authors catch payload mistakes early
        schema_errors = validate_payload_against_schema(payload, export_spec.input_schema)
        if schema_errors:
            raise ServiceError(
                "plugin_interop_invalid_payload",
                f"入参不符合 {export_name} Schema：{schema_errors[0]}",
                http_status=400,
                data={"errors": schema_errors[:8]},
            )

        # Default draft mode: deterministic desensitized mock (NEVER touch live production data implicitly!)
        if not preview_project_id:
            annotate_operation(request.scope, draftMock=True)
            return generate_mock_from_schema(export_spec.output_schema)

        # Explicit opt-in live read-only test against admin-selected previewProjectId
        rt.core.identity.get_project(preview_project_id)
        nav_overrides = await rt.plugin_nav_store.list_for_tenant_async(tenant_id)
        if export_spec.scope == "project":
            _evaluate_bilateral_project_policy(
                rt,
                caller_pid=None,
                target_pid=target_pid,
                project_id=preview_project_id,
                logical_method="GET",
                nav_overrides=nav_overrides,
            )
        rbac_ok, missing_perm = _check_user_rbac_for_export(rt, target_entry, export_spec)
        if not rbac_ok:
            raise ServiceError(
                "plugin_interop_permission_denied",
                f"当前用户缺少目标接口所需权限 {missing_perm!r}。",
                http_status=403,
            )
        draft_read_limiter.check_or_raise(
            (tenant_id, ctx["scopePluginId"], user_id),
            message="草稿预览跨插件只读联调过于频繁，请稍后重试。",
        )
        return await _dispatch_to_target_worker(
            caller_pid=ctx["scopePluginId"],
            target_pid=target_pid,
            target_entry=target_entry,
            export_spec=export_spec,
            payload=payload,
            tenant_id=tenant_id,
            user_id=user_id,
            resolved_project_id=preview_project_id,
            max_response_bytes=INTEROP_DRAFT_MAX_RESPONSE_BYTES,
        )

    return router
