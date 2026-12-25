"""Gateway state bootstrap, LLM model pool CRUD, policy-aware resolution, and live endpoint probes."""

from __future__ import annotations

import json
import secrets
import time
from typing import Any
from uuid import uuid4

from wharttest_contracts import ServiceError

from ..model_pool import CoreModelPoolService, new_model_id
from .common import (
    _DEFAULT_MAX_OUTPUT_TOKENS,
    _DEFAULT_PLATFORM_ENDPOINT,
    _MAX_MODEL_CONCURRENCY,
    _MAX_MODEL_SYSTEM_PROMPT_CHARS,
    _MAX_MODEL_TIMEOUT_SECONDS,
    _MAX_OUTPUT_TOKENS_CEILING,
    _MIN_MODEL_CONCURRENCY,
    _MIN_MODEL_TIMEOUT_SECONDS,
    PROVIDER_REASONING_PRESETS,
    _extract_model_policy,
    _is_keyless_endpoint,
    _normalize_model_custom_headers,
    _parse_model_float,
    _parse_model_int,
    _parse_model_max_iters,
    _parse_model_token_int,
    _same_model_endpoint,
    _serialize_model_record,
    clamp_model_max_output,
    default_module_routing,
    parse_context_window_tokens,
    resolve_max_output_ceiling,
)

# 「测试工具调用」探针的最小 dummy tool：只用于验证网关是否接受 tools 参数，
# 名称 / 描述固定、不含任何业务上下文，也永远不会被真实执行。
_MODEL_TOOLS_PROBE_TOOL_OPENAI = {
    "type": "function",
    "function": {
        "name": "wharttest_probe_get_time",
        "description": "连通性探针专用示例工具：返回当前时间（不会被真实调用）",
        "parameters": {
            "type": "object",
            "properties": {
                "tz": {"type": "string", "description": "时区名称，如 Asia/Shanghai"},
            },
            "required": [],
        },
    },
}
_MODEL_TOOLS_PROBE_TOOL_ANTHROPIC = {
    "name": "wharttest_probe_get_time",
    "description": "连通性探针专用示例工具：返回当前时间（不会被真实调用）",
    "input_schema": {
        "type": "object",
        "properties": {
            "tz": {"type": "string", "description": "时区名称，如 Asia/Shanghai"},
        },
        "required": [],
    },
}
_MODEL_TOOLS_PROBE_TOOL_RESPONSES = {
    "type": "function",
    "name": "wharttest_probe_get_time",
    "description": "连通性探针专用示例工具：返回当前时间（不会被真实调用）",
    "parameters": {
        "type": "object",
        "properties": {
            "tz": {"type": "string", "description": "时区名称，如 Asia/Shanghai"},
        },
        "required": [],
    },
}


def _model_tools_probe_tool(protocol: str) -> dict[str, Any]:
    """Return the dummy tool in the wire format the given probe protocol expects."""
    if protocol == "anthropic":
        return dict(_MODEL_TOOLS_PROBE_TOOL_ANTHROPIC)
    if protocol == "openai-responses":
        return dict(_MODEL_TOOLS_PROBE_TOOL_RESPONSES)
    return dict(_MODEL_TOOLS_PROBE_TOOL_OPENAI)


def _policy_restricted_model_view(record: dict[str, Any]) -> dict[str, str]:
    """策略未开放模型的摘要：只给选模型器写说明要用的标识与归属服务商，不带连接信息。"""
    return {
        "id": str(record.get("id") or ""),
        "name": str(record.get("name") or ""),
        "modelId": str(record.get("modelId") or ""),
        "providerId": str(record.get("providerId") or ""),
        "providerName": str(record.get("providerName") or ""),
    }


class AiGatewayModelsMixin:
    """State initialization, LLM model management, policy resolution, and connection testing."""

    def __init__(self) -> None:
        # 基座不预置任何模型：选哪家服务商是部署期决策，由用户在自己的工作区添加。
        # PROVIDER_REASONING_PRESETS 只提供「新增模型」时的厂商模板与推理档位，属于能力而非数据。
        # 事实源是模型池（服务商 → 模型两张表）；_models 是它的运行期投影，键集与旧记录完全一致。
        # 旧代码直接往 _models 里赋值的写法仍然生效：每个访问器先把它搬进池（_sync_legacy_writes），
        # 再按池换投影——不做双写，池始终是唯一事实源。
        # 池加载成功之前，_models 就是启动时从旧快照恢复的那一份（迁移源兼回退兜底）。
        self._models: dict[str, dict[str, Any]] = {}
        self._pool = CoreModelPoolService()
        # 下面这组是进程内的加载状态，都不进 L1 快照（persistence._SNAPSHOT_EXCLUDED_ATTRS）：
        # 每个进程启动后自己从池里加载，不能从上一个进程的快照里继承「已加载」。
        self._pool_projection_ids: frozenset[str] = frozenset()
        self._pool_loaded = False
        self._pool_loading = False
        self._pool_retry_at = 0.0
        self._pool_error = ""
        self._pool_last_migration: dict[str, Any] | None = None
        self._pool_pending_legacy = False

        # 模块路由只保留基座仍存在的能力模块（注册表见 MODULE_ROUTING_SPECS）。
        # 快捷对话复用 llm_chat 路由；加载历史快照时会按注册表过滤。
        self._module_routing: dict[str, dict[str, Any]] = default_module_routing()

        # Quick Chat configuration (system-management.html#quickchat)
        self._quickchat_mode: str = "floating"  # "floating" | "topbar"
        self._user_avatars: dict[str, str] = {"u-admin": "capsule-star"}
        self._custom_avatars: list[dict[str, Any]] = []

        # External MCP servers & Platform MCP Server (system-management.html#mcp): 默认不预置演示服务
        self._external_mcp: dict[str, dict[str, Any]] = {}

        # 真实探测得到的 MCP 调用延迟样本（毫秒）。只有真实发起过请求才会写入，
        # 页面上的「平均响应」据此计算；没有样本时返回 None，不再展示写死的 142ms。
        self._mcp_latency_samples: list[int] = []

        # 平台 MCP Server：端点、传输与访问令牌是真实可用的能力；工具清单不落库、不写死，
        # 每次请求都从 packages/ai 的工具注册表实时读取，基座未装业务工具时就是「端点可用、工具为空」。
        # 令牌在实例启动时随机生成，不再硬编码演示令牌。
        platform_token = f"wht_live_{secrets.token_hex(8)}"
        self._platform_mcp: dict[str, Any] = {
            "enabled": True,
            "endpoint": _DEFAULT_PLATFORM_ENDPOINT,
            "transport": "Streamable HTTP",
            "authType": "Bearer Token",
            "rateLimitPerMin": 0,
            "scope": "当前工作区",
            "token": platform_token,
            "maskedToken": f"wht_live_••••••••{platform_token[-4:]}",
        }
        # 工具暴露开关：键是注册表里的工具名，未出现的按默认 exposed 处理。
        self._platform_tool_exposure: dict[str, bool] = {}

        # Skills & SkillHub: 已安装技能只来自真实安装（SkillHub 下载并解析 SKILL.md），
        # 基座不再预置任何"已安装"假数据，也没有内存里的假市场条目。
        self._skills: dict[str, dict[str, Any]] = {}

        # SkillHub 平台侧配置（地址 / 访问令牌）：空值表示回退到环境变量。
        # 只存在实例属性里并随 PostgreSQL 快照持久化，绝不写文件、不进日志；
        # 令牌对外只回显掩码，绝不返回全文。
        self._skillhub_settings: dict[str, Any] = {
            "baseUrl": "",
            "token": "",
            "updatedAt": None,
        }
        # SkillHub 命名空间清单的进程内缓存（约 10 分钟），配置变更后清空。
        self._skillhub_namespaces_cache: dict[str, Any] = {"fetchedAt": 0.0, "labels": {}}

        # Tool approval policies: 基座保持零演示数据，工具列表实时汇总外部/平台 MCP 与已安装 Skill。
        self._tool_approval_config: dict[str, Any] = {
            "defaultPolicy": "写操作需审批",
            "scope": "当前工作区",
            "notification": "站内 + 邮件",
            "timeoutMinutes": 30,
            "aiJudgeEnabled": True,
            "rules": [],
        }
        # 每个用户独立一份工具权限配置；键为用户 id，缺省回落到 _tool_approval_config 的默认模板。
        self._tool_approval_configs: dict[str, dict[str, Any]] = {}
        self._tool_last_called: dict[str, str] = {}
        self._tool_call_counts: dict[str, int] = {}
        self._tool_total_calls: int = 0
        self._ai_usage_stats: dict[str, Any] = {
            "totalCalls": 0,
            "callsByModule": {},
            "totalTokens": 0,
            "inputTokens": 0,
            "outputTokens": 0,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 0,
            "modelUsage": {},
        }
        self._daily_activity: dict[str, dict[str, Any]] = {}
        # 日桶分项（工具×次数、模型×用量）按 UTC 日键放在旁路属性：桶内只留旧版本也认得的
        # 整数字段，回滚旧版再升级分项不被剥离（WHTEST-792）；分项不与 15 分钟槽同键，键基数
        # 不随槽数放大（WHTEST-790，见 routing_telemetry._record_daily_activity）。
        self._daily_activity_details: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # 1. LLM Models & Reasoning Levels
    # ------------------------------------------------------------------
    def list_models(
        self,
        *,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
        only_enabled: bool = False,
    ) -> dict[str, Any]:
        self._sync_legacy_writes()
        scoped_project = [
            dict(m) for m in (project_models or []) if isinstance(m, dict) and str(m.get("id") or "").strip()
        ]
        project_enabled_ids = {
            str(m.get("id") or "").strip() for m in scoped_project if m.get("enabled", True)
        }
        mode, allowed_ids, default_model_id = _extract_model_policy(
            project_policy,
            extra_allowed_ids=project_enabled_ids,
        )
        items: list[dict[str, Any]] = []
        # 项目私有模型只在显式传入当前项目作用域列表时才合并（排在平台模型前，带 scope="project"）。
        for pm in scoped_project:
            if only_enabled and not pm.get("enabled", True):
                continue
            ser = _serialize_model_record(pm)
            ser["scope"] = "project"
            ser["isDefault"] = False
            items.append(ser)
        # WHTEST-1235：被项目策略白名单挡在外面的已启用对话模型单独记一份摘要，随列表下发。
        # 选模型器据此说明「策略只开放了这些」并给出策略配置入口，而不是静默少掉几项。
        policy_restricted: list[dict[str, str]] = []
        for m in self._models.values():
            if only_enabled and not m.get("enabled", True):
                continue
            if mode == "custom" and str(m.get("id") or "") not in allowed_ids:
                if str(m.get("modelType") or "chat") == "chat":
                    policy_restricted.append(_policy_restricted_model_view(_serialize_model_record(m)))
                continue
            ser = _serialize_model_record(m)
            ser["scope"] = "platform"
            items.append(ser)

        if default_model_id:
            q = default_model_id.lower()
            default_candidates = [
                m
                for m in items
                if m.get("modelType") == "chat"
                and m.get("enabled")
                and (
                    str(m.get("id", "")).lower() == q
                    or str(m.get("name", "")).lower() == q
                    or str(m.get("modelId", "")).lower() == q
                )
            ]
            # 按记录 ID 精确命中的优先：同名 / 同模型 ID 的模型可以并存，点名了记录就不能落到别的记录上。
            default_candidates = _prefer_exact_id(default_candidates, q)
            default_candidates.sort(
                key=lambda m: (
                    1 if str(m.get("id", "")).lower() == q else 0,
                    1 if m.get("scope") == "project" else 0,
                ),
                reverse=True,
            )
            matched_default = default_candidates[0] if default_candidates else None
            if matched_default is not None:
                for m in items:
                    if m.get("modelType") == "chat":
                        m["isDefault"] = m.get("id") == matched_default.get("id")

        # 没有模型时返回空串：页面据此展示空态，不再回落成写死的演示模型名；已停用模型绝不作为默认模型上报。
        default_chat = next(
            (m["name"] for m in items if m.get("modelType") == "chat" and m.get("isDefault") and m.get("enabled")),
            next((m["name"] for m in items if m.get("modelType") == "chat" and m.get("enabled")), ""),
        )
        default_embed = next(
            (m["name"] for m in items if m.get("modelType") == "embedding" and m.get("isDefault") and m.get("enabled")),
            next((m["name"] for m in items if m.get("modelType") == "embedding" and m.get("enabled")), ""),
        )
        result: dict[str, Any] = {
            "items": items,
            "total": len(items),
            "defaultChatModel": default_chat,
            "defaultEmbeddingModel": default_embed,
            "providers": list(PROVIDER_REASONING_PRESETS.keys()),
        }
        # 只有带项目策略的调用（对话选模型器的项目范围口径）才下发策略摘要；管理态完整模型池不带。
        if project_policy is not None:
            result["projectPolicy"] = {
                "mode": mode,
                "restrictedModels": policy_restricted,
            }
        return result

    def pull_provider_levels(self, provider: str, model_id: str | None = None) -> dict[str, Any]:
        preset = PROVIDER_REASONING_PRESETS.get(provider, PROVIDER_REASONING_PRESETS["DeepSeek"])
        levels = list(preset["levels"])
        default_level = preset["defaultLevel"]
        effective_model_id = model_id or preset["defaultModelId"]
        if model_id and "gpt-5" in model_id.lower():
            levels = ["minimal", "low", "medium", "high"]
            default_level = "high"
        context_window = str(preset.get("contextWindow", "128K"))
        max_limit = resolve_max_output_ceiling(context_window)
        default_max_out = min(int(preset.get("defaultMaxOutput", _DEFAULT_MAX_OUTPUT_TOKENS)), max_limit)
        return {
            "provider": provider,
            "protocol": preset.get("protocol", "openai-completions"),
            "modelId": effective_model_id,
            "baseUrl": preset["baseUrl"],
            "contextWindow": context_window,
            "defaultMaxOutput": default_max_out,
            "maxOutputLimit": max_limit,
            "levels": levels,
            "defaultLevel": default_level,
        }

    def save_model(self, payload: dict[str, Any], *, model_id: str | None = None) -> dict[str, Any]:
        # 写路径在工作线程里调用（路由层 asyncio.to_thread）：持写锁串行化，池未加载时 503（不静默写快照副本）。
        with self._pool_write():
            return self._save_model_in_pool(payload, model_id=model_id)

    def _save_model_in_pool(self, payload: dict[str, Any], *, model_id: str | None) -> dict[str, Any]:
        """写入一个平台模型：参数校验在门面，落库走模型池（服务商 → 模型两张表）。

        兼容期两种写法：带 providerId 时连接信息全部由服务商提供（出现 baseUrl / apiKey /
        customHeaders / vendor 即 400）；不带时按 vendor + 规范化 Base URL 找服务商，没有就建。
        """
        explicit_id = model_id or payload.get("id") or ""
        mid = explicit_id or payload.get("name", "").lower().replace(" ", "-") or f"llm-{uuid4().hex[:6]}"
        existing = self._models.get(mid, {})
        provider = payload.get("provider", existing.get("provider", "DeepSeek"))
        preset = PROVIDER_REASONING_PRESETS.get(provider, PROVIDER_REASONING_PRESETS["DeepSeek"])
        # 服务商归属先于「更新还是新建」的裁决：隐式写法的服务商由 vendor + Base URL 解析 / 新建，
        # 只有拿到本次写入实际落的服务商，才判得出要不要另起新记录（WHTEST-1290）。
        provider_row = self._model_write_provider(payload, existing=existing, provider=str(provider), preset=preset)
        if not explicit_id and existing:
            # 没点名记录、按名称派生 id 命中已有模型的写入是一次「按名 upsert」：只有服务商与上游模型 ID
            # 都与那条一致（同一个模型的重复提交）才沿用更新；改挂到别的服务商（WHTEST-1290）或同服务商下
            # 换了上游模型 ID（WHTEST-1291）都是另一条模型——另起 new_model_id() 新建，绝不改挂 / 覆盖已有
            # 记录（名称只是展示名，唯一性按「服务商 × 模型 ID」判，WHTEST-1242）。
            same_provider = str(existing.get("providerId") or "") == str(provider_row["id"])
            upstream = str(payload.get("modelId") or "").strip()
            upstream_same = not upstream or (
                upstream.lower() == str(existing.get("modelId") or "").strip().lower()
            )
            if not same_provider or not upstream_same:
                mid = new_model_id()
                existing = {}
        context_window = str(
            payload.get("contextWindow", existing.get("contextWindow", preset.get("contextWindow", "128K")))
            or preset.get("contextWindow", "128K")
        ).strip()

        model_type = str(payload.get("modelType", existing.get("modelType", "chat")) or "chat").strip()
        if model_type not in {"chat", "embedding"}:
            raise ServiceError("invalid_model_type", "模型类型仅支持对话模型（chat）或向量模型（embedding）", http_status=400)

        if model_type == "embedding":
            raw_levels = payload.get("reasoningLevels", existing.get("reasoningLevels", []))
            levels = list(raw_levels) if isinstance(raw_levels, list) else []
            default_level = payload.get("defaultReasoningLevel", existing.get("defaultReasoningLevel")) or None
            if levels and default_level not in levels:
                default_level = levels[0]
            elif not levels:
                default_level = None
        else:
            levels = list(payload.get("reasoningLevels", existing.get("reasoningLevels", list(preset["levels"]))))
            default_level = payload.get(
                "defaultReasoningLevel",
                existing.get("defaultReasoningLevel", preset["defaultLevel"]),
            )
            if levels and default_level not in levels:
                default_level = levels[0]

        temperature = _parse_model_float(
            payload.get("temperature") if "temperature" in payload else existing.get("temperature", 0.3),
            0.3,
            field_label="温度（Temperature）",
            min_val=0.0,
            max_val=2.0,
        )
        top_p = _parse_model_float(
            payload.get("topP") if "topP" in payload else existing.get("topP", 0.95),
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
            payload.get("maxOutput") if "maxOutput" in payload else existing.get("maxOutput", default_max_output),
            default_max_output,
            field_label="最大输出 Token",
            min_val=1,
            max_val=_MAX_OUTPUT_TOKENS_CEILING,
        )
        if model_type == "chat":
            if not explicit_max_output:
                max_output = clamp_model_max_output(
                    max_output,
                    context_window=context_window,
                )
            elif context_tokens is not None and max_output > context_tokens:
                raise ServiceError(
                    "invalid_model_param",
                    f"最大输出 Token（{max_output}）不能超过上下文窗口（{context_window}）",
                    http_status=400,
                )
        timeout = _parse_model_int(
            payload.get("timeout") if "timeout" in payload else existing.get("timeout", 300),
            300,
            field_label="超时时间（秒）",
            min_val=_MIN_MODEL_TIMEOUT_SECONDS,
            max_val=_MAX_MODEL_TIMEOUT_SECONDS,
        )
        concurrency = _parse_model_int(
            payload.get("concurrency") if "concurrency" in payload else existing.get("concurrency", 8),
            8,
            field_label="并发上限",
            min_val=_MIN_MODEL_CONCURRENCY,
            max_val=_MAX_MODEL_CONCURRENCY,
        )
        # 每轮最大步数：可选，留空（None）即沿用对话侧缺省 MAX_AGENT_ITERS；显式传 null 表示清掉已配的值。
        max_iters = _parse_model_max_iters(
            payload.get("maxIters") if "maxIters" in payload else existing.get("maxIters")
        )

        raw_prompt = payload.get("systemPrompt", existing.get("systemPrompt", ""))
        system_prompt = "" if raw_prompt is None else str(raw_prompt)
        if len(system_prompt) > _MAX_MODEL_SYSTEM_PROMPT_CHARS:
            raise ServiceError(
                "invalid_model_param",
                f"系统提示词长度不能超过 {_MAX_MODEL_SYSTEM_PROMPT_CHARS} 字符",
                http_status=400,
            )

        fallback_enabled = bool(payload.get("fallbackEnabled", existing.get("fallbackEnabled", False)))
        raw_fallback = payload.get("fallbackModel", existing.get("fallbackModel"))
        fallback_model = str(raw_fallback).strip() or None if isinstance(raw_fallback, str) else None
        if fallback_enabled:
            if not fallback_model:
                raise ServiceError("invalid_fallback_model", "启用失败降级时必须选择备用模型", http_status=400)
            if fallback_model == mid:
                raise ServiceError("invalid_fallback_model", "备用降级模型不能指向当前模型自身", http_status=400)
            fb_target = self._models.get(fallback_model)
            if fb_target is None:
                raise ServiceError("invalid_fallback_model", "所选备用降级模型不存在", http_status=400)
            if str(fb_target.get("modelType") or "chat") != model_type:
                raise ServiceError("invalid_fallback_model", "备用降级模型必须与当前模型类型一致", http_status=400)
            if not bool(fb_target.get("enabled", True)):
                raise ServiceError(
                    "invalid_fallback_model",
                    "所选备用降级模型已停用，请选择已启用的模型或关闭失败降级",
                    http_status=400,
                )
        elif fallback_model == mid:
            fallback_model = None

        supports_vision = bool(payload.get("supportsVision", existing.get("supportsVision", False)))
        default_supports_tools = model_type != "embedding"
        supports_tools = bool(payload.get("supportsTools", existing.get("supportsTools", default_supports_tools)))

        enabled = bool(payload.get("enabled", existing.get("enabled", True)))
        was_default = bool(existing.get("isDefault", False))
        is_default = bool(payload.get("isDefault", existing.get("isDefault", False)))
        if not enabled:
            is_default = False
        elif not any(
            m.get("modelType") == model_type and m.get("isDefault") and m.get("enabled", True)
            for other_id, m in self._models.items()
            if other_id != mid
        ):
            is_default = True

        raw_mapping = payload.get("levelMapping") if "levelMapping" in payload else existing.get("levelMapping")
        level_mapping = (
            {str(k): str(v) for k, v in raw_mapping.items() if str(k).strip() and str(v).strip()}
            if isinstance(raw_mapping, dict)
            else {}
        )

        fields: dict[str, Any] = {
            "provider_id": str(provider_row["id"]),
            "name": str(payload.get("name", existing.get("name", mid)) or mid),
            "model_id": str(payload.get("modelId", existing.get("modelId", preset["defaultModelId"])) or ""),
            "model_type": model_type,
            "context_window": context_window,
            "max_output": max_output,
            "reasoning_levels": levels,
            "default_reasoning_level": str(default_level or ""),
            "level_mapping": level_mapping,
            "supports_vision": supports_vision,
            "supports_tools": supports_tools,
            "temperature": temperature,
            "top_p": top_p,
            "max_iters": max_iters,
            "timeout": timeout,
            "concurrency": concurrency,
            "stream": bool(payload.get("stream", existing.get("stream", True))),
            "fallback_model_id": fallback_model or "",
            "system_prompt": system_prompt,
            "enabled": enabled,
            "is_default": is_default,
        }
        if existing:
            self._pool.update_model(mid, fields)
        else:
            self._pool.create_model(fields, model_id=mid)
        if is_default:
            self._pool.set_default_model(mid, model_type=model_type)
        elif not enabled and was_default:
            # 停用当前默认模型时，自动把同类型下一个已启用模型提升为默认，避免默认指针滞留在已停用模型上。
            for candidate in self._pool.list_model_rows():
                if str(candidate["id"]) == mid or str(candidate.get("model_type") or "chat") != model_type:
                    continue
                if not int(candidate.get("enabled") or 0):
                    continue
                self._pool.update_model(str(candidate["id"]), {"is_default": 1})
                break
        self._refresh_projection()
        flat = self._pool.flat_record(mid)
        if flat is None:
            raise ServiceError("model_not_found", f"Model {mid!r} not found", http_status=404)
        return _serialize_model_record(flat)

    def _model_write_provider(
        self,
        payload: dict[str, Any],
        *,
        existing: dict[str, Any],
        provider: str,
        preset: dict[str, Any],
    ) -> dict[str, Any]:
        """写模型时的服务商归属：显式 providerId 或按旧字段隐式复用 / 新建。"""
        explicit_provider = str(payload.get("providerId") or "").strip()
        if explicit_provider:
            rejected = [
                field
                for field in ("baseUrl", "apiKey", "api_key", "vendor", "customHeaders")
                if payload.get(field) not in (None, "", {})
            ]
            if rejected:
                raise ServiceError(
                    "invalid_model_param",
                    "指定服务商后模型上不能再填写 Base URL / 密钥 / 协议 / 请求头，请直接修改服务商",
                    http_status=400,
                )
            return self._pool.get_provider_row(explicit_provider)

        # 请求头由全服务商共享：旧写接口带了空对象 {}、或过滤后为空，都等于「没提」（None），
        # 不去动服务商已存的那份；只有明确的非空集合才整包替换（WHTEST-1219）。
        raw_headers = payload["customHeaders"] if "customHeaders" in payload else None
        custom_headers = _normalize_model_custom_headers(
            raw_headers,
            existing.get("customHeaders") if isinstance(existing.get("customHeaders"), dict) else None,
        )
        api_key = str(payload.get("apiKey") or payload.get("api_key") or "").strip() or str(
            existing.get("apiKey") or ""
        )
        row = self._pool.resolve_provider_for_legacy(
            vendor=str(payload.get("vendor", existing.get("vendor", provider.lower())) or ""),
            base_url=str(payload.get("baseUrl", existing.get("baseUrl", preset["baseUrl"])) or ""),
            provider_key=str(provider or "custom"),
            api_key=api_key,
            custom_headers=custom_headers or None,
        )
        return row

    def delete_model(self, model_id: str) -> dict[str, Any]:
        """删除模型，并维护默认模型（不可恢复的写操作）。"""
        with self._pool_write():
            return self._delete_model_in_pool(model_id)

    def _promote_next_default(self, model_type: str) -> str:
        """同类型默认缺位时把第一个已启用模型提为默认；返回提升的模型名，没有候选返回空串。

        删单个模型与级联删服务商共用同一提升口径（调用方持写锁）。
        """
        for candidate in self._pool.list_model_rows():
            if str(candidate.get("model_type") or "chat") == model_type and int(candidate.get("enabled") or 0):
                self._pool.update_model(str(candidate["id"]), {"is_default": 1})
                return str(candidate.get("name") or candidate["id"])
        return ""

    def _delete_model_in_pool(self, model_id: str) -> dict[str, Any]:
        mid = str(model_id or "").strip()
        row = self._pool.find_model_row(mid)
        if row is None:
            raise ServiceError("model_not_found", f"Model {mid!r} not found", http_status=404)

        model_type = str(row.get("model_type") or "chat")
        model_name = str(row.get("name") or mid)
        was_default = bool(int(row.get("is_default") or 0))

        self._pool.delete_model_row(mid)
        stats = getattr(self, "_ai_usage_stats", None)
        if isinstance(stats, dict) and isinstance(stats.get("modelUsage"), dict):
            stats["modelUsage"].pop(model_name, None)
            raw_mid = str(row.get("model_id") or "").strip()
            if raw_mid:
                stats["modelUsage"].pop(raw_mid, None)

        promoted_name = self._promote_next_default(model_type) if was_default else ""
        self._refresh_projection()

        pool = self.list_models()
        return {
            "deleted": mid,
            "name": model_name,
            "modelType": model_type,
            "wasDefault": was_default,
            "promotedDefaultModel": promoted_name,
            "remainingTotal": pool["total"],
            "defaultChatModel": pool["defaultChatModel"],
            "defaultEmbeddingModel": pool["defaultEmbeddingModel"],
        }

    def resolve_chat_model(
        self,
        requested_name_or_id: str | None = None,
        *,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        self._sync_legacy_writes()
        scoped_project = [
            {**m, "scope": "project"}
            for m in (project_models or [])
            if isinstance(m, dict) and str(m.get("id") or "").strip()
        ]
        project_enabled_ids = {
            str(m.get("id") or "").strip() for m in scoped_project if m.get("enabled", True)
        }
        mode, allowed_ids, default_model_id = _extract_model_policy(
            project_policy,
            extra_allowed_ids=project_enabled_ids,
        )

        def _is_in_scope(m: dict[str, Any]) -> bool:
            if m.get("scope") == "project":
                return True
            return mode != "custom" or str(m.get("id") or "") in allowed_ids

        def _is_usable(m: dict[str, Any]) -> bool:
            return _is_in_scope(m) and bool(m.get("enabled", True))

        all_pool = [*scoped_project, *self._models.values()]

        if requested_name_or_id and requested_name_or_id.strip():
            q = requested_name_or_id.strip().lower()
            matches = [
                m
                for m in all_pool
                if (
                    str(m.get("id", "")).lower() == q
                    or str(m.get("name", "")).lower() == q
                    or str(m.get("modelId", "")).lower() == q
                )
            ]
            if matches:
                # 记录 ID 精确命中的优先于一切可用性排序：同名 / 同模型 ID 的模型可以并存（WHTEST-1242），
                # 点名了记录 ID 就只看那一条——它停用 / 不在项目范围内时照常报错，绝不换成别的服务商下的同名模型。
                matches = _prefer_exact_id(matches, q)
                matches.sort(
                    key=lambda m: (
                        1 if _is_usable(m) else 0,
                        1 if bool(m.get("enabled", True)) else 0,
                        1 if _is_in_scope(m) else 0,
                        1 if str(m.get("modelType") or "chat") == "chat" else 0,
                        1 if str(m.get("id", "")).lower() == q else 0,
                        1 if m.get("scope") == "project" else 0,
                    ),
                    reverse=True,
                )
                matched = matches[0]
                if not _is_in_scope(matched):
                    label = str(matched.get("name") or requested_name_or_id.strip())
                    raise ServiceError(
                        "model_not_allowed_in_project",
                        f"模型「{label}」不在当前项目可用范围内",
                        http_status=403,
                    )
                if not bool(matched.get("enabled", True)):
                    label = str(matched.get("name") or requested_name_or_id.strip())
                    raise ServiceError(
                        "model_disabled",
                        f"模型「{label}」已停用，请先启用或切换其他模型",
                        http_status=403,
                    )
                return matched
            if mode == "custom" or q.startswith("pmdl-"):
                # 模型池里根本没有这个模型（或试图跨项目 / 在平台层点名项目私有模型 pmdl-*）时 fail-closed 404；
                # 只有「模型存在但被项目白名单或启停开关挡住」才是 403。
                raise ServiceError(
                    "model_not_found",
                    f"Model {requested_name_or_id.strip()!r} not found",
                    http_status=404,
                )

        candidates = [m for m in all_pool if _is_usable(m)]
        if default_model_id:
            dq = default_model_id.lower()
            def_matches = [
                m
                for m in candidates
                if m.get("modelType") == "chat"
                and m.get("enabled")
                and (
                    str(m.get("id", "")).lower() == dq
                    or str(m.get("name", "")).lower() == dq
                    or str(m.get("modelId", "")).lower() == dq
                )
            ]
            def_matches = _prefer_exact_id(def_matches, dq)
            def_matches.sort(
                key=lambda m: (
                    1 if str(m.get("id", "")).lower() == dq else 0,
                    1 if m.get("scope") == "project" else 0,
                ),
                reverse=True,
            )
            for m in def_matches:
                if m.get("apiKey") or _is_keyless_endpoint(str(m.get("baseUrl") or "")):
                    return m
            if def_matches:
                return def_matches[0]

        # Prioritize enabled default chat model with usable credentials before arbitrary fallbacks
        for m in candidates:
            if (
                m.get("modelType") == "chat"
                and m.get("enabled")
                and m.get("isDefault")
                and (m.get("apiKey") or _is_keyless_endpoint(str(m.get("baseUrl") or "")))
            ):
                return m
        for m in candidates:
            if (
                m.get("modelType") == "chat"
                and m.get("enabled")
                and (m.get("apiKey") or _is_keyless_endpoint(str(m.get("baseUrl") or "")))
            ):
                return m
        for m in candidates:
            if m.get("modelType") == "chat" and m.get("enabled") and m.get("isDefault"):
                return m
        for m in candidates:
            if m.get("modelType") == "chat" and m.get("enabled"):
                return m
        return None

    def resolve_module_model(
        self,
        module_key: str,
        requested_name_or_id: str | None = None,
        *,
        project_policy: Any | None = None,
        project_models: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Resolve chat model with explicit override -> project default -> module routing -> fallback precedence."""
        self._sync_legacy_writes()
        if requested_name_or_id and requested_name_or_id.strip():
            return self.resolve_chat_model(
                requested_name_or_id.strip(),
                project_policy=project_policy,
                project_models=project_models,
            )

        project_enabled_ids = {
            str(m.get("id") or "").strip()
            for m in (project_models or [])
            if isinstance(m, dict) and m.get("enabled", True) and str(m.get("id") or "").strip()
        }
        mode, allowed_ids, default_model_id = _extract_model_policy(
            project_policy,
            extra_allowed_ids=project_enabled_ids,
        )
        if module_key == "llm_chat" and default_model_id:
            project_default = self.resolve_chat_model(
                None,
                project_policy=project_policy,
                project_models=project_models,
            )
            if project_default is not None:
                return project_default

        route = self._module_routing.get(module_key)
        selected = str((route or {}).get("selectedModel") or "").strip()
        if selected:
            q = selected.lower()

            def _routable(m: dict[str, Any]) -> bool:
                if not m.get("enabled", True) or str(m.get("modelType") or "chat") != "chat":
                    return False
                return mode != "custom" or str(m.get("id") or "") in allowed_ids

            # 路由值可以是记录 ID，也可以是旧数据里的模型名 / 上游模型 ID（同名模型可以并存，WHTEST-1242）：
            # 按 ID 点名的路由只认那一条记录，它不可用时回到默认模型，绝不换成别的服务商下的同名模型；
            # 没按 ID 命中才按名称 / 模型 ID 找，取池里顺序最前的那条可用模型。
            by_id = [m for m in self._models.values() if str(m.get("id", "")).lower() == q]
            for m in by_id or self._models.values():
                if not _routable(m):
                    continue
                if by_id or str(m.get("name", "")).lower() == q or str(m.get("modelId", "")).lower() == q:
                    return m
        return self.resolve_chat_model(
            None,
            project_policy=project_policy,
            project_models=project_models,
        )

    def pin_module_routes_to_records(self) -> None:
        """把因同名并存而变得歧义的名称路由固化为记录 ID（WHTEST-1293）。

        旧数据的路由值是模型名：同名模型可以并存后，按名称解析会随池序「漂移」到别的服务商下的
        同名模型（凭据与地址跟着变）。在投影刷新（池加载 / 池写入）时检查仍按名称 / 上游模型 ID 存的
        路由：名称在池里仍唯一的老路由保持原样（存名称的既有口径不变）；同名超过一个的，按
        resolve_module_model 的同一解析顺序固化为它当前解析到的那条记录（池里第一条已启用的对话
        模型命中，即配置时的原绑定），此后这条路由永远点名同一条记录，不再静默漂移；歧义本身由
        路由接口的 ambiguous 标记透出，引导管理员重新选择。已是记录 ID 的路由原样保留，幂等；
        持锁调用（_reload_projection_locked）。
        """
        for item in self._module_routing.values():
            selected = str((item or {}).get("selectedModel") or "").strip()
            if not selected:
                continue
            q = selected.lower()
            if any(str(m.get("id", "")).lower() == q for m in self._models.values()):
                continue
            matches = [
                m
                for m in self._models.values()
                if str(m.get("name", "")).lower() == q or str(m.get("modelId", "")).lower() == q
            ]
            if len({str(m.get("id")) for m in matches}) <= 1:
                # 名称仍唯一：按名称存的旧路由原样保留（解析结果不受影响）。
                continue
            # 同名并存：按运行时同一顺序固化到当前解析的那条，绑定不再随池序漂移。
            for m in self._models.values():
                if not m.get("enabled", True) or str(m.get("modelType") or "chat") != "chat":
                    continue
                if str(m.get("name", "")).lower() == q or str(m.get("modelId", "")).lower() == q:
                    item["selectedModel"] = str(m.get("id") or selected)
                    break

    @staticmethod
    def _candidate_models_urls(base_url: str) -> list[str]:
        # 版本段判断与 wharttest_ai 共用同一份规则（根域名补 /v1、已带 /v1|v1beta|v2… 不重复补），
        # 避免"测试连接通过、对话却 404"的漂移。候选顺序保持不变。
        from wharttest_ai import has_api_version_segment, strip_endpoint_suffixes

        clean = strip_endpoint_suffixes(base_url)
        candidates: list[str] = []
        if has_api_version_segment(clean):
            candidates.append(f"{clean}/models")
        else:
            candidates.append(f"{clean}/v1/models")
            candidates.append(f"{clean}/models")
        if "11434" in clean:
            root = clean[:-3] if clean.endswith("/v1") else clean
            candidates.append(f"{root}/api/tags")
        return candidates

    @staticmethod
    def _candidate_chat_urls(base_url: str) -> list[str]:
        from wharttest_ai import has_api_version_segment, strip_endpoint_suffixes

        clean = base_url.strip().rstrip("/")
        if clean.endswith(("/chat/completions", "/messages")):
            return [clean]
        clean = strip_endpoint_suffixes(clean)
        if has_api_version_segment(clean):
            return [f"{clean}/chat/completions"]
        return [f"{clean}/v1/chat/completions", f"{clean}/chat/completions"]

    @staticmethod
    def _candidate_responses_urls(base_url: str) -> list[str]:
        from wharttest_ai import has_api_version_segment, strip_endpoint_suffixes

        clean = base_url.strip().rstrip("/")
        if clean.endswith("/responses"):
            return [clean]
        clean = strip_endpoint_suffixes(clean)
        if has_api_version_segment(clean):
            return [f"{clean}/responses"]
        return [f"{clean}/v1/responses", f"{clean}/responses"]

    @staticmethod
    def _candidate_embedding_urls(base_url: str) -> list[str]:
        from wharttest_ai import has_api_version_segment, strip_endpoint_suffixes

        clean = base_url.strip().rstrip("/")
        if clean.endswith("/embeddings"):
            return [clean]
        clean = strip_endpoint_suffixes(clean)
        if has_api_version_segment(clean):
            return [f"{clean}/embeddings"]
        return [f"{clean}/v1/embeddings", f"{clean}/embeddings"]

    @staticmethod
    def _candidate_anthropic_urls(base_url: str) -> list[str]:
        from wharttest_ai import normalize_base_url

        clean = base_url.strip().rstrip("/")
        if clean.endswith("/messages"):
            return [clean]
        root = normalize_base_url(clean, provider="Anthropic", anthropic_native=True)
        return [f"{root}/v1/messages"]

    @staticmethod
    def _resolve_probe_protocol(vendor: str, provider: str, base_url: str) -> str:
        v = vendor.strip().lower()
        if v in {"anthropic", "openai-responses", "openai-completions"}:
            return v
        lower_url = base_url.strip().lower()
        if lower_url.endswith("/responses") or "/responses" in lower_url:
            return "openai-responses"
        if (
            provider.strip().lower() == "anthropic"
            or "anthropic" in lower_url
            or lower_url.endswith("/messages")
        ) and not any(m in lower_url for m in ("/chat/completions", "compatible-mode", "/openai", "openrouter")):
            return "anthropic"
        return "openai-completions"

    def _resolve_probe_custom_headers(
        self,
        payload: dict[str, Any],
        *,
        existing_id: str,
        base_url: str,
    ) -> dict[str, str]:
        self._sync_legacy_writes()
        saved_headers: dict[str, str] | None = None
        if existing_id and existing_id in self._models:
            saved_model = self._models[existing_id]
            if _same_model_endpoint(str(saved_model.get("baseUrl") or ""), base_url):
                raw_saved = saved_model.get("customHeaders")
                if isinstance(raw_saved, dict):
                    saved_headers = raw_saved
        if "customHeaders" not in payload:
            return dict(saved_headers or {})
        return _normalize_model_custom_headers(
            payload.get("customHeaders"),
            saved_headers,
            allow_empty_new=True,
        )

    def fetch_remote_models(self, payload: dict[str, Any]) -> dict[str, Any]:
        from . import _http_request

        self._sync_legacy_writes()
        base_url = str(payload.get("baseUrl") or "").strip()
        api_key = str(payload.get("apiKey") or "").strip()
        vendor = str(payload.get("vendor") or "").strip()
        existing_id = str(payload.get("id") or "").strip()
        if not api_key and existing_id and existing_id in self._models:
            saved_model = self._models[existing_id]
            if _same_model_endpoint(str(saved_model.get("baseUrl") or ""), base_url):
                api_key = str(saved_model.get("apiKey") or "").strip()
        if not base_url.startswith(("http://", "https://")):
            raise ServiceError("invalid_base_url", "请先填写以 http:// 或 https:// 开头的 Base URL", http_status=400)

        custom_headers = self._resolve_probe_custom_headers(payload, existing_id=existing_id, base_url=base_url)
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "WHartTest/3.0 (OpenAI-Compatible)",
        }
        headers.update(custom_headers)
        if api_key:
            headers.setdefault("Authorization", f"Bearer {api_key}")
            if vendor.lower() == "anthropic" or "anthropic" in base_url.lower():
                headers.setdefault("x-api-key", api_key)
                headers.setdefault("anthropic-version", "2023-06-01")

        candidates = self._candidate_models_urls(base_url)
        last_err = "未能从服务端获取模型列表"
        t0 = time.perf_counter()

        try:
            for url in candidates:
                try:
                    status_code, resp_text = _http_request("GET", url, headers=headers, timeout=12.0)
                except Exception as exc:
                    last_err = str(exc)
                    continue
                if status_code >= 300:
                    try:
                        err_json = json.loads(resp_text)
                        err_detail = (
                            err_json.get("error", {}).get("message")
                            if isinstance(err_json.get("error"), dict)
                            else str(err_json)
                        )
                    except Exception:
                        err_detail = resp_text[:160]
                    last_err = f"HTTP {status_code} ({url}): {err_detail}"
                    continue

                try:
                    body = json.loads(resp_text)
                except Exception:
                    last_err = f"接口 {url} 返回非 JSON 响应"
                    continue

                raw_items: list[Any] = []
                if isinstance(body, dict):
                    if isinstance(body.get("data"), list):
                        raw_items = body["data"]
                    elif isinstance(body.get("models"), list):
                        raw_items = body["models"]
                    elif isinstance(body.get("items"), list):
                        raw_items = body["items"]
                elif isinstance(body, list):
                    raw_items = body

                model_ids: list[str] = []
                seen: set[str] = set()
                for item in raw_items:
                    mid = ""
                    if isinstance(item, str):
                        mid = item.strip()
                    elif isinstance(item, dict):
                        mid = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
                    if mid and mid not in seen:
                        seen.add(mid)
                        model_ids.append(mid)

                if model_ids:
                    latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
                    return {
                        "ok": True,
                        "models": model_ids,
                        "total": len(model_ids),
                        "endpoint": url,
                        "latencyMs": latency_ms,
                        "message": f"成功从服务端获取 {len(model_ids)} 个模型（{latency_ms} ms）",
                    }
                last_err = f"接口 {url} 返回的模型列表为空"
        except Exception as exc:
            last_err = str(exc)

        return {
            "ok": False,
            "models": [],
            "total": 0,
            "message": f"获取模型列表失败：{last_err}",
        }

    def test_model_connection(
        self,
        model_id_or_payload: str | dict[str, Any],
        *,
        with_tools: bool = False,
    ) -> dict[str, Any]:
        """真实连通性探针；``with_tools`` 时附带 1 个 dummy tool 验证网关是否支持 tools 参数。

        带工具探针只多一个最小工具定义（不含任何业务上下文），失败时把上游响应体原样带回，
        供模型配置页直接看网关的拒绝原因（如 glm-5.3-flash 的笼统 400）。
        """
        from . import _http_request

        self._sync_legacy_writes()
        if isinstance(model_id_or_payload, str):
            model = self._models.get(model_id_or_payload)
            if not model:
                raise ServiceError("model_not_found", f"Model {model_id_or_payload!r} not found", http_status=404)
            base_url = str(model.get("baseUrl") or "").strip()
            name = str(model.get("name") or model_id_or_payload)
            model_id = str(model.get("modelId") or "")
            api_key = str(model.get("apiKey") or "").strip()
            vendor = str(model.get("vendor") or "")
            provider = str(model.get("provider") or "")
            model_type = str(model.get("modelType") or "chat")
            raw_saved_headers = model.get("customHeaders")
            custom_headers = (
                {str(k): str(v) for k, v in raw_saved_headers.items() if str(k).strip() and str(v)}
                if isinstance(raw_saved_headers, dict)
                else {}
            )
            probe_timeout = float(max(5, min(int(model.get("timeout") or 15), 30)))
            configured_max_output: int | None = (
                clamp_model_max_output(
                    _parse_model_token_int(
                        model.get("maxOutput"),
                        _DEFAULT_MAX_OUTPUT_TOKENS,
                        field_label="最大输出 Token",
                        min_val=1,
                        max_val=_MAX_OUTPUT_TOKENS_CEILING,
                    ),
                    context_window=str(model.get("contextWindow") or ""),
                )
                if model_type == "chat"
                else None
            )
        else:
            base_url = str(model_id_or_payload.get("baseUrl") or "").strip()
            name = str(model_id_or_payload.get("name") or model_id_or_payload.get("modelId") or "Custom LLM")
            model_id = str(model_id_or_payload.get("modelId") or "")
            api_key = str(model_id_or_payload.get("apiKey") or "").strip()
            vendor = str(model_id_or_payload.get("vendor") or "")
            provider = str(model_id_or_payload.get("provider") or "")
            model_type = str(model_id_or_payload.get("modelType") or "chat")
            existing_id = str(model_id_or_payload.get("id") or "").strip()
            if not api_key and existing_id and existing_id in self._models:
                saved_model = self._models[existing_id]
                if _same_model_endpoint(str(saved_model.get("baseUrl") or ""), base_url):
                    api_key = str(saved_model.get("apiKey") or "").strip()
            custom_headers = self._resolve_probe_custom_headers(
                model_id_or_payload,
                existing_id=existing_id,
                base_url=base_url,
            )
            raw_timeout = model_id_or_payload.get("timeout")
            try:
                probe_timeout = float(max(5, min(int(raw_timeout or 15), 30)))
            except (TypeError, ValueError):
                probe_timeout = 15.0
            raw_probe_max = model_id_or_payload.get("maxOutput")
            configured_max_output = (
                clamp_model_max_output(
                    _parse_model_token_int(
                        raw_probe_max,
                        _DEFAULT_MAX_OUTPUT_TOKENS,
                        field_label="最大输出 Token",
                        min_val=1,
                        max_val=_MAX_OUTPUT_TOKENS_CEILING,
                    ),
                    context_window=str(model_id_or_payload.get("contextWindow") or ""),
                )
                if model_type == "chat" and raw_probe_max not in (None, "")
                else None
            )
        if not base_url.startswith(("http://", "https://")):
            raise ServiceError("model_test_failed", "Base URL 必须以 http:// 或 https:// 开头", http_status=400)

        is_keyless_endpoint = _is_keyless_endpoint(base_url)
        if api_key or is_keyless_endpoint:
            t0 = time.perf_counter()
            protocol = self._resolve_probe_protocol(vendor, provider, base_url)
            headers: dict[str, str] = {
                "Content-Type": "application/json",
                "User-Agent": "WHartTest/3.0 (OpenAI-Compatible)",
            }
            headers.update(custom_headers)
            if model_type == "embedding":
                if api_key:
                    headers.setdefault("Authorization", f"Bearer {api_key}")
                endpoints = self._candidate_embedding_urls(base_url)
                req_json: dict[str, Any] = {
                    "model": model_id or "text-embedding-3-small",
                    "input": "hi",
                }
            elif protocol == "anthropic":
                if api_key:
                    headers.setdefault("x-api-key", api_key)
                headers.setdefault("anthropic-version", "2023-06-01")
                endpoints = self._candidate_anthropic_urls(base_url)
                req_json = {
                    "model": model_id or "claude-sonnet-4-20260514",
                    "max_tokens": configured_max_output if configured_max_output is not None else 8,
                    "messages": [{"role": "user", "content": "hi"}],
                }
                if with_tools and model_type == "chat":
                    req_json["tools"] = [_model_tools_probe_tool(protocol)]
            elif protocol == "openai-responses":
                if api_key:
                    headers.setdefault("Authorization", f"Bearer {api_key}")
                endpoints = self._candidate_responses_urls(base_url)
                req_json = {
                    "model": model_id or "gpt-5",
                    "input": "hi",
                    "max_output_tokens": configured_max_output if configured_max_output is not None else 16,
                }
                if with_tools and model_type == "chat":
                    req_json["tools"] = [_model_tools_probe_tool(protocol)]
            else:
                if api_key:
                    headers.setdefault("Authorization", f"Bearer {api_key}")
                endpoints = self._candidate_chat_urls(base_url)
                req_json = {
                    "model": model_id or "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": configured_max_output if configured_max_output is not None else 5,
                    "stream": False,
                }
                if with_tools and model_type == "chat":
                    req_json["tools"] = [_model_tools_probe_tool(protocol)]
            last_err = "请求未响应"
            try:
                for endpoint in endpoints:
                    status_code, resp_text = _http_request(
                        "POST",
                        endpoint,
                        headers=headers,
                        json_body=req_json,
                        timeout=probe_timeout,
                    )
                    latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
                    if status_code < 300:
                        if with_tools and model_type == "chat":
                            ok_message = (
                                f"模型 {name}（{model_id}）带工具请求校验通过："
                                f"网关支持 tools 参数（{latency_ms} ms）"
                            )
                        else:
                            ok_message = f"模型 {name}（{model_id}）真实连通性校验通过（{latency_ms} ms）"
                        return {
                            "ok": True,
                            "realConnection": True,
                            "model": name,
                            "modelId": model_id,
                            "baseUrl": base_url,
                            "latencyMs": latency_ms,
                            "message": ok_message,
                        }
                    is_model_err = False
                    try:
                        err_body = json.loads(resp_text)
                        if isinstance(err_body, dict) and isinstance(err_body.get("error"), dict):
                            is_model_err = True
                            err_detail = err_body["error"].get("message") or str(err_body["error"])
                        else:
                            err_detail = str(err_body)
                    except Exception:
                        err_detail = resp_text[:160]
                    last_err = f"HTTP {status_code}：{err_detail}"
                    if status_code != 404 or is_model_err:
                        break
                latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
                return {
                    "ok": False,
                    "realConnection": True,
                    "model": name,
                    "modelId": model_id,
                    "baseUrl": base_url,
                    "latencyMs": latency_ms,
                    "message": last_err,
                }
            except Exception as exc:
                latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
                return {
                    "ok": False,
                    "realConnection": True,
                    "model": name,
                    "modelId": model_id,
                    "baseUrl": base_url,
                    "latencyMs": latency_ms,
                    "message": f"连接异常：{exc}",
                }

        # 云端模型未配置密钥时无法发起任何真实请求：返回可读的失败结果，
        # 不再伪造 118ms 的成功延迟（旧实现让「未配置 Key」的模型看起来也能连通）。
        return {
            "ok": False,
            "realConnection": False,
            "model": name,
            "modelId": model_id,
            "baseUrl": base_url,
            "latencyMs": None,
            "needsApiKey": True,
            "message": f"未配置 API Key，无法测试模型 {name} 的连通性（请在模型配置中填写密钥后重试）",
        }


def _prefer_exact_id(records: list[dict[str, Any]], wanted: str) -> list[dict[str, Any]]:
    """候选里有按记录 ID 精确命中的就只留它们（没有则原样返回）。

    模型的唯一性按「服务商 × 模型 ID」判：同一个模型 ID、甚至同一个名称可以挂在不同服务商下并存，
    按名称 / 模型 ID 匹配会命中多条。调用方点名记录 ID 时结果必须是那一条记录——服务商与凭据跟着记录走，
    绝不落到别的服务商下的同名模型上。
    """
    exact = [m for m in records if str(m.get("id", "")).lower() == wanted]
    return exact or records
