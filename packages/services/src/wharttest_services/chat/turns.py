"""Model resolution, tool cards, SOP reference wiring, non-streaming & streaming AgentScope turns, and stop persistence."""

from __future__ import annotations

import asyncio
import copy
import logging
import math
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from wharttest_contracts import (
    AgentScopeRunner,
    CreateSessionInput,
    ServiceError,
    TurnInput,
)

from ..document_parser import build_document_prompt_section
from .approvals import _get_session_approval_lock, stamp_session_server_now
from .common import (
    CLIENT_MODEL_OVERRIDE_FIELDS,
    DEFAULT_APPROVAL_TTL_SECONDS,
    DEFAULT_CHAT_SYSTEM_PROMPT,
    DEFAULT_MAIN_SESSION_SYSTEM_PROMPT,
    DEFAULT_PLATFORM_SYSTEM_PROMPT,
    HANDOFF_SYSTEM_PROMPT,
    HISTORY_WINDOW_MAX_MESSAGES,
    MAX_CHAT_IMAGES_TOTAL_BYTES,
    PENDING_APPROVAL_CONTENT,
    STOP_REASON_TIMEOUT,
    _is_keyless_url,
    _normalize_chat_layer,
    _parse_chat_images,
    _render_project_prompt_template,
    call_gateway_model_resolver,
    model_not_allowed_error,
    promote_session,
    resolve_turn_max_iters,
    resolve_turn_stop_reason,
    safe_nonneg_int,
    serialize_project_policy,
    touch_session_updated,
    touch_session_user_activity,
)
from .image_store import (
    apply_legacy_image_migrations_on_loop,
    collect_legacy_image_migration_jobs,
    hydrate_history_images,
    hydrate_message_images_in_place,
    hydrate_session_images_in_place,
    prepare_legacy_image_migrations,
    store_session_images,
)
from .sessions import _parse_approval_policy
from .turn_index import attach_session_turn_index

logger = logging.getLogger(__name__)
_MSG_ID_NUM_RE = re.compile(r"^msg-(\d+)$")
_SESSION_MSG_SEQS: WeakKeyDictionary[Any, dict[str, int]] = WeakKeyDictionary()
MAX_CHAT_DOCUMENTS_PER_MESSAGE = 3
MAX_CHAT_DOCUMENT_PROMPT_CHARS = 80_000
MAX_CHAT_DOCUMENTS_TOTAL_PROMPT_CHARS = 160_000
HISTORY_DOCUMENT_PROMPT_BUDGET_CHARS = 120_000
HISTORY_DOCUMENT_PER_DOC_CHARS = 40_000


def _normalize_chat_document_refs(raw: Any) -> list[dict[str, str]]:
    """Validate the uploaded-file references of one user message (``documents``)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ServiceError("invalid_chat_documents", "文档附件格式无效", http_status=400)
    if len(raw) > MAX_CHAT_DOCUMENTS_PER_MESSAGE:
        raise ServiceError(
            "too_many_chat_documents",
            f"单条消息最多附带 {MAX_CHAT_DOCUMENTS_PER_MESSAGE} 个文档",
            http_status=400,
        )
    refs: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            file_id = item.strip()
        elif isinstance(item, dict):
            file_id = str(item.get("fileId") or item.get("file_id") or item.get("id") or "").strip()
        else:
            raise ServiceError("invalid_chat_documents", "文档附件项格式无效", http_status=400)
        if not file_id or len(file_id) > 100:
            raise ServiceError("invalid_chat_documents", "文档附件标识无效", http_status=400)
        if file_id in seen:
            continue
        seen.add(file_id)
        refs.append({"fileId": file_id})
    return refs


async def _call_chat_document_loader(
    loader: Callable[[str], dict[str, Any]] | None,
    file_id: str,
) -> dict[str, Any]:
    if loader is None:
        raise ServiceError(
            "document_upload_unavailable",
            "当前环境暂不支持文档附件，请升级服务端后重试。",
            http_status=400,
        )
    try:
        loaded = await asyncio.to_thread(loader, file_id)
    except ServiceError:
        raise
    except Exception as exc:  # noqa: BLE001 - loader failures surface as a readable 400
        logger.warning("加载对话文档附件失败：%s", type(exc).__name__)
        raise ServiceError("file_parse_failed", "文档解析失败，请重新上传后重试。", http_status=400) from exc
    if not isinstance(loaded, dict):
        raise ServiceError("file_not_found", "文档附件不存在或已被删除。", http_status=404)
    return loaded


async def _load_current_documents(
    loader: Callable[[str], dict[str, Any]] | None,
    refs: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    metas: list[dict[str, Any]] = []
    prompt_docs: list[dict[str, Any]] = []
    remaining = MAX_CHAT_DOCUMENTS_TOTAL_PROMPT_CHARS
    for ref in refs:
        file_id = ref["fileId"]
        loaded = await _call_chat_document_loader(loader, file_id)
        text = str(loaded.get("text") or "").strip()
        allowed = max(0, min(MAX_CHAT_DOCUMENT_PROMPT_CHARS, remaining))
        clipped = len(text) > allowed
        excerpt = text[:allowed] if clipped else text
        remaining = max(0, remaining - len(excerpt))
        name = str(loaded.get("name") or "文档").strip()[:200] or "文档"
        kind = str(loaded.get("kind") or "document").strip() or "document"
        parsed_truncated = bool(loaded.get("truncated"))
        metas.append(
            {
                "id": file_id,
                "fileId": file_id,
                "name": name,
                "kind": kind,
                "mediaType": str(loaded.get("mediaType") or ""),
                "bytes": int(loaded.get("bytes") or 0),
                "chars": int(loaded.get("chars") or len(text)),
                "truncated": parsed_truncated or clipped,
            }
        )
        prompt_docs.append(
            {
                "name": name,
                "kind": kind,
                "text": excerpt,
                "truncated": parsed_truncated or clipped,
            }
        )
    return metas, prompt_docs


async def _history_document_section(
    loader: Callable[[str], dict[str, Any]] | None,
    raw_docs: Any,
    budget: list[int],
) -> str:
    if not isinstance(raw_docs, list) or not raw_docs:
        return ""
    sections: list[str] = []
    for item in raw_docs:
        if not isinstance(item, dict):
            continue
        file_id = str(item.get("fileId") or item.get("file_id") or item.get("id") or "").strip()
        fallback_name = str(item.get("name") or "文档").strip()[:200] or "文档"
        if not file_id:
            sections.append(f"[附件：{fallback_name}]")
            continue
        try:
            loaded = await _call_chat_document_loader(loader, file_id)
        except ServiceError:
            sections.append(f"[附件：{fallback_name}（内容不可用）]")
            continue
        text = str(loaded.get("text") or "").strip()
        name = str(loaded.get("name") or fallback_name).strip()[:200] or fallback_name
        kind = str(loaded.get("kind") or item.get("kind") or "document").strip() or "document"
        if not text:
            sections.append(f"[附件：{name}]")
            continue
        allowed = min(HISTORY_DOCUMENT_PER_DOC_CHARS, max(0, budget[0]))
        if allowed <= 0:
            sections.append(f"[附件：{name}（内容已省略）]")
            continue
        clipped = len(text) > allowed
        excerpt = text[:allowed]
        budget[0] = max(0, budget[0] - len(excerpt))
        sections.append(
            build_document_prompt_section(
                [
                    {
                        "name": name,
                        "kind": kind,
                        "text": excerpt,
                        "truncated": bool(loaded.get("truncated")) or clipped,
                    }
                ]
            )
        )
    return "\n\n".join(section for section in sections if section)


def _viewer_tz_offset_minutes(source: dict[str, Any]) -> int | None:
    """读取查看者相对 UTC 的时区偏移分钟数（WHTEST-699）。

    与 oplogs / notifications / dashboard 同一约定：前端传 ``tzOffsetMinutes``
    （兼容 ``tz_offset_minutes``），东八区为 +480。越界钳制到 ±14 小时；
    缺失、非数值或非有限值（NaN/±Infinity）返回 ``None``，调用方回退服务器
    本地时间以兼容旧客户端。
    """
    raw = source.get("tzOffsetMinutes")
    if raw is None:
        raw = source.get("tz_offset_minutes")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if isinstance(raw, float) and not math.isfinite(raw):
        # json.loads 默认接受 NaN/±Infinity 字面量，int() 会抛 ValueError/OverflowError
        # 导致未捕获 500（WHTEST-708）：按缺失值回退。只判 float——超大 int 仍走钳制。
        return None
    return max(-14 * 60, min(14 * 60, int(raw)))


def _message_now_str(offset_minutes: int | None) -> str:
    """消息时间戳 ``HH:mm``：按查看者时区格式化，避免容器默认 UTC 让东八区用户看到慢 8 小时的时间。"""
    if offset_minutes is None:
        return datetime.now().strftime("%H:%M")
    return (
        datetime.now(UTC).astimezone(timezone(timedelta(minutes=offset_minutes))).strftime("%H:%M")
    )


def _build_sop_resolvers(
    sops: Any | None,
    *,
    allow_write: bool = False,
    tenant_id: str | None = None,
    user_id: str = "",
) -> tuple[
    Callable[[], Awaitable[list[dict[str, Any]]]],
    Callable[[str], Awaitable[dict[str, Any] | None]],
    Callable[..., Awaitable[dict[str, Any]]] | None,
] | None:
    """Wrap the SOP service into async catalog / lookup / save readers the AgentScope runtime expects.

    The catalog only exposes id / name / description / step count (plus the default flag) so the
    「流程参考地图」stays small; single SOP reads happen on demand via wharttest__sop_lookup and
    writes via wharttest__sop_save are only attached when the caller holds SOP management permission.
    三者都按发起对话的租户与用户取数（WHTEST-949）：别的租户的流程、他人私有的流程既不进地图也不可按 id 读取。
    """
    if sops is None:
        return None
    list_fn = getattr(sops, "list_sops_async", None)
    get_fn = getattr(sops, "get_sop_async", None)
    if not callable(list_fn) or not callable(get_fn):
        return None

    async def _catalog() -> list[dict[str, Any]]:
        listing = await list_fn(tenant_id=tenant_id, user_id=user_id)
        items = listing.get("items") if isinstance(listing, dict) else None
        catalog: list[dict[str, Any]] = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or not str(item.get("id") or "").strip():
                continue
            raw_steps = item.get("steps")
            catalog.append(
                {
                    "id": str(item["id"]),
                    "name": str(item.get("name") or ""),
                    "description": str(item.get("description") or ""),
                    "stepCount": len(raw_steps) if isinstance(raw_steps, list) else 0,
                    "isDefault": bool(item.get("isDefault")),
                }
            )
        return catalog

    async def _resolve(sop_id: str) -> dict[str, Any] | None:
        try:
            record = await get_fn(str(sop_id or "").strip(), tenant_id=tenant_id, user_id=user_id)
        except ServiceError:
            return None
        return record if isinstance(record, dict) else None

    save_fn = getattr(sops, "save_sop_async", None) if allow_write else None

    async def _save(payload: dict[str, Any], *, sop_id: str | None = None) -> dict[str, Any]:
        return await save_fn(  # type: ignore[misc]
            payload,
            sop_id=sop_id,
            tenant_id=tenant_id,
            user_id=user_id,
            can_manage=allow_write,
        )

    return _catalog, _resolve, (_save if callable(save_fn) else None)


def _attach_sop_resolvers(turn_context: dict[str, Any], ctx: dict[str, Any]) -> None:
    """Hand the SOP catalog / lookup / write handlers to the runtime per turn."""
    resolvers = ctx.get("sop_resolvers")
    if ctx.get("sop_mode") and resolvers is not None:
        turn_context["sopCatalogResolver"], turn_context["sopResolver"] = resolvers[0], resolvers[1]
        allow_write = bool(ctx.get("allow_sop_write", False))
        turn_context["allowSopWrite"] = allow_write
        if allow_write and len(resolvers) > 2 and callable(resolvers[2]):
            turn_context["sopWriter"] = resolvers[2]


def _stamp_sop_reply(
    reply_msg: dict[str, Any],
    ctx: dict[str, Any],
    *,
    used_sop_id: str = "",
    used_sop_name: str = "",
) -> None:
    """Carry the SOP switch / explicit SOP on the reply, plus the SOP the model declared it follows this turn.

    The footnote's ``usedSopId`` is the runtime's adopt record (``adopt=true`` after reading); a bare lookup
    is only a pre-check and never reaches here (WHTEST-2473).
    """
    if not ctx.get("sop_mode"):
        return
    reply_msg["sopMode"] = True
    if ctx.get("sop_id"):
        reply_msg["sopId"] = ctx["sop_id"]
    if ctx.get("sop_name"):
        reply_msg["sopName"] = ctx["sop_name"]
    clean = str(used_sop_id or "").strip()
    if clean:
        reply_msg["usedSopId"] = clean
        if used_sop_name:
            reply_msg["usedSopName"] = str(used_sop_name)


def _capture_sop_hit(state: dict[str, Any], ag_session: Any) -> None:
    """WHTEST-971：把运行时已记录的流程参考采用（usedSopId）即时快照进 state。

    停止 / 断连可能在任意 await 点打断回合，``_persist_stopped_reply`` 只能读 state；
    采用记录必须随事件循环与 finally 及时落 state，不能等回合正常结束才写，否则被停止的
    消息丢失 usedSopId 脚注。
    """
    state["used_sop_id"] = str(getattr(ag_session, "used_sop_id", "") or "")
    state["used_sop_name"] = str(getattr(ag_session, "used_sop_name", "") or "")


def _allocate_turn_message_ids(
    service: Any, session_id: str, messages: list[dict[str, Any]]
) -> tuple[str, str]:
    """Allocate strictly monotonic `(user_msg_id, reply_msg_id)` on the event loop without mutating `sess`."""
    per_service = _SESSION_MSG_SEQS.get(service)
    if per_service is None:
        per_service = {}
        _SESSION_MSG_SEQS[service] = per_service
    key = str(session_id or "")
    max_existing = len(messages)
    for m in messages:
        if isinstance(m, dict):
            matched = _MSG_ID_NUM_RE.match(str(m.get("id") or ""))
            if matched:
                max_existing = max(max_existing, int(matched.group(1)))
    base = max(max_existing, per_service.get(key, 0))
    per_service[key] = base + 2
    return f"msg-{base + 1:03d}", f"msg-{base + 2:03d}"


def _hydrate_history_slices_sync(
    service: object,
    *,
    tenant_id: str,
    session_id: str,
    jobs: list[tuple[int, list[dict[str, Any]]]],
    budget: int,
) -> dict[int, list[dict[str, Any]]]:
    hydrated_by_idx: dict[int, list[dict[str, Any]]] = {}
    remaining = budget
    for idx_in_slice, raw_imgs in jobs:
        if remaining <= 0:
            break
        hyd, remaining = hydrate_history_images(
            service,
            tenant_id=tenant_id,
            session_id=session_id,
            raw_images=raw_imgs,
            remaining_budget=remaining,
        )
        if hyd:
            hydrated_by_idx[idx_in_slice] = hyd
    return hydrated_by_idx

class ChatTurnsMixin:
    """Server-side model policy resolution, tool/approval card builders, and streaming/non-streaming turns."""

    if TYPE_CHECKING:
        _sessions: list[dict[str, Any]]
        _memories: list[dict[str, Any]]
        _context_state: dict[str, bool]
        _auto_trim: bool

        @staticmethod
        def _estimate_tokens_k(text: str) -> float: ...
        @staticmethod
        def _parse_capacity_k(raw_window: str | None) -> tuple[float, str]: ...
        def one_shot_generator(
            self,
            *,
            runner: AgentScopeRunner | None,
            ai_gateway: Any | None,
            project_policy: Any | None,
            tenant_id: str,
            project_id: str,
            project_models: list[dict[str, Any]] | None = None,
            preferred_model: str | None = None,
        ) -> Any: ...
        async def compact_session_history_async(
            self,
            sess: dict[str, Any] | None,
            *,
            capacity_k: float,
            fixed_overhead_k: float = 0.0,
            one_shot: Any | None = None,
            force_manual: bool = False,
            max_index: int | None = None,
            pre_compact_hook: Callable[[list[dict[str, Any]], int], Awaitable[int]] | None = None,
        ) -> dict[str, Any]: ...

        def _parse_execution_target(self, raw: Any) -> dict[str, Any] | None: ...
        def resolve_session_prompt(self, sess: dict[str, Any] | None) -> dict[str, Any] | None: ...
        def _accumulate_session_tokens(
            self,
            sess: dict[str, Any],
            total_tokens: Any,
            *,
            input_tokens: int = 0,
            output_tokens: int = 0,
            cache_read_tokens: int = 0,
            cache_write_tokens: int = 0,
        ) -> str: ...
        def _prepare_pending_title_summary(
            self,
            sess: dict[str, Any],
            *,
            user_text: str,
            assistant_text: str,
            runner: AgentScopeRunner | None,
            ai_gateway: Any | None,
            project_policy: Any | None = None,
        ) -> bool: ...

        @classmethod
        def _reconcile_session_approvals(
            cls,
            sess: dict[str, Any],
            *,
            runner: Any | None = None,
            force_expire_all: bool = False,
            force_expire_id: str | None = None,
        ) -> bool: ...

    @staticmethod
    def _safe_nonneg_int(value: Any) -> int:
        return safe_nonneg_int(value)

    @staticmethod
    def _serialize_project_policy(project_policy: Any | None) -> dict[str, Any] | None:
        return serialize_project_policy(project_policy)

    @staticmethod
    def _call_gateway_model_resolver(
        fn: Any,
        *args: Any,
        project_policy: Any | None = None,
    ) -> dict[str, Any] | None:
        return call_gateway_model_resolver(fn, *args, project_policy=project_policy)

    @staticmethod
    def _project_model_policy(project_policy: Any | None) -> tuple[str, set[str]]:
        """解析项目策略的模型段，返回 (mode, allowed_model_ids)。"""
        serialized = serialize_project_policy(project_policy) or {}
        models_pol = (
            serialized.get("models") if isinstance(serialized.get("models"), dict) else {}
        )
        mode = str(models_pol.get("mode") or "all").strip() or "all"
        raw_ids = (
            models_pol.get("allowedModelIds")
            if "allowedModelIds" in models_pol
            else models_pol.get("allowed_model_ids")
        )
        allowed_ids = {str(mid).strip() for mid in (raw_ids or []) if str(mid).strip()}
        return mode, allowed_ids

    @staticmethod
    def _model_not_allowed_error(label: str) -> ServiceError:
        return model_not_allowed_error(label)

    def _resolve_project_model_server_side(
        self,
        requested_id: str,
        *,
        ai_gateway: Any | None,
        project_policy: Any | None,
        project_models: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """项目限制模型且网关未解析出模型时，由服务端按项目策略重新解析（fail closed）。

        客户端给的 baseUrl/apiKey 一律不采用，避免把对话内容转发到任意端点。
        """
        if ai_gateway is None or not hasattr(ai_gateway, "resolve_chat_model"):
            raise model_not_allowed_error(requested_id)
        try:
            resolved = call_gateway_model_resolver(
                ai_gateway.resolve_chat_model,
                requested_id or None,
                project_policy=project_policy,
                project_models=project_models,
            )
        except ServiceError:
            # 网关侧的 model_not_found / model_not_allowed_in_project 统一收敛为项目范围 403。
            raise model_not_allowed_error(requested_id) from None
        if not resolved:
            raise model_not_allowed_error(requested_id)
        return dict(resolved)

    @staticmethod
    def _apply_client_model_overrides(
        effective: dict[str, Any],
        model_cfg: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """仅允许客户端 modelConfig 覆盖提示/采样类字段，禁止覆盖身份与路由字段。"""
        merged = dict(effective)
        if model_cfg:
            for key in CLIENT_MODEL_OVERRIDE_FIELDS:
                value = model_cfg.get(key)
                if value not in (None, ""):
                    merged[key] = value
        return merged

    def _merge_restricted_model_config(
        self,
        resolved: dict[str, Any] | None,
        model_cfg: dict[str, Any] | None,
        *,
        requested_model: str,
        ai_gateway: Any | None,
        project_policy: Any | None,
        project_models: list[dict[str, Any]] | None = None,
        allowed_ids: set[str],
    ) -> dict[str, Any] | None:
        """项目限制模型时合并客户端 modelConfig：只允许提示/采样字段覆盖身份与路由。"""
        project_enabled_ids = {
            str(m.get("id") or "").strip()
            for m in (project_models or [])
            if isinstance(m, dict) and m.get("enabled", True) and str(m.get("id") or "").strip()
        }
        effective_allowed_ids = allowed_ids | project_enabled_ids
        client_id = str((model_cfg or {}).get("id") or "").strip()
        if client_id and client_id not in effective_allowed_ids:
            # 客户端显式点名了白名单外（或不存在）的模型：直接 403，不静默降级为默认模型。
            raise model_not_allowed_error(str((model_cfg or {}).get("name") or client_id))
        effective = dict(resolved) if resolved else None
        if effective is None and model_cfg:
            explicit_id = str(model_cfg.get("id") or requested_model or "").strip()
            effective = self._resolve_project_model_server_side(
                explicit_id,
                ai_gateway=ai_gateway,
                project_policy=project_policy,
                project_models=project_models,
            )
        if effective is None:
            return None
        effective = self._apply_client_model_overrides(effective, model_cfg)
        effective_id = str(effective.get("id") or "").strip()
        if effective_id not in effective_allowed_ids:
            raise model_not_allowed_error(str(effective.get("name") or effective_id))
        return effective

    def _resolve_model_config(
        self,
        requested_model: str,
        explicit_cfg: Any,
        *,
        ai_gateway: Any | None,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        model_cfg: dict[str, Any] | None = (
            dict(explicit_cfg) if isinstance(explicit_cfg, dict) else None
        )
        mode, allowed_ids = self._project_model_policy(project_policy)
        client_id = str((model_cfg or {}).get("id") or "").strip()
        gateway_query = requested_model or client_id
        resolved: dict[str, Any] | None = None
        if ai_gateway is not None:
            if hasattr(ai_gateway, "resolve_module_model"):
                resolved = call_gateway_model_resolver(
                    ai_gateway.resolve_module_model,
                    "llm_chat",
                    gateway_query or None,
                    project_policy=project_policy,
                    project_models=project_models,
                )
            elif hasattr(ai_gateway, "resolve_chat_model"):
                resolved = call_gateway_model_resolver(
                    ai_gateway.resolve_chat_model,
                    gateway_query or None,
                    project_policy=project_policy,
                    project_models=project_models,
                )
        if mode == "custom":
            return self._merge_restricted_model_config(
                resolved,
                model_cfg,
                requested_model=requested_model,
                ai_gateway=ai_gateway,
                project_policy=project_policy,
                project_models=project_models,
                allowed_ids=allowed_ids,
            )
        if ai_gateway is not None:
            if resolved:
                return self._apply_client_model_overrides(resolved, model_cfg)
            return None
        return model_cfg

    def _build_effective_system_prompt(
        self,
        model_cfg: dict[str, Any],
        *,
        ai_gateway: Any | None,
        layer: str = "platform",
        project_name: str | None = None,
        plugin_builder_mode: bool = False,
        is_main: bool = False,
        main_prompt: dict[str, Any] | None = None,
        use_agentic_memory: bool = False,
        fallback_memories: list[dict[str, Any]] | None = None,
        sess: dict[str, Any] | None = None,
    ) -> tuple[str, list[str]]:
        _ = (ai_gateway, layer)
        active_skill_ids: list[str] = []

        if plugin_builder_mode:
            return DEFAULT_PLATFORM_SYSTEM_PROMPT, active_skill_ids

        explicit_prompt = str(model_cfg.get("systemPrompt") or "").strip()
        if is_main:
            # 主会话使用专属的常驻主智能体提示词（支持每用户自定义），不被普通专题会话的全局垂直提示词劫持。
            main_prompt_content = (
                str(main_prompt.get("content") or "").strip()
                if isinstance(main_prompt, dict)
                else ""
            )
            raw_prompt = (
                explicit_prompt or main_prompt_content or DEFAULT_MAIN_SESSION_SYSTEM_PROMPT
            )
        else:
            # WHTEST-1241：专题提示词按会话取（用户专题会话用它自己记住的那一条，其余沿用全局缺省），
            # 判定只在 resolve_session_prompt 一处——各会话互不影响，并发回合也不串。
            active_prompt = self.resolve_session_prompt(sess)
            raw_prompt = (
                explicit_prompt
                or (str(active_prompt.get("content") or "").strip() if active_prompt else "")
                or DEFAULT_CHAT_SYSTEM_PROMPT
            )
        sys_prompt = _render_project_prompt_template(raw_prompt, project_name)

        if not use_agentic_memory:
            source_memories = fallback_memories if fallback_memories is not None else self._memories
            enabled_memories = [
                m
                for m in source_memories
                if isinstance(m, dict)
                and str(m.get("text") or m.get("content") or "").strip()
                and self._context_state.get(f"mem-{m.get('id')}", True)
            ]
            if enabled_memories:
                mem_lines = [
                    f"- {str(m.get('text') or m.get('content')).strip()}"
                    for m in enabled_memories[:6]
                ]
                sys_prompt = f"{sys_prompt}\n\n## 项目参考记忆\n" + "\n".join(mem_lines)
        return sys_prompt, active_skill_ids

    @staticmethod
    def _build_tool_card_from_result(data: dict[str, Any]) -> dict[str, Any]:
        status = str(data.get("status") or "done")
        default_badge = (
            "已完成" if status == "done" else ("已拒绝" if status == "denied" else "异常")
        )
        card: dict[str, Any] = {
            "name": str(data.get("displayName") or data.get("tool") or "tool"),
            "badge": str(data.get("badge") or default_badge),
            "status": status,
            "output": str(data.get("output") or ""),
        }
        if data.get("tool"):
            card["tool"] = str(data["tool"])
        # toolCallId 恒带：前端（与持久化消息）按 id 把结果卡对回运行中的进度卡（tool.progress）。
        if data.get("toolCallId"):
            card["toolCallId"] = str(data["toolCallId"])
        if data.get("agent"):
            card["agent"] = str(data["agent"])
        if data.get("kind"):
            card["kind"] = str(data["kind"])
        return card

    @staticmethod
    def _build_tool_progress_card(data: dict[str, Any]) -> dict[str, Any]:
        """tool.progress → 运行中的工具卡（带 progressText；同一张卡只保留最新一条进度）。"""
        card: dict[str, Any] = {
            "name": str(data.get("displayName") or data.get("tool") or "tool"),
            "badge": "执行中",
            "status": "running",
            "progressText": str(data.get("text") or ""),
        }
        if data.get("toolCallId"):
            card["toolCallId"] = str(data["toolCallId"])
        if data.get("tool"):
            card["tool"] = str(data["tool"])
        return card

    @staticmethod
    def _is_delegated_call_event(data: dict[str, Any]) -> bool:
        return data.get("kind") == "subagent" or data.get("tool") == "wharttest__subagent_run"

    @staticmethod
    def _build_running_delegated_card(data: dict[str, Any]) -> dict[str, Any]:
        args = data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
        task_prompt = str(args.get("task") or "").strip()
        agent = str(data.get("agent") or args.get("role") or "").strip()
        card = {
            "name": str(data.get("displayName") or "子智能体"),
            "badge": "执行中",
            "status": "running",
            "tool": str(data.get("tool") or "wharttest__subagent_run"),
            "kind": "subagent",
            "output": f"任务：{task_prompt}" if task_prompt else "正在执行子任务…",
        }
        if data.get("toolCallId"):
            card["toolCallId"] = str(data["toolCallId"])
        if agent:
            card["agent"] = agent
        return card

    def _build_running_tool_card(self, data: dict[str, Any]) -> dict[str, Any]:
        """所有工具调用开始时的运行中卡片：子智能体沿用委派描述，其余工具给出名称与执行中状态。"""
        if self._is_delegated_call_event(data):
            return self._build_running_delegated_card(data)
        card: dict[str, Any] = {
            "name": str(data.get("displayName") or data.get("tool") or "tool"),
            "badge": "执行中",
            "status": "running",
        }
        if data.get("toolCallId"):
            card["toolCallId"] = str(data["toolCallId"])
        if data.get("tool"):
            card["tool"] = str(data["tool"])
        if data.get("agent"):
            card["agent"] = str(data["agent"])
        return card

    @staticmethod
    def _append_activity_thinking(steps: list[dict[str, Any]], delta: str) -> None:
        """按真实时间顺序记录思考步骤：连续思考并入同一步，工具调用后的新思考另起一步。"""
        if not delta:
            return
        if steps and str(steps[-1].get("kind") or "") == "thinking":
            steps[-1]["text"] = str(steps[-1].get("text") or "") + delta
            return
        if delta.strip():
            steps.append({"kind": "thinking", "text": delta})

    @staticmethod
    def _append_activity_text(steps: list[dict[str, Any]], text: str) -> None:
        """记录一段中间正文输出（工具调用前的模型说明文字）；与紧邻文本步骤合并。"""
        clean = str(text or "").strip()
        if not clean:
            return
        if steps and str(steps[-1].get("kind") or "") == "text":
            prev = str(steps[-1].get("text") or "").strip()
            steps[-1]["text"] = f"{prev}\n\n{clean}" if prev else clean
            return
        steps.append({"kind": "text", "text": clean})

    @classmethod
    def _finalize_pending_activity_text(
        cls, steps: list[dict[str, Any]], pending_parts: list[str]
    ) -> None:
        """工具调用到来时，把此前累积但未定性的正文冻结为中间输出步骤。"""
        if not pending_parts:
            return
        text = "".join(pending_parts).strip()
        pending_parts.clear()
        if text:
            cls._append_activity_text(steps, text)

    @staticmethod
    def _record_activity_tool_step(steps: list[dict[str, Any]], card: dict[str, Any]) -> None:
        """记录工具步骤（仅存 toolCallId / approvalId 引用，卡片内容统一由 toolCalls 承载）。"""
        tool_call_id = str(card.get("toolCallId") or "").strip()
        approval_id = str(card.get("approvalId") or "").strip()
        if not tool_call_id and not approval_id:
            return
        for step in steps:
            if not isinstance(step, dict) or step.get("kind") != "tool":
                continue
            if tool_call_id and str(step.get("toolCallId") or "") == tool_call_id:
                return
            if approval_id and str(step.get("approvalId") or "") == approval_id:
                return
        entry: dict[str, Any] = {"kind": "tool"}
        if tool_call_id:
            entry["toolCallId"] = tool_call_id
        if approval_id:
            entry["approvalId"] = approval_id
        steps.append(entry)

    @classmethod
    def _normalized_activity_steps(cls, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for step in steps:
            if not isinstance(step, dict):
                continue
            kind = str(step.get("kind") or "")
            if kind == "thinking":
                text = str(step.get("text") or "").strip()
                if text:
                    out.append({"kind": "thinking", "text": text})
            elif kind == "text":
                text = str(step.get("text") or "").strip()
                if text:
                    out.append({"kind": "text", "text": text})
            elif kind == "tool":
                entry: dict[str, Any] = {"kind": "tool"}
                if step.get("toolCallId"):
                    entry["toolCallId"] = str(step["toolCallId"])
                if step.get("approvalId"):
                    entry["approvalId"] = str(step["approvalId"])
                if len(entry) > 1:
                    out.append(entry)
        return out

    @classmethod
    def _activity_steps_from_message(cls, msg: dict[str, Any]) -> list[dict[str, Any]]:
        """审批续跑等场景：已有 activitySteps 直接复用；旧消息按思考 + 工具卡回退成初始步骤。"""
        raw = msg.get("activitySteps")
        if isinstance(raw, list) and raw:
            return cls._normalized_activity_steps(raw)
        steps: list[dict[str, Any]] = []
        thinking = str(msg.get("thinking") or "").strip()
        if thinking:
            steps.append({"kind": "thinking", "text": thinking})
        for card in msg.get("toolCalls") or []:
            if isinstance(card, dict):
                cls._record_activity_tool_step(steps, card)
        return steps

    @staticmethod
    def _upsert_tool_card(cards: list[dict[str, Any]], card: dict[str, Any]) -> dict[str, Any]:
        approval_id = str(card.get("approvalId") or "").strip()
        tool_call_id = str(card.get("toolCallId") or "").strip()
        for idx, existing in enumerate(cards):
            if not isinstance(existing, dict):
                continue
            if approval_id and existing.get("approvalId") == approval_id:
                updated = {**existing, **card}
                cards[idx] = updated
                return updated
            if (
                tool_call_id
                and existing.get("toolCallId") == tool_call_id
                and not existing.get("approvalId")
            ):
                updated = {**existing, **card}
                cards[idx] = updated
                return updated
        cards.append(card)
        return card

    @staticmethod
    def _build_pending_approval_card(data: dict[str, Any]) -> dict[str, Any]:
        req_id = str(data.get("requestId") or "")
        ttl = int(data.get("ttlSeconds") or DEFAULT_APPROVAL_TTL_SECONDS)
        now_dt = datetime.now(UTC)
        server_now = str(data.get("serverNow") or "").strip() or now_dt.isoformat()
        expires_at = str(data.get("expiresAt") or "").strip()
        if not expires_at:
            expires_at = (now_dt + timedelta(seconds=max(1, ttl))).isoformat()
        raw_rem = data.get("remainingSeconds")
        remaining_seconds = (
            max(0, int(raw_rem))
            if isinstance(raw_rem, (int, float)) and not isinstance(raw_rem, bool)
            else max(1, ttl)
        )
        card: dict[str, Any] = {
            "name": str(data.get("displayName") or data.get("tool") or "tool"),
            "badge": "待审批",
            "status": "pending_approval",
            "approvalId": req_id,
            "tool": str(data.get("tool") or ""),
            "arguments": (
                dict(data.get("arguments") or {}) if isinstance(data.get("arguments"), dict) else {}
            ),
            "output": f"等待人工审批（审批单：{req_id}）",
            "serverNow": server_now,
            "expiresAt": expires_at,
            "ttlSeconds": ttl,
            "remainingSeconds": remaining_seconds,
        }
        # 保留 toolCallId：待审批卡替换运行中卡 / 续跑结果回填同一条工具步骤时按它对齐。
        if data.get("toolCallId"):
            card["toolCallId"] = str(data["toolCallId"])
        if data.get("agent"):
            card["agent"] = str(data["agent"])
        return card

    @staticmethod
    def _build_session_input(
        ctx: dict[str, Any],
        *,
        stream: bool,
        tenant_id: str | None,
        project_id: str | None,
        owner_user_id: str | None,
        preset_id: str = "platform-assistant",
    ) -> CreateSessionInput:
        plugin_builder_mode = bool(ctx.get("plugin_builder_mode", False))
        handoff_mode = bool(ctx.get("handoff_mode", False))
        effective_stream = bool(stream) and bool(ctx["model_cfg"].get("stream", True))
        metadata: dict[str, Any] = {
            "modelConfig": dict(ctx["model_cfg"]),
            "systemPrompt": ctx["system_prompt"],
            "history": list(ctx["history"]),
            "thinkingLevel": ctx["thinking_level"],
            "stream": effective_stream,
            "senderName": ctx["sender_name"],
            "requester": owner_user_id or ctx["user_sender"],
            "maxIters": resolve_turn_max_iters(ctx["model_cfg"], plugin_builder_mode=plugin_builder_mode),
            "sopMode": bool(ctx.get("sop_mode", False)),
            "pluginBuilderMode": plugin_builder_mode,
            "layer": str(ctx.get("layer") or "platform"),
            "chatSessionId": str((ctx.get("sess") or {}).get("id") or ""),
            "chatSessionTitle": str((ctx.get("sess") or {}).get("title") or ""),
            "autoMemory": False if handoff_mode else bool(ctx.get("auto_memory", True)),
            "allowSopWrite": bool(ctx.get("allow_sop_write", False)),
        }
        if handoff_mode:
            # 插件转交的系统执行会话：任务级工具白名单 + 关闭与任务无关的附加能力，
            # 与 openChat 的标题/工具声明配套（渐进披露：只挂任务要用的工具）。
            metadata["disableSkills"] = True
            metadata["disableMemory"] = True
            metadata["disableSubagent"] = True
            metadata["disableTasks"] = True
            metadata["restrictTools"] = True
        serialized_policy = serialize_project_policy(ctx.get("project_policy"))
        if serialized_policy is not None:
            metadata["projectPolicy"] = serialized_policy
        if isinstance(ctx.get("fallback_model_cfg"), dict):
            metadata["fallbackModelConfig"] = dict(ctx["fallback_model_cfg"])
        if isinstance(ctx.get("project_tool_scopes"), dict):
            metadata["projectToolScopes"] = copy.deepcopy(ctx["project_tool_scopes"])
        if ctx.get("sop_mode"):
            if ctx.get("sop_id"):
                metadata["sopId"] = ctx["sop_id"]
            if ctx.get("sop_name"):
                metadata["sopName"] = ctx["sop_name"]
            if ctx.get("sop_description"):
                metadata["sopDescription"] = ctx["sop_description"]
            if ctx.get("sop_instructions"):
                metadata["sopInstructions"] = ctx["sop_instructions"]
            if ctx.get("sop_steps"):
                metadata["sopSteps"] = list(ctx["sop_steps"])
        if isinstance(ctx.get("execution_target"), dict):
            metadata["executionTarget"] = copy.deepcopy(ctx["execution_target"])
        if ctx.get("approval_policy"):
            metadata["approvalPolicy"] = str(ctx["approval_policy"])
        return CreateSessionInput(
            tenant_id=tenant_id or "t-1",
            project_id=project_id or "",
            preset_id=preset_id,
            model_profile=ctx["target_model_id"] or "default",
            mcp_tools=(
                list(ctx.get("allowed_tools") or []) if handoff_mode else []
            ),
            metadata=metadata,
        )

    async def _prepare_send_context_async(
        self,
        session_id: str,
        payload: dict[str, Any],
        *,
        runner: Any | None = None,
        ai_gateway: Any | None = None,
        sops: Any | None = None,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        project_id: str | None = None,
        project_name: str | None = None,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
        project_tool_scopes: dict[str, Any] | None = None,
        layer: str | None = None,
        is_admin: bool = False,
        auto_memory: bool = True,
        allow_sop_write: bool = False,
        use_agentic_memory: bool = False,
        fallback_memories: list[dict[str, Any]] | None = None,
        main_prompt: dict[str, Any] | None = None,
        pre_compact_hook: Callable[[list[dict[str, Any]], int], Awaitable[int]] | None = None,
        document_loader: Callable[[str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Event-loop-serialized send preparation: only disk image IO runs in worker threads (WHTEST-615)."""
        async with _get_session_approval_lock(self, session_id):
            text = str(payload.get("content") or payload.get("text") or "").strip()
            parsed_images = _parse_chat_images(payload.get("images"))
            doc_refs = _normalize_chat_document_refs(payload.get("documents"))
            if not text and not parsed_images and not doc_refs:
                raise ServiceError("empty_message", "请先输入内容或粘贴图片", http_status=400)
            # 时区偏移先于任何会话变更解析：解析一旦抛错不得留下孤儿空会话（WHTEST-709）。
            tz_offset_minutes = _viewer_tz_offset_minutes(payload)
            user_document_refs, user_documents_prompt = await _load_current_documents(
                document_loader, doc_refs
            )

            existing_sess: dict[str, Any] | None = None
            for s in self._sessions:
                if s["id"] == session_id:
                    if not self._session_visible(
                        s,
                        owner_user_id=owner_user_id,
                        tenant_id=tenant_id,
                        is_admin=is_admin,
                    ):
                        raise ServiceError(
                            "session_not_found",
                            f"Chat session {session_id!r} not found",
                            http_status=404,
                        )
                    existing_sess = s
                    break

            if existing_sess is not None:
                mig_jobs = collect_legacy_image_migration_jobs(
                    [existing_sess],
                    fallback_tenant_id=tenant_id,
                    caller_user_id=owner_user_id,
                )
                migrated = (
                    await asyncio.to_thread(prepare_legacy_image_migrations, self, mig_jobs)
                    if mig_jobs
                    else {}
                )
                self._normalize_session_stats(existing_sess)
                apply_legacy_image_migrations_on_loop(
                    existing_sess,
                    migrated,
                    fallback_tenant_id=tenant_id,
                    caller_user_id=owner_user_id,
                )
                self._normalize_assistant_messages_only(existing_sess)

            target_sess: dict[str, Any] = (
                existing_sess
                if existing_sess is not None
                else {
                    "id": session_id,
                    "origin": "user",
                    "title": str(
                        payload.get("content")
                        or text
                        or ("图片对话" if parsed_images else ("文档对话" if doc_refs else "新建对话"))
                    )[:20],
                    "group": "今天",
                    "updatedAt": "刚刚",
                    "updatedAtTs": datetime.now(UTC).isoformat(),
                    "messageCount": 0,
                    "status": "in_progress",
                    "requirement": "当前工作区",
                    "referencedFilesCount": 0,
                    "stats": {
                        "tokens": "0",
                        "tokenTotal": 0,
                        "toolCalls": 0,
                        "generatedCases": 0,
                        "pendingReview": 0,
                    },
                    "messages": [],
                    **({"ownerUserId": owner_user_id} if owner_user_id else {}),
                    **({"tenantId": tenant_id} if tenant_id else {}),
                    **({"projectId": project_id} if project_id else {}),
                }
            )

            handoff_mode = bool(target_sess.get("handoff"))
            model = str(payload.get("model") or "").strip()
            thinking_level = str(
                payload.get("thinkingLevel") or payload.get("thinking_level") or "medium"
            )
            user_sender = str(payload.get("sender") or "我").strip() or "我"
            plugin_builder_requested = (
                not handoff_mode
                and bool(
                    payload.get("pluginBuilderMode") or payload.get("plugin_builder_mode")
                )
            )
            sop_mode_specified = "sopMode" in payload or "sop_mode" in payload
            raw_sop_mode = (
                payload.get("sopMode")
                if "sopMode" in payload
                else payload.get("sop_mode", not plugin_builder_requested)
            )
            # 插件转交的系统执行会话不注入 SOP 地图 / 前置核查：任务指令由插件写全，
            # SOP 是通用对话的参考能力，与任务无关（否则模型会先花一轮查候选 SOP）。
            sop_mode = bool(raw_sop_mode) and not plugin_builder_requested and not handoff_mode
            requested_sop_id = str(payload.get("sopId") or payload.get("sop_id") or "").strip()

            # 仅当显式传入 sopId 时才解析注入「参考流程」；未指定时清空会话固定流程并交给
            # 「流程参考地图」+ wharttest__sop_lookup，由 AI 自主分析匹配；若指定的流程已不存在
            # （且请求体未自带自定义步骤/名称），同样回落到自动匹配而非强套默认流程。
            # 解析只在本租户、当前用户可见的流程里进行：别的租户 / 他人私有的流程按 id 也读不到。
            resolved_sop: dict[str, Any] | None = None
            if sop_mode and requested_sop_id and sops is not None:
                try:
                    if hasattr(sops, "resolve_sop_async"):
                        try:
                            resolved_sop = await sops.resolve_sop_async(
                                requested_sop_id,
                                fallback_to_default=False,
                                tenant_id=tenant_id,
                                user_id=owner_user_id or "",
                            )
                        except TypeError:
                            resolved_sop = await sops.resolve_sop_async(requested_sop_id)
                    elif hasattr(sops, "resolve_sop"):
                        try:
                            resolved_sop = sops.resolve_sop(
                                requested_sop_id, fallback_to_default=False
                            )
                        except TypeError:
                            resolved_sop = sops.resolve_sop(requested_sop_id)
                except ServiceError as exc:
                    # SOP 只是参考：存储抖动 / 不可用不得放大成整条消息发不出去，与同域的地图读取失败
                    # （仅 warning 跳过）和 lookup 工具吞 ServiceError 的语义对齐，按「SOP 缺失」回落自动匹配
                    # （WHTEST-954）。
                    logger.warning(
                        "解析显式流程 SOP 失败（已回落自动匹配）：code=%s sop_id=%s",
                        getattr(exc, "code", ""),
                        requested_sop_id,
                    )
                    resolved_sop = None

            raw_sop_steps = (
                payload.get("sopSteps") if isinstance(payload.get("sopSteps"), list) else None
            )
            raw_sop_name = str(payload.get("sopName") or "").strip()
            sop_steps = (
                raw_sop_steps
                if raw_sop_steps is not None
                else (list(resolved_sop.get("steps") or []) if resolved_sop else None)
            )
            if resolved_sop is not None:
                sop_id = str(resolved_sop.get("id") or "")
            elif raw_sop_steps is not None or raw_sop_name:
                sop_id = requested_sop_id
            else:
                sop_id = ""
            sop_name = str(resolved_sop.get("name") or "") if resolved_sop else raw_sop_name
            sop_description = (
                str(resolved_sop.get("description") or "").strip() if resolved_sop else ""
            )
            sop_instructions = (
                str(resolved_sop.get("instructions") or "").strip() if resolved_sop else ""
            )
            sop_resolvers = (
                _build_sop_resolvers(
                    sops,
                    allow_write=bool(allow_sop_write),
                    tenant_id=tenant_id,
                    user_id=owner_user_id or "",
                )
                if sop_mode
                else None
            )

            model_cfg = self._resolve_model_config(
                model,
                payload.get("modelConfig"),
                ai_gateway=ai_gateway,
                project_policy=project_policy,
                project_models=project_models,
            )
            fallback_model_cfg: dict[str, Any] | None = None
            if (
                isinstance(model_cfg, dict)
                and model_cfg.get("fallbackEnabled")
                and str(model_cfg.get("fallbackModel") or "").strip()
                and ai_gateway is not None
                and hasattr(ai_gateway, "resolve_chat_model")
            ):
                fb_key = str(model_cfg.get("fallbackModel") or "").strip()
                try:
                    fb_res = call_gateway_model_resolver(
                        ai_gateway.resolve_chat_model,
                        fb_key,
                        project_policy=project_policy,
                        project_models=project_models,
                    )
                    if isinstance(fb_res, dict):
                        fallback_model_cfg = dict(fb_res)
                except ServiceError:
                    fallback_model_cfg = None
            if (
                parsed_images
                and model_cfg is not None
                and not bool(model_cfg.get("supportsVision", False))
            ):
                raise ServiceError(
                    "vision_not_supported",
                    "当前所选模型未开启视觉能力，请切换支持视觉的模型或在模型配置中开启「视觉」",
                    http_status=400,
                )

            eff_tenant = str(target_sess.get("tenantId") or tenant_id or "t-1").strip() or "t-1"
            existing_msgs_snapshot = copy.deepcopy(
                target_sess.get("messages") if isinstance(target_sess.get("messages"), list) else []
            )
            if parsed_images:
                image_refs, turn_images = await asyncio.to_thread(
                    store_session_images,
                    self,
                    tenant_id=eff_tenant,
                    session_id=session_id,
                    existing_messages=existing_msgs_snapshot,
                    parsed_images=parsed_images,
                )
            else:
                image_refs, turn_images = [], []

            if existing_sess is None:
                self._sessions.insert(0, target_sess)
                sess = self._sessions[0]
            else:
                sess = existing_sess
                self._reconcile_session_approvals(sess, runner=runner, force_expire_all=True)

            if sop_mode:
                sess["sopMode"] = True
                if sop_id:
                    sess["sopId"] = sop_id
                else:
                    sess.pop("sopId", None)
            elif sop_mode_specified:
                sess.pop("sopMode", None)
                sess.pop("sopId", None)

            # WHTEST-707 方案A：把解析出的模型 id 持久化进会话（与 sopMode/executionTarget 同一模式），
            # 刷新/切换会话时前端据此恢复选择；旧会话缺键由前端回落默认，向后兼容。
            resolved_model_id = str((model_cfg or {}).get("id") or model).strip()
            if resolved_model_id:
                sess["model"] = resolved_model_id

            now_str = _message_now_str(tz_offset_minutes)
            turn_started_dt = datetime.now(UTC)
            user_msg_id, reserved_reply_id = _allocate_turn_message_ids(
                self, session_id, sess["messages"]
            )
            user_msg: dict[str, Any] = {
                "id": user_msg_id,
                "role": "user",
                "sender": user_sender,
                "time": now_str,
                # 与助手回复落盘时间戳配对，供前端展示本轮耗时（与回复的 timestamp 同一字段口径）。
                "timestamp": turn_started_dt.isoformat(),
                "content": text,
            }
            if image_refs:
                user_msg["images"] = copy.deepcopy(image_refs)
            if user_document_refs:
                user_msg["documents"] = copy.deepcopy(user_document_refs)
            sess["messages"].append(user_msg)
            # WHTEST-1263：最后一次用户发送的时间单独记档，列表展示时间优先取它。
            touch_session_user_activity(sess, now_dt=turn_started_dt)

            base_url = str((model_cfg or {}).get("baseUrl") or "").strip()
            api_key = str((model_cfg or {}).get("apiKey") or "").strip()
            target_model_id = str((model_cfg or {}).get("modelId") or model).strip()
            sender_name = str((model_cfg or {}).get("name") or model or "系统助手").strip()
            has_real_llm = bool(base_url and (api_key or _is_keyless_url(base_url)))

            has_exec_key = "executionTarget" in payload or "execution_target" in payload
            if has_exec_key:
                raw_exec_target = (
                    payload["executionTarget"]
                    if "executionTarget" in payload
                    else payload.get("execution_target")
                )
                parsed_exec_target = self._parse_execution_target(raw_exec_target)
                if parsed_exec_target is not None:
                    sess["executionTarget"] = parsed_exec_target
                else:
                    sess.pop("executionTarget", None)
            has_approval_key = "approvalPolicy" in payload or "approval_policy" in payload
            if has_approval_key:
                raw_approval = (
                    payload["approvalPolicy"]
                    if "approvalPolicy" in payload
                    else payload.get("approval_policy")
                )
                parsed_approval = _parse_approval_policy(raw_approval)
                if parsed_approval:
                    sess["approvalPolicy"] = parsed_approval
                else:
                    sess.pop("approvalPolicy", None)
            approval_policy = str(sess.get("approvalPolicy") or "").strip() or None

            execution_target = (
                copy.deepcopy(sess["executionTarget"])
                if isinstance(sess.get("executionTarget"), dict)
                else None
            )

            builder_specified = "pluginBuilderMode" in payload or "plugin_builder_mode" in payload
            if builder_specified:
                raw_builder = (
                    payload["pluginBuilderMode"]
                    if "pluginBuilderMode" in payload
                    else payload.get("plugin_builder_mode", False)
                )
                plugin_builder_mode = bool(raw_builder)
                if plugin_builder_mode:
                    sess["pluginBuilderMode"] = True
                else:
                    sess.pop("pluginBuilderMode", None)
            else:
                plugin_builder_mode = bool(sess.get("pluginBuilderMode", False))

            existing_layer = str(sess.get("layer") or "").strip().lower()
            is_main = sess.get("kind") == "main" or sess.get("deletable") is False
            if is_main:
                # 主会话归属用户级，随本次交互动态跟随平台层/项目层上下文；用户主动发言时顺带清零未读。
                sess["unreadCount"] = 0
                raw_layer = (
                    layer
                    if layer in ("platform", "project")
                    else (payload.get("layer") if "layer" in payload else sess.get("layer"))
                )
                resolved_layer = _normalize_chat_layer(raw_layer, default="platform")
                sess["layer"] = resolved_layer
                if resolved_layer == "project" and project_id:
                    sess["projectId"] = project_id
            elif existing_sess is not None and existing_layer in ("platform", "project"):
                # 存的是项目层、但这一轮没有可用项目（原属项目已删除 / 不可见，路由层按平台层继续，
                # WHTEST-1250）：这一轮就是平台层，不给 AgentScope 会话留下「项目层」的假象。
                resolved_layer = (
                    existing_layer if existing_layer == "platform" or project_id else "platform"
                )
            else:
                raw_layer = (
                    layer
                    if layer in ("platform", "project")
                    else (payload.get("layer") if "layer" in payload else sess.get("layer"))
                )
                resolved_layer = _normalize_chat_layer(raw_layer, default="platform")
                sess["layer"] = resolved_layer

            default_main_text = (
                str(main_prompt.get("content") or "").strip()
                if isinstance(main_prompt, dict)
                else ""
            ) or DEFAULT_MAIN_SESSION_SYSTEM_PROMPT
            system_prompt = (
                HANDOFF_SYSTEM_PROMPT
                if handoff_mode
                else (
                    DEFAULT_PLATFORM_SYSTEM_PROMPT
                    if plugin_builder_mode
                    else (default_main_text if is_main else DEFAULT_CHAT_SYSTEM_PROMPT)
                )
            )
            active_skill_ids: list[str] = []
            history: list[dict[str, Any]] = []
            auto_compacted = False
            if has_real_llm and model_cfg is not None:
                system_prompt, active_skill_ids = self._build_effective_system_prompt(
                    model_cfg,
                    ai_gateway=ai_gateway,
                    layer=resolved_layer,
                    project_name=project_name,
                    plugin_builder_mode=plugin_builder_mode,
                    is_main=is_main,
                    main_prompt=main_prompt,
                    use_agentic_memory=use_agentic_memory,
                    fallback_memories=fallback_memories,
                    sess=sess,
                )
                if handoff_mode:
                    # 插件转交会话用最小任务执行提示词，不继承用户选择的通用对话提示词、
                    # 项目记忆与技能索引（渐进披露：模型只看到任务指令和声明的工具）。
                    system_prompt = HANDOFF_SYSTEM_PROMPT
                    active_skill_ids = []
                if self._auto_trim:
                    capacity_k, _ = self._parse_capacity_k(
                        str(model_cfg.get("contextWindow") or "")
                    )
                    fixed_overhead_k = self._estimate_tokens_k(
                        system_prompt
                    ) + self._estimate_tokens_k(text)
                    one_shot = self.one_shot_generator(
                        runner=runner,
                        ai_gateway=ai_gateway,
                        project_policy=project_policy,
                        tenant_id=eff_tenant,
                        project_id=project_id or "",
                        project_models=project_models,
                        preferred_model=resolved_model_id or None,
                    )
                    compact_res = await self.compact_session_history_async(
                        sess,
                        capacity_k=capacity_k,
                        fixed_overhead_k=fixed_overhead_k,
                        one_shot=one_shot,
                        force_manual=False,
                        max_index=max(0, len(sess["messages"]) - 1),
                        pre_compact_hook=pre_compact_hook,
                    )
                    auto_compacted = bool(compact_res.get("compacted"))

                context_summary = str(sess.get("contextSummary") or "").strip()
                if context_summary:
                    history.append(
                        {
                            "role": "assistant",
                            "sender": "上下文摘要",
                            "content": f"[早期对话摘要]\n{context_summary}",
                        }
                    )
                vision_enabled = bool(model_cfg.get("supportsVision", False))
                prior_msgs = list(sess["messages"][:-1])
                try:
                    summary_up_to = max(
                        0, min(len(prior_msgs), int(sess.get("contextSummaryUpTo") or 0))
                    )
                except (TypeError, ValueError):
                    summary_up_to = 0
                slice_msgs = prior_msgs[summary_up_to:][-HISTORY_WINDOW_MAX_MESSAGES:]
                hydrated_by_idx: dict[int, list[dict[str, Any]]] = {}
                if vision_enabled:
                    history_jobs: list[tuple[int, list[dict[str, Any]]]] = []
                    for rev_idx in range(len(slice_msgs) - 1, -1, -1):
                        prev_msg = slice_msgs[rev_idx]
                        prev_imgs = (
                            prev_msg.get("images")
                            if isinstance(prev_msg.get("images"), list)
                            else []
                        )
                        if prev_msg.get("role") == "user" and prev_imgs:
                            history_jobs.append((rev_idx, copy.deepcopy(prev_imgs)))
                    if history_jobs:
                        hydrated_by_idx = await asyncio.to_thread(
                            _hydrate_history_slices_sync,
                            self,
                            tenant_id=eff_tenant,
                            session_id=session_id,
                            jobs=history_jobs,
                            budget=MAX_CHAT_IMAGES_TOTAL_BYTES,
                        )
                history_doc_budget = [HISTORY_DOCUMENT_PROMPT_BUDGET_CHARS]
                for idx_in_slice, prev in enumerate(slice_msgs):
                    role = "assistant" if prev.get("role") == "assistant" else "user"
                    prev_content = str(prev.get("content") or "").strip()
                    prev_docs = prev.get("documents") if isinstance(prev.get("documents"), list) else []
                    if role == "user" and prev_docs:
                        doc_section = await _history_document_section(
                            document_loader, prev_docs, history_doc_budget
                        )
                        if doc_section:
                            prev_content = "\n\n".join(
                                part for part in (prev_content, doc_section) if part
                            )
                    prev_images = prev.get("images") if isinstance(prev.get("images"), list) else []
                    if prev_content or prev_images:
                        hyd_imgs = hydrated_by_idx.get(idx_in_slice)
                        entry: dict[str, Any] = {
                            "role": role,
                            "sender": str(prev.get("sender") or role),
                            "content": prev_content or ("[图片]" if not hyd_imgs else ""),
                        }
                        if role == "user" and hyd_imgs:
                            entry["images"] = hyd_imgs
                        history.append(entry)

            return {
                "sess": sess,
                "user_msg": user_msg,
                "reply_id": reserved_reply_id,
                "user_text": text,
                "user_images": turn_images,
                "user_documents": user_documents_prompt,
                "user_sender": user_sender,
                "now_str": now_str,
                "tz_offset_minutes": tz_offset_minutes,
                "thinking_level": thinking_level,
                "sop_mode": sop_mode,
                "sop_id": sop_id,
                "sop_name": sop_name,
                "sop_description": sop_description,
                "sop_instructions": sop_instructions,
                "sop_steps": sop_steps,
                "sop_resolvers": sop_resolvers,
                "allow_sop_write": bool(allow_sop_write),
                "model_cfg": model_cfg,
                "fallback_model_cfg": fallback_model_cfg,
                "base_url": base_url,
                "target_model_id": target_model_id,
                "sender_name": sender_name,
                "has_real_llm": has_real_llm,
                "system_prompt": system_prompt,
                "history": history,
                "active_skill_ids": active_skill_ids,
                "execution_target": execution_target,
                "approval_policy": approval_policy,
                "plugin_builder_mode": plugin_builder_mode,
                "layer": resolved_layer,
                "project_policy": project_policy,
                "project_models": project_models,
                "project_tool_scopes": (
                    copy.deepcopy(project_tool_scopes)
                    if isinstance(project_tool_scopes, dict)
                    else None
                ),
                "auto_memory": bool(auto_memory),
                "auto_compacted": auto_compacted,
                "handoff_mode": handoff_mode,
                "allowed_tools": (
                    list(target_sess.get("handoffTools") or []) if handoff_mode else None
                ),
            }

    async def send_message(
        self,
        session_id: str,
        payload: dict[str, Any],
        *,
        runner: AgentScopeRunner | None = None,
        ai_gateway: Any | None = None,
        sops: Any | None = None,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        project_id: str | None = None,
        project_name: str | None = None,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
        project_tool_scopes: dict[str, Any] | None = None,
        layer: str | None = None,
        is_admin: bool = False,
        auto_memory: bool = True,
        allow_sop_write: bool = False,
        use_agentic_memory: bool = False,
        fallback_memories: list[dict[str, Any]] | None = None,
        main_prompt: dict[str, Any] | None = None,
        pre_compact_hook: Callable[[list[dict[str, Any]], int], Awaitable[int]] | None = None,
        document_loader: Callable[[str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        ctx = await self._prepare_send_context_async(
            session_id,
            payload,
            runner=runner,
            ai_gateway=ai_gateway,
            sops=sops,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            project_id=project_id,
            project_name=project_name,
            project_policy=project_policy,
            project_models=project_models,
            project_tool_scopes=project_tool_scopes,
            layer=layer,
            is_admin=is_admin,
            auto_memory=auto_memory,
            allow_sop_write=allow_sop_write,
            use_agentic_memory=use_agentic_memory,
            fallback_memories=fallback_memories,
            main_prompt=main_prompt,
            pre_compact_hook=pre_compact_hook,
            document_loader=document_loader,
        )
        sess = ctx["sess"]
        user_msg = ctx["user_msg"]
        reply_id = str(ctx.get("reply_id") or f"msg-{len(sess['messages']) + 1:03d}")
        now_str = ctx["now_str"]
        thinking_level = ctx["thinking_level"]
        model_cfg = ctx["model_cfg"]
        base_url = ctx["base_url"]
        target_model_id = ctx["target_model_id"]
        sender_name = ctx["sender_name"]
        # 超时标记必须在分支外初始化：未配置 API Key 的 else 分支同样会读它（WHTEST-1050）。
        timed_out = False
        # 自动停止原因（步数到顶 / 模型中途出错 / 超时）：有值即按「已停止」持久化并下发给界面解释。
        stop_reason = ""
        stop_detail = ""
        # 运行时以 interrupted 收尾的回合（被取消，WHTEST-994）：同样按「已停止」持久化，但不带原因。
        interrupted = False

        if ctx["has_real_llm"] and model_cfg is not None:
            if runner is None:
                raise ServiceError(
                    "agent_runner_unavailable",
                    "AgentScope 执行运行时未就绪，无法发起对话",
                    http_status=503,
                )
            content_parts: list[str] = []
            pending_text_parts: list[str] = []
            thinking_parts: list[str] = []
            executed_cards: list[dict[str, Any]] = []
            activity_steps: list[dict[str, Any]] = []
            completed_tool_count = 0
            input_tokens = 0
            output_tokens = 0
            cache_read_tokens = 0
            cache_write_tokens = 0
            total_tokens = 0
            error_msg = ""
            has_pending_approval = False
            turn_max_iters = resolve_turn_max_iters(
                model_cfg, plugin_builder_mode=bool(ctx.get("plugin_builder_mode", False))
            )

            session_input = self._build_session_input(
                ctx,
                stream=False,
                tenant_id=tenant_id,
                project_id=project_id,
                owner_user_id=owner_user_id,
                preset_id=str(payload.get("presetId") or "platform-assistant"),
            )
            ag_session: Any | None = None
            try:
                ag_session = await runner.create_session(session_input)
                sess["nativeSessionId"] = ag_session.native_session_id
                turn_context: dict[str, Any] = {
                    "approvalPolicy": ctx.get("approval_policy") or "",
                }
                if ctx.get("user_images"):
                    turn_context["images"] = ctx["user_images"]
                if ctx.get("user_documents"):
                    turn_context["documents"] = ctx["user_documents"]
                if isinstance(ctx.get("project_tool_scopes"), dict):
                    turn_context["projectToolScopes"] = copy.deepcopy(ctx["project_tool_scopes"])
                _attach_sop_resolvers(turn_context, ctx)
                async for evt in ag_session.run_turn(
                    TurnInput(prompt=ctx["user_text"], context=turn_context)
                ):
                    if evt.type == "text.delta":
                        delta = str(evt.data.get("delta") or evt.data.get("text") or "")
                        if delta:
                            pending_text_parts.append(delta)
                    elif evt.type == "thinking.delta":
                        delta = str(evt.data.get("delta") or evt.data.get("text") or "")
                        if delta:
                            thinking_parts.append(delta)
                            self._append_activity_thinking(activity_steps, delta)
                    elif evt.type == "tool.call":
                        self._finalize_pending_activity_text(activity_steps, pending_text_parts)
                        card = self._upsert_tool_card(
                            executed_cards, self._build_running_tool_card(evt.data)
                        )
                        self._record_activity_tool_step(activity_steps, card)
                    elif evt.type == "tool.progress":
                        # 进度只更新运行中的工具卡（同一张卡保留最新一条），不计数、不进正文。
                        self._finalize_pending_activity_text(activity_steps, pending_text_parts)
                        card = self._upsert_tool_card(
                            executed_cards, self._build_tool_progress_card(evt.data)
                        )
                        self._record_activity_tool_step(activity_steps, card)
                    elif evt.type == "tool.result":
                        self._finalize_pending_activity_text(activity_steps, pending_text_parts)
                        card = self._upsert_tool_card(
                            executed_cards, self._build_tool_card_from_result(evt.data)
                        )
                        self._record_activity_tool_step(activity_steps, card)
                        completed_tool_count += 1
                    elif evt.type == "approval.requested":
                        self._finalize_pending_activity_text(activity_steps, pending_text_parts)
                        has_pending_approval = True
                        card = self._upsert_tool_card(
                            executed_cards, self._build_pending_approval_card(evt.data)
                        )
                        self._record_activity_tool_step(activity_steps, card)
                    elif evt.type == "usage":
                        _, in_t, out_t, cr_t, cw_t, step_t = self._record_live_context_usage(
                            sess, evt.data
                        )
                        input_tokens += in_t
                        output_tokens += out_t
                        cache_read_tokens += cr_t
                        cache_write_tokens += cw_t
                        total_tokens += step_t
                    elif evt.type == "error":
                        error_msg = str(
                            evt.data.get("message") or evt.data.get("code") or "执行异常"
                        )
                    elif evt.type == "turn.finished":
                        # 自动停止（步数到顶 / 模型中途出错 / WHTEST-1050 回合总时长兜底）：
                        # 回合没有完整结束，按「已停止」收敛本轮并记下原因。
                        stop = resolve_turn_stop_reason(
                            evt.data.get("status"),
                            evt.data,
                            has_output=bool(
                                "".join(pending_text_parts).strip()
                                or "".join(content_parts).strip()
                                or executed_cards
                            ),
                            error_message=error_msg,
                            fallback_max_iters=turn_max_iters,
                        )
                        if stop is not None:
                            stop_reason, stop_detail = stop
                            timed_out = stop_reason == STOP_REASON_TIMEOUT
                        elif (
                            str(getattr(evt.data.get("status"), "value", evt.data.get("status")) or "").strip()
                            == "interrupted"
                        ):
                            # 与流式回合同一口径：被取消的回合不是一条完整回复，按用户停止落「已停止」。
                            interrupted = True
            except Exception as exc:  # noqa: BLE001 - 运行时异常转为友好对话错误卡片
                error_msg = str(exc)
            finally:
                ctx["history"] = []
                if not has_pending_approval:
                    session_input.metadata.pop("history", None)
                    close_fn = getattr(ag_session, "close", None)
                    if callable(close_fn):
                        try:
                            await close_fn()
                        except Exception as close_exc:  # noqa: BLE001 - 会话关闭异常不得污染已完成的对话响应
                            logger.warning(
                                "关闭对话运行时会话异常，已忽略（session_id=%s, tenant_id=%s, err=%s）",
                                session_id,
                                tenant_id or "t-1",
                                type(close_exc).__name__,
                            )

            final_content = "".join(pending_text_parts).strip() or "".join(content_parts).strip()
            if error_msg and not final_content and not executed_cards:
                reply_msg: dict[str, Any] = {
                    "id": reply_id,
                    "role": "assistant",
                    "sender": sender_name,
                    "modelId": target_model_id,
                    "time": now_str,
                    "tokens": 0,
                    "tag": "调用异常",
                    "thinking": None,
                    "content": (
                        f"调用大模型「{sender_name}（{target_model_id}）」失败：{error_msg}\n"
                        f"请前往「系统管理 → 模型配置」检查 Base URL（{base_url}）、API Key 与模型 ID 是否正确。"
                    ),
                    "realLlm": False,
                }
            else:
                if has_pending_approval and not final_content:
                    final_content = PENDING_APPROVAL_CONTENT
                reply_tokens = max(int(total_tokens or 0), input_tokens + output_tokens)
                self._accumulate_session_tokens(
                    sess,
                    reply_tokens,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_tokens=cache_read_tokens,
                    cache_write_tokens=cache_write_tokens,
                )
                if completed_tool_count:
                    sess["stats"]["toolCalls"] = (
                        int(sess["stats"].get("toolCalls", 0) or 0) + completed_tool_count
                    )
                if ai_gateway is not None and hasattr(ai_gateway, "record_module_call"):
                    ai_gateway.record_module_call(
                        "llm_chat",
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        cache_read_tokens=cache_read_tokens,
                        cache_write_tokens=cache_write_tokens,
                        total_tokens=reply_tokens,
                        model_name=sender_name or target_model_id,
                    )
                reasoning_text = "".join(thinking_parts).strip() or None
                if not reasoning_text and thinking_level != "off":
                    reasoning_text = f"[{thinking_level}] 由模型 {sender_name}（{target_model_id}）通过 AgentScope 实时推理生成"
                reply_msg = {
                    "id": reply_id,
                    "role": "assistant",
                    "sender": sender_name,
                    "modelId": target_model_id,
                    "time": now_str,
                    "tokens": reply_tokens,
                    "thinking": reasoning_text,
                    "content": final_content,
                    "realLlm": True,
                }
                _stamp_sop_reply(
                    reply_msg,
                    ctx,
                    used_sop_id=str(getattr(ag_session, "used_sop_id", "") or ""),
                    used_sop_name=str(getattr(ag_session, "used_sop_name", "") or ""),
                )
                if executed_cards:
                    reply_msg["toolCalls"] = executed_cards
                normalized_steps = self._normalized_activity_steps(activity_steps)
                if normalized_steps:
                    reply_msg["activitySteps"] = normalized_steps
                if has_pending_approval:
                    reply_msg["tag"] = "待审批"
                elif not reply_tokens:
                    reply_msg["tag"] = "实时响应"
        else:
            reply_msg = {
                "id": reply_id,
                "role": "assistant",
                "sender": sender_name,
                "time": now_str,
                "tokens": 0,
                "tag": "未配置 API Key",
                "thinking": None,
                "content": (
                    "当前尚未配置可用的大模型 API Key。\n"
                    "请前往「系统管理 → 模型配置」点击「新建 LLM」或编辑现有模型，填写有效的 Base URL、模型 ID 与 API Key 并保存，即可在此进行真实大模型对话。"
                ),
                "realLlm": False,
            }

        if stop_reason or interrupted:
            # 自动停止按「已停止」持久化：保留已生成内容与工具卡，带上原因供界面解释，不再触发标题总结；
            # 超时且一字未出时沿用原有的空内容提示语。
            reply_msg["status"] = "stopped"
            reply_msg["tag"] = "已停止"
            if stop_reason:
                # 自动停止带原因；被取消的回合（interrupted）不带。
                reply_msg["stopReason"] = stop_reason
                reply_msg["stopDetail"] = stop_detail
            if timed_out and not str(reply_msg.get("content") or "").strip():
                reply_msg["content"] = "本轮执行超过最长时限，已自动停止。"
        sess["messages"].append(reply_msg)
        sess["messageCount"] = int(sess["messageCount"]) + 2
        _touch_dt = datetime.now(UTC)
        touch_session_updated(sess, now_dt=_touch_dt)
        promote_session(self._sessions, sess)
        reply_msg["timestamp"] = _touch_dt.isoformat()
        needs_title_summary = False
        if (
            reply_msg.get("realLlm") is True
            and reply_msg.get("tag") != "待审批"
            and not stop_reason
            and not interrupted
            and str(reply_msg.get("content") or "").strip()
        ):
            needs_title_summary = self._prepare_pending_title_summary(
                sess,
                user_text=ctx["user_text"] or ("图片对话" if ctx.get("user_images") else ("文档对话" if ctx.get("user_documents") else "")),
                assistant_text=str(reply_msg["content"]),
                runner=runner,
                ai_gateway=ai_gateway,
                project_policy=project_policy,
                project_models=project_models,
            )
        user_out = copy.deepcopy(user_msg)
        sess_out = copy.deepcopy(sess)
        if bool(payload.get("includeImageData") or payload.get("include_image_data")):
            eff_tid = str(sess.get("tenantId") or tenant_id or "t-1")
            await asyncio.to_thread(
                hydrate_message_images_in_place,
                self,
                user_out,
                tenant_id=eff_tid,
                session_id=session_id,
            )
            await asyncio.to_thread(
                hydrate_session_images_in_place, self, sess_out, fallback_tenant_id=eff_tid
            )
        attach_session_turn_index(sess_out, sess.get("messages"))
        stamp_session_server_now(sess_out)
        return {
            "userMessage": user_out,
            "assistantMessage": copy.deepcopy(reply_msg),
            "session": sess_out,
            "needsTitleSummary": needs_title_summary,
            "autoCompacted": bool(ctx.get("auto_compacted")),
        }

    async def stream_message(
        self,
        session_id: str,
        payload: dict[str, Any],
        *,
        runner: AgentScopeRunner | None = None,
        ai_gateway: Any | None = None,
        sops: Any | None = None,
        owner_user_id: str | None = None,
        tenant_id: str | None = None,
        project_id: str | None = None,
        project_name: str | None = None,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
        project_tool_scopes: dict[str, Any] | None = None,
        layer: str | None = None,
        is_admin: bool = False,
        auto_memory: bool = True,
        allow_sop_write: bool = False,
        use_agentic_memory: bool = False,
        fallback_memories: list[dict[str, Any]] | None = None,
        main_prompt: dict[str, Any] | None = None,
        pre_compact_hook: Callable[[list[dict[str, Any]], int], Awaitable[int]] | None = None,
        document_loader: Callable[[str], dict[str, Any]] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        ctx = await self._prepare_send_context_async(
            session_id,
            payload,
            runner=runner,
            ai_gateway=ai_gateway,
            sops=sops,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            project_id=project_id,
            project_name=project_name,
            project_policy=project_policy,
            project_models=project_models,
            project_tool_scopes=project_tool_scopes,
            layer=layer,
            is_admin=is_admin,
            auto_memory=auto_memory,
            allow_sop_write=allow_sop_write,
            use_agentic_memory=use_agentic_memory,
            fallback_memories=fallback_memories,
            main_prompt=main_prompt,
            pre_compact_hook=pre_compact_hook,
            document_loader=document_loader,
        )
        state: dict[str, Any] = {
            "content_parts": [],
            "pending_text_parts": [],
            "thinking_parts": [],
            "cards": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "reply_tokens": 0,
            "real_llm": False,
            "recorded_usage": False,
            "ai_gateway": ai_gateway,
            "finalized": False,
            "activity_steps": [],
        }
        try:
            async for event in self._stream_turn(
                ctx,
                state,
                payload=payload,
                runner=runner,
                ai_gateway=ai_gateway,
                owner_user_id=owner_user_id,
                tenant_id=tenant_id,
                project_id=project_id,
            ):
                yield event
        except (asyncio.CancelledError, GeneratorExit):
            self._persist_stopped_reply(ctx, state)
            raise

    async def _stream_turn(
        self,
        ctx: dict[str, Any],
        state: dict[str, Any],
        *,
        payload: dict[str, Any],
        runner: AgentScopeRunner | None,
        ai_gateway: Any | None,
        owner_user_id: str | None,
        tenant_id: str | None,
        project_id: str | None,
    ) -> AsyncIterator[dict[str, Any]]:
        sess = ctx["sess"]
        user_msg = ctx["user_msg"]
        now_str = ctx["now_str"]
        model_cfg = ctx["model_cfg"]
        base_url = ctx["base_url"]
        target_model_id = ctx["target_model_id"]
        sender_name = ctx["sender_name"]

        want_image_data = bool(
            payload.get("includeImageData") or payload.get("include_image_data")
        )
        eff_tid = str(sess.get("tenantId") or tenant_id or "t-1")
        sid = str(sess.get("id") or "")

        reply_id = str(ctx.get("reply_id") or f"msg-{len(sess['messages']) + 1:03d}")
        state["reply_id"] = reply_id
        draft_reply: dict[str, Any] = {
            "id": reply_id,
            "role": "assistant",
            "sender": sender_name,
            "modelId": target_model_id,
            "time": now_str,
            "tokens": 0,
            "content": "",
            "thinking": None,
        }
        _stamp_sop_reply(draft_reply, ctx)
        start_user_out = copy.deepcopy(user_msg)
        if want_image_data:
            await asyncio.to_thread(
                hydrate_message_images_in_place,
                self,
                start_user_out,
                tenant_id=eff_tid,
                session_id=sid,
            )
        yield {
            "type": "start",
            "userMessage": start_user_out,
            "assistantMessage": copy.deepcopy(draft_reply),
        }

        content_parts: list[str] = state["content_parts"]
        pending_text_parts: list[str] = state.setdefault("pending_text_parts", [])
        thinking_parts: list[str] = state["thinking_parts"]
        executed_cards: list[dict[str, Any]] = state["cards"]
        activity_steps: list[dict[str, Any]] = state.setdefault("activity_steps", [])
        completed_tool_count = 0
        input_tokens = 0
        output_tokens = 0
        cache_read_tokens = 0
        cache_write_tokens = 0
        total_tokens = 0
        reply_tokens = 0
        reply_tag = ""
        real_llm = False
        has_pending_approval = False
        error_msg = ""
        timed_out = False
        turn_queued = False
        # 自动停止原因（步数到顶 / 模型中途出错 / 超时）：有值即按「已停止」持久化并下发给界面解释。
        stop_reason = ""
        stop_detail = ""
        # 运行时以 interrupted 收尾的回合（被取消）：同样按「已停止」持久化，但不带原因。
        interrupted = False

        if ctx["has_real_llm"] and model_cfg is not None:
            if runner is None:
                error_msg = "AgentScope 执行运行时未就绪"
                err_text = (
                    f"调用大模型「{sender_name}（{target_model_id}）」失败：{error_msg}\n"
                    f"请前往「系统管理 → 模型配置」检查 Base URL（{base_url}）、API Key 与模型 ID 是否正确。"
                )
                content_parts = [err_text]
                reply_tag = "调用异常"
                yield {"type": "delta", "content": err_text, "thinking": ""}
            else:
                session_input = self._build_session_input(
                    ctx,
                    stream=True,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    owner_user_id=owner_user_id,
                    preset_id=str(payload.get("presetId") or "platform-assistant"),
                )
                ag_session: Any | None = None
                turn_max_iters = resolve_turn_max_iters(
                    model_cfg, plugin_builder_mode=bool(ctx.get("plugin_builder_mode", False))
                )
                try:
                    ag_session = await runner.create_session(session_input)
                    sess["nativeSessionId"] = ag_session.native_session_id
                    turn_context: dict[str, Any] = {
                        "approvalPolicy": ctx.get("approval_policy") or "",
                    }
                    if ctx.get("user_images"):
                        turn_context["images"] = ctx["user_images"]
                    if ctx.get("user_documents"):
                        turn_context["documents"] = ctx["user_documents"]
                    if isinstance(ctx.get("project_tool_scopes"), dict):
                        turn_context["projectToolScopes"] = copy.deepcopy(ctx["project_tool_scopes"])
                    _attach_sop_resolvers(turn_context, ctx)
                    async for evt in ag_session.run_turn(
                        TurnInput(prompt=ctx["user_text"], context=turn_context)
                    ):
                        # 每个事件到达即快照 SOP 命中：GeneratorExit 在 yield 点打断时也能带上脚注。
                        _capture_sop_hit(state, ag_session)
                        if evt.type == "text.delta":
                            c_delta = str(evt.data.get("delta") or evt.data.get("text") or "")
                            if c_delta:
                                pending_text_parts.append(c_delta)
                                yield {"type": "delta", "content": c_delta, "thinking": ""}
                        elif evt.type == "thinking.delta":
                            t_delta = str(evt.data.get("delta") or evt.data.get("text") or "")
                            if t_delta:
                                thinking_parts.append(t_delta)
                                self._append_activity_thinking(activity_steps, t_delta)
                                yield {"type": "delta", "content": "", "thinking": t_delta}
                        elif evt.type == "model.queued":
                            # 回合在模型并发闸门前排队：把「前面还有几轮」下发给气泡显示排队，不进正文、
                            # 不落库。旧消费方对新 SSE 类型安全忽略。
                            turn_queued = True
                            yield {
                                "type": "queued",
                                "ahead": max(0, int(evt.data.get("ahead") or 0)),
                            }
                        elif evt.type == "turn.started" and turn_queued:
                            # 轮到了：turn.started 紧跟在闸门放行之后发出，排队到此为止——气泡回到
                            # 「正在生成」，不必等到模型的第一个字。
                            turn_queued = False
                            yield {"type": "queued", "ahead": None}
                        elif evt.type == "tool.call":
                            self._finalize_pending_activity_text(activity_steps, pending_text_parts)
                            card = self._upsert_tool_card(
                                executed_cards, self._build_running_tool_card(evt.data)
                            )
                            self._record_activity_tool_step(activity_steps, card)
                            if self._is_delegated_call_event(evt.data):
                                yield {"type": "tool_call", "toolCall": card}
                            else:
                                # 普通工具开始执行：独立事件让前端把运行中卡片按真实顺序放进行步骤，
                                # 不改变 tool_call（结果卡）事件计数口径。
                                yield {"type": "tool_started", "toolCall": card}
                        elif evt.type == "tool.progress":
                            # 工具执行期进度：下发给前端挂到运行中的工具卡上（同一张卡只留最新一条），
                            # 不进正文、不计工具数；旧消费方对新 SSE 类型安全忽略。
                            self._finalize_pending_activity_text(activity_steps, pending_text_parts)
                            card = self._upsert_tool_card(
                                executed_cards, self._build_tool_progress_card(evt.data)
                            )
                            self._record_activity_tool_step(activity_steps, card)
                            yield {
                                "type": "tool_progress",
                                "text": str(evt.data.get("text") or ""),
                                "toolCallId": str(evt.data.get("toolCallId") or ""),
                                "toolCall": card,
                            }
                        elif evt.type == "tool.result":
                            self._finalize_pending_activity_text(activity_steps, pending_text_parts)
                            card = self._upsert_tool_card(
                                executed_cards, self._build_tool_card_from_result(evt.data)
                            )
                            self._record_activity_tool_step(activity_steps, card)
                            completed_tool_count += 1
                            yield {"type": "tool_call", "toolCall": card}
                        elif evt.type == "approval.requested":
                            self._finalize_pending_activity_text(activity_steps, pending_text_parts)
                            has_pending_approval = True
                            card = self._upsert_tool_card(
                                executed_cards, self._build_pending_approval_card(evt.data)
                            )
                            self._record_activity_tool_step(activity_steps, card)
                            apr_payload = dict(evt.data)
                            apr_payload.setdefault("serverNow", card["serverNow"])
                            yield {"type": "tool_call", "toolCall": card}
                            yield {
                                "type": "approval_requested",
                                "approval": apr_payload,
                                "toolCall": card,
                            }
                        elif evt.type == "usage":
                            usage_payload = self._build_live_usage_sse_payload(
                                sess,
                                evt.data,
                                model_cfg=model_cfg,
                                model=target_model_id or None,
                                ai_gateway=ai_gateway,
                                project_policy=ctx.get("project_policy"),
                                project_models=ctx.get("project_models"),
                            )
                            in_t = usage_payload["inputTokens"]
                            out_t = usage_payload["outputTokens"]
                            cr_t = usage_payload["cacheReadTokens"]
                            cw_t = usage_payload["cacheWriteTokens"]
                            step_t = usage_payload["totalTokens"]
                            input_tokens += in_t
                            output_tokens += out_t
                            cache_read_tokens += cr_t
                            cache_write_tokens += cw_t
                            total_tokens += step_t
                            state["input_tokens"] = input_tokens
                            state["output_tokens"] = output_tokens
                            state["cache_read_tokens"] = cache_read_tokens
                            state["cache_write_tokens"] = cache_write_tokens
                            state["reply_tokens"] = total_tokens
                            state["real_llm"] = True
                            yield {"type": "usage", "usage": usage_payload}
                        elif evt.type == "error":
                            error_msg = str(
                                evt.data.get("message") or evt.data.get("code") or "执行异常"
                            )
                        elif evt.type == "turn.finished":
                            # 自动停止（步数到顶 / 模型中途出错 / WHTEST-1050 回合总时长兜底）：
                            # 回合没有完整结束，按「已停止」收敛本轮并记下原因。
                            finished_status = str(
                                getattr(evt.data.get("status"), "value", evt.data.get("status")) or ""
                            ).strip()
                            stop = resolve_turn_stop_reason(
                                evt.data.get("status"),
                                evt.data,
                                has_output=bool(
                                    "".join(pending_text_parts).strip()
                                    or "".join(content_parts).strip()
                                    or executed_cards
                                ),
                                error_message=error_msg,
                                fallback_max_iters=turn_max_iters,
                            )
                            if stop is not None:
                                stop_reason, stop_detail = stop
                                timed_out = stop_reason == STOP_REASON_TIMEOUT
                            elif finished_status == "interrupted":
                                # 回合被取消（用户显式停止 / 进程关停，WHTEST-994）：取消落在 AgentScope 内部时会被
                                # 它吸收、以 interrupted 收尾——这一轮并没有完整结束，按用户停止落「已停止」
                                # （不带 stopReason），与在输出点被打断同一口径；不能当成一条完整回复。
                                interrupted = True
                except Exception as exc:  # noqa: BLE001 - 流式回合异常收敛为错误消息输出
                    error_msg = str(exc)
                finally:
                    # 取消（CancelledError）在任意 await 点抛出时 finally 仍会执行：
                    # 这里再快照一次，覆盖「命中已记录但事件尚未吐出」的中断窗口。
                    _capture_sop_hit(state, ag_session)
                    ctx["history"] = []
                    if not has_pending_approval:
                        session_input.metadata.pop("history", None)
                        close_fn = getattr(ag_session, "close", None)
                        if callable(close_fn):
                            try:
                                await close_fn()
                            except Exception as close_exc:  # noqa: BLE001 - 会话关闭异常不得污染已完成的对话响应
                                logger.warning(
                                    "关闭流式对话运行时会话异常，已忽略（session_id=%s, tenant_id=%s, err=%s）",
                                    sid or str(ctx.get("sess", {}).get("id") or ""),
                                    tenant_id or "t-1",
                                    type(close_exc).__name__,
                                )

                if (
                    error_msg
                    and not ("".join(pending_text_parts).strip() or "".join(content_parts).strip())
                    and not executed_cards
                ):
                    if total_tokens > 0:
                        self._accumulate_session_tokens(sess, total_tokens)
                        if ai_gateway is not None and hasattr(ai_gateway, "record_module_call"):
                            ai_gateway.record_module_call(
                                "llm_chat",
                                input_tokens=input_tokens,
                                output_tokens=output_tokens,
                                cache_read_tokens=cache_read_tokens,
                                cache_write_tokens=cache_write_tokens,
                                total_tokens=total_tokens,
                                model_name=sender_name or target_model_id,
                            )
                        state["recorded_usage"] = True
                    err_text = (
                        f"调用大模型「{sender_name}（{target_model_id}）」失败：{error_msg}\n"
                        f"请前往「系统管理 → 模型配置」检查 Base URL（{base_url}）、API Key 与模型 ID 是否正确。"
                    )
                    content_parts = [err_text]
                    thinking_parts = []
                    reply_tokens = 0
                    reply_tag = "调用异常"
                    yield {"type": "delta", "content": err_text, "thinking": ""}
                else:
                    if (
                        has_pending_approval
                        and not ("".join(pending_text_parts).strip() or "".join(content_parts).strip())
                    ):
                        content_parts.append(PENDING_APPROVAL_CONTENT)
                        yield {"type": "delta", "content": PENDING_APPROVAL_CONTENT, "thinking": ""}
                    real_llm = True
                    reply_tokens = max(int(total_tokens or 0), input_tokens + output_tokens)
                    if has_pending_approval:
                        reply_tag = "待审批"
                    elif not reply_tokens:
                        reply_tag = "实时响应"
                    self._accumulate_session_tokens(
                        sess,
                        reply_tokens,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        cache_read_tokens=cache_read_tokens,
                        cache_write_tokens=cache_write_tokens,
                    )
                    if completed_tool_count:
                        sess["stats"]["toolCalls"] = (
                            int(sess["stats"].get("toolCalls", 0) or 0) + completed_tool_count
                        )
                    if ai_gateway is not None and hasattr(ai_gateway, "record_module_call"):
                        ai_gateway.record_module_call(
                            "llm_chat",
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            cache_read_tokens=cache_read_tokens,
                            cache_write_tokens=cache_write_tokens,
                            total_tokens=reply_tokens,
                            model_name=sender_name or target_model_id,
                        )
                    state["recorded_usage"] = True
        else:
            guide_text = (
                "当前尚未配置可用的大模型 API Key。\n"
                "请前往「系统管理 → 模型配置」点击「新建 LLM」或编辑现有模型，填写有效的 Base URL、模型 ID 与 API Key 并保存，即可在此进行真实大模型对话。"
            )
            reply_tokens = 0
            reply_tag = "未配置 API Key"
            step = 4
            for idx in range(0, len(guide_text), step):
                chunk = guide_text[idx : idx + step]
                content_parts.append(chunk)
                yield {"type": "delta", "content": chunk, "thinking": ""}
                await asyncio.sleep(0.015)

        if timed_out and not (
            "".join(pending_text_parts).strip() or "".join(content_parts).strip()
        ):
            timeout_notice = "本轮执行超过最长时限，已自动停止。"
            content_parts.append(timeout_notice)
            yield {"type": "delta", "content": timeout_notice, "thinking": ""}
        state["reply_tokens"] = reply_tokens
        state["real_llm"] = real_llm
        final_content = "".join(pending_text_parts).strip() or "".join(content_parts).strip()
        final_thinking = "".join(thinking_parts).strip() or None
        reply_msg: dict[str, Any] = {
            "id": reply_id,
            "role": "assistant",
            "sender": sender_name,
            "modelId": target_model_id,
            "time": now_str,
            "tokens": reply_tokens,
            "thinking": final_thinking,
            "content": final_content,
            "realLlm": real_llm,
        }
        if real_llm:
            _stamp_sop_reply(
                reply_msg,
                ctx,
                used_sop_id=str(state.get("used_sop_id") or ""),
                used_sop_name=str(state.get("used_sop_name") or ""),
            )
        if executed_cards:
            reply_msg["toolCalls"] = executed_cards
        normalized_steps = self._normalized_activity_steps(activity_steps)
        if normalized_steps:
            reply_msg["activitySteps"] = normalized_steps
        if reply_tag:
            reply_msg["tag"] = reply_tag
        if stop_reason or interrupted:
            # 自动停止（步数到顶 / 模型中途出错 / 超时）与被取消的回合都按停止持久化：保留已生成内容与工具卡，
            # 与用户主动停止同一口径；自动停止另带原因供界面解释，被取消的不带。
            reply_msg["status"] = "stopped"
            reply_msg["tag"] = "已停止"
            if stop_reason:
                reply_msg["stopReason"] = stop_reason
                reply_msg["stopDetail"] = stop_detail
        sess["messages"].append(reply_msg)
        sess["messageCount"] = int(sess["messageCount"]) + 2
        _touch_dt = datetime.now(UTC)
        touch_session_updated(sess, now_dt=_touch_dt)
        promote_session(self._sessions, sess)
        reply_msg["timestamp"] = _touch_dt.isoformat()
        state["finalized"] = True
        needs_title_summary = False
        if (
            real_llm
            and not error_msg
            and not has_pending_approval
            and not stop_reason
            and not interrupted
            and final_content
        ):
            needs_title_summary = self._prepare_pending_title_summary(
                sess,
                user_text=ctx["user_text"] or ("图片对话" if ctx.get("user_images") else ("文档对话" if ctx.get("user_documents") else "")),
                assistant_text=final_content,
                runner=runner,
                ai_gateway=ai_gateway,
                project_policy=ctx.get("project_policy"),
                project_models=ctx.get("project_models"),
            )
        done_user_out = copy.deepcopy(user_msg)
        done_sess_out = copy.deepcopy(sess)
        if want_image_data:
            await asyncio.to_thread(
                hydrate_message_images_in_place,
                self,
                done_user_out,
                tenant_id=eff_tid,
                session_id=sid,
            )
            await asyncio.to_thread(
                hydrate_session_images_in_place,
                self,
                done_sess_out,
                fallback_tenant_id=eff_tid,
            )
        attach_session_turn_index(done_sess_out, sess.get("messages"))
        stamp_session_server_now(done_sess_out)
        yield {
            "type": "done",
            "userMessage": done_user_out,
            "assistantMessage": copy.deepcopy(reply_msg),
            "session": done_sess_out,
            "needsTitleSummary": needs_title_summary,
            "autoCompacted": bool(ctx.get("auto_compacted")),
        }

    def _persist_stopped_reply(self, ctx: dict[str, Any], state: dict[str, Any]) -> None:
        """把被停止的那一轮写回会话，标记 status=stopped / tag「已停止」（WHTEST-1226）。

        停止 / 断连发生在首个输出之前时同样追加一条空的已停止回复：此前这种回合直接早退、只留下用户
        提问，刷新后看不出是「已停止」还是「丢答」。空回复不进模型历史（历史只收有正文 / 图片的
        消息），会话列表摘要取的仍是用户提问，不会显示成一条空回复。
        """
        if state.get("finalized"):
            return
        state["finalized"] = True
        content = (
            "".join(state.get("pending_text_parts") or []).strip()
            or "".join(state.get("content_parts") or []).strip()
        )
        thinking = "".join(state.get("thinking_parts") or []).strip() or None
        cards = list(state.get("cards") or [])
        reply_tokens = safe_nonneg_int(state.get("reply_tokens"))
        sess = ctx["sess"]
        if (state.get("real_llm") or reply_tokens > 0) and not state.get("recorded_usage"):
            in_stopped = safe_nonneg_int(state.get("input_tokens"))
            out_stopped = safe_nonneg_int(state.get("output_tokens"))
            cr_stopped = safe_nonneg_int(state.get("cache_read_tokens"))
            cw_stopped = safe_nonneg_int(state.get("cache_write_tokens"))
            reply_tokens = max(reply_tokens, in_stopped + out_stopped)
            if reply_tokens > 0:
                self._accumulate_session_tokens(
                    sess,
                    reply_tokens,
                    input_tokens=in_stopped,
                    output_tokens=out_stopped,
                    cache_read_tokens=cr_stopped,
                    cache_write_tokens=cw_stopped,
                )
            ai_gateway = state.get("ai_gateway")
            if ai_gateway is not None and hasattr(ai_gateway, "record_module_call"):
                ai_gateway.record_module_call(
                    "llm_chat",
                    input_tokens=in_stopped,
                    output_tokens=out_stopped,
                    cache_read_tokens=cr_stopped,
                    cache_write_tokens=cw_stopped,
                    total_tokens=reply_tokens,
                    model_name=str(ctx.get("sender_name") or ctx.get("target_model_id") or "").strip(),
                )
            state["recorded_usage"] = True
        reply_msg: dict[str, Any] = {
            # 回合尚未进入 _stream_turn（图片水合途中被断开）时 state 里还没有 reply_id，
            # 回落到准备阶段为本轮预留的回复 id，与随后落盘的用户提问保持同一轮次编号。
            "id": str(
                state.get("reply_id")
                or ctx.get("reply_id")
                or f"msg-{len(sess['messages']) + 1:03d}"
            ),
            "role": "assistant",
            "sender": str(ctx.get("sender_name") or "系统助手"),
            "modelId": str(ctx.get("target_model_id") or ""),
            "time": str(ctx.get("now_str") or _message_now_str(ctx.get("tz_offset_minutes"))),
            "tokens": reply_tokens,
            "thinking": thinking,
            "content": content,
            "realLlm": bool(state.get("real_llm")),
            "status": "stopped",
            "tag": "已停止",
        }
        _stamp_sop_reply(
            reply_msg,
            ctx,
            used_sop_id=str(state.get("used_sop_id") or ""),
            used_sop_name=str(state.get("used_sop_name") or ""),
        )
        if cards:
            reply_msg["toolCalls"] = cards
        stopped_steps = self._normalized_activity_steps(
            list(state.get("activity_steps") or [])
        )
        if stopped_steps:
            reply_msg["activitySteps"] = stopped_steps
        sess["messages"].append(reply_msg)
        sess["messageCount"] = int(sess["messageCount"]) + 2
        _touch_dt = datetime.now(UTC)
        touch_session_updated(sess, now_dt=_touch_dt)
        promote_session(self._sessions, sess)
        reply_msg["timestamp"] = _touch_dt.isoformat()
