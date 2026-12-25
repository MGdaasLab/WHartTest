from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Mapping
from typing import Any
from urllib.parse import urlparse, urlunparse

from agentscope.credential import (
    AnthropicCredential,
    DashScopeCredential,
    DeepSeekCredential,
    OpenAICredential,
)
from agentscope.model import (
    AnthropicChatModel,
    ChatModelBase,
    DashScopeChatModel,
    DeepSeekChatModel,
    OpenAIChatModel,
    OpenAIResponseModel,
)
from pydantic import SecretStr

_LOCAL_KEYLESS_HOSTS = frozenset(
    {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}
)
_CTX_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([KkMm]?)\s*$")
_ACTIVE_REASONING_LEVELS = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})
_REASONING_LEVEL_ORDER = ("minimal", "low", "medium", "high", "xhigh", "max")
_OFF_REASONING_LEVELS = frozenset({"off", "none"})
_REASONING_EFFORTS = _ACTIVE_REASONING_LEVELS | _OFF_REASONING_LEVELS
_OPENAI_CHAT_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
_ANTHROPIC_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
# 已带版本段的路径片段：v1 / v1beta / v2 / v3 / v1alpha1 …（不区分大小写）。
_VERSION_SEGMENT_RE = re.compile(r"^v[0-9]+[a-z0-9._-]*$")
# Azure 的 deployment 路径本身已含版本信息，不能再补 /v1。
_AZURE_DEPLOYMENT_MARKER = "/openai/deployments"
# 上游错误体在对话错误事件里的展示上限（字符数）。
_ERROR_BODY_LIMIT = 300
_SECRET_QUERY_MARKERS = ("key", "token", "secret", "password", "signature", "credential")


def is_keyless_endpoint(base_url: str) -> bool:
    """Return True for local inference servers (Ollama/vLLM/LM Studio) that accept keyless calls."""
    if not base_url:
        return False
    parsed = urlparse(base_url.strip())
    host = (parsed.hostname or "").lower()
    if host in _LOCAL_KEYLESS_HOSTS:
        return True
    return parsed.port == 11434 or "11434" in base_url


def parse_context_window(raw: Any, default: int = 128_000) -> int:
    """Convert display context windows like '128K' or '1M' into integer token counts."""
    if isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        return max(1024, int(raw))
    text = str(raw or "").strip()
    if not text:
        return default
    match = _CTX_RE.match(text)
    if not match:
        return default
    num = float(match.group(1))
    unit = match.group(2).upper()
    if num <= 0:
        return default
    scale = {"": 1, "K": 1000, "M": 1_000_000}[unit]
    return max(1024, int(round(num * scale)))


def strip_endpoint_suffixes(url: str) -> str:
    """Remove a pasted endpoint suffix (chat/completions, responses, models …) from a base URL."""
    clean = url.strip().rstrip("/")
    for suffix in ("/chat/completions", "/completions", "/responses", "/embeddings", "/messages", "/models"):
        if clean.endswith(suffix):
            clean = clean[: -len(suffix)].rstrip("/")
    return clean


def has_api_version_segment(base_url: str) -> bool:
    """Return True when the URL path already carries an API version segment.

    Covers ``/v1``, ``/v1beta``, ``/v2``, ``/api/v1``, ``/openai/v1`` and
    ``/compatible-mode/v1`` so callers never append or strip ``/v1`` twice.
    """
    clean = strip_endpoint_suffixes(base_url)
    if not clean:
        return False
    path = (urlparse(clean).path or "").strip("/")
    if not path:
        return False
    return any(_VERSION_SEGMENT_RE.match(segment.lower()) for segment in path.split("/"))


def _is_root_path(url: str) -> bool:
    return urlparse(url).path in {"", "/"}


def _needs_v1_suffix(clean: str) -> bool:
    if has_api_version_segment(clean):
        return False
    if "11434" in clean:
        return True
    if _AZURE_DEPLOYMENT_MARKER in clean.lower():
        return False
    return _is_root_path(clean)


def resolve_openai_base_url(base_url: str, *, provider: str = "openai") -> str:
    """Resolve the OpenAI-compatible base URL the SDK should call.

    A bare root host (``https://host``, ``https://host/``) gets ``/v1`` appended, matching
    what the model-config "test connection" probe already tries. URLs that already carry a
    version segment (``/v1``, ``/v1beta``, ``/v2``, ``/openai/v1``, ``/compatible-mode/v1``)
    and Azure deployment paths are returned untouched.
    """
    clean = strip_endpoint_suffixes(base_url)
    prov = provider.strip().lower()
    if not clean:
        defaults = {
            "deepseek": "https://api.deepseek.com",
            "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "ollama": "http://127.0.0.1:11434/v1",
        }
        return defaults.get(prov, "https://api.openai.com/v1")

    if _needs_v1_suffix(clean):
        return f"{clean}/v1"
    return clean


def _resolve_model_protocol(model_config: dict[str, Any]) -> str:
    vendor = str(model_config.get("vendor") or "").strip().lower()
    if vendor in {"anthropic", "openai-responses", "openai-completions"}:
        return vendor
    provider = str(model_config.get("provider") or "OpenAI").strip()
    raw_base_url = str(model_config.get("baseUrl") or "").strip()
    if "/responses" in raw_base_url.lower():
        return "openai-responses"
    if _use_anthropic_native(provider, raw_base_url):
        return "anthropic"
    return "openai-completions"


def _extract_custom_headers(model_config: dict[str, Any]) -> dict[str, str]:
    raw = model_config.get("customHeaders")
    if not isinstance(raw, dict):
        return {}
    headers: dict[str, str] = {}
    for raw_k, raw_v in raw.items():
        key = str(raw_k or "").strip()
        val = str(raw_v or "").strip()
        if not key or not val:
            continue
        if any(ch in key or ch in val for ch in ("\r", "\n", "\x00")):
            continue
        headers[key] = val
    return headers


def resolve_chat_request_url(model_config: dict[str, Any]) -> str:
    """Return the final chat request URL a model config resolves to (never contains secrets)."""
    provider = str(model_config.get("provider") or "OpenAI").strip()
    raw_base_url = str(model_config.get("baseUrl") or "").strip()
    protocol = _resolve_model_protocol(model_config)
    if protocol == "anthropic":
        base_url = normalize_base_url(raw_base_url, provider=provider, anthropic_native=True)
        return f"{base_url}/v1/messages"
    base_url = resolve_openai_base_url(raw_base_url, provider=provider)
    if protocol == "openai-responses":
        return f"{base_url}/responses"
    return f"{base_url}/chat/completions"


def redact_url(url: str) -> str:
    """Return a log-safe URL: userinfo removed and secret-looking query values masked."""
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    netloc = parsed.hostname or ""
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port:
        netloc = f"{netloc}:{port}"
    items: list[str] = []
    for item in (parsed.query or "").split("&"):
        if not item:
            continue
        name, _, value = item.partition("=")
        if any(marker in name.lower() for marker in _SECRET_QUERY_MARKERS):
            value = "***"
        items.append(f"{name}={value}")
    return urlunparse((parsed.scheme, netloc, parsed.path, "", "&".join(items), ""))


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001
            return str(value)
    return str(value).strip()


def _extract_error_body(exc: BaseException) -> str:
    text = _as_text(getattr(exc, "body", None))
    if text:
        return text
    response = getattr(exc, "response", None)
    if response is not None and response is not exc:
        try:
            text = _as_text(getattr(response, "text", None))
        except Exception:  # noqa: BLE001 - 错误格式化本身绝不能抛异常
            text = ""
        if text:
            return text
    return _as_text(getattr(exc, "detail", None))


def _extract_request_url(exc: BaseException) -> str:
    response = getattr(exc, "response", None)
    candidates = (
        getattr(getattr(exc, "request", None), "url", None),
        getattr(response, "url", None),
        getattr(getattr(response, "request", None), "url", None),
        getattr(exc, "url", None),
    )
    for candidate in candidates:
        if candidate:
            safe = redact_url(str(candidate))
            if safe:
                return safe
    return ""


def describe_llm_error(exc: BaseException, *, request_url: str = "") -> str:
    """Compose a readable LLM failure: upstream body (≤300 chars) plus the final request URL.

    OpenAI-compatible SDK errors stringify as a bare ``Error code: 404``, which cannot tell
    "model not found" apart from "wrong path". Attaching the upstream body and the URL the
    request actually hit keeps that diagnosis possible without leaking credentials.
    """
    message = str(exc).strip() or exc.__class__.__name__
    try:
        body = _extract_error_body(exc)
        final_url = _extract_request_url(exc) or redact_url(request_url)
    except Exception:  # noqa: BLE001 - 错误格式化本身绝不能抛异常
        body, final_url = "", ""
    if len(body) > _ERROR_BODY_LIMIT:
        body = body[: _ERROR_BODY_LIMIT - 1] + "…"
    details: list[str] = []
    if body and body not in message:
        details.append(f"上游响应：{body}")
    if final_url:
        details.append(f"请求地址：{final_url}")
    if not details:
        return message
    return f"{message}；" + "；".join(details)


def _use_anthropic_native(provider: str, base_url: str) -> bool:
    if provider.strip().lower() != "anthropic":
        return False
    lower = base_url.strip().rstrip("/").lower()
    if not lower:
        return True
    if any(
        marker in lower
        for marker in ("/chat/completions", "compatible-mode", "/openai", "openrouter")
    ):
        return False
    return True


def normalize_base_url(base_url: str, *, provider: str, anthropic_native: bool = False) -> str:
    """Normalize a configured model baseUrl for AgentScope SDK clients."""
    clean = strip_endpoint_suffixes(base_url)
    if anthropic_native:
        if not clean:
            return "https://api.anthropic.com"
        # AsyncAnthropic appends /v1/messages when base_url is the root host.
        if clean.endswith("/v1"):
            clean = clean[: -len("/v1")].rstrip("/")
        return clean or "https://api.anthropic.com"

    return resolve_openai_base_url(clean, provider=provider)


def _clamp_temperature(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val < 0.0:
        return 0.0
    if val >= 2.0:
        return 1.99
    return val


def _clamp_top_p(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val <= 0.0 or val > 1.0:
        return None
    return val


def _positive_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _model_supports_reasoning(model_config: dict[str, Any]) -> bool:
    """Return True when the model config enables reasoning/thinking parameters.

    Strictly config-driven (never gated on hardcoded model-name whitelists):
    - When ``reasoningLevels`` is configured (normal WHartTest pool & models.dev autofill),
      reasoning is supported iff at least one active (non-off/none) level is listed.
      Models explicitly configured with ``["off"]`` or ``[]`` (e.g. non-reasoning chat
      models like gpt-4o) never receive reasoning parameters.
    - When ``reasoningLevels`` is omitted from a minimal dict config, allow sending
      reasoning parameters whenever an explicit thinking level is supplied.
    """
    raw_levels = model_config.get("reasoningLevels")
    if isinstance(raw_levels, (list, tuple, set)):
        normalized = {
            str(item or "").strip().lower()
            for item in raw_levels
            if str(item or "").strip()
        }
        return bool(normalized & _ACTIVE_REASONING_LEVELS)
    return True


def _model_declares_off_level(model_config: dict[str, Any]) -> bool:
    """Return True when it is safe to send an explicit "disable thinking" parameter.

    Strictly config-driven, mirroring ``_model_supports_reasoning``:
    - Declared ``reasoningLevels`` containing an off level ("off"/"none"): the model
      officially supports disabling thinking — keep the existing behavior.
    - Declared ``reasoningLevels`` WITHOUT any off level (always-thinking models such as
      glm-5.3-flash with ["low", "high", "max"]): gateways reject
      ``enable_thinking=false`` per docs (400 "不支持关闭思考") — omit the parameter and
      let the model follow its own default behavior.
    - No declared list (minimal dict config): keep legacy behavior and honor the
      explicit off level.
    """
    raw_levels = model_config.get("reasoningLevels")
    if isinstance(raw_levels, (list, tuple, set)):
        normalized = {
            str(item or "").strip().lower()
            for item in raw_levels
            if str(item or "").strip()
        }
        return bool(normalized & _OFF_REASONING_LEVELS)
    return True


def _normalize_reasoning_level(
    level: str,
    model_config: dict[str, Any],
    *,
    mapped_explicitly: bool = False,
) -> str:
    """Align a requested thinking level with the model's declared ``reasoningLevels``.

    - Explicit ``levelMapping`` outputs are respected as-is (provider-configured wire value).
    - Models without a declared ``reasoningLevels`` list preserve legacy pass-through behavior.
    - When a model declares ``reasoningLevels`` (e.g. ``["low", "high", "max"]``), an undeclared
      active level (such as the runtime fallback ``"medium"``) is clamped to the model's declared
      ``defaultReasoningLevel`` (if valid) or the closest declared active level, preventing strict
      gateways from returning 400 on unsupported reasoning effort values.
    """
    if not level or mapped_explicitly:
        return level
    raw_levels = model_config.get("reasoningLevels")
    if not isinstance(raw_levels, (list, tuple, set)):
        return level
    declared = {
        str(item or "").strip().lower()
        for item in raw_levels
        if str(item or "").strip()
    }
    if not declared:
        return ""
    if level in _OFF_REASONING_LEVELS:
        return level if (declared & _OFF_REASONING_LEVELS) else ""
    if level not in _ACTIVE_REASONING_LEVELS:
        return ""
    if level in declared:
        return level
    active_declared = declared & _ACTIVE_REASONING_LEVELS
    if not active_declared:
        return ""
    default_lv = str(model_config.get("defaultReasoningLevel") or "").strip().lower()
    if default_lv in active_declared:
        return default_lv
    target_idx = _REASONING_LEVEL_ORDER.index(level)
    return min(
        active_declared,
        key=lambda cand: (abs(_REASONING_LEVEL_ORDER.index(cand) - target_idx), _REASONING_LEVEL_ORDER.index(cand)),
    )


def _resolve_openai_chat_effort(
    level: str,
    *,
    base_url: str,
    model_config: dict[str, Any],
    mapped_explicitly: bool = False,
) -> str:
    """Map platform level to OpenAI Chat Completions ``reasoning_effort`` safely across gateways."""
    if level == "max":
        try:
            host = (urlparse(base_url).hostname or "").lower()
        except ValueError:
            host = ""
        raw_levels = model_config.get("reasoningLevels")
        declares_xhigh = isinstance(raw_levels, (list, tuple, set)) and any(
            str(item or "").strip().lower() == "xhigh" for item in raw_levels
        )
        # Only OpenAI official endpoints (or models explicitly declaring xhigh) reliably accept "xhigh";
        # third-party OpenAI-compatible gateways (e.g. Zhipu / One-API / vLLM) commonly validate against
        # low/medium/high and reject "xhigh" with 400.
        if host == _OFFICIAL_OPENAI_HOST or declares_xhigh or mapped_explicitly:
            return "xhigh"
        return "high"
    return level if level in _OPENAI_CHAT_EFFORTS else "high"


def _backfill_reasoning_content(target: Any) -> None:
    """Copy ``reasoning`` / ``reasoning_text`` into ``reasoning_content`` when gateways use alternate names."""
    if target is None:
        return
    existing = getattr(target, "reasoning_content", None)
    if isinstance(existing, str) and existing:
        return
    for alt_attr in ("reasoning", "reasoning_text"):
        val = getattr(target, alt_attr, None)
        if isinstance(val, str) and val:
            try:
                target.reasoning_content = val
            except Exception:  # noqa: BLE001
                pass
            return


class _ReasoningCompatStream:
    """AsyncStream wrapper that backfills alternate reasoning delta fields into ``reasoning_content``."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._stream: Any = None

    async def __aenter__(self) -> _ReasoningCompatStream:
        self._stream = await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        return await self._inner.__aexit__(exc_type, exc, tb)

    async def __aiter__(self) -> AsyncIterator[Any]:
        src = self._stream if self._stream is not None else self._inner
        async for chunk in src:
            choices = getattr(chunk, "choices", None)
            if choices:
                _backfill_reasoning_content(getattr(choices[0], "delta", None))
            yield chunk


class _CompatDeepSeekChatModel(DeepSeekChatModel):
    """DeepSeekChatModel subclass that also surfaces ``delta.reasoning`` / ``message.reasoning``."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        _install_reject_summary_hook(self.client.chat.completions, "create")

    def _parse_stream_response(self, start_datetime: Any, response: Any) -> Any:
        return super()._parse_stream_response(start_datetime, _ReasoningCompatStream(response))

    def _parse_completion_response(self, start_datetime: Any, response: Any) -> Any:
        choices = getattr(response, "choices", None)
        if choices:
            _backfill_reasoning_content(getattr(choices[0], "message", None))
        return super()._parse_completion_response(start_datetime, response)


class _CompatDashScopeChatModel(DashScopeChatModel):
    """DashScopeChatModel subclass that also surfaces ``delta.reasoning`` / ``message.reasoning``."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        _install_reject_summary_hook(self.client.chat.completions, "create")

    def _parse_stream_response(self, start_datetime: Any, response: Any) -> Any:
        return super()._parse_stream_response(start_datetime, _ReasoningCompatStream(response))

    def _parse_completion_response(self, start_datetime: Any, response: Any) -> Any:
        choices = getattr(response, "choices", None)
        if choices:
            _backfill_reasoning_content(getattr(choices[0], "message", None))
        return super()._parse_completion_response(start_datetime, response)


# OpenAI 官方域名：只有它确定按新参数名 max_completion_tokens 收输出上限；其余（公司网关、智谱 /
# Moonshot / vLLM / Ollama / one-api 等 OpenAI 兼容端点）的事实标准是 max_tokens（WHTEST-1073）。
_OFFICIAL_OPENAI_HOST = "api.openai.com"
# 已明确回绝 max_tokens、点名要 max_completion_tokens 的上游（base_url × model_id）：记住之后
# 直接按它的要求发，不必每次调用都先吃一次 400。条目有界，满了整体清空重新学习。
_COMPLETION_TOKENS_ONLY_UPSTREAMS: set[tuple[str, str]] = set()
_COMPLETION_TOKENS_ONLY_UPSTREAMS_LIMIT = 512


def _remember_completion_tokens_upstream(upstream: tuple[str, str]) -> None:
    if len(_COMPLETION_TOKENS_ONLY_UPSTREAMS) >= _COMPLETION_TOKENS_ONLY_UPSTREAMS_LIMIT:
        _COMPLETION_TOKENS_ONLY_UPSTREAMS.clear()
    _COMPLETION_TOKENS_ONLY_UPSTREAMS.add(upstream)


def _prefers_max_tokens(upstream: tuple[str, str]) -> bool:
    if upstream in _COMPLETION_TOKENS_ONLY_UPSTREAMS:
        return False
    try:
        host = (urlparse(upstream[0]).hostname or "").lower()
    except ValueError:
        host = ""
    return host != _OFFICIAL_OPENAI_HOST


def _rejects_max_tokens(message: str) -> bool:
    """上游是否明确回绝 max_tokens 并点名要 max_completion_tokens（其余 400 一律原样上抛）。"""
    lower = message.lower()
    return "max_tokens" in lower and "max_completion_tokens" in lower


# ---- 400/422 请求结构摘要（2026-12-17，定位 aigw glm-5.3-flash 带工具请求 400）----------------
# 仅当上游以 400/422 拒绝时，把本次请求的「结构性参数」摘要挂到异常对象上（
# wharttest_request_summary），由 runtime._log_upstream_rejection_detail 随响应体一起落日志。
# 脱敏红线：绝不记录 messages 正文、工具定义正文与任何密钥——messages 只记条数与是否含
# system，tools 只记数量与名称清单，其余只记标量参数与顶层参数名。排查完成后可整体删除。
_REJECT_SUMMARY_STATUSES = (400, 422)
_REJECT_SUMMARY_SAMPLING_KEYS = (
    "temperature",
    "top_p",
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "presence_penalty",
    "frequency_penalty",
)
_REJECT_SUMMARY_REASONING_KEYS = (
    "reasoning_effort",
    "reasoning",
    "thinking_enable",
    "enable_thinking",
    "thinking",
    "output_config",
)
# 工具与输出形态相关、取值为标量 / 小配置对象的其余参数（AgentScope 带 tools 时恒发 parallel_tool_calls）。
_REJECT_SUMMARY_MISC_KEYS = (
    "parallel_tool_calls",
    "modalities",
    "audio",
)
_REJECT_SUMMARY_TOOL_NAME_LIMIT = 50
_REJECT_SUMMARY_VALUE_LIMIT = 200


def _summary_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (bool, int, float, str))


def summarize_chat_request_kwargs(kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """提炼 chat.completions.create() 关键字参数的结构摘要（不含任何消息 / 工具正文）。"""
    summary: dict[str, Any] = {}
    messages = kwargs.get("messages")
    if not isinstance(messages, (list, tuple)):
        messages = kwargs.get("input")
    if isinstance(messages, (list, tuple)):
        summary["messageCount"] = len(messages)
        has_system = bool(kwargs.get("system"))
        if not has_system:
            for item in messages:
                role = str(item.get("role") or "").strip().lower() if isinstance(item, Mapping) else ""
                if role in {"system", "developer"}:
                    has_system = True
                    break
        summary["hasSystem"] = has_system
    tools = kwargs.get("tools")
    if isinstance(tools, (list, tuple)):
        names: list[str] = []
        for item in tools:
            fn = item.get("function") if isinstance(item, Mapping) else None
            name = fn.get("name") if isinstance(fn, Mapping) else None
            if not name and isinstance(item, Mapping):
                name = item.get("name")
            names.append(str(name or "?"))
        summary["toolCount"] = len(tools)
        summary["toolNames"] = names[:_REJECT_SUMMARY_TOOL_NAME_LIMIT]
    tool_choice = kwargs.get("tool_choice")
    if tool_choice is not None:
        summary["toolChoice"] = tool_choice if _summary_scalar(tool_choice) else str(tool_choice)
    summary["stream"] = bool(kwargs.get("stream"))
    for key in _REJECT_SUMMARY_SAMPLING_KEYS:
        if key in kwargs and kwargs[key] is not None:
            summary[key] = kwargs[key] if _summary_scalar(kwargs[key]) else str(kwargs[key])
    for key in (*_REJECT_SUMMARY_REASONING_KEYS, *_REJECT_SUMMARY_MISC_KEYS):
        if key in kwargs and kwargs[key] is not None:
            value = kwargs[key]
            if not _summary_scalar(value):
                value = json.dumps(value, ensure_ascii=False, default=str)[:_REJECT_SUMMARY_VALUE_LIMIT]
            summary[key] = value
    extra_body = kwargs.get("extra_body")
    if isinstance(extra_body, Mapping) and extra_body:
        summary["extraBodyKeys"] = sorted(str(k) for k in extra_body.keys())
    known = {
        "messages",
        "input",
        "system",
        "tools",
        "tool_choice",
        "stream",
        "extra_body",
        *_REJECT_SUMMARY_SAMPLING_KEYS,
        *_REJECT_SUMMARY_REASONING_KEYS,
        *_REJECT_SUMMARY_MISC_KEYS,
    }
    others = sorted(str(k) for k in kwargs.keys() if k not in known)
    if others:
        summary["otherParamKeys"] = others
    return summary


def attach_reject_request_summary(exc: BaseException, kwargs: Mapping[str, Any]) -> None:
    """仅当上游以 400/422 拒绝时挂上请求结构摘要；任何情况下不得干扰原始异常上抛。"""
    try:
        if getattr(exc, "status_code", None) not in _REJECT_SUMMARY_STATUSES:
            return
        exc.wharttest_request_summary = summarize_chat_request_kwargs(kwargs)
    except Exception:  # noqa: BLE001 - 诊断辅助绝不能干扰原始异常
        pass


def _install_reject_summary_hook(target: Any, method_name: str = "create") -> None:
    """Wrap an async SDK ``create`` method to attach structural request summaries on 400/422."""
    original = getattr(target, method_name, None)
    if original is None or getattr(original, "_wharttest_reject_hooked", False):
        return

    async def _wrapped(**kwargs: Any) -> Any:
        try:
            return await original(**kwargs)
        except Exception as exc:
            attach_reject_request_summary(exc, kwargs)
            raise

    _wrapped._wharttest_reject_hooked = True  # type: ignore[attr-defined]
    setattr(target, method_name, _wrapped)


class _CompatOpenAIChatModel(OpenAIChatModel):
    """OpenAIChatModel +「最大输出 Token」按上游认得的参数名下发（WHTEST-1073）。

    AgentScope 把 parameters.max_tokens 固定编成 max_completion_tokens：那是 OpenAI 官方推理
    模型（o 系列 / gpt-5）才要求的新参数名，OpenAI 兼容网关与第三方推理服务普遍只认
    max_tokens——收到 max_completion_tokens 直接忽略，模型配置里的上限就此静默失效（把它调成 1
    也照样输出完整回复）。这里只包住 SDK 的 chat.completions.create 这一个调用点：

    - OpenAI 官方域名：保持 SDK 行为（max_completion_tokens）；
    - 其余端点：发 max_tokens；上游明确回绝并点名要 max_completion_tokens 时，同一次调用里
      改用它重发一次，并记住该上游、之后直接用它。
    调用方经 generate_kwargs 显式传入的 max_tokens / max_completion_tokens 保持原值（显式值优先）。
    """

    def __init__(self, *, base_url: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._install_output_limit_compat((str(base_url), str(self.model)))

    def _install_output_limit_compat(self, upstream: tuple[str, str]) -> None:
        import openai

        bad_request = openai.BadRequestError
        completions = self.client.chat.completions
        original_create = completions.create

        async def create(**kwargs: Any) -> Any:
            renamed = False
            if "max_tokens" in kwargs:
                # 调用方逐次显式给了 max_tokens：它优先于模型参数，不再同时发两份上限。
                kwargs.pop("max_completion_tokens", None)
            elif "max_completion_tokens" in kwargs and _prefers_max_tokens(upstream):
                kwargs["max_tokens"] = kwargs.pop("max_completion_tokens")
                renamed = True
            try:
                return await original_create(**kwargs)
            except Exception as exc:
                # 400/422 时把请求结构摘要挂在异常上（runtime 的上游拒绝日志会用），再走原重试逻辑。
                attach_reject_request_summary(exc, kwargs)
                if isinstance(exc, bad_request) and renamed and _rejects_max_tokens(str(exc)):
                    _remember_completion_tokens_upstream(upstream)
                    kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
                    try:
                        return await original_create(**kwargs)
                    except Exception as retry_exc:
                        attach_reject_request_summary(retry_exc, kwargs)
                        raise
                raise

        completions.create = create  # type: ignore[method-assign]


_MAX_OUTPUT_TOKENS_CEILING = 10_000_000
_MIN_MODEL_TIMEOUT_SECONDS = 5
_MAX_MODEL_TIMEOUT_SECONDS = 3600


def _clamp_max_output_tokens(
    raw_max_tokens: int | None,
    *,
    context_size: int,
) -> int | None:
    """Clamp max_tokens only against context_size and global sanity ceiling (never stale provider caps)."""
    if raw_max_tokens is None:
        return None
    capped = min(raw_max_tokens, _MAX_OUTPUT_TOKENS_CEILING)
    if context_size > 0:
        capped = min(capped, context_size)
    return max(1, capped)


def build_chat_model(
    model_config: dict[str, Any],
    *,
    stream: bool = True,
    thinking_level: str | None = None,
    http_client: Any | None = None,
) -> ChatModelBase:
    """Build an AgentScope 2.0 ChatModelBase instance from WHartTest model config."""
    provider = str(model_config.get("provider") or "OpenAI").strip()
    provider_lower = provider.lower()
    raw_base_url = str(model_config.get("baseUrl") or "").strip()
    api_key = str(model_config.get("apiKey") or "").strip()
    model_id = str(
        model_config.get("modelId")
        or model_config.get("model")
        or model_config.get("name")
        or ""
    ).strip()
    if not model_id:
        raise ValueError("Model config is missing 'modelId'")

    effective_key = api_key or ("wharttest-keyless" if is_keyless_endpoint(raw_base_url) else "")
    context_size = parse_context_window(model_config.get("contextWindow"))
    timeout_s = float(
        max(
            _MIN_MODEL_TIMEOUT_SECONDS,
            min(int(model_config.get("timeout") or 300), _MAX_MODEL_TIMEOUT_SECONDS),
        )
    )
    temperature = _clamp_temperature(model_config.get("temperature"))
    top_p = _clamp_top_p(model_config.get("topP"))
    max_tokens = _clamp_max_output_tokens(
        _positive_int(model_config.get("maxOutput") or model_config.get("maxTokens")),
        context_size=context_size,
    )
    raw_level = str(thinking_level or model_config.get("defaultReasoningLevel") or "").strip().lower()
    level = raw_level
    mapped_explicitly = False
    # 服务商可给模型配「平台档位 → 上游档位」的映射（模型池的 level_mapping_json）：
    # 命中即替换档位，未配置或未命中时行为与旧记录完全一致（不改变任何现有取值）。
    level_mapping = model_config.get("levelMapping")
    if isinstance(level_mapping, dict) and raw_level:
        mapped = str(level_mapping.get(raw_level) or "").strip().lower()
        if mapped:
            level = mapped
            mapped_explicitly = True
    level = _normalize_reasoning_level(level, model_config, mapped_explicitly=mapped_explicitly)
    supports_reasoning = _model_supports_reasoning(model_config)
    protocol = _resolve_model_protocol(model_config)
    custom_headers = _extract_custom_headers(model_config)

    client_kwargs: dict[str, Any] = {
        "timeout": timeout_s,
        "max_retries": 0,
    }
    if custom_headers:
        client_kwargs["default_headers"] = custom_headers
    if http_client is not None:
        client_kwargs["http_client"] = http_client

    if protocol == "anthropic":
        base_url = normalize_base_url(raw_base_url, provider=provider, anthropic_native=True)
        anthropic_kwargs: dict[str, Any] = {}
        if max_tokens is not None:
            anthropic_kwargs["max_tokens"] = max_tokens
        if supports_reasoning:
            if level in _OFF_REASONING_LEVELS and _model_declares_off_level(model_config):
                anthropic_kwargs["thinking_enable"] = False
            elif level == "minimal":
                anthropic_kwargs["reasoning_effort"] = "low"
            elif level in _ANTHROPIC_EFFORTS:
                anthropic_kwargs["reasoning_effort"] = level
        anth_model = AnthropicChatModel(
            credential=AnthropicCredential(
                api_key=SecretStr(effective_key),
                base_url=base_url,
            ),
            model=model_id,
            parameters=AnthropicChatModel.Parameters(**anthropic_kwargs),
            stream=stream,
            max_retries=0,
            context_size=context_size,
            client_kwargs=client_kwargs,
        )
        _install_reject_summary_hook(anth_model.client.messages, "create")
        return anth_model

    base_url = normalize_base_url(raw_base_url, provider=provider, anthropic_native=False)

    if protocol == "openai-responses":
        resp_kwargs: dict[str, Any] = {
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if supports_reasoning:
            if level in _OFF_REASONING_LEVELS and _model_declares_off_level(model_config):
                resp_kwargs["thinking_enable"] = False
            elif level in _ACTIVE_REASONING_LEVELS:
                resp_kwargs["reasoning_effort"] = (
                    "xhigh" if level == "max" else (level if level in _OPENAI_CHAT_EFFORTS else "high")
                )
        resp_model = OpenAIResponseModel(
            credential=OpenAICredential(
                api_key=SecretStr(effective_key),
                base_url=base_url,
            ),
            model=model_id,
            parameters=OpenAIResponseModel.Parameters(**resp_kwargs),
            stream=stream,
            max_retries=0,
            context_size=context_size,
            client_kwargs=client_kwargs,
        )
        _install_reject_summary_hook(resp_model.client.responses, "create")
        return resp_model

    if provider_lower in {"qwen", "dashscope"} or "dashscope" in base_url.lower():
        dash_kwargs: dict[str, Any] = {
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": top_p,
        }
        if supports_reasoning:
            if level in _OFF_REASONING_LEVELS and _model_declares_off_level(model_config):
                dash_kwargs["thinking_enable"] = False
            elif level in _ACTIVE_REASONING_LEVELS:
                dash_kwargs["thinking_enable"] = True
        return _CompatDashScopeChatModel(
            credential=DashScopeCredential(
                api_key=SecretStr(effective_key),
                base_url=base_url,
            ),
            model=model_id,
            parameters=DashScopeChatModel.Parameters(**dash_kwargs),
            stream=stream,
            max_retries=0,
            context_size=context_size,
            client_kwargs=client_kwargs,
        )

    # 模型 id 本身就是 DeepSeek 的也算（经公司网关或别的 OpenAI 兼容中转托管时，提供方与地址里都看不出来）：
    # 必须走 DeepSeekChatModel——开关思考均通过 thinking.type（enabled/disabled）下发，
    # 不再写死旧模型名白名单，严格按模型配置 reasoningLevels 与当前档位决定。
    if (
        provider_lower == "deepseek"
        or "deepseek" in base_url.lower()
        or "deepseek" in model_id.lower()
    ):
        ds_kwargs: dict[str, Any] = {
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": top_p,
        }
        if supports_reasoning:
            if level in _OFF_REASONING_LEVELS and _model_declares_off_level(model_config):
                ds_kwargs["thinking_enable"] = False
            elif level in _ACTIVE_REASONING_LEVELS:
                ds_kwargs["thinking_enable"] = True
                if level in {"high", "xhigh", "max"}:
                    ds_kwargs["reasoning_effort"] = "max" if level in {"xhigh", "max"} else "high"
        return _CompatDeepSeekChatModel(
            credential=DeepSeekCredential(
                api_key=SecretStr(effective_key),
                base_url=base_url,
            ),
            model=model_id,
            parameters=DeepSeekChatModel.Parameters(**ds_kwargs),
            stream=stream,
            max_retries=0,
            context_size=context_size,
            client_kwargs=client_kwargs,
        )

    openai_kwargs: dict[str, Any] = {
        "max_tokens": max_tokens,
        "temperature": temperature,
        "top_p": top_p,
    }
    if supports_reasoning:
        if level in _OFF_REASONING_LEVELS and _model_declares_off_level(model_config):
            openai_kwargs["thinking_enable"] = False
        elif level in _ACTIVE_REASONING_LEVELS:
            openai_kwargs["reasoning_effort"] = _resolve_openai_chat_effort(
                level,
                base_url=base_url,
                model_config=model_config,
                mapped_explicitly=mapped_explicitly,
            )

    return _CompatOpenAIChatModel(
        credential=OpenAICredential(
            api_key=SecretStr(effective_key),
            base_url=base_url,
        ),
        model=model_id,
        parameters=OpenAIChatModel.Parameters(**openai_kwargs),
        stream=stream,
        max_retries=0,
        context_size=context_size,
        client_kwargs=client_kwargs,
        base_url=base_url,
    )


async def close_chat_model(model: ChatModelBase | None) -> None:
    """Close underlying async HTTP clients held by an AgentScope ChatModel."""
    if model is None:
        return
    client = getattr(model, "client", None)
    if client is None:
        return
    close_fn = getattr(client, "close", None)
    if close_fn is None:
        return
    res = close_fn()
    if res is not None and hasattr(res, "__await__"):
        await res
