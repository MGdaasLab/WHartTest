"""Dedicated FastAPI router for AI Plugin Builder drafts, live preview assets, and `.zip` export."""

from __future__ import annotations

import math
import mimetypes
import time
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, Response
from wharttest_contracts import CreateSessionInput, ServiceError, TurnInput
from wharttest_services.plugin_kv_sharing import SHARED_NS_PREFIX
from wharttest_services.plugin_kv_store import MAX_NAMESPACE_LEN

from .plugin_bridge_routes import (
    _CHARS_PER_TOKEN_ESTIMATE,
    _resolve_hard_prompt_cap,
    resolve_bridge_ai_limits,
)

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

_DRAFT_NOTIFY_RATE_LIMIT = 10
# Draft AI quotas are deliberately far stricter than the installed-plugin bridge (30 / 45): drafts run
# unsigned, UNVERIFIED code, and their per-request prompt/output caps are the SAME model-driven limits
# as installed plugins (see `draft_bridge_ai_complete`; WHTEST-853 decision kept by WHTEST-1087).
# Call quotas alone no longer bound the per-minute token cost after the limits were enlarged ~16x, so a
# fail-closed per-user token budget reserves each call's worst-case cost at admission (WHTEST-1087).
# Pinned by tests/test_plugin_bridge_ai_limits.py together with the `host.ai.complete` clause in
# docs/FRONTEND-PLUGIN-CONTRACT.md.
_DRAFT_AI_RATE_LIMIT = 6
_DRAFT_AI_USER_LIMIT = 10
# Per (tenant, user) across ALL drafts, per 60s window: ~one full-size 128K-model call
# (134,400 prompt chars / 1.5 + 16,000 output tokens ≈ 105.6K), restoring the pre-enlargement
# cost envelope (~77K tokens/min/user) instead of the ~1.27M ceiling the 6/10 call quotas alone allow.
_DRAFT_AI_USER_TOKEN_BUDGET = 128_000
_DRAFT_RATE_WINDOW_SECONDS = 60.0


class _DraftWindowLimiter:
    """草稿限流器共用的有界桶表（WHTEST-1164）：桶以 (tenant, plugin|*, user) 为键。

    桶字典只随「最近一个窗口内来过的 (租户 × 用户)」增长，不随见过的组合总数增长：
    - 判定后已空的桶当场删键（含「单次 charge 超预算、从未入账」的拒绝）；
    - 每过一个窗口做一次全表清扫，删掉最后一条记录已出窗的桶。只靠前者不够：出窗记录只在
      同一个键再次被调用时才剔除，来过一次就不再来的用户会永久留一只空壳桶。
    """

    def __init__(self, window_seconds: float) -> None:
        self._window = window_seconds
        self._buckets: dict[tuple[str, str, str], deque[Any]] = {}
        self._next_sweep_at = 0.0

    def _live_bucket(self, key: tuple[str, str, str]) -> tuple[float, deque[Any]]:
        """返回 (now, 已剔除出窗记录的桶)；这个键还没有桶就新建。"""
        now = time.monotonic()
        if now >= self._next_sweep_at:
            self._sweep(now)
        bucket = self._buckets.setdefault(key, deque())
        cutoff = now - self._window
        while bucket and self._entry_time(bucket[0]) < cutoff:
            bucket.popleft()
        return now, bucket

    def _sweep(self, now: float) -> None:
        self._next_sweep_at = now + self._window
        cutoff = now - self._window
        # 记录按单调时钟依次追加：最后一条已出窗即整桶出窗。
        stale = [
            key
            for key, bucket in self._buckets.items()
            if not bucket or self._entry_time(bucket[-1]) < cutoff
        ]
        for key in stale:
            del self._buckets[key]

    def _forget_if_empty(self, key: tuple[str, str, str], bucket: deque[Any]) -> None:
        if not bucket:
            self._buckets.pop(key, None)

    def _entry_time(self, entry: Any) -> float:
        raise NotImplementedError


class _DraftSlidingLimiter(_DraftWindowLimiter):
    def __init__(self, limit: int, window_seconds: float = _DRAFT_RATE_WINDOW_SECONDS) -> None:
        super().__init__(window_seconds)
        self._limit = limit

    @staticmethod
    def _entry_time(entry: Any) -> float:
        return float(entry)

    def check_or_raise(self, key: tuple[str, str, str], *, code: str, message: str) -> None:
        now, bucket = self._live_bucket(key)
        if len(bucket) >= self._limit:
            self._forget_if_empty(key, bucket)
            raise ServiceError(code, message, http_status=429)
        bucket.append(now)


class _DraftTokenBudgetLimiter(_DraftWindowLimiter):
    """Sliding-window token budget (WHTEST-1087): worst-case cost is reserved at admission.

    Fail-closed: the charge is the call's estimated input tokens plus its reserved output
    (`maxTokens`), checked BEFORE the model session is created; reservations are never
    refunded, so concurrent or failing calls can never overshoot the per-minute ceiling.
    """

    def __init__(self, budget: int, window_seconds: float = _DRAFT_RATE_WINDOW_SECONDS) -> None:
        super().__init__(window_seconds)
        self._budget = budget

    @staticmethod
    def _entry_time(entry: Any) -> float:
        return float(entry[0])

    def check_or_raise(
        self, key: tuple[str, str, str], *, charge: int, code: str, message: str
    ) -> None:
        now, bucket = self._live_bucket(key)
        if sum(c for _, c in bucket) + charge > self._budget:
            self._forget_if_empty(key, bucket)
            raise ServiceError(code, message, http_status=429)
        bucket.append((now, charge))


def _clean_draft_namespace(raw_namespace: Any) -> str:
    clean = str(raw_namespace or "default").strip() or "default"
    if "\x00" in clean or len(clean) > MAX_NAMESPACE_LEN:
        raise ServiceError(
            "plugin_kv_invalid_namespace",
            f"插件存储 namespace 必须为 1–{MAX_NAMESPACE_LEN} 个非空字符。",
            http_status=400,
        )
    if clean.startswith(SHARED_NS_PREFIX):
        # Drafts have no installed identity, so they can never declare sharing (WHTEST-772).
        raise ServiceError(
            "plugin_kv_sharing_denied",
            "草稿实时预览不参与跨插件数据共享，shared: 命名空间仅限已安装且声明 data:store:shared 的插件。",
            http_status=403,
        )
    return clean


def build_plugin_studio_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
) -> APIRouter:
    """Create `/api/v1/plugin-studio/*` draft lifecycle & preview routes plus `/api/v1/plugins/{id}/export`.

    插件工坊整体归 plugin.edit（docs/PERMISSION-ACTIONS.md §4）：草稿的增删改查、试装、预览桥与导出
    插件包都是同一组编辑入口；旧的 plugin.manage 持有者加载时已换算出本点。
    """
    router = APIRouter()

    def _scope() -> tuple[str, str]:
        return (
            rt.core.identity.current_tenant_id or "t-1",
            rt.core.identity.current_user_id or "u-admin",
        )

    @router.get("/api/v1/plugin-studio/guide")
    async def get_plugin_builder_guide() -> dict[str, Any]:
        require_permission("plugin.edit")
        from .plugin_studio import build_plugin_contract_guide

        return build_plugin_contract_guide()

    @router.get("/api/v1/plugin-studio/drafts")
    async def list_drafts(session_id: str | None = None) -> dict[str, Any]:
        require_permission("plugin.edit")
        tenant_id, _uid = _scope()
        items = await rt.plugin_studio.list_drafts_async(tenant_id=tenant_id, session_id=session_id)
        return {"items": items, "total": len(items)}

    @router.get("/api/v1/plugin-studio/drafts/{draft_id}")
    async def get_draft(draft_id: str, includeContents: bool = True) -> dict[str, Any]:
        require_permission("plugin.edit")
        tenant_id, uid = _scope()
        return await rt.plugin_studio.get_draft_detail_async(
            draft_id,
            tenant_id=tenant_id,
            user_id=uid,
            include_contents=includeContents,
        )

    @router.post("/api/v1/plugin-studio/drafts/from-installed/{plugin_id}")
    async def import_installed_to_draft(
        plugin_id: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        require_permission("plugin.edit")
        tenant_id, uid = _scope()
        session_id = str((body or {}).get("sessionId") or "")
        return await rt.plugin_studio.import_installed_to_draft_async(
            plugin_id,
            tenant_id=tenant_id,
            owner_user_id=uid,
            session_id=session_id,
        )

    @router.post("/api/v1/plugin-studio/drafts/{draft_id}/validate")
    async def validate_draft(draft_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        require_permission("plugin.edit")
        tenant_id, uid = _scope()
        payload = body or {}
        return await rt.plugin_studio.validate_and_test_draft_async(
            draft_id,
            tenant_id=tenant_id,
            user_id=uid,
            smoke_action=str(payload.get("smokeAction") or "").strip() or None,
            smoke_payload=payload.get("smokePayload") if isinstance(payload.get("smokePayload"), dict) else None,
        )

    @router.post("/api/v1/plugin-studio/drafts/{draft_id}/install")
    async def install_draft(draft_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        require_permission("plugin.edit")
        tenant_id, uid = _scope()
        enable = bool((body or {}).get("enable", True))
        return await rt.plugin_studio.install_draft_async(
            draft_id,
            tenant_id=tenant_id,
            user_id=uid,
            enable=enable,
        )

    @router.delete("/api/v1/plugin-studio/drafts/{draft_id}")
    async def delete_draft(draft_id: str) -> dict[str, Any]:
        require_permission("plugin.edit")
        tenant_id, _uid = _scope()
        return await rt.plugin_studio.delete_draft_async(draft_id, tenant_id=tenant_id)

    @router.get("/api/v1/plugin-studio/drafts/s/{asset_token}/{draft_id}/{asset_path:path}")
    async def serve_signed_draft_asset(
        asset_token: str,
        draft_id: str,
        asset_path: str,
    ) -> Response:
        rt.plugin_studio.verify_draft_asset_token(asset_token, draft_id=draft_id)
        file_path = rt.plugin_studio.resolve_draft_asset_file(draft_id, asset_path)
        media_type, _ = mimetypes.guess_type(str(file_path))
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        }
        if file_path.suffix.lower() in (".html", ".htm"):
            headers["Content-Security-Policy"] = (
                "sandbox allow-scripts; default-src 'self' 'unsafe-inline' data: blob:; "
                "connect-src 'none'; form-action 'none'; base-uri 'none'"
            )
        else:
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        return FileResponse(file_path, headers=headers, media_type=media_type)

    notify_limiter = _DraftSlidingLimiter(_DRAFT_NOTIFY_RATE_LIMIT)
    ai_limiter = _DraftSlidingLimiter(_DRAFT_AI_RATE_LIMIT)
    user_ai_limiter = _DraftSlidingLimiter(_DRAFT_AI_USER_LIMIT)
    user_ai_token_budget = _DraftTokenBudgetLimiter(_DRAFT_AI_USER_TOKEN_BUDGET)

    # Draft preview sandboxed host bridge (strictly scoped to `draft:<draftId>`, never live plugins)
    async def _authorize_draft_bridge(
        draft_id: str,
        request: Request,
        *,
        http_method: str,
        bridge_method: str,
        require_store_cap: bool = False,
    ) -> dict[str, Any]:
        require_permission("plugin.edit")
        tenant_id, uid = _scope()
        raw_bridge = (request.headers.get("x-wharttest-t2-bridge") or "").strip()
        return await rt.plugin_studio.authorize_draft_bridge_async(
            draft_id,
            tenant_id=tenant_id,
            user_id=uid,
            raw_bridge_token=raw_bridge,
            http_method=http_method,
            bridge_method=bridge_method,
            require_store_cap=require_store_cap,
        )

    @router.get("/api/v1/plugin-studio/drafts/{draft_id}/bridge/store/keys")
    async def draft_store_keys(draft_id: str, request: Request, namespace: str = "default") -> dict[str, Any]:
        ctx = await _authorize_draft_bridge(
            draft_id,
            request,
            http_method="GET",
            bridge_method="plugin.store.list",
            require_store_cap=True,
        )
        clean_ns = _clean_draft_namespace(namespace)
        keys = await rt.core.data_store.list_keys_async(ctx["tenantId"], ctx["scopePluginId"], clean_ns)
        return {"namespace": clean_ns, "keys": keys}

    @router.get("/api/v1/plugin-studio/drafts/{draft_id}/bridge/store/item")
    async def draft_store_get(
        draft_id: str, request: Request, key: str, namespace: str = "default"
    ) -> dict[str, Any]:
        ctx = await _authorize_draft_bridge(
            draft_id,
            request,
            http_method="GET",
            bridge_method="plugin.store.get",
            require_store_cap=True,
        )
        clean_ns = _clean_draft_namespace(namespace)
        value = await rt.core.data_store.get_async(ctx["tenantId"], ctx["scopePluginId"], clean_ns, key)
        return {"namespace": clean_ns, "key": key, "found": value is not None, "value": value}

    @router.put("/api/v1/plugin-studio/drafts/{draft_id}/bridge/store/item")
    async def draft_store_put(draft_id: str, request: Request, body: dict[str, Any]) -> dict[str, Any]:
        ctx = await _authorize_draft_bridge(
            draft_id,
            request,
            http_method="PUT",
            bridge_method="plugin.store.put",
            require_store_cap=True,
        )
        clean_ns = _clean_draft_namespace(body.get("namespace") or "default")
        key = str(body.get("key") or "")
        raw_val = body.get("value")
        val = raw_val if isinstance(raw_val, dict) else {"value": raw_val}
        await rt.core.data_store.put_async(ctx["tenantId"], ctx["scopePluginId"], clean_ns, key, val)
        return {"ok": True, "namespace": clean_ns, "key": key}

    @router.delete("/api/v1/plugin-studio/drafts/{draft_id}/bridge/store/item")
    async def draft_store_delete(
        draft_id: str, request: Request, key: str, namespace: str = "default"
    ) -> dict[str, Any]:
        ctx = await _authorize_draft_bridge(
            draft_id,
            request,
            http_method="DELETE",
            bridge_method="plugin.store.delete",
            require_store_cap=True,
        )
        clean_ns = _clean_draft_namespace(namespace)
        deleted = await rt.core.data_store.delete_async(ctx["tenantId"], ctx["scopePluginId"], clean_ns, key)
        return {"ok": True, "deleted": deleted}

    @router.post("/api/v1/plugin-studio/drafts/{draft_id}/bridge/notify")
    async def draft_bridge_notify(
        draft_id: str, request: Request, body: dict[str, Any]
    ) -> dict[str, Any]:
        ctx = await _authorize_draft_bridge(
            draft_id,
            request,
            http_method="POST",
            bridge_method="host.notify",
        )
        tenant_id = ctx["tenantId"]
        user_id = ctx["userId"]
        scope_pid = ctx["scopePluginId"]
        notify_limiter.check_or_raise(
            (tenant_id, scope_pid, user_id),
            code="plugin_notify_rate_limited",
            message="草稿预览通知发送过于频繁，请稍后重试。",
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
            plugin_id=ctx["pluginId"],
            title=title,
            body=content,
            level=level,
        )
        return {"ok": True, "draftId": ctx["draftId"], "pluginId": ctx["pluginId"], "delivery": delivered}

    @router.post("/api/v1/plugin-studio/drafts/{draft_id}/bridge/ai/complete")
    async def draft_bridge_ai_complete(
        draft_id: str, request: Request, body: dict[str, Any]
    ) -> dict[str, Any]:
        ctx = await _authorize_draft_bridge(
            draft_id,
            request,
            http_method="POST",
            bridge_method="host.ai.complete",
        )
        tenant_id = ctx["tenantId"]
        user_id = ctx["userId"]
        scope_pid = ctx["scopePluginId"]
        ai_limiter.check_or_raise(
            (tenant_id, scope_pid, user_id),
            code="plugin_ai_rate_limited",
            message="草稿预览调用大模型过于频繁，请稍后重试。",
        )
        user_ai_limiter.check_or_raise(
            (tenant_id, "*", user_id),
            code="plugin_ai_rate_limited",
            message="当前账号通过插件调用大模型过于频繁，请稍后重试。",
        )
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            raise ServiceError("invalid_prompt", "prompt 不能为空。", http_status=400)
        hard_cap = _resolve_hard_prompt_cap()
        if len(prompt) > hard_cap:
            raise ServiceError(
                "prompt_too_long",
                f"prompt 长度（{len(prompt)} 字符）超过平台安全上限（{hard_cap} 字符）。",
                http_status=400,
            )

        active_project_id = rt.effective_project_id()
        project_policy = rt.core.identity.get_project_policy(active_project_id)
        model_cfg = rt.core.ai_gateway.resolve_chat_model(None, project_policy=project_policy)
        if not isinstance(model_cfg, dict) or not model_cfg:
            raise ServiceError("model_not_configured", "当前未配置可用的默认对话模型。", http_status=400)

        # Drafts intentionally share the installed-plugin per-request caps (WHTEST-853 decision,
        # re-affirmed by WHTEST-1087): prompt / system / output budgets follow the active model exactly
        # like the plugin bridge, with no fixed draft-size ceiling (the former 8000 / 2000 / 1024
        # constants were retired by design). Cost control for this unverified-code path is the stricter
        # call quota checked above PLUS the per-user token budget reserved below, not a smaller
        # per-request limit.
        limits = resolve_bridge_ai_limits(model_cfg)
        if len(prompt) > limits.max_prompt_chars:
            raise ServiceError(
                "prompt_too_long",
                (
                    f"prompt 长度（{len(prompt)} 字符）超过当前模型上限（{limits.max_prompt_chars} 字符，"
                    f"基于上下文窗口 {limits.context_window_tokens} tokens）。"
                ),
                http_status=400,
            )
        system_prompt = str(body.get("systemPrompt") or "").strip()[: limits.max_system_chars]
        raw_max_tokens = body.get("maxTokens")
        max_tokens = limits.default_output_tokens
        if isinstance(raw_max_tokens, (int, float)) and not isinstance(raw_max_tokens, bool):
            max_tokens = max(64, min(int(raw_max_tokens), limits.max_output_tokens))

        effective_system_prompt = (
            system_prompt or f"你是插件草稿 {ctx['pluginId']} 的辅助 AI 助手，请简洁、准确地回答。"
        )
        # WHTEST-1087: reserve the call's worst-case token cost (estimated input + reserved output)
        # against the per-user per-minute budget BEFORE creating the model session — fail-closed,
        # so a burst of full-size draft calls can never exceed the documented cost ceiling.
        estimated_input_tokens = math.ceil(
            (len(prompt) + len(effective_system_prompt)) / _CHARS_PER_TOKEN_ESTIMATE
        )
        user_ai_token_budget.check_or_raise(
            (tenant_id, "*", user_id),
            charge=estimated_input_tokens + max_tokens,
            code="plugin_ai_rate_limited",
            message="当前账号草稿预览的大模型 token 预算（每分钟）已用尽，请稍后重试。",
        )

        effective_cfg = dict(model_cfg)
        effective_cfg["maxOutput"] = max_tokens
        effective_cfg["maxTokens"] = max_tokens
        session_input = CreateSessionInput(
            tenant_id=tenant_id,
            project_id=active_project_id,
            preset_id="plugin-bridge",
            model_profile=str(effective_cfg.get("id") or "default"),
            metadata={
                "modelConfig": effective_cfg,
                "systemPrompt": effective_system_prompt,
                "disableTools": True,
                "stream": False,
                "requester": f"{scope_pid}:{user_id}",
                "projectPolicy": project_policy.model_dump(by_alias=True),
            },
        )
        session = await rt.agent_runner.create_session(session_input)
        text_parts: list[str] = []
        usage_data: dict[str, Any] = {}
        try:
            async for evt in session.run_turn(TurnInput(prompt=prompt)):
                if evt.type == "text.delta":
                    text_parts.append(str(evt.data.get("delta") or evt.data.get("text") or ""))
                elif evt.type == "usage":
                    usage_data = dict(evt.data)
                elif evt.type == "error":
                    raise ServiceError(
                        "plugin_ai_failed",
                        "大模型调用失败，请稍后重试。",
                        http_status=502,
                    )
        finally:
            await session.close()

        output_text = "".join(text_parts)
        if hasattr(rt.core.ai_gateway, "record_ai_usage"):
            rt.core.ai_gateway.record_ai_usage(
                module=scope_pid,
                model_id=str(effective_cfg.get("id") or effective_cfg.get("name") or ""),
                model_name=str(effective_cfg.get("name") or effective_cfg.get("modelId") or ""),
                input_tokens=int(usage_data.get("inputTokens") or 0),
                output_tokens=int(usage_data.get("outputTokens") or 0),
                total_tokens=int(usage_data.get("totalTokens") or 0),
            )
        return {
            "ok": True,
            "draftId": ctx["draftId"],
            "pluginId": ctx["pluginId"],
            "model": str(effective_cfg.get("name") or effective_cfg.get("modelId") or ""),
            "text": output_text,
            "usage": usage_data,
        }

    @router.post("/api/v1/plugin-studio/drafts/{draft_id}/bridge/invoke")
    async def draft_bridge_invoke_unavailable(
        draft_id: str, request: Request, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        _ = body
        await _authorize_draft_bridge(
            draft_id,
            request,
            http_method="POST",
            bridge_method="plugin.invoke",
        )
        raise ServiceError(
            "draft_invoke_requires_install",
            "草稿预览阶段尚未安装并启动常驻 T1 worker，请先安装并启用插件后再调用 plugin.invoke（草稿阶段可使用校验接口的 smokeAction 测试后端动作）。",
            http_status=409,
        )

    @router.get("/api/v1/plugins/{plugin_id}/export")
    async def export_installed_plugin(plugin_id: str) -> Response:
        require_permission("plugin.edit")
        filename, data = await rt.plugin_studio.export_installed_plugin_zip_async(plugin_id)
        if not data:
            raise ServiceError("plugin_export_empty", "导出插件包为空。", http_status=500)
        return Response(
            content=data,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    return router
