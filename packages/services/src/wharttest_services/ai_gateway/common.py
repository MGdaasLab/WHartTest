"""Shared constants, presets, HTTP probe helper, and model/policy parsers for AI Gateway."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime
from typing import Any
from urllib.parse import urlparse, urlsplit

import httpx
from wharttest_contracts import ServiceError

from ..chat.common import MAX_MODEL_MAX_ITERS, MIN_MODEL_MAX_ITERS
from ..mcp_client import mask_secret_value

_LEGACY_PLATFORM_ENDPOINT = "https://wharttest.local/mcp"
_DEFAULT_PLATFORM_ENDPOINT = "http://127.0.0.1:8080/mcp"


# 无需 API Key 即可访问的本地推理端点（Ollama / vLLM / LM Studio 等）。
_LOCAL_KEYLESS_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}

# 模块路由在模型池为空时的占位文案（前端据此展示"去新增模型"的空态，而不是假模型名）。
MODULE_ROUTING_UNCONFIGURED = "未配置模型"

# 基座只保留两个能力模块：LLM 对话（快捷对话复用同一条路由）与对话标题总结。
# 需求、用例、执行、知识图谱等业务域已随插件体系移除，它们的路由项不再进入注册表；
# 历史快照里残留的模块在加载时被丢弃（见 filter_module_routing_state）。
MODULE_ROUTING_SPECS: tuple[dict[str, Any], ...] = (
    {
        "module": "llm_chat",
        "name": "LLM 对话",
        "description": "多轮对话、工具调用与快捷问答",
        "vector": False,
    },
    {
        "module": "chat_title_summary",
        "name": "对话标题总结",
        "description": "会话标题、摘要与关键词提炼",
        "vector": False,
    },
)

MODULE_ROUTING_KEYS: tuple[str, ...] = tuple(str(spec["module"]) for spec in MODULE_ROUTING_SPECS)


def default_module_routing() -> dict[str, dict[str, Any]]:
    """按注册表生成默认路由表：selectedModel=None 表示继承默认模型。"""
    return {
        str(spec["module"]): {
            **spec,
            "selectedModel": None,
            "lastCalled": "暂无调用",
        }
        for spec in MODULE_ROUTING_SPECS
    }


def filter_module_routing_state(raw: Any) -> dict[str, dict[str, Any]]:
    """把历史快照里的路由状态收敛到当前注册表。

    旧库（基座收敛前）存过业务域模块的路由；未知模块直接丢弃且不回写，
    已知模块只保留可解释的字段。返回值的键恒等于注册表里的两个模块。
    """
    state = default_module_routing()
    if not isinstance(raw, dict):
        return state
    for key, candidate in raw.items():
        if key not in state or not isinstance(candidate, dict):
            continue
        selected = candidate.get("selectedModel")
        state[key]["selectedModel"] = selected if isinstance(selected, str) and selected else None
        last_called = candidate.get("lastCalled")
        if isinstance(last_called, str) and last_called:
            state[key]["lastCalled"] = last_called
    return state


def _is_keyless_endpoint(base_url: str) -> bool:
    """判断端点是否属于本地推理服务：这类服务默认不校验密钥，可以直接发起真实请求。"""
    parsed = urlparse(base_url)
    host = (parsed.hostname or "").lower()
    if host in _LOCAL_KEYLESS_HOSTS:
        return True
    return parsed.port == 11434 or "11434" in base_url


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> tuple[int, str]:
    """Execute an HTTP/HTTPS request via httpx, falling back to curl.exe if local Python _ssl DLL is unavailable."""
    hdrs = dict(headers or {})
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            resp = client.request(method, url, headers=hdrs, json=json_body)
            return resp.status_code, resp.text
    except Exception as httpx_exc:
        curl_bin = shutil.which("curl.exe") or shutil.which("curl")
        if not curl_bin:
            raise httpx_exc
        cmd = [
            curl_bin,
            "-sS",
            "-L",
            "-m",
            str(max(5, int(timeout))),
            "-w",
            "\n__WH_HTTP_STATUS__:%{http_code}",
            "-X",
            method.upper(),
        ]
        for k, v in hdrs.items():
            cmd.extend(["-H", f"{k}: {v}"])
        stdin_bytes: bytes | None = None
        if json_body is not None:
            stdin_bytes = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            cmd.extend(["--data-binary", "@-"])
        cmd.append(url)
        proc = subprocess.run(cmd, input=stdin_bytes, capture_output=True, check=False)
        out = proc.stdout.decode("utf-8", errors="replace")
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        if "__WH_HTTP_STATUS__:" in out:
            body_text, status_part = out.rsplit("__WH_HTTP_STATUS__:", 1)
            status_code = int(status_part.strip() or "0")
            if status_code == 0:
                raise RuntimeError(err or "无法连接到远端模型服务") from httpx_exc
            return status_code, body_text.strip()
        raise RuntimeError(err or str(httpx_exc)) from httpx_exc


PROVIDER_REASONING_PRESETS: dict[str, dict[str, Any]] = {
    "DeepSeek": {
        "protocol": "openai-completions",
        "baseUrl": "https://api.deepseek.com/v1",
        "defaultModelId": "deepseek-chat",
        "contextWindow": "128K",
        "defaultMaxOutput": 8192,
        "levels": ["off", "low", "medium", "high"],
        "defaultLevel": "medium",
    },
    "Qwen": {
        "protocol": "openai-completions",
        "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "defaultModelId": "qwen-max",
        "contextWindow": "128K",
        "defaultMaxOutput": 8192,
        "levels": ["off", "low", "medium", "high"],
        "defaultLevel": "medium",
    },
    "OpenAI": {
        "protocol": "openai-completions",
        "baseUrl": "https://api.openai.com/v1",
        "defaultModelId": "gpt-5",
        "contextWindow": "256K",
        "defaultMaxOutput": 8192,
        "levels": ["minimal", "low", "medium", "high"],
        "defaultLevel": "high",
    },
    "Anthropic": {
        "protocol": "anthropic",
        "baseUrl": "https://api.anthropic.com/v1",
        "defaultModelId": "claude-sonnet-4-20260514",
        "contextWindow": "200K",
        "defaultMaxOutput": 8192,
        "levels": ["off", "low", "medium", "high", "xhigh"],
        "defaultLevel": "high",
    },
    "Google Gemini": {
        "protocol": "openai-completions",
        "baseUrl": "https://generativelanguage.googleapis.com/v1beta/openai",
        "defaultModelId": "gemini-2.5-pro",
        "contextWindow": "1M",
        "defaultMaxOutput": 8192,
        "levels": ["off", "minimal", "low", "medium", "high"],
        "defaultLevel": "medium",
    },
    "Azure OpenAI": {
        "protocol": "openai-completions",
        "baseUrl": "https://example.openai.azure.com/openai/deployments/gpt-5",
        "defaultModelId": "gpt-5",
        "contextWindow": "128K",
        "defaultMaxOutput": 8192,
        "levels": ["minimal", "low", "medium", "high"],
        "defaultLevel": "high",
    },
    "Moonshot": {
        "protocol": "openai-completions",
        "baseUrl": "https://api.moonshot.cn/v1",
        "defaultModelId": "kimi-k2-thinking",
        "contextWindow": "128K",
        "defaultMaxOutput": 8192,
        "levels": ["off", "low", "medium", "high"],
        "defaultLevel": "medium",
    },
    "Zhipu": {
        "protocol": "openai-completions",
        "baseUrl": "https://open.bigmodel.cn/api/paas/v4",
        "defaultModelId": "glm-4.5",
        "contextWindow": "128K",
        "defaultMaxOutput": 8192,
        "levels": ["off", "low", "medium", "high"],
        "defaultLevel": "medium",
    },
    "Volcengine": {
        "protocol": "openai-completions",
        "baseUrl": "https://ark.cn-beijing.volces.com/api/v3",
        "defaultModelId": "doubao-seed-1-6",
        "contextWindow": "256K",
        "defaultMaxOutput": 8192,
        "levels": ["off", "minimal", "low", "medium", "high"],
        "defaultLevel": "medium",
    },
    "MiniMax": {
        "protocol": "openai-completions",
        "baseUrl": "https://api.minimax.chat/v1",
        "defaultModelId": "MiniMax-M1",
        "contextWindow": "1M",
        "defaultMaxOutput": 8192,
        "levels": ["off", "low", "medium", "high"],
        "defaultLevel": "medium",
    },
    "OpenRouter": {
        "protocol": "openai-completions",
        "baseUrl": "https://openrouter.ai/api/v1",
        "defaultModelId": "openai/gpt-5",
        "contextWindow": "128K",
        "defaultMaxOutput": 8192,
        "levels": ["off", "minimal", "low", "medium", "high", "xhigh"],
        "defaultLevel": "medium",
    },
    "SiliconFlow": {
        "protocol": "openai-completions",
        "baseUrl": "https://api.siliconflow.cn/v1",
        "defaultModelId": "deepseek-ai/DeepSeek-V3",
        "contextWindow": "128K",
        "defaultMaxOutput": 8192,
        "levels": ["off", "low", "medium", "high"],
        "defaultLevel": "medium",
    },
    "Ollama": {
        "protocol": "openai-completions",
        "baseUrl": "http://127.0.0.1:11434/v1",
        "defaultModelId": "qwen3:32b",
        "contextWindow": "64K",
        "defaultMaxOutput": 8192,
        "levels": ["off", "low", "medium", "high"],
        "defaultLevel": "medium",
    },
    "vLLM": {
        "protocol": "openai-completions",
        "baseUrl": "http://127.0.0.1:8000/v1",
        "defaultModelId": "default",
        "contextWindow": "128K",
        "defaultMaxOutput": 8192,
        "levels": ["off", "low", "medium", "high"],
        "defaultLevel": "off",
    },
}

_MODEL_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
_MAX_MODEL_CUSTOM_HEADERS = 20
_MAX_MODEL_HEADER_VALUE_LEN = 2048
_MAX_MODEL_SYSTEM_PROMPT_CHARS = 100_000
_MIN_MODEL_TIMEOUT_SECONDS = 5
_MAX_MODEL_TIMEOUT_SECONDS = 3600
_MIN_MODEL_CONCURRENCY = 1
_MAX_MODEL_CONCURRENCY = 1024


def _normalize_model_custom_headers(
    raw: Any,
    existing: dict[str, str] | None = None,
    *,
    allow_empty_new: bool = False,
) -> dict[str, str]:
    """校验并合并模型自定义请求头：禁止 CRLF 注入；编辑态空值沿用已存同名头。"""
    prev = {str(k): str(v) for k, v in (existing or {}).items() if str(k).strip() and str(v)}
    if raw is None:
        return prev
    if not isinstance(raw, dict):
        raise ServiceError("invalid_custom_headers", "自定义请求头必须为键值对对象", http_status=400)
    if len(raw) > _MAX_MODEL_CUSTOM_HEADERS:
        raise ServiceError(
            "invalid_custom_headers",
            f"自定义请求头最多配置 {_MAX_MODEL_CUSTOM_HEADERS} 项",
            http_status=400,
        )
    prev_lower = {k.lower(): v for k, v in prev.items()}
    normalized: dict[str, str] = {}
    for raw_key, raw_val in raw.items():
        key = str(raw_key or "").strip()
        if not key or not _MODEL_HEADER_NAME_RE.match(key):
            raise ServiceError("invalid_custom_headers", f"非法请求头名称：{key!r}", http_status=400)
        val_text = "" if raw_val is None else str(raw_val).strip()
        if not val_text:
            kept = prev.get(key) or prev_lower.get(key.lower()) or ""
            if kept:
                normalized[key] = kept
                continue
            if allow_empty_new:
                continue
            raise ServiceError("invalid_custom_headers", f"请求头 {key} 的值不能为空", http_status=400)
        if any(ch in val_text for ch in ("\r", "\n", "\x00")):
            raise ServiceError("invalid_custom_headers", f"请求头 {key} 包含非法换行字符", http_status=400)
        if len(val_text) > _MAX_MODEL_HEADER_VALUE_LEN:
            raise ServiceError("invalid_custom_headers", f"请求头 {key} 的值过长", http_status=400)
        normalized[key] = val_text
    return normalized


def _parse_model_float(
    raw: Any,
    default: float,
    *,
    field_label: str,
    min_val: float,
    max_val: float,
    exclusive_min: bool = False,
) -> float:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ServiceError("invalid_model_param", f"{field_label} 必须为数字", http_status=400)
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ServiceError("invalid_model_param", f"{field_label} 必须为有效数字", http_status=400) from exc
    if value != value or (value <= min_val if exclusive_min else value < min_val) or value > max_val:
        bound = f"({min_val}, {max_val}]" if exclusive_min else f"[{min_val}, {max_val}]"
        raise ServiceError("invalid_model_param", f"{field_label} 须在 {bound} 范围内", http_status=400)
    return value


def _parse_model_int(
    raw: Any,
    default: int,
    *,
    field_label: str,
    min_val: int,
    max_val: int,
) -> int:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ServiceError("invalid_model_param", f"{field_label} 必须为整数", http_status=400)
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ServiceError("invalid_model_param", f"{field_label} 必须为有效整数", http_status=400) from exc
    if value < min_val or value > max_val:
        raise ServiceError("invalid_model_param", f"{field_label} 须在 {min_val}–{max_val} 范围内", http_status=400)
    return value


_DEFAULT_MAX_OUTPUT_TOKENS = 8192
_MAX_OUTPUT_TOKENS_CEILING = 10_000_000
_TOKEN_SHORTHAND_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([KkMm]?)\s*$")
_PLAIN_INT_RE = re.compile(r"[+-]?[0-9]+")


def _parse_model_max_iters(raw: Any) -> int | None:
    """解析模型配置的「每轮最大步数」（``maxIters``）：留空返回 None，表示沿用对话侧缺省。

    只接受 1–100000 的整数（整数值的浮点与纯数字串也算）；0、负数、超出范围与非整数（如 8.5、"abc"）
    一律拒绝，不像 ``_parse_model_int`` 那样把浮点静默截断。范围取自对话侧
    ``MIN_MODEL_MAX_ITERS`` / ``MAX_MODEL_MAX_ITERS``（WHTEST-1218：上限 200 → 100000）。
    """

    def _invalid(message: str) -> ServiceError:
        return ServiceError("invalid_model_param", message, data={"field": "maxIters"}, http_status=400)

    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    value: int
    if isinstance(raw, bool):
        raise _invalid("每轮最大步数必须为整数")
    if isinstance(raw, float):
        if not raw.is_integer():
            raise _invalid("每轮最大步数必须为整数")
        value = int(raw)
    elif isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and _PLAIN_INT_RE.fullmatch(raw.strip()):
        value = int(raw.strip())
    else:
        raise _invalid("每轮最大步数必须为整数")
    if value < MIN_MODEL_MAX_ITERS or value > MAX_MODEL_MAX_ITERS:
        raise _invalid(f"每轮最大步数须在 {MIN_MODEL_MAX_ITERS}–{MAX_MODEL_MAX_ITERS} 范围内")
    return value


def parse_context_window_tokens(raw: Any) -> int | None:
    """Parse display context window like '128K' or '1M' into integer tokens (None if unparseable)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float):
        return int(raw) if raw == raw and raw > 0 and raw.is_integer() else None
    match = _TOKEN_SHORTHAND_RE.match(str(raw))
    if not match:
        return None
    num = float(match.group(1))
    if num <= 0:
        return None
    scale = {"": 1, "K": 1000, "M": 1_000_000}[match.group(2).upper()]
    return int(round(num * scale))


def resolve_max_output_ceiling(context_window: Any) -> int:
    """Return effective maxOutput ceiling: context window if parseable, bounded by global sanity cap."""
    ctx_tokens = parse_context_window_tokens(context_window)
    if ctx_tokens is not None and ctx_tokens > 0:
        return min(ctx_tokens, _MAX_OUTPUT_TOKENS_CEILING)
    return _MAX_OUTPUT_TOKENS_CEILING


def clamp_model_max_output(
    raw_max: int,
    *,
    context_window: str,
) -> int:
    """Clamp saved/legacy `maxOutput` down only to context-window and global sanity ceilings."""
    ceiling = resolve_max_output_ceiling(context_window)
    return max(1, min(int(raw_max), ceiling))


def _parse_model_token_int(
    raw: Any,
    default: int,
    *,
    field_label: str,
    min_val: int,
    max_val: int,
) -> int:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ServiceError("invalid_model_param", f"{field_label} 必须为有效整数或如 128K 的容量值", http_status=400)
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float):
        if raw != raw or not raw.is_integer():
            raise ServiceError("invalid_model_param", f"{field_label} 必须为整数", http_status=400)
        value = int(raw)
    else:
        match = _TOKEN_SHORTHAND_RE.match(str(raw))
        if not match:
            raise ServiceError("invalid_model_param", f"{field_label} 格式无效（支持整数或如 128K）", http_status=400)
        num = float(match.group(1))
        unit = match.group(2).upper()
        if unit == "" and "." in match.group(1):
            raise ServiceError("invalid_model_param", f"{field_label} 必须为整数", http_status=400)
        scale = {"": 1, "K": 1000, "M": 1_000_000}[unit]
        value = int(round(num * scale))
    if value < min_val or value > max_val:
        raise ServiceError("invalid_model_param", f"{field_label} 须在 {min_val}–{max_val} 范围内", http_status=400)
    return value


_LEGACY_DEFAULT_MODEL_TIMEOUT = 60  # 2026-12-01 之前的模型池默认超时；之后默认 300 秒


def upgrade_legacy_model_records(
    records: Any,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """恢复旧快照的模型池时修正一行旧默认值：``timeout`` 仍是旧的 60 秒的视为没显式配过，改成新的默认 300。

    60 是默认值改版前服务端新建模型时写进记录的（与「用户显式填了 60」在数据上无法区分）；超时放宽只是让长调用不再
    被误杀，管理员仍可在模型配置里改回。别的字段、认不出的记录原样保留（只收 dict，键转成字符串）。

    返回 ``(记录, 是否有改动)``：有改动时调用方要把恢复结果立刻回写一次快照，否则库里一直留着旧的 60、与运行态不一致。"""
    out: dict[str, dict[str, Any]] = {}
    changed = False
    if not isinstance(records, dict):
        return out, changed
    for key, value in records.items():
        if not isinstance(value, dict):
            continue
        record = dict(value)
        # 只迁一次：打上标记后不再动它——管理员之后在模型配置里改回 60 秒也不会每次重启又被改回 300
        if not record.get("_legacyTimeoutUpgraded") and record.get("timeout") == _LEGACY_DEFAULT_MODEL_TIMEOUT:
            record["timeout"] = 300
            record["_legacyTimeoutUpgraded"] = True
            changed = True
        out[str(key)] = record
    return out, changed


def _serialize_model_record(record: dict[str, Any]) -> dict[str, Any]:
    """对外序列化模型记录：剥离明文 API Key 与自定义请求头值，补齐旧快照缺省字段。"""
    out = dict(record)
    out.pop("_legacyTimeoutUpgraded", None)  # 内部迁移标记：不出现在接口与界面里
    raw_key = str(out.pop("apiKey", "") or "")
    out["hasApiKey"] = bool(raw_key)
    out["apiKeyMasked"] = (
        f"{raw_key[:4]}****{raw_key[-4:]}" if len(raw_key) >= 8 else ("****" if raw_key else "")
    )
    raw_headers = out.pop("customHeaders", None)
    clean_headers = (
        {str(k): str(v) for k, v in raw_headers.items() if str(k).strip() and str(v)}
        if isinstance(raw_headers, dict)
        else {}
    )
    out["customHeaderNames"] = sorted(clean_headers.keys())
    out["customHeadersMasked"] = {k: mask_secret_value(v) for k, v in clean_headers.items()}
    out.setdefault("temperature", 0.3)
    out.setdefault("topP", 0.95)
    out.setdefault("maxOutput", _DEFAULT_MAX_OUTPUT_TOKENS)
    if str(out.get("modelType") or "chat") == "chat" and isinstance(out.get("maxOutput"), int):
        out["maxOutput"] = clamp_model_max_output(
            out["maxOutput"],
            context_window=str(out.get("contextWindow") or ""),
        )
    # 默认超时按大模型一次调用的实际耗时给足（差异说明这类长输出的单次调用可达一两分钟；模型配置里可改，5–3600 秒）
    out.setdefault("timeout", 300)
    out.setdefault("concurrency", 8)
    # 老快照没有「每轮最大步数」：回显 null（= 沿用对话侧缺省 MAX_AGENT_ITERS），与运行时回退一致。
    out.setdefault("maxIters", None)
    out.setdefault("stream", True)
    out.setdefault("fallbackEnabled", False)
    out.setdefault("fallbackModel", None)
    out.setdefault("systemPrompt", "")
    out["supportsVision"] = bool(out.get("supportsVision", False))
    out["supportsTools"] = bool(out.get("supportsTools", True))
    out.setdefault("scope", "platform")
    return out


def _now_local_iso() -> str:
    """带本机时区偏移的 ISO 时间（例如 2026-11-21T23:40:00+08:00）。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _same_model_endpoint(saved_url: str, requested_url: str) -> bool:
    """Return True only when caller's requested URL targets the saved model endpoint."""
    a = urlsplit(str(saved_url or "").strip())
    b = urlsplit(str(requested_url or "").strip())
    if not a.scheme or not a.netloc or not b.scheme or not b.netloc:
        return False
    return (
        a.scheme.lower() == b.scheme.lower()
        and a.netloc.lower() == b.netloc.lower()
        and a.path.rstrip("/") == b.path.rstrip("/")
    )


def _extract_model_policy(
    project_policy: Any | None,
    *,
    extra_allowed_ids: set[str] | None = None,
) -> tuple[str, set[str], str]:
    """Extract normalized (mode, allowed_model_ids, default_model_id) from a project policy."""
    if project_policy is None:
        return "all", set(), ""
    models_section: Any
    if hasattr(project_policy, "models"):
        models_section = project_policy.models
    elif isinstance(project_policy, dict) and (
        "models" in project_policy
        or (
            "mode" not in project_policy
            and "allowedModelIds" not in project_policy
            and "allowed_model_ids" not in project_policy
        )
    ):
        models_section = project_policy.get("models")
    else:
        models_section = project_policy

    if models_section is None:
        return "all", set(), ""
    if isinstance(models_section, dict):
        raw_mode = str(models_section.get("mode") or "all").strip()
        raw_ids = (
            models_section.get("allowedModelIds")
            if "allowedModelIds" in models_section
            else models_section.get("allowed_model_ids")
        )
        raw_default = (
            models_section.get("defaultModelId")
            if "defaultModelId" in models_section
            else models_section.get("default_model_id")
        )
    else:
        raw_mode = str(getattr(models_section, "mode", "all") or "all").strip()
        raw_ids = getattr(models_section, "allowed_model_ids", [])
        raw_default = getattr(models_section, "default_model_id", "")

    mode = "custom" if raw_mode == "custom" else "all"
    allowed_ids = {str(mid).strip() for mid in (raw_ids or []) if str(mid).strip()}
    default_id = str(raw_default or "").strip()
    if mode == "custom" and default_id and default_id not in allowed_ids:
        if not (extra_allowed_ids and default_id in extra_allowed_ids):
            default_id = ""
    return mode, allowed_ids, default_id
