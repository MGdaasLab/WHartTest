"""models.dev 开源模型元数据目录同步与推荐参数匹配服务。

职责与边界：
- 仅用于给模型配置提供「自动填充推荐值」（上下文窗口、最大输出、多模态、工具调用、推理档位、模型类型），
  绝不作为模型保存或运行的硬拦截上限；
- 独立挂载在控制面 `PlatformRuntime.model_catalog`，不进入 `CoreAiGatewayService` 与 L1 pickle 快照，
  也不维护模块级可变全局状态；
- 支持本地磁盘精简缓存（原子落盘）、后台定时刷新（默认 24 小时 TTL）、失败冷却与完全离线降级。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .common import _MAX_OUTPUT_TOKENS_CEILING

logger = logging.getLogger("wharttest_services.ai_gateway.model_catalog")

# 默认走国内可达的镜像仓库（GitHub Actions 定时从 models.dev 同步的快照），地址写死在代码里、
# 不提供环境变量切换；内网 / 离线部署显式传 source_url=None（或 "off" 等禁用标记）彻底关闭远端同步。
DEFAULT_MODEL_CATALOG_URL = "https://raw.githubusercontent.com/duanxiangchun/models/main/api.json"

DEFAULT_CATALOG_TTL_SECONDS = 86_400.0  # 24 小时
FAILURE_COOLDOWN_SECONDS = 300.0  # 拉取失败后 5 分钟内不再反复触发按需后台刷新
MAX_CATALOG_RESPONSE_BYTES = 32 * 1024 * 1024  # 32 MiB 硬上限
_CATALOG_SCHEMA_VERSION = 1

_CANONICAL_REASONING_ORDER: tuple[str, ...] = (
    "off",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
_CANONICAL_REASONING_SET = frozenset(_CANONICAL_REASONING_ORDER)

_DATE_SUFFIX_RE = re.compile(
    r"(?:[-:@](?:20\d{2}-\d{2}-\d{2}|20\d{6}|2\d{5}|(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])|latest))$"
)
_DISABLED_URL_MARKERS = frozenset({"0", "false", "off", "none", "disabled"})

CatalogFetcher = Callable[[str, float], Awaitable[dict[str, Any]]]


def format_exact_token_count(value: int) -> str:
    """无损格式化 Token 数量：整百万 -> 1M，整千 -> 128K，其余（如 1048576 / 262144）保留精确整数。"""
    if value >= 1_000_000 and value % 1_000_000 == 0:
        return f"{value // 1_000_000}M"
    if value >= 1000 and value % 1000 == 0:
        return f"{value // 1000}K"
    return str(value)


def _positive_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float):
        return int(raw) if raw == raw and raw > 0 and raw.is_integer() else None
    try:
        parsed = int(str(raw).strip())
        return parsed if parsed > 0 else None
    except (TypeError, ValueError):
        return None


def _strip_vendor_prefix(raw_id: str) -> str:
    text = raw_id.strip().lower()
    if "/" in text:
        return text.rsplit("/", 1)[-1].strip()
    return text


def _normalize_model_key(raw_id: str) -> str:
    bare = _strip_vendor_prefix(raw_id)
    return bare.replace(".", "-").replace("_", "-")


def _strip_date_suffix(key: str) -> str:
    prev = key
    for _ in range(2):
        stripped = _DATE_SUFFIX_RE.sub("", prev)
        if stripped == prev or not stripped:
            break
        prev = stripped
    return prev


def _normalize_reasoning(
    raw: dict[str, Any],
    *,
    model_type: str,
) -> tuple[bool | None, list[str] | None, str | None]:
    """将 models.dev 的 `reasoning` + `reasoning_options` 规范化为 WHartTest 的 7 档推理配置。"""
    if model_type == "embedding":
        return False, [], None

    raw_reasoning = raw.get("reasoning")
    if raw_reasoning is False:
        return False, ["off"], "off"
    if raw_reasoning is not True:
        return None, None, None

    raw_options = raw.get("reasoning_options")
    has_toggle = False
    effort_values: set[str] = set()
    if isinstance(raw_options, list):
        for opt in raw_options:
            if not isinstance(opt, dict):
                continue
            opt_type = str(opt.get("type") or "").strip().lower()
            if opt_type == "toggle":
                has_toggle = True
            elif opt_type == "effort":
                values = opt.get("values")
                if isinstance(values, list):
                    for item in values:
                        val = str(item or "").strip().lower()
                        if val == "none":
                            val = "off"
                        if val in _CANONICAL_REASONING_SET:
                            effort_values.add(val)

    if effort_values:
        if has_toggle:
            effort_values.add("off")
        levels = [lvl for lvl in _CANONICAL_REASONING_ORDER if lvl in effort_values]
    else:
        # 仅支持开关或 budget_tokens 的思考模型（如 qwen3 / gemini-2.5 / glm-4.7）
        levels = ["off", "low", "medium", "high"]

    if "medium" in levels:
        default_level = "medium"
    elif "high" in levels:
        default_level = "high"
    else:
        non_off = [lvl for lvl in levels if lvl != "off"]
        default_level = non_off[0] if non_off else (levels[0] if levels else None)
    return True, levels, default_level


def _normalize_catalog_entry(provider_key: str, model_key: str, raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    raw_id = str(raw.get("id") or model_key or "").strip()
    if not raw_id:
        return None

    raw_type = str(raw.get("type") or "").strip().lower()
    model_type = "embedding" if raw_type == "embedding" else "chat"

    limit = raw.get("limit") if isinstance(raw.get("limit"), dict) else {}
    context_tokens = _positive_int(limit.get("context"))
    max_output = _positive_int(limit.get("output"))
    if max_output is not None:
        cap = min(context_tokens, _MAX_OUTPUT_TOKENS_CEILING) if context_tokens else _MAX_OUTPUT_TOKENS_CEILING
        max_output = min(max_output, cap)

    modalities = raw.get("modalities") if isinstance(raw.get("modalities"), dict) else {}
    raw_in = modalities.get("input") if isinstance(modalities.get("input"), list) else []
    raw_out = modalities.get("output") if isinstance(modalities.get("output"), list) else []
    input_modalities = [str(m).strip().lower() for m in raw_in if str(m).strip()]
    output_modalities = [str(m).strip().lower() for m in raw_out if str(m).strip()]

    supports_vision = model_type == "chat" and any(m in {"image", "video"} for m in input_modalities)
    if model_type == "embedding":
        supports_tools = False
    elif "tool_call" in raw and isinstance(raw.get("tool_call"), bool):
        supports_tools = bool(raw["tool_call"])
    else:
        supports_tools = True

    reasoning, reasoning_levels, default_level = _normalize_reasoning(raw, model_type=model_type)
    canonical_id = str(raw.get("canonical_model_id") or "").strip()
    if not canonical_id:
        canonical_id = raw_id if "/" in raw_id else f"{provider_key}/{raw_id}"

    return {
        "id": raw_id,
        "canonicalId": canonical_id,
        "name": str(raw.get("name") or raw_id).strip(),
        "providerKey": provider_key,
        "modelType": model_type,
        "contextTokens": context_tokens,
        "contextWindow": format_exact_token_count(context_tokens) if context_tokens is not None else None,
        "maxOutput": max_output,
        "supportsVision": supports_vision,
        "supportsTools": supports_tools,
        "reasoning": reasoning,
        "reasoningLevels": reasoning_levels,
        "defaultReasoningLevel": default_level,
        "inputModalities": input_modalities,
        "outputModalities": output_modalities,
    }


def parse_models_dev_payload(payload: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """解析 `models.dev/api.json` 或 `models.dev/models.json` 为按 provider 分组的精简规格表。"""
    if not isinstance(payload, dict):
        return {}
    providers: dict[str, dict[str, dict[str, Any]]] = {}
    for top_key, top_val in payload.items():
        if not isinstance(top_val, dict):
            continue
        models_map = top_val.get("models")
        if isinstance(models_map, dict):
            prov_key = str(top_val.get("id") or top_key or "").strip().lower()
            if not prov_key:
                continue
            bucket = providers.setdefault(prov_key, {})
            for model_key, raw_model in models_map.items():
                entry = _normalize_catalog_entry(prov_key, str(model_key), raw_model)
                if entry is not None:
                    bucket[entry["id"]] = entry
        elif "limit" in top_val or "modalities" in top_val:
            # 兼容 provider-agnostic 的 models.json（键形如 "alibaba/qwen4-max"）
            full_id = str(top_val.get("id") or top_key or "").strip()
            if "/" in full_id:
                prov_key, bare_id = full_id.split("/", 1)
                prov_key = prov_key.strip().lower()
            else:
                prov_key, bare_id = "canonical", full_id
            if not prov_key or not bare_id:
                continue
            raw_copy = {**top_val, "id": bare_id, "canonical_model_id": full_id}
            entry = _normalize_catalog_entry(prov_key, bare_id, raw_copy)
            if entry is not None:
                providers.setdefault(prov_key, {})[bare_id] = entry
    return providers


class _ProviderLookupIndex:
    """单个 provider 维度的多级匹配索引（O(1) 查表）。"""

    __slots__ = ("base", "canonical", "exact", "norm")

    def __init__(self, models: dict[str, dict[str, Any]]) -> None:
        self.exact: dict[str, dict[str, Any]] = {}
        self.norm: dict[str, dict[str, Any]] = {}
        self.canonical: dict[str, dict[str, Any]] = {}
        self.base: dict[str, dict[str, Any]] = {}

        for raw_id, entry in models.items():
            low = raw_id.strip().lower()
            if low and low not in self.exact:
                self.exact[low] = entry
            bare = _strip_vendor_prefix(low)
            if bare and bare not in self.exact:
                self.exact[bare] = entry

            norm = _normalize_model_key(low)
            if norm and norm not in self.norm:
                self.norm[norm] = entry

            canon = str(entry.get("canonicalId") or "").strip().lower()
            if canon:
                canon_bare = _strip_vendor_prefix(canon)
                canon_norm = _normalize_model_key(canon)
                if canon and canon not in self.canonical:
                    self.canonical[canon] = entry
                if canon_bare and canon_bare not in self.canonical:
                    self.canonical[canon_bare] = entry
                if canon_norm and canon_norm not in self.canonical:
                    self.canonical[canon_norm] = entry
                canon_base = _strip_date_suffix(canon_norm)
                if canon_base and canon_base not in self.base:
                    self.base[canon_base] = entry

            base = _strip_date_suffix(norm)
            if base and (base == norm or base not in self.base):
                self.base[base] = entry

    def find_exact(self, raw_lower: str, bare_lower: str) -> dict[str, Any] | None:
        return self.exact.get(raw_lower) or self.exact.get(bare_lower)

    def find_canonical_or_norm(self, raw_lower: str, bare_lower: str, norm: str) -> dict[str, Any] | None:
        return (
            self.canonical.get(raw_lower)
            or self.canonical.get(bare_lower)
            or self.canonical.get(norm)
            or self.norm.get(norm)
        )

    def find_base(self, base: str) -> dict[str, Any] | None:
        return self.base.get(base)


def _resolve_catalog_url(explicit_url: str | None) -> str | None:
    # 关闭语义由调用方显式参数承载：传 None（或 "off" 等禁用标记、非法地址）即无远端、彻底离线；
    # 默认镜像地址由 __init__ 的参数缺省值提供，本函数不再回落任何默认地址。
    if explicit_url is None:
        return None
    cleaned = explicit_url.strip()
    if cleaned.lower() in _DISABLED_URL_MARKERS:
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        logger.warning("忽略非法的模型目录地址：%r", cleaned)
        return None
    return cleaned


def _resolve_catalog_ttl(explicit_ttl: float | None) -> float:
    # 刷新周期只有显式参数与写死的默认 24 小时两种来源，不再读环境变量。
    if explicit_ttl is None:
        return DEFAULT_CATALOG_TTL_SECONDS
    return max(1.0, float(explicit_ttl))


async def _default_fetch_catalog_json(url: str, timeout: float) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        async with client.stream(
            "GET",
            url,
            headers={"Accept": "application/json", "User-Agent": "WHartTest/3.0 (ModelCatalog)"},
        ) as resp:
            resp.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > MAX_CATALOG_RESPONSE_BYTES:
                    raise ValueError(f"Catalog response exceeds {MAX_CATALOG_RESPONSE_BYTES} bytes")
                chunks.append(chunk)
            data = json.loads(b"".join(chunks).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Catalog response root must be a JSON object")
            return data


class ModelCatalogService:
    """models.dev 元数据定时同步、磁盘缓存与模型参数推荐匹配服务（实例级状态）。"""

    def __init__(
        self,
        *,
        cache_path: Path | None = None,
        source_url: str | None = DEFAULT_MODEL_CATALOG_URL,
        ttl_seconds: float | None = None,
        enable_remote: bool = True,
        fetcher: CatalogFetcher | None = None,
        failure_cooldown_seconds: float = FAILURE_COOLDOWN_SECONDS,
    ) -> None:
        self._cache_path: Path | None = cache_path
        self._source_url: str | None = _resolve_catalog_url(source_url) if enable_remote else None
        self._ttl_seconds: float = _resolve_catalog_ttl(ttl_seconds)
        self._fetcher: CatalogFetcher = fetcher or _default_fetch_catalog_json
        self._failure_cooldown_seconds: float = max(0.0, float(failure_cooldown_seconds))

        self._providers: dict[str, dict[str, dict[str, Any]]] = {}
        self._indexes: dict[str, _ProviderLookupIndex] = {}
        self._fetched_at: float = 0.0
        self._last_failure_at: float = 0.0
        self._disk_loaded: bool = False

        self._refresh_lock: asyncio.Lock | None = None
        self._refresh_lock_loop: asyncio.AbstractEventLoop | None = None
        self._bg_loop_task: asyncio.Task[None] | None = None
        self._bg_oneshot_task: asyncio.Task[None] | None = None

    @property
    def cache_path(self) -> Path | None:
        return self._cache_path

    @property
    def is_ready(self) -> bool:
        return bool(self._providers)

    @property
    def fetched_at(self) -> float:
        return self._fetched_at

    def _get_refresh_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._refresh_lock is None or self._refresh_lock_loop is not loop:
            self._refresh_lock = asyncio.Lock()
            self._refresh_lock_loop = loop
        return self._refresh_lock

    def _install_providers(
        self,
        providers: dict[str, dict[str, dict[str, Any]]],
        *,
        fetched_at: float,
    ) -> None:
        self._providers = providers
        self._indexes = {prov: _ProviderLookupIndex(models) for prov, models in providers.items()}
        self._fetched_at = fetched_at

    def load_from_payload(self, payload: dict[str, Any], *, fetched_at: float | None = None) -> int:
        """直接从原始 models.dev JSON 字典载入索引（供同步初始化或测试使用）。"""
        providers = parse_models_dev_payload(payload)
        self._install_providers(providers, fetched_at=fetched_at if fetched_at is not None else time.time())
        self._disk_loaded = True
        return sum(len(models) for models in providers.values())

    def _load_disk_cache_sync(self) -> bool:
        if self._disk_loaded:
            return bool(self._providers)
        self._disk_loaded = True
        if self._cache_path is None or not self._cache_path.is_file():
            return False
        try:
            raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - 磁盘缓存损坏时回退远端拉取
            logger.warning("读取模型目录本地缓存失败（将忽略）：%s", exc)
            return False
        if not isinstance(raw, dict) or raw.get("schemaVersion") != _CATALOG_SCHEMA_VERSION:
            return False
        providers = raw.get("providers")
        fetched_at = raw.get("fetchedAt")
        if not isinstance(providers, dict) or not isinstance(fetched_at, (int, float)):
            return False
        clean: dict[str, dict[str, dict[str, Any]]] = {}
        for prov, models in providers.items():
            if isinstance(prov, str) and isinstance(models, dict):
                clean[prov] = {
                    str(mid): dict(spec)
                    for mid, spec in models.items()
                    if isinstance(spec, dict)
                }
        if not clean:
            return False
        self._install_providers(clean, fetched_at=float(fetched_at))
        return True

    def _save_disk_cache_sync(
        self,
        providers: dict[str, dict[str, dict[str, Any]]],
        fetched_at: float,
    ) -> None:
        if self._cache_path is None:
            return
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            doc = {
                "schemaVersion": _CATALOG_SCHEMA_VERSION,
                "source": "models.dev",
                "fetchedAt": fetched_at,
                "providers": providers,
            }
            data = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            fd, tmp_name = tempfile.mkstemp(prefix=".models-catalog-", suffix=".tmp", dir=str(self._cache_path.parent))
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                os.replace(tmp_name, self._cache_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except Exception as exc:  # noqa: BLE001 - 缓存落盘失败不影响内存使用
            logger.warning("写入模型目录本地缓存失败（已忽略）：%s", exc)

    def _is_stale(self, now: float | None = None) -> bool:
        if not self._providers or self._fetched_at <= 0:
            return True
        ts = time.time() if now is None else now
        return (ts - self._fetched_at) >= self._ttl_seconds

    def _in_failure_cooldown(self, now: float | None = None) -> bool:
        if self._last_failure_at <= 0 or self._failure_cooldown_seconds <= 0:
            return False
        ts = time.time() if now is None else now
        return (ts - self._last_failure_at) < self._failure_cooldown_seconds

    async def refresh_async(self, *, force: bool = False, timeout: float = 15.0) -> bool:
        """异步从 models.dev 拉取最新目录并原子写入本地缓存（带单飞锁与失败冷却）。"""
        if not self._source_url:
            return False
        if not self._disk_loaded:
            await asyncio.to_thread(self._load_disk_cache_sync)
        if not force and not self._is_stale():
            return True
        if not force and self._in_failure_cooldown():
            return False

        lock = self._get_refresh_lock()
        async with lock:
            if not force and not self._is_stale():
                return True
            if not force and self._in_failure_cooldown():
                return False
            try:
                raw_payload = await self._fetcher(self._source_url, timeout)
                providers = await asyncio.to_thread(parse_models_dev_payload, raw_payload)
                if not providers:
                    raise ValueError("models.dev payload yielded 0 models")
                now = time.time()
                self._install_providers(providers, fetched_at=now)
                self._last_failure_at = 0.0
                await asyncio.to_thread(self._save_disk_cache_sync, providers, now)
                logger.info(
                    "已同步 models.dev 模型目录：%d 个服务商、%d 条模型规格",
                    len(providers),
                    sum(len(m) for m in providers.values()),
                )
                return True
            except Exception as exc:  # noqa: BLE001 - 外部源不可用时静默降级
                self._last_failure_at = time.time()
                logger.warning("同步 models.dev 模型目录失败（将沿用已有缓存或离线降级）：%s", exc)
                return False

    async def start(self) -> None:
        """控制面启动时加载本地缓存，并在允许联网时启动后台定时同步任务。"""
        await asyncio.to_thread(self._load_disk_cache_sync)
        if not self._source_url:
            return
        if self._bg_loop_task is not None and not self._bg_loop_task.done():
            return

        async def _periodic_sync() -> None:
            try:
                while True:
                    if self._is_stale():
                        await self.refresh_async(timeout=15.0)
                    now = time.time()
                    if self._providers and self._fetched_at > 0:
                        remaining = max(60.0, self._ttl_seconds - (now - self._fetched_at))
                    else:
                        remaining = max(60.0, self._failure_cooldown_seconds or 300.0)
                    await asyncio.sleep(remaining)
            except asyncio.CancelledError:
                return

        self._bg_loop_task = asyncio.create_task(_periodic_sync(), name="wharttest-model-catalog-sync")

    async def stop(self) -> None:
        """优雅取消后台同步任务。"""
        tasks = [t for t in (self._bg_loop_task, self._bg_oneshot_task) if t is not None and not t.done()]
        self._bg_loop_task = None
        self._bg_oneshot_task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _lookup_entry(self, model_id: str, provider: str = "") -> dict[str, Any] | None:
        """只按模型 ID 在全目录跨服务商匹配；``provider`` 仅为兼容旧调用签名保留、不参与匹配。

        目录中任一 provider 收录该模型 ID 即命中；同一模型被多个 provider 收录时，
        按 provider 键名升序取首个，保证结果确定、不随目录刷新漂移。
        匹配层级仍从精确到宽松：exact -> canonical/归一化 -> 剥日期后缀的 base。
        """
        raw_id = str(model_id or "").strip()
        if not raw_id or not self._indexes:
            return None
        raw_lower = raw_id.lower()
        bare_lower = _strip_vendor_prefix(raw_lower)
        norm = _normalize_model_key(raw_lower)
        base = _strip_date_suffix(norm)

        provider_keys = sorted(self._indexes)
        for prov_key in provider_keys:
            hit = self._indexes[prov_key].find_exact(raw_lower, bare_lower)
            if hit is not None:
                return hit
        for prov_key in provider_keys:
            hit = self._indexes[prov_key].find_canonical_or_norm(raw_lower, bare_lower, norm)
            if hit is not None:
                return hit
        if base:
            for prov_key in provider_keys:
                hit = self._indexes[prov_key].find_base(base)
                if hit is not None:
                    return hit
        return None

    def lookup(self, model_id: str, provider: str = "") -> dict[str, Any]:
        """同步查询本地已加载缓存中的推荐参数（不做网络 IO）。

        匹配只按模型 ID 跨服务商进行；``provider`` 仅为兼容旧调用方（HTTP 路由等）保留，不参与匹配。
        """
        if not self._disk_loaded:
            self._load_disk_cache_sync()
        entry = self._lookup_entry(model_id, provider)
        if entry is None:
            return {
                "found": False,
                "source": "models.dev",
                "catalogReady": bool(self._providers),
            }
        return {
            "found": True,
            "source": "models.dev",
            "catalogReady": True,
            "matchedModelId": entry["id"],
            "canonicalModelId": entry["canonicalId"],
            "matchedProvider": entry["providerKey"],
            "name": entry["name"],
            "modelType": entry["modelType"],
            "contextWindow": entry["contextWindow"],
            "contextTokens": entry["contextTokens"],
            "maxOutput": entry["maxOutput"],
            "supportsVision": entry["supportsVision"],
            "supportsTools": entry["supportsTools"],
            "reasoning": entry["reasoning"],
            "reasoningLevels": entry["reasoningLevels"],
            "defaultReasoningLevel": entry["defaultReasoningLevel"],
            "inputModalities": entry["inputModalities"],
            "outputModalities": entry["outputModalities"],
        }

    async def lookup_async(self, model_id: str, provider: str = "") -> dict[str, Any]:
        """异步查询推荐参数：只读本地已加载缓存、绝不阻塞请求；无缓存或过期时仅触发一次后台静默刷新。"""
        if not self._disk_loaded:
            await asyncio.to_thread(self._load_disk_cache_sync)
        # `_is_stale` 在无任何缓存时恒为 True；这里只排队后台任务、不 await 它，
        # 否则内网 / 离线环境下首个查询会同步等待外网超时（WHTEST-812）。
        if (
            self._is_stale()
            and self._source_url
            and not self._in_failure_cooldown()
            and (self._bg_oneshot_task is None or self._bg_oneshot_task.done())
        ):
            self._bg_oneshot_task = asyncio.create_task(
                self.refresh_async(timeout=15.0),
                name="wharttest-model-catalog-bg-refresh",
            )
        return self.lookup(model_id, provider)

    async def annotate_recommended_max_output(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """给模型池列表里的对话模型补上 models.dev 推荐的最大输出 Token（字段 ``recommendedMaxOutput``）。

        只补推荐值：不改记录自己的 ``maxOutput``，也不拦任何保存或运行（WHTEST-816——服务商硬上限移除后，
        存量误配记录按配置原样发往上游，这里只负责让管理员在列表上看见「超出推荐值」）。
        目录未命中、向量模型或推荐值缺失的条目原样返回；入参不被修改。
        """
        if not self._disk_loaded:
            await asyncio.to_thread(self._load_disk_cache_sync)
        out: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                out.append(item)
                continue
            annotated = dict(item)
            if str(annotated.get("modelType") or "chat") == "chat":
                entry = self._lookup_entry(
                    str(annotated.get("modelId") or ""),
                    str(annotated.get("provider") or ""),
                )
                recommended = _positive_int(entry.get("maxOutput")) if entry is not None else None
                if recommended is not None:
                    annotated["recommendedMaxOutput"] = recommended
            out.append(annotated)
        return out
