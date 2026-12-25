"""项目私有自定义模型（``/api/v1/projects/{project_id}/models``）的服务规则与加解密。

本模块是 :class:`CoreProjectConfigService` 的项目模型这一面（mixin）：
- 严格归属 ``(tenant_id, project_id)``，绝不写入平台全局模型池 ``ai_gateway._models``，不进 L1 pickle 快照。
- 敏感凭据（``apiKey``、``customHeaders``）经 :class:`SecretBox` AES-256-GCM 加密后整体存入
  ``credentials_enc`` 一列（AAD 绑定 ``project-model:<tenant_id>:<project_id>:<model_id>``）；
  ``config_json`` 绝不出现明文凭据；对外列表 / 保存响应统一经 ``_serialize_model_record`` 脱敏。
- 同项目内名称不分大小写唯一（409 ``model_name_conflict``），单项目上限 50 个（400 ``project_model_limit_reached``）。
- 探活（测试连接 / 拉取远端模型列表）复用网关同一套协议与 HTTP 探测实现，但在继承已存凭据时只查本项目表、
  且强制复核 ``_same_model_endpoint``，绝不跨项目或跨地址透传凭据。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from wharttest_contracts import ServiceError

from ..ai_gateway.common import (
    _DEFAULT_MAX_OUTPUT_TOKENS,
    _MAX_MODEL_CONCURRENCY,
    _MAX_MODEL_SYSTEM_PROMPT_CHARS,
    _MAX_MODEL_TIMEOUT_SECONDS,
    _MAX_OUTPUT_TOKENS_CEILING,
    _MIN_MODEL_CONCURRENCY,
    _MIN_MODEL_TIMEOUT_SECONDS,
    PROVIDER_REASONING_PRESETS,
    _normalize_model_custom_headers,
    _parse_model_float,
    _parse_model_int,
    _parse_model_max_iters,
    _parse_model_token_int,
    _same_model_endpoint,
    _serialize_model_record,
    clamp_model_max_output,
    parse_context_window_tokens,
)
from .secretbox import SecretBox, SecretUndecryptable, model_credentials_aad
from .service_base import (
    _F_NAME,
    Actor,
    Recheck,
    _fail,
    _guarded,
    _Lifecycle,
    _object,
    _Pending,
    _row_id,
    _settled,
    _text,
)
from .store import ConfigStore

logger = logging.getLogger("wharttest.project_config.models")

MODEL_ID_PREFIX = "pmdl-"
MAX_PROJECT_MODELS = 50
_MAX_PROVIDER_CHARS = 64
_MAX_MODEL_ID_CHARS = 200
_MAX_BASE_URL_CHARS = 1024
_MAX_CONTEXT_WINDOW_CHARS = 32
_MAX_REASONING_LEVELS = 16


def _sort_models(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """项目自定义模型的统一顺序：按创建时间升序，并列按 id。"""
    return sorted(rows, key=lambda row: (row["created_at"], row["id"]))


def _load_config_json(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw else {}
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _encrypt_credentials(
    secret_box: SecretBox,
    *,
    tenant_id: str,
    project_id: str,
    model_id: str,
    api_key: str,
    custom_headers: dict[str, str],
) -> str:
    if not api_key and not custom_headers:
        return ""
    payload = json.dumps(
        {"apiKey": api_key, "customHeaders": custom_headers},
        ensure_ascii=False,
    )
    return secret_box.encrypt(
        payload,
        aad=model_credentials_aad(tenant_id, project_id, model_id),
    )


def _decrypt_credentials(
    secret_box: SecretBox,
    *,
    tenant_id: str,
    project_id: str,
    model_id: str,
    cipher: str,
) -> tuple[str, dict[str, str]]:
    if not cipher:
        return "", {}
    raw = secret_box.decrypt(
        cipher,
        aad=model_credentials_aad(tenant_id, project_id, model_id),
    )
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise SecretUndecryptable("模型凭据密文格式损坏") from exc
    if not isinstance(parsed, dict):
        raise SecretUndecryptable("模型凭据密文结构损坏")
    api_key = str(parsed.get("apiKey") or "")
    raw_headers = parsed.get("customHeaders")
    custom_headers = (
        {str(k): str(v) for k, v in raw_headers.items() if str(k).strip() and str(v)}
        if isinstance(raw_headers, dict)
        else {}
    )
    return api_key, custom_headers


def _clean_short_text(value: Any, *, max_len: int, field: str, message: str, required: bool = False) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise ServiceError("invalid_model_param", message, data={"field": field}, http_status=400)
    if required and not text:
        raise ServiceError("invalid_model_param", message, data={"field": field}, http_status=400)
    if len(text) > max_len or any(not ch.isprintable() for ch in text):
        raise ServiceError("invalid_model_param", message, data={"field": field}, http_status=400)
    return text


def _normalize_reasoning_levels(raw: Any, fallback: list[str]) -> list[str]:
    if raw is None:
        return list(fallback)
    if not isinstance(raw, list):
        raise ServiceError("invalid_model_param", "推理深度档位必须为字符串列表", http_status=400)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        val = str(item or "").strip()
        if not val or len(val) > 32 or any(not ch.isprintable() for ch in val):
            continue
        if val not in seen:
            seen.add(val)
            out.append(val)
    if len(out) > _MAX_REASONING_LEVELS:
        raise ServiceError("invalid_model_param", "推理深度档位数量过多", http_status=400)
    return out


def _build_validated_model(
    payload: dict[str, Any],
    *,
    model_id: str,
    project_id: str,
    existing_cfg: dict[str, Any] | None = None,
    existing_name: str | None = None,
    existing_type: str | None = None,
    existing_enabled: bool = True,
    existing_api_key: str = "",
    existing_headers: dict[str, str] | None = None,
    available_fallbacks: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, str, int, dict[str, Any], str, dict[str, str]]:
    """校验并组装项目私有模型记录，返回 (name, model_type, enabled_int, config_dict, api_key, custom_headers)。"""
    prev = existing_cfg or {}

    if "name" in payload or existing_name is None:
        name = _text(payload.get("name"), _F_NAME, required=True)
    else:
        name = existing_name

    provider = _clean_short_text(
        payload.get("provider") if "provider" in payload else prev.get("provider", "DeepSeek"),
        max_len=_MAX_PROVIDER_CHARS,
        field="provider",
        message="服务商名称必填且不超过 64 个字符",
        required=True,
    )
    preset = PROVIDER_REASONING_PRESETS.get(provider, PROVIDER_REASONING_PRESETS["DeepSeek"])

    vendor = _clean_short_text(
        payload.get("vendor") if "vendor" in payload else prev.get("vendor", provider.lower()),
        max_len=_MAX_PROVIDER_CHARS,
        field="vendor",
        message="协议标识不合法",
    ) or provider.lower()

    upstream_model_id = _clean_short_text(
        payload.get("modelId") if "modelId" in payload else prev.get("modelId", preset["defaultModelId"]),
        max_len=_MAX_MODEL_ID_CHARS,
        field="modelId",
        message="模型 ID 必填且不超过 200 个字符",
        required=True,
    )

    base_url = _clean_short_text(
        payload.get("baseUrl") if "baseUrl" in payload else prev.get("baseUrl", preset["baseUrl"]),
        max_len=_MAX_BASE_URL_CHARS,
        field="baseUrl",
        message="Base URL 必填且必须以 http:// 或 https:// 开头",
        required=True,
    )
    if not base_url.startswith(("http://", "https://")):
        raise ServiceError(
            "invalid_base_url",
            "Base URL 必须以 http:// 或 https:// 开头",
            data={"field": "baseUrl"},
            http_status=400,
        )

    model_type = str(
        payload.get("modelType") if "modelType" in payload else (existing_type or prev.get("modelType") or "chat")
    ).strip()
    if model_type not in {"chat", "embedding"}:
        raise ServiceError(
            "invalid_model_type",
            "模型类型仅支持对话模型（chat）或向量模型（embedding）",
            http_status=400,
        )

    context_window = _clean_short_text(
        payload.get("contextWindow")
        if "contextWindow" in payload
        else prev.get("contextWindow", preset.get("contextWindow", "128K")),
        max_len=_MAX_CONTEXT_WINDOW_CHARS,
        field="contextWindow",
        message="上下文窗口格式不合法",
    ) or str(preset.get("contextWindow", "128K"))

    if model_type == "embedding":
        levels = _normalize_reasoning_levels(
            payload.get("reasoningLevels") if "reasoningLevels" in payload else prev.get("reasoningLevels"),
            [],
        )
        raw_def = payload.get("defaultReasoningLevel") if "defaultReasoningLevel" in payload else prev.get("defaultReasoningLevel")
        default_level = str(raw_def).strip() or None if raw_def is not None else None
        if levels and default_level not in levels:
            default_level = levels[0]
        elif not levels:
            default_level = None
    else:
        levels = _normalize_reasoning_levels(
            payload.get("reasoningLevels") if "reasoningLevels" in payload else prev.get("reasoningLevels"),
            list(preset["levels"]),
        )
        raw_def = (
            payload.get("defaultReasoningLevel")
            if "defaultReasoningLevel" in payload
            else prev.get("defaultReasoningLevel", preset["defaultLevel"])
        )
        default_level = str(raw_def).strip() if raw_def is not None else ""
        if levels and default_level not in levels:
            default_level = levels[0]
        elif not levels:
            default_level = None

    temperature = _parse_model_float(
        payload.get("temperature") if "temperature" in payload else prev.get("temperature", 0.3),
        0.3,
        field_label="温度（Temperature）",
        min_val=0.0,
        max_val=2.0,
    )
    top_p = _parse_model_float(
        payload.get("topP") if "topP" in payload else prev.get("topP", 0.95),
        0.95,
        field_label="Top-P",
        min_val=0.0,
        max_val=1.0,
        exclusive_min=True,
    )
    context_tokens = parse_context_window_tokens(context_window)
    default_max_output = int(preset.get("defaultMaxOutput", _DEFAULT_MAX_OUTPUT_TOKENS))
    if context_tokens is not None:
        default_max_output = min(default_max_output, context_tokens)
    explicit_max_output = "maxOutput" in payload and payload.get("maxOutput") not in (None, "")
    max_output = _parse_model_token_int(
        payload.get("maxOutput") if "maxOutput" in payload else prev.get("maxOutput", default_max_output),
        default_max_output,
        field_label="最大输出 Token",
        min_val=1,
        max_val=_MAX_OUTPUT_TOKENS_CEILING,
    )
    if model_type == "chat":
        if not explicit_max_output:
            max_output = clamp_model_max_output(max_output, context_window=context_window)
        elif context_tokens is not None and max_output > context_tokens:
            raise ServiceError(
                "invalid_model_param",
                f"最大输出 Token（{max_output}）不能超过上下文窗口（{context_window}）",
                http_status=400,
            )

    timeout = _parse_model_int(
        payload.get("timeout") if "timeout" in payload else prev.get("timeout", 300),
        300,
        field_label="超时时间（秒）",
        min_val=_MIN_MODEL_TIMEOUT_SECONDS,
        max_val=_MAX_MODEL_TIMEOUT_SECONDS,
    )
    concurrency = _parse_model_int(
        payload.get("concurrency") if "concurrency" in payload else prev.get("concurrency", 8),
        8,
        field_label="并发上限",
        min_val=_MIN_MODEL_CONCURRENCY,
        max_val=_MAX_MODEL_CONCURRENCY,
    )
    # 每轮最大步数：与平台模型池同一套校验；留空（None）即沿用对话侧缺省 MAX_AGENT_ITERS。
    max_iters = _parse_model_max_iters(payload.get("maxIters") if "maxIters" in payload else prev.get("maxIters"))

    raw_prompt = payload.get("systemPrompt", prev.get("systemPrompt", ""))
    system_prompt = "" if raw_prompt is None else str(raw_prompt)
    if len(system_prompt) > _MAX_MODEL_SYSTEM_PROMPT_CHARS:
        raise ServiceError(
            "invalid_model_param",
            f"系统提示词长度不能超过 {_MAX_MODEL_SYSTEM_PROMPT_CHARS} 字符",
            http_status=400,
        )

    fallback_enabled = bool(payload.get("fallbackEnabled", prev.get("fallbackEnabled", False)))
    raw_fallback = payload.get("fallbackModel", prev.get("fallbackModel"))
    fallback_model = str(raw_fallback).strip() or None if isinstance(raw_fallback, str) else None
    if fallback_enabled:
        if not fallback_model:
            raise ServiceError("invalid_fallback_model", "启用失败降级时必须选择备用模型", http_status=400)
        if fallback_model == model_id:
            raise ServiceError("invalid_fallback_model", "备用降级模型不能指向当前模型自身", http_status=400)
        fb_target = (available_fallbacks or {}).get(fallback_model)
        if fb_target is None:
            raise ServiceError("invalid_fallback_model", "所选备用降级模型不存在或不可用于当前项目", http_status=400)
        if str(fb_target.get("modelType") or "chat") != model_type:
            raise ServiceError("invalid_fallback_model", "备用降级模型必须与当前模型类型一致", http_status=400)
        if not bool(fb_target.get("enabled", True)):
            raise ServiceError(
                "invalid_fallback_model",
                "所选备用降级模型已停用，请选择已启用的模型或关闭失败降级",
                http_status=400,
            )
    elif fallback_model == model_id:
        fallback_model = None

    raw_headers = payload["customHeaders"] if "customHeaders" in payload else None
    custom_headers = _normalize_model_custom_headers(raw_headers, existing_headers)

    supports_vision = bool(payload.get("supportsVision", prev.get("supportsVision", False)))
    default_supports_tools = model_type != "embedding"
    supports_tools = bool(payload.get("supportsTools", prev.get("supportsTools", default_supports_tools)))
    stream = bool(payload.get("stream", prev.get("stream", True)))
    enabled = bool(payload.get("enabled", existing_enabled))

    raw_api_key_in = payload.get("apiKey") if "apiKey" in payload else payload.get("api_key")
    if raw_api_key_in is not None and not isinstance(raw_api_key_in, str):
        raise ServiceError("invalid_model_param", "API Key 必须为字符串", data={"field": "apiKey"}, http_status=400)
    raw_api_key = str(raw_api_key_in or "").strip()
    if raw_api_key and any(ch in raw_api_key for ch in ("\r", "\n", "\x00")):
        raise ServiceError("invalid_model_param", "API Key 包含非法控制字符", data={"field": "apiKey"}, http_status=400)
    effective_api_key = raw_api_key or existing_api_key

    config = {
        "provider": provider,
        "vendor": vendor,
        "modelId": upstream_model_id,
        "baseUrl": base_url,
        "contextWindow": context_window,
        "reasoningLevels": levels,
        "defaultReasoningLevel": default_level,
        "temperature": temperature,
        "topP": top_p,
        "maxOutput": max_output,
        "timeout": timeout,
        "concurrency": concurrency,
        "maxIters": max_iters,
        "stream": stream,
        "fallbackEnabled": fallback_enabled,
        "fallbackModel": fallback_model,
        "systemPrompt": system_prompt,
        "supportsVision": supports_vision,
        "supportsTools": supports_tools,
        "scope": "project",
        "projectId": project_id,
    }
    return name, model_type, 1 if enabled else 0, config, effective_api_key, custom_headers


def _row_to_runtime_record(
    row: dict[str, Any],
    *,
    api_key: str,
    custom_headers: dict[str, str],
    undecryptable: bool = False,
) -> dict[str, Any]:
    cfg = _load_config_json(row.get("config_json"))
    record: dict[str, Any] = {
        **cfg,
        "id": row["id"],
        "name": row["name"],
        "modelType": row.get("model_type") or cfg.get("modelType") or "chat",
        "enabled": bool(row.get("enabled", 1)),
        "isDefault": False,
        "scope": "project",
        "projectId": row["project_id"],
        "apiKey": api_key,
        "customHeaders": custom_headers,
        "createdBy": row.get("created_by") or "",
        "createdByName": row.get("created_by_name") or "",
        "createdAt": row.get("created_at") or "",
        "updatedBy": row.get("updated_by") or "",
        "updatedByName": row.get("updated_by_name") or "",
        "updatedAt": row.get("updated_at") or "",
    }
    if undecryptable:
        record["undecryptable"] = True
    return record


def _serialize_project_model_row(
    row: dict[str, Any],
    *,
    secret_box: SecretBox,
    tenant_id: str,
    project_id: str,
) -> dict[str, Any]:
    cipher = str(row.get("credentials_enc") or "")
    undecryptable = False
    api_key = ""
    custom_headers: dict[str, str] = {}
    if cipher:
        try:
            api_key, custom_headers = _decrypt_credentials(
                secret_box,
                tenant_id=tenant_id,
                project_id=project_id,
                model_id=row["id"],
                cipher=cipher,
            )
        except SecretUndecryptable:
            undecryptable = True
    runtime_rec = _row_to_runtime_record(
        row,
        api_key=api_key,
        custom_headers=custom_headers,
        undecryptable=undecryptable,
    )
    out = _serialize_model_record(runtime_rec)
    out["scope"] = "project"
    out["projectId"] = project_id
    if undecryptable:
        out["hasApiKey"] = True
        out["apiKeyMasked"] = "****"
        out["undecryptable"] = True
    return out


class _ModelsMixin:
    """项目私有自定义模型（``/api/v1/projects/{project_id}/models``）的公开方法。"""

    _store: ConfigStore
    _secret_box: SecretBox
    _lifecycle: _Lifecycle
    _io: Callable[..., Any]
    _commit: Callable[..., Any]
    _stamp: Callable[[], str]

    def _collect_fallbacks(
        self,
        project_rows: list[dict[str, Any]],
        platform_models: dict[str, dict[str, Any]] | None,
    ) -> dict[str, dict[str, Any]]:
        pool: dict[str, dict[str, Any]] = {}
        for mid, rec in (platform_models or {}).items():
            if isinstance(rec, dict):
                pool[str(mid)] = rec
        for row in project_rows:
            pool[str(row["id"])] = {
                "id": row["id"],
                "modelType": row.get("model_type") or "chat",
                "enabled": bool(row.get("enabled", 1)),
            }
        return pool

    @_guarded
    @_settled
    async def list_project_models(self, tenant_id: str, project_id: str) -> list[dict[str, Any]]:
        """返回本项目的所有自定义模型（已脱敏，不含明文 API Key / 请求头值）。"""
        rows = _sort_models(await self._io(self._store.list_models, tenant_id, project_id))

        def _serialize_all() -> list[dict[str, Any]]:
            return [
                _serialize_project_model_row(
                    row,
                    secret_box=self._secret_box,
                    tenant_id=tenant_id,
                    project_id=project_id,
                )
                for row in rows
            ]

        if any(row.get("credentials_enc") for row in rows):
            return await self._io(_serialize_all)
        return _serialize_all()

    @_guarded
    @_settled
    async def list_project_models_runtime(self, tenant_id: str, project_id: str) -> list[dict[str, Any]]:
        """返回本项目的运行时模型配置（含解密后的凭据，仅供服务端网关解析与执行层使用，严禁直接返回给客户端）。"""
        rows = _sort_models(await self._io(self._store.list_models, tenant_id, project_id))
        if not rows:
            return []

        def _decrypt_all() -> list[dict[str, Any]]:
            items: list[dict[str, Any]] = []
            for row in rows:
                cipher = str(row.get("credentials_enc") or "")
                api_key = ""
                custom_headers: dict[str, str] = {}
                undecryptable = False
                if cipher:
                    try:
                        api_key, custom_headers = _decrypt_credentials(
                            self._secret_box,
                            tenant_id=tenant_id,
                            project_id=project_id,
                            model_id=row["id"],
                            cipher=cipher,
                        )
                    except SecretUndecryptable:
                        logger.warning(
                            "项目模型凭据无法解密（tenant=%s project=%s model=%s）",
                            tenant_id,
                            project_id,
                            row["id"],
                        )
                        undecryptable = True
                items.append(
                    _row_to_runtime_record(
                        row,
                        api_key=api_key,
                        custom_headers=custom_headers,
                        undecryptable=undecryptable,
                    )
                )
            return items

        if any(row.get("credentials_enc") for row in rows):
            return await self._io(_decrypt_all)
        return _decrypt_all()

    @_guarded
    @_settled
    async def create_project_model(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        body: Any,
        *,
        recheck: Recheck,
        platform_models: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """新增一条项目私有自定义模型，凭据 AES-256-GCM 加密后直写 PG 表。"""
        payload = _object(body)
        pending: _Pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            model_id = f"{MODEL_ID_PREFIX}{uuid4().hex[:12]}"

            async def _write() -> dict[str, Any]:
                current_rows = await self._io(self._store.list_models, tenant_id, project_id)
                fallbacks = self._collect_fallbacks(current_rows, platform_models)
                name, model_type, enabled_int, config, api_key, custom_headers = _build_validated_model(
                    payload,
                    model_id=model_id,
                    project_id=project_id,
                    available_fallbacks=fallbacks,
                )
                credentials_enc = await self._io(
                    _encrypt_credentials,
                    self._secret_box,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    model_id=model_id,
                    api_key=api_key,
                    custom_headers=custom_headers,
                )
                now = self._stamp()
                row = await self._io(
                    self._store.insert_model,
                    {
                        "id": model_id,
                        "tenant_id": tenant_id,
                        "project_id": project_id,
                        "name": name,
                        "model_type": model_type,
                        "enabled": enabled_int,
                        "config_json": json.dumps(config, ensure_ascii=False),
                        "credentials_enc": credentials_enc,
                        "created_by": actor[0],
                        "created_by_name": actor[1],
                        "created_at": now,
                        "updated_by": actor[0],
                        "updated_by_name": actor[1],
                        "updated_at": now,
                    },
                )
                runtime_rec = _row_to_runtime_record(row, api_key=api_key, custom_headers=custom_headers)
                out = _serialize_model_record(runtime_rec)
                out["scope"] = "project"
                out["projectId"] = project_id
                return out

            return await self._commit(
                pending,
                recheck,
                _write,
                limit=("models", MAX_PROJECT_MODELS, "project_model_limit_reached"),
            )
        finally:
            self._lifecycle.end(pending)

    @_guarded
    @_settled
    async def update_project_model(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        model_id: str,
        body: Any,
        *,
        recheck: Recheck,
        platform_models: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """更新本项目内指定自定义模型（支持部分更新与启停切换，凭据留空沿用已存密文）。"""
        mid = _row_id(model_id, "model_not_found")
        payload = _object(body)
        pending: _Pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            async def _write() -> dict[str, Any]:
                current_rows = await self._io(self._store.list_models, tenant_id, project_id)
                existing = next((r for r in current_rows if r["id"] == mid), None)
                if existing is None:
                    raise _fail("model_not_found", http_status=404)
                existing_cfg = _load_config_json(existing.get("config_json"))
                cipher = str(existing.get("credentials_enc") or "")
                existing_api_key = ""
                existing_headers: dict[str, str] = {}
                if cipher:
                    try:
                        existing_api_key, existing_headers = await self._io(
                            _decrypt_credentials,
                            self._secret_box,
                            tenant_id=tenant_id,
                            project_id=project_id,
                            model_id=mid,
                            cipher=cipher,
                        )
                    except SecretUndecryptable:
                        # 主密钥不匹配时：若调用方重新提供了新 API Key 则允许覆盖修复，否则拒绝静默丢失密钥。
                        incoming_key = str(payload.get("apiKey") or payload.get("api_key") or "").strip()
                        if not incoming_key:
                            raise _fail("secret_undecryptable", http_status=503) from None

                fallbacks = self._collect_fallbacks(current_rows, platform_models)
                name, model_type, enabled_int, config, api_key, custom_headers = _build_validated_model(
                    payload,
                    model_id=mid,
                    project_id=project_id,
                    existing_cfg=existing_cfg,
                    existing_name=existing["name"],
                    existing_type=existing.get("model_type") or "chat",
                    existing_enabled=bool(existing.get("enabled", 1)),
                    existing_api_key=existing_api_key,
                    existing_headers=existing_headers,
                    available_fallbacks=fallbacks,
                )
                credentials_enc = await self._io(
                    _encrypt_credentials,
                    self._secret_box,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    model_id=mid,
                    api_key=api_key,
                    custom_headers=custom_headers,
                )
                now = self._stamp()
                updated = await self._io(
                    self._store.update_model,
                    tenant_id,
                    project_id,
                    mid,
                    {
                        "name": name,
                        "model_type": model_type,
                        "enabled": enabled_int,
                        "config_json": json.dumps(config, ensure_ascii=False),
                        "credentials_enc": credentials_enc,
                        "updated_by": actor[0],
                        "updated_by_name": actor[1],
                        "updated_at": now,
                    },
                )
                if updated is None:
                    raise _fail("model_not_found", http_status=404)
                runtime_rec = _row_to_runtime_record(updated, api_key=api_key, custom_headers=custom_headers)
                out = _serialize_model_record(runtime_rec)
                out["scope"] = "project"
                out["projectId"] = project_id
                return out

            return await self._commit(pending, recheck, _write)
        finally:
            self._lifecycle.end(pending)

    @_guarded
    @_settled
    async def delete_project_model(
        self,
        tenant_id: str,
        project_id: str,
        model_id: str,
        *,
        recheck: Recheck,
    ) -> dict[str, Any]:
        """删除本项目内的自定义模型，并清理同项目其他模型对它的降级引用。"""
        mid = _row_id(model_id, "model_not_found")
        pending: _Pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            async def _write() -> dict[str, Any]:
                current_rows = await self._io(self._store.list_models, tenant_id, project_id)
                target = next((r for r in current_rows if r["id"] == mid), None)
                if target is None:
                    raise _fail("model_not_found", http_status=404)
                deleted = await self._io(self._store.delete_model, tenant_id, project_id, mid)
                if not deleted:
                    raise _fail("model_not_found", http_status=404)
                for other in current_rows:
                    if other["id"] == mid:
                        continue
                    other_cfg = _load_config_json(other.get("config_json"))
                    if str(other_cfg.get("fallbackModel") or "").strip() == mid:
                        other_cfg["fallbackModel"] = None
                        other_cfg["fallbackEnabled"] = False
                        await self._io(
                            self._store.update_model,
                            tenant_id,
                            project_id,
                            other["id"],
                            {
                                "config_json": json.dumps(other_cfg, ensure_ascii=False),
                                "updated_at": self._stamp(),
                            },
                        )
                return {
                    "deleted": mid,
                    "name": target["name"],
                    "modelType": target.get("model_type") or "chat",
                    "remainingTotal": len(current_rows) - 1,
                }

            return await self._commit(pending, recheck, _write)
        finally:
            self._lifecycle.end(pending)

    async def _resolve_probe_payload(
        self,
        tenant_id: str,
        project_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """构造探活字典：绝不带全局 id；若指定本项目已存模型 id 且端点一致，才继承已存凭据。"""
        probe = dict(payload)
        existing_id = str(probe.pop("id", "") or "").strip()
        base_url = str(probe.get("baseUrl") or "").strip()
        saved_api_key = ""
        saved_headers: dict[str, str] | None = None
        if existing_id and existing_id.isprintable():
            row = await self._io(self._store.get_model, tenant_id, project_id, existing_id)
            if row is not None:
                saved_cfg = _load_config_json(row.get("config_json"))
                if _same_model_endpoint(str(saved_cfg.get("baseUrl") or ""), base_url):
                    cipher = str(row.get("credentials_enc") or "")
                    if cipher:
                        try:
                            saved_api_key, saved_headers = await self._io(
                                _decrypt_credentials,
                                self._secret_box,
                                tenant_id=tenant_id,
                                project_id=project_id,
                                model_id=row["id"],
                                cipher=cipher,
                            )
                        except SecretUndecryptable:
                            raise _fail("secret_undecryptable", http_status=503) from None

        if not str(probe.get("apiKey") or "").strip() and saved_api_key:
            probe["apiKey"] = saved_api_key

        if "customHeaders" in probe:
            probe["customHeaders"] = _normalize_model_custom_headers(
                probe.get("customHeaders"),
                saved_headers,
                allow_empty_new=True,
            )
        elif saved_headers:
            probe["customHeaders"] = dict(saved_headers)

        return probe

    @_guarded
    @_settled
    async def test_project_model(
        self,
        tenant_id: str,
        project_id: str,
        model_id: str,
        *,
        probe_fn: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """测试本项目已保存模型的连通性（凭据仅从本项目行解密）。"""
        mid = _row_id(model_id, "model_not_found")
        row = await self._io(self._store.get_model, tenant_id, project_id, mid)
        if row is None:
            raise _fail("model_not_found", http_status=404)
        cipher = str(row.get("credentials_enc") or "")
        api_key = ""
        custom_headers: dict[str, str] = {}
        if cipher:
            try:
                api_key, custom_headers = await self._io(
                    _decrypt_credentials,
                    self._secret_box,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    model_id=mid,
                    cipher=cipher,
                )
            except SecretUndecryptable:
                raise _fail("secret_undecryptable", http_status=503) from None
        rec = _row_to_runtime_record(row, api_key=api_key, custom_headers=custom_headers)
        rec.pop("id", None)  # 探活函数按字典直测，绝不回查全局模型池
        return await asyncio.to_thread(probe_fn, rec)

    @_guarded
    @_settled
    async def test_project_model_draft(
        self,
        tenant_id: str,
        project_id: str,
        body: Any,
        *,
        probe_fn: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """测试项目模型草稿的连通性（编辑态同端点可继承本项目已存凭据）。"""
        payload = _object(body)
        probe = await self._resolve_probe_payload(tenant_id, project_id, payload)
        return await asyncio.to_thread(probe_fn, probe)

    @_guarded
    @_settled
    async def fetch_project_remote_models(
        self,
        tenant_id: str,
        project_id: str,
        body: Any,
        *,
        fetch_fn: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """从远端服务商拉取模型列表（编辑态同端点可继承本项目已存凭据）。"""
        payload = _object(body)
        probe = await self._resolve_probe_payload(tenant_id, project_id, payload)
        return await asyncio.to_thread(fetch_fn, probe)
