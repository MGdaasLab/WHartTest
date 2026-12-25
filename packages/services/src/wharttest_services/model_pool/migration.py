"""存量模型池迁移：旧快照 _models 的扁平记录 → 服务商 + 模型两张表的行。

纯函数（分组 / 字段映射）与落库动作分开：分组可单测、可按 --dry-run 只算不写；
落库由 CoreModelPoolService.migrate_legacy 负责（备份、迁移标记、告警）。

本模块只在真正迁移时被导入（service 内部惰性 import），因此可以安全地依赖 ai_gateway.common：
ai_gateway.models 在导入期会反向依赖 model_pool，模块级互相 import 会成环。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .service import PROTOCOLS, fingerprint_of, infer_protocol, normalize_base_url

# 迁移告警只记 id 与原因，绝不带 Key / 请求头值。
WARN_UNKNOWN_PROTOCOL = "unknown_protocol"
WARN_DANGLING_FALLBACK = "dangling_fallback"
WARN_SKIPPED_RECORD = "skipped_record"


def snapshot_digest(records: Any) -> str:
    """一份模型记录（旧快照 _models 或它的投影）的内容摘要：与键序、进程无关。

    备份行的主键由它决定——同一份快照无论重试多少次只有一行备份；已迁移的池与快照对不上时，
    也先按它核对「这份快照是不是就是迁移前那一份」。
    """
    canonical = {str(key): value for key, value in dict(records or {}).items() if isinstance(value, dict)}
    encoded = json.dumps(
        canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]


def snapshot_digest_of_json(raw: Any) -> str | None:
    """备份行 payload_json 的同口径摘要；不是合法 JSON 对象时返回 None。"""
    try:
        parsed = json.loads(str(raw or ""))
    except ValueError:
        return None
    return snapshot_digest(parsed) if isinstance(parsed, dict) else None


def backup_id_for(digest: str) -> str:
    return f"abkp-{digest}"


@dataclass
class LegacyGroup:
    """一组共享连接信息的旧记录 → 一个服务商行。"""

    protocol: str
    base_url: str
    api_key: str
    provider_key: str
    custom_headers: dict[str, str] = field(default_factory=dict)
    model_ids: list[str] = field(default_factory=list)
    # 同组内已出现过的非空上游模型 ID（小写）：存量迁移不得在同一服务商下落重复的上游 ID，
    # 否则会被「服务商 × 模型 ID」部分唯一索引（WHTEST-1292）整批拒掉。
    upstream_seen: set[str] = field(default_factory=set)

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (
            self.protocol,
            self.base_url,
            fingerprint_of(self.api_key),
            json.dumps(dict(sorted(self.custom_headers.items())), ensure_ascii=False),
        )

    @property
    def host(self) -> str:
        try:
            return urlsplit(self.base_url).hostname or ""
        except ValueError:
            return ""


@dataclass
class MigrationPlan:
    groups: list[LegacyGroup] = field(default_factory=list)
    models: list[tuple[str, LegacyGroup]] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _headers(record: dict[str, Any]) -> dict[str, str]:
    raw = record.get("customHeaders")
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if _text(k) and _text(v)}


def _protocol(record: dict[str, Any]) -> str:
    """旧记录 → 合法协议：vendor 是协议就用它，否则按 Base URL 推断（与兼容写接口同一口径）。"""
    return infer_protocol(record.get("vendor"), record.get("baseUrl"))


def plan_migration(records: Any) -> MigrationPlan:
    """按（协议、规范化 Base URL、Key 指纹、请求头）分组；同组共用一个服务商。"""
    from ..ai_gateway.common import upgrade_legacy_model_records

    plan = MigrationPlan()
    normalized, _changed = upgrade_legacy_model_records(records)
    by_key: dict[tuple[str, str, str, str], LegacyGroup] = {}
    for raw_id, raw in normalized.items():
        if not isinstance(raw, dict):
            plan.warnings.append({"modelId": str(raw_id), "reason": WARN_SKIPPED_RECORD})
            continue
        record = dict(raw)
        model_id = _text(record.get("id")) or str(raw_id)
        if _text(record.get("vendor")).lower() not in PROTOCOLS:
            plan.warnings.append({"modelId": model_id, "reason": WARN_UNKNOWN_PROTOCOL})
        candidate = LegacyGroup(
            protocol=_protocol(record),
            base_url=normalize_base_url(_text(record.get("baseUrl"))),
            api_key=_text(record.get("apiKey")),
            provider_key=_text(record.get("provider")) or "custom",
            custom_headers=_headers(record),
        )
        group = by_key.get(candidate.key)
        if group is None:
            group = candidate
            by_key[candidate.key] = group
            plan.groups.append(group)
        if model_id in group.model_ids:
            # 同一 id 出现两次（快照被手改过）：只搬一次，第二条记告警。
            plan.warnings.append({"modelId": model_id, "reason": WARN_SKIPPED_RECORD})
            continue
        upstream = _text(record.get("modelId")).lower()
        if upstream and upstream in group.upstream_seen:
            # 同服务商下重复的上游模型 ID（WHTEST-1292）：只搬第一条，其余记告警，不整批失败。
            plan.warnings.append({"modelId": model_id, "reason": WARN_SKIPPED_RECORD})
            continue
        if upstream:
            group.upstream_seen.add(upstream)
        group.model_ids.append(model_id)
        plan.models.append((model_id, group))
    return plan


def unique_provider_name(base: str, used: set[str], *, host: str = "") -> str:
    """名称唯一（不区分大小写）：先试预设键，再追加主机名，最后从 2 起加序号。"""
    key = _text(base) or "custom"
    if key.lower() not in used:
        return key
    if host and f"{key} · {host}".lower() not in used:
        return f"{key} · {host}"
    index = 2
    while f"{key} · {index}".lower() in used:
        index += 1
    return f"{key} · {index}"


def unique_model_name(base: str, used: set[str], *, fallback: str = "") -> str:
    """模型名称唯一（不区分大小写）：重名追加「· 2」起的序号，绝不因重名丢掉整次迁移。"""
    key = _text(base) or _text(fallback) or "model"
    if key.lower() not in used:
        return key
    index = 2
    while f"{key} · {index}".lower() in used:
        index += 1
    return f"{key} · {index}"


def model_row_fields(record: dict[str, Any], provider_id: str, *, sort_order: int = 0) -> dict[str, Any]:
    """旧扁平记录 → 模型行字段（连接信息留在服务商上）。"""
    model_type = _text(record.get("modelType")) or "chat"
    raw_levels = record.get("reasoningLevels")
    levels = [str(item) for item in raw_levels] if isinstance(raw_levels, list) else []
    default_level = _text(record.get("defaultReasoningLevel"))
    if model_type == "chat":
        if levels and default_level not in levels:
            default_level = levels[0]
    else:
        default_level = default_level if default_level in levels else ""
    raw_mapping = record.get("levelMapping")
    mapping = (
        {str(k): str(v) for k, v in raw_mapping.items() if _text(k) and _text(v)}
        if isinstance(raw_mapping, dict)
        else {}
    )
    raw_fallback = record.get("fallbackModel")
    fallback = _text(raw_fallback) if isinstance(raw_fallback, str) else ""
    raw_iters = record.get("maxIters")
    return {
        "provider_id": provider_id,
        "name": _text(record.get("name")) or _text(record.get("id")),
        "model_id": _text(record.get("modelId")),
        "model_type": model_type,
        "context_window": _text(record.get("contextWindow")) or "128K",
        "max_output": int(record.get("maxOutput") or 8192),
        "reasoning_levels": levels,
        "default_reasoning_level": default_level,
        "level_mapping": mapping,
        "supports_vision": bool(record.get("supportsVision")),
        "supports_tools": bool(record.get("supportsTools", True)),
        "temperature": float(record.get("temperature", 0.3)),
        "top_p": float(record.get("topP", 0.95)),
        "max_iters": int(raw_iters) if isinstance(raw_iters, int) else None,
        "timeout": int(record.get("timeout") or 300),
        "concurrency": int(record.get("concurrency") or 8),
        "stream": bool(record.get("stream", True)),
        "fallback_model_id": fallback or None,
        "system_prompt": _text(record.get("systemPrompt")),
        "enabled": bool(record.get("enabled", True)),
        "is_default": bool(record.get("isDefault")),
        "sort_order": int(sort_order),
    }
