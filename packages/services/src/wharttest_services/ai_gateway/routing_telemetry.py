"""AI call/token usage telemetry, 7-day daily activity trends, and module model routing."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from wharttest_contracts import ServiceError

from .common import MODULE_ROUTING_UNCONFIGURED

_MODEL_USAGE_FIELDS = (
    "calls",
    "inputTokens",
    "outputTokens",
    "cacheReadTokens",
    "cacheWriteTokens",
    "totalTokens",
)

# 归集到查看者本地日时必须携带 chat/summary 分项，否则区间拆分会被丢成 0（WHTEST-764 口径）。
_DAILY_ACTIVITY_FIELDS = (
    "aiCalls",
    "chatCalls",
    "summaryCalls",
    "toolCalls",
    "tokens",
    "inputTokens",
    "outputTokens",
    "cacheReadTokens",
    "cacheWriteTokens",
)

# 日桶形状版本：2 = 分项离开桶内、放在旁路属性 _daily_activity_details（WHTEST-792）；
# 3 = 分项键从 15 分钟槽收敛为 UTC 日键，键基数不再随槽数放大（WHTEST-790）。
# 快照整体 pickle 会保留 _daily_activity_normalized 与 _daily_activity 的同一对象关系，同版本
# 恢复时“对象变了才规范化”不触发；旧形状（分项在桶内/挂在槽键上）的快照没有这个标记，靠它补一次迁移。
_DAILY_ACTIVITY_SHAPE_VERSION = 3

# 15 分钟槽精度保留窗口（WHTEST-779 决策）：满年全部按槽保留会把键基数放大 96 倍
# （365 天 × 96 槽 ≈ 3.5 万键），快照体积实测增约百倍；只给最近 7 天（默认趋势窗口）留槽
# 精度，更早的槽在按天裁剪时加法压缩为 UTC 日桶——读取端本就只按查看者本地日归集，压缩
# 出的日桶走既有的 UTC 正午锚点，与更早的旧版日桶同口径（接受跨零点几小时的本地日归属
# 偏差）。总量相加不丢数；日键是旧版本也认得的形状，回滚旧版可读，无需迁移。
_DAILY_ACTIVITY_SLOT_DAYS = 7


class AiGatewayRoutingTelemetryMixin:
    """Cumulative AI/tool telemetry, daily trends, and module routing assignments."""

    _MAX_MODEL_USAGE_BUCKETS = 200
    _MAX_TOOL_USAGE_KEYS = 500

    if TYPE_CHECKING:
        _module_routing: dict[str, dict[str, Any]]
        _tool_approval_config: dict[str, Any]
        _tool_last_called: dict[str, str]
        _tool_call_counts: dict[str, int]
        _tool_total_calls: int
        _ai_usage_stats: dict[str, Any]
        _daily_activity: dict[str, dict[str, Any]]
        _daily_activity_details: dict[str, dict[str, Any]]
        _daily_activity_normalized: dict[str, dict[str, Any]] | None
        _daily_activity_shape_version: int | None
        _daily_activity_pruned_day: str | None

        def list_models(self, *, project_policy: Any | None = None) -> dict[str, Any]: ...

    @staticmethod
    def _non_neg_int(value: Any) -> int:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        return 0

    def _normalize_usage_stats_dict(self, raw: Any) -> dict[str, Any]:
        stats = raw if isinstance(raw, dict) else {}
        raw_by_module = stats.get("callsByModule")
        by_module = (
            {
                str(k).strip(): self._non_neg_int(v)
                for k, v in raw_by_module.items()
                if str(k).strip()
            }
            if isinstance(raw_by_module, dict)
            else {}
        )
        raw_model_usage = stats.get("modelUsage")
        model_usage: dict[str, dict[str, int]] = {}
        if isinstance(raw_model_usage, dict):
            for m_key, m_bucket in raw_model_usage.items():
                name = str(m_key or "").strip()
                if not name or not isinstance(m_bucket, dict):
                    continue
                model_usage[name] = {
                    "calls": self._non_neg_int(m_bucket.get("calls", 0)),
                    "inputTokens": self._non_neg_int(m_bucket.get("inputTokens", 0)),
                    "outputTokens": self._non_neg_int(m_bucket.get("outputTokens", 0)),
                    "cacheReadTokens": self._non_neg_int(m_bucket.get("cacheReadTokens", 0)),
                    "cacheWriteTokens": self._non_neg_int(m_bucket.get("cacheWriteTokens", 0)),
                    "totalTokens": self._non_neg_int(m_bucket.get("totalTokens", 0)),
                }
        return {
            "totalCalls": self._non_neg_int(stats.get("totalCalls", 0)),
            "callsByModule": by_module,
            "totalTokens": self._non_neg_int(stats.get("totalTokens", 0)),
            "inputTokens": self._non_neg_int(stats.get("inputTokens", 0)),
            "outputTokens": self._non_neg_int(stats.get("outputTokens", 0)),
            "cacheReadTokens": self._non_neg_int(stats.get("cacheReadTokens", 0)),
            "cacheWriteTokens": self._non_neg_int(stats.get("cacheWriteTokens", 0)),
            "modelUsage": model_usage,
        }

    def _ensure_usage_stats(self) -> dict[str, Any]:
        normalized = self._normalize_usage_stats_dict(getattr(self, "_ai_usage_stats", None))
        self._ai_usage_stats = normalized
        return normalized

    @staticmethod
    def _parse_iso_day(raw_key: Any) -> date | None:
        text = str(raw_key or "").strip()
        if len(text) != 10:
            return None
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None

    @staticmethod
    def _parse_activity_slot(raw_key: Any) -> datetime | None:
        """Parse a 15-minute UTC slot key ``YYYY-MM-DDTHH:MM`` into an aware UTC datetime."""
        text = str(raw_key or "").strip()
        if len(text) != 16 or text[10] != "T" or text[13] != ":":
            return None
        try:
            day = date.fromisoformat(text[:10])
            hour = int(text[11:13])
            minute = int(text[14:16])
        except ValueError:
            return None
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)

    def _normalize_daily_activity_dict(
        self, raw: Any
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """Return ``(buckets, details)``.

        ``buckets`` 的每个桶只含旧版本 main 也认得的 9 个整数字段；桶内若还带着 WHTEST-766
        写进去的 toolCounts/modelUsage，则抬到同键的 ``details`` 交给调用方迁入旁路属性——
        分项留在桶内会被旧版本的规范化静默剥离并随快照写回（WHTEST-792）。调用方随后把
        分项键统一收敛为 UTC 日键（WHTEST-790）。
        """
        if not isinstance(raw, dict):
            return {}, {}
        cleaned: dict[str, dict[str, Any]] = {}
        details: dict[str, dict[str, Any]] = {}
        for day_key, bucket in raw.items():
            if not isinstance(bucket, dict):
                continue
            parsed_day = self._parse_iso_day(day_key)
            if parsed_day is not None:
                canonical_key = parsed_day.isoformat()
            else:
                slot = self._parse_activity_slot(day_key)
                if slot is None:
                    continue
                canonical_key = slot.strftime("%Y-%m-%dT%H:%M")
            entry: dict[str, Any] = {
                "aiCalls": self._non_neg_int(bucket.get("aiCalls", 0)),
                # 旧快照日桶没有按模块分项：缺失时保持 0，区间汇总不得把这部分总数回填成对话。
                "chatCalls": self._non_neg_int(bucket.get("chatCalls", 0)),
                "summaryCalls": self._non_neg_int(bucket.get("summaryCalls", 0)),
                "toolCalls": self._non_neg_int(bucket.get("toolCalls", 0)),
                "tokens": self._non_neg_int(bucket.get("tokens", 0)),
                "inputTokens": self._non_neg_int(bucket.get("inputTokens", 0)),
                "outputTokens": self._non_neg_int(bucket.get("outputTokens", 0)),
                "cacheReadTokens": self._non_neg_int(bucket.get("cacheReadTokens", 0)),
                "cacheWriteTokens": self._non_neg_int(bucket.get("cacheWriteTokens", 0)),
            }
            # 日桶分项（工具×次数、模型×用量）供日期区间排行/分布对账；旧快照只有总量时缺省为空。
            detail: dict[str, Any] = {}
            raw_tool_counts = bucket.get("toolCounts")
            if isinstance(raw_tool_counts, dict):
                tool_counts = {
                    str(t_key).strip(): self._non_neg_int(t_val)
                    for t_key, t_val in raw_tool_counts.items()
                    if str(t_key).strip() and self._non_neg_int(t_val) > 0
                }
                if tool_counts:
                    detail["toolCounts"] = tool_counts
            raw_model_usage = bucket.get("modelUsage")
            if isinstance(raw_model_usage, dict):
                model_usage: dict[str, dict[str, int]] = {}
                for m_key, m_bucket in raw_model_usage.items():
                    name = str(m_key or "").strip()
                    if not name or not isinstance(m_bucket, dict):
                        continue
                    model_usage[name] = {
                        field: self._non_neg_int(m_bucket.get(field, 0)) for field in _MODEL_USAGE_FIELDS
                    }
                if model_usage:
                    detail["modelUsage"] = model_usage
            if detail:
                details[canonical_key] = detail
            cleaned[canonical_key] = entry
        return cleaned, details

    @classmethod
    def _merge_daily_detail(cls, target: dict[str, Any], incoming: Any) -> None:
        """把一分项（toolCounts / modelUsage）加法并入 ``target``；非字典的入参或子结构按空处理。"""
        if not isinstance(incoming, dict):
            return
        tools = incoming.get("toolCounts")
        if isinstance(tools, dict):
            acc_tools = target.get("toolCounts")
            if not isinstance(acc_tools, dict):
                acc_tools = {}
                target["toolCounts"] = acc_tools
            for t_key, t_cnt in tools.items():
                acc_tools[t_key] = cls._non_neg_int(acc_tools.get(t_key, 0)) + cls._non_neg_int(
                    t_cnt
                )
        models = incoming.get("modelUsage")
        if isinstance(models, dict):
            acc_models = target.get("modelUsage")
            if not isinstance(acc_models, dict):
                acc_models = {}
                target["modelUsage"] = acc_models
            for m_key, m_bucket in models.items():
                if not isinstance(m_bucket, dict):
                    continue
                agg = acc_models.get(m_key)
                if not isinstance(agg, dict):
                    agg = {field: 0 for field in _MODEL_USAGE_FIELDS}
                    acc_models[m_key] = agg
                for field in _MODEL_USAGE_FIELDS:
                    agg[field] = cls._non_neg_int(agg.get(field, 0)) + cls._non_neg_int(
                        m_bucket.get(field, 0)
                    )

    def _daily_details(self) -> dict[str, dict[str, Any]]:
        details = getattr(self, "_daily_activity_details", None)
        if not isinstance(details, dict):
            details = {}
            self._daily_activity_details = details
        return details

    @staticmethod
    def _day_detail(details: dict[str, dict[str, Any]], day_key: str) -> dict[str, Any]:
        detail = details.get(day_key)
        if not isinstance(detail, dict):
            detail = {}
            details[day_key] = detail
        return detail

    @classmethod
    def _normalize_daily_detail_keys(cls, details: dict[str, dict[str, Any]]) -> None:
        """把旁路分项键统一收敛为 UTC 日键（WHTEST-790），就地搬移、重复执行幂等。

        形状版本 ≤2 的分项与 15 分钟槽同键，键基数随槽数放大（35k 槽规模快照体积实测增约
        2.2 倍）；槽键分项加法并入所属 UTC 日，既不是日期也不是槽的非法键丢弃。
        """
        for raw_key in [key for key in details if cls._parse_iso_day(key) is None]:
            entry = details.pop(raw_key)
            slot = cls._parse_activity_slot(raw_key)
            if slot is None:
                continue
            cls._merge_daily_detail(cls._day_detail(details, slot.date().isoformat()), entry)

    def _ensure_daily_activity(self) -> dict[str, dict[str, Any]]:
        daily = getattr(self, "_daily_activity", None)
        if not isinstance(daily, dict):
            daily = {}
            self._daily_activity = daily
        details = self._daily_details()
        # 快照恢复/外部整体替换都会换掉字典对象：仅在对象变化时全量规范化一次并缓存，
        # 写入热路径只维护当前槽桶，不再逐调用重建全部日桶分项（门禁性能项）。
        # 对象没变但形状版本落后（旧快照整体 pickle 保留了缓存对象的同一性）同样要重跑一次，
        # 否则桶内的旧分项永远不会被抬到旁路属性。
        if (
            getattr(self, "_daily_activity_normalized", None) is not daily
            or getattr(self, "_daily_activity_shape_version", None) != _DAILY_ACTIVITY_SHAPE_VERSION
        ):
            daily, lifted = self._normalize_daily_activity_dict(daily)
            self._daily_activity = daily
            self._daily_activity_normalized = daily
            self._daily_activity_shape_version = _DAILY_ACTIVITY_SHAPE_VERSION
            self._daily_activity_pruned_day = None
            # 桶内分项抬到旁路属性：同键已有分项时相加——两段累计互不重叠（旧版在抬走后的
            # 桶上重新累加，旁路属性则原样透传），不是同一份数据的两份拷贝。
            for key, detail in lifted.items():
                self._merge_daily_detail(self._day_detail(details, key), detail)
            # 分项键收敛为 UTC 日键（WHTEST-790），随后清掉日键下没有任何桶的孤儿分项——
            # 只能是旧版本剥掉桶后透传下来的残留，留着会在区间排行里虚增到滚出 364 天窗口。
            self._normalize_daily_detail_keys(details)
            bucket_days = {key[:10] for key in daily}
            for key in [key for key in details if key[:10] not in bucket_days]:
                details.pop(key, None)
        return daily

    def _record_daily_activity(
        self,
        *,
        ai_calls: int = 0,
        chat_calls: int = 0,
        summary_calls: int = 0,
        tool_calls: int = 0,
        tokens: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        tool_counts: dict[str, int] | None = None,
        model_name: str = "",
    ) -> None:
        daily = self._ensure_daily_activity()
        details = self._daily_details()
        now = datetime.now(UTC)
        # 日界必须跟随查看者本地时区（与 dashboard_metrics 的会话/通知/oplogs 口径一致）：
        # UTC 日桶会让非 UTC 查看者漏掉本地凌晨的调用。真实时区偏移都是 15 分钟的整数倍，
        # 故按 15 分钟 UTC 槽存储、读取时按查看者日界归集；旧快照的 YYYY-MM-DD 日桶仍可读。
        # 该键格式只向前兼容：WHTEST-765 之前的版本只认 10 位日键，回滚后首次记录/读取即经
        # _normalize_daily_activity_dict 丢弃全部槽桶并随快照落盘。按 WHTEST-780 决策（开发阶段）
        # 不提供回滚迁移或双写日桶：回滚即接受丢失升级期间积累的日趋势，累计计数器不受影响；
        # 再改此键格式必须同时给出双向兼容或显式迁移，不得再静默向前-only。
        # 桶内因此只写旧版本也认得的 9 个整数字段（WHTEST-792）：toolCounts/modelUsage 分项写在
        # UTC 日键的旁路属性 _daily_activity_details——分项与总量同槽落库会把键基数放大 96 倍、
        # 快照体积随模型/工具基数线性膨胀（WHTEST-790），按日收敛后由读取端随日桶一起归集；
        # 旧版本的规范化只重建桶内字段，而快照恢复/落盘对服务属性是整体 setattr / vars 透传，
        # 分项能原样穿过「回滚旧版 → 再升级」而不被剥离。
        day_key = now.strftime("%Y-%m-%dT%H:") + f"{(now.minute // 15) * 15:02d}"
        today_key = now.date().isoformat()
        # 键已规范化为 ISO 前缀（日桶或 15 分钟槽），字典序即时间序，直接按日期前缀裁剪。
        # 裁剪按天触发（恢复/替换后重置），放在写桶之前：同一天内新增的只有当前槽，无需逐调用
        # 遍历全表；滚出 364 天窗口的键直接丢弃，窗口内但超过槽精度保留期（WHTEST-779，
        # _DAILY_ACTIVITY_SLOT_DAYS）的槽就地压缩为其 UTC 日桶——恢复快照后首次写入即可把
        # 满年 3.5 万槽键瘦身回千级键，后续快照落盘与恢复规范化不再随槽数放大。旁路分项随其
        # 所属 UTC 日的桶一起裁剪，日键下没有桶的分项是旧版本剥掉桶后透传下来的孤儿，一并
        # 清掉（恢复路径的规范化已清一次，这里兜底整体 pickle 保留对象同一性、规范化被跳过
        # 的场景，避免排行按残留分项虚增到滚出 364 天窗口）。
        if getattr(self, "_daily_activity_pruned_day", None) != today_key:
            cutoff = (now.date() - timedelta(days=364)).isoformat()
            slot_cutoff = (now.date() - timedelta(days=_DAILY_ACTIVITY_SLOT_DAYS)).isoformat()
            for existing in list(daily):
                day_prefix = existing[:10]
                if day_prefix < cutoff:
                    daily.pop(existing, None)
                    continue
                # 规范化后的键只有 10 位日键与 16 位槽键两种，长于 10 位即槽键。
                if len(existing) > 10 and day_prefix < slot_cutoff:
                    slot_bucket = daily.pop(existing)
                    day_bucket = daily.get(day_prefix)
                    if day_bucket is None:
                        day_bucket = dict.fromkeys(_DAILY_ACTIVITY_FIELDS, 0)
                        daily[day_prefix] = day_bucket
                    for field in _DAILY_ACTIVITY_FIELDS:
                        day_bucket[field] = self._non_neg_int(day_bucket.get(field, 0)) + self._non_neg_int(
                            slot_bucket.get(field, 0)
                        )
            bucket_days = {existing[:10] for existing in daily}
            for existing in list(details):
                if existing[:10] < cutoff or existing[:10] not in bucket_days:
                    details.pop(existing, None)
            self._daily_activity_pruned_day = today_key
        bucket = daily.get(day_key)
        if bucket is None:
            bucket = {
                "aiCalls": 0,
                "chatCalls": 0,
                "summaryCalls": 0,
                "toolCalls": 0,
                "tokens": 0,
                "inputTokens": 0,
                "outputTokens": 0,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
            }
            daily[day_key] = bucket
        bucket["aiCalls"] = self._non_neg_int(bucket.get("aiCalls", 0)) + self._non_neg_int(ai_calls)
        bucket["chatCalls"] = self._non_neg_int(bucket.get("chatCalls", 0)) + self._non_neg_int(chat_calls)
        bucket["summaryCalls"] = self._non_neg_int(bucket.get("summaryCalls", 0)) + self._non_neg_int(summary_calls)
        bucket["toolCalls"] = self._non_neg_int(bucket.get("toolCalls", 0)) + self._non_neg_int(tool_calls)
        bucket["tokens"] = self._non_neg_int(bucket.get("tokens", 0)) + self._non_neg_int(tokens)
        bucket["inputTokens"] = self._non_neg_int(bucket.get("inputTokens", 0)) + self._non_neg_int(input_tokens)
        bucket["outputTokens"] = self._non_neg_int(bucket.get("outputTokens", 0)) + self._non_neg_int(output_tokens)
        bucket["cacheReadTokens"] = self._non_neg_int(bucket.get("cacheReadTokens", 0)) + self._non_neg_int(
            cache_read_tokens
        )
        bucket["cacheWriteTokens"] = self._non_neg_int(bucket.get("cacheWriteTokens", 0)) + self._non_neg_int(
            cache_write_tokens
        )
        if tool_counts:
            day_detail = self._day_detail(details, today_key)
            day_tools = day_detail.get("toolCounts")
            if not isinstance(day_tools, dict):
                day_tools = {}
                day_detail["toolCounts"] = day_tools
            for t_name, t_delta in tool_counts.items():
                t_key = str(t_name).strip()
                inc = self._non_neg_int(t_delta)
                if not t_key or inc <= 0:
                    continue
                day_tools[t_key] = self._non_neg_int(day_tools.get(t_key, 0)) + inc
            if len(day_tools) > self._MAX_TOOL_USAGE_KEYS:
                victims = sorted(day_tools.items(), key=lambda item: self._non_neg_int(item[1]))
                for victim_key, _ in victims[: len(day_tools) - self._MAX_TOOL_USAGE_KEYS]:
                    if victim_key not in tool_counts:
                        day_tools.pop(victim_key, None)
        m_label = str(model_name or "").strip()
        if m_label:
            day_detail = self._day_detail(details, today_key)
            day_models = day_detail.get("modelUsage")
            if not isinstance(day_models, dict):
                day_models = {}
                day_detail["modelUsage"] = day_models
            m_bucket = day_models.get(m_label)
            if not isinstance(m_bucket, dict):
                m_bucket = {field: 0 for field in _MODEL_USAGE_FIELDS}
                day_models[m_label] = m_bucket
            for field, delta in (
                ("calls", ai_calls),
                ("inputTokens", input_tokens),
                ("outputTokens", output_tokens),
                ("cacheReadTokens", cache_read_tokens),
                ("cacheWriteTokens", cache_write_tokens),
                ("totalTokens", tokens),
            ):
                m_bucket[field] = self._non_neg_int(m_bucket.get(field, 0)) + self._non_neg_int(delta)
            if len(day_models) > self._MAX_MODEL_USAGE_BUCKETS:
                victims = sorted(
                    day_models.items(),
                    key=lambda item: (
                        self._non_neg_int(item[1].get("calls", 0)),
                        self._non_neg_int(item[1].get("totalTokens", 0)),
                    ),
                )
                for victim_key, _ in victims[: len(day_models) - self._MAX_MODEL_USAGE_BUCKETS]:
                    if victim_key != m_label:
                        day_models.pop(victim_key, None)

    def record_module_call(
        self,
        module_key: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        total_tokens: int = 0,
        model_name: str = "",
    ) -> None:
        """Update the lastCalled display timestamp, call count, and token/cache usage for an AI module."""
        entry = self._module_routing.get(module_key)
        if isinstance(entry, dict):
            entry["lastCalled"] = datetime.now().strftime("今天 %H:%M")
        stats = self._ensure_usage_stats()
        key = str(module_key or "").strip() or "unknown"
        stats["totalCalls"] = stats["totalCalls"] + 1
        by_module = stats["callsByModule"]
        by_module[key] = self._non_neg_int(by_module.get(key, 0)) + 1
        in_tok = self._non_neg_int(input_tokens)
        out_tok = self._non_neg_int(output_tokens)
        cr_tok = self._non_neg_int(cache_read_tokens)
        cw_tok = self._non_neg_int(cache_write_tokens)
        tot_tok = max(self._non_neg_int(total_tokens), in_tok + out_tok)
        stats["inputTokens"] = stats["inputTokens"] + in_tok
        stats["outputTokens"] = stats["outputTokens"] + out_tok
        stats["cacheReadTokens"] = stats["cacheReadTokens"] + cr_tok
        stats["cacheWriteTokens"] = stats["cacheWriteTokens"] + cw_tok
        stats["totalTokens"] = stats["totalTokens"] + tot_tok

        m_label = str(model_name or "").strip()
        if m_label:
            m_map = stats["modelUsage"]
            m_bucket = m_map.setdefault(
                m_label,
                {
                    "calls": 0,
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                    "totalTokens": 0,
                },
            )
            m_bucket["calls"] = self._non_neg_int(m_bucket.get("calls", 0)) + 1
            m_bucket["inputTokens"] = self._non_neg_int(m_bucket.get("inputTokens", 0)) + in_tok
            m_bucket["outputTokens"] = self._non_neg_int(m_bucket.get("outputTokens", 0)) + out_tok
            m_bucket["cacheReadTokens"] = self._non_neg_int(m_bucket.get("cacheReadTokens", 0)) + cr_tok
            m_bucket["cacheWriteTokens"] = self._non_neg_int(m_bucket.get("cacheWriteTokens", 0)) + cw_tok
            m_bucket["totalTokens"] = self._non_neg_int(m_bucket.get("totalTokens", 0)) + tot_tok
            if len(m_map) > self._MAX_MODEL_USAGE_BUCKETS:
                victims = sorted(
                    m_map.items(),
                    key=lambda item: (
                        self._non_neg_int(item[1].get("calls", 0)),
                        self._non_neg_int(item[1].get("totalTokens", 0)),
                    ),
                )
                for victim_key, _ in victims[: len(m_map) - self._MAX_MODEL_USAGE_BUCKETS]:
                    if victim_key != m_label:
                        m_map.pop(victim_key, None)

        self._record_daily_activity(
            ai_calls=1,
            chat_calls=1 if key == "llm_chat" else 0,
            summary_calls=1 if key == "chat_title_summary" else 0,
            tokens=tot_tok,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_read_tokens=cr_tok,
            cache_write_tokens=cw_tok,
            model_name=m_label,
        )

    def record_tool_rule_call(self, tool_names: list[str] | tuple[str, ...]) -> None:
        """Update lastCalled display timestamp and call count for executed tools and matching approval rules."""
        targets = {str(n).strip() for n in tool_names if str(n).strip()}
        if not targets:
            return
        if not hasattr(self, "_tool_last_called") or not isinstance(self._tool_last_called, dict):
            self._tool_last_called = {}
        if not hasattr(self, "_tool_call_counts") or not isinstance(self._tool_call_counts, dict):
            self._tool_call_counts = {}
        self._tool_total_calls = self._non_neg_int(getattr(self, "_tool_total_calls", 0)) + 1
        self._record_daily_activity(tool_calls=1, tool_counts={target: 1 for target in targets})
        now_label = datetime.now().strftime("今天 %H:%M")
        for target in targets:
            self._tool_last_called[target] = now_label
            prev = self._tool_call_counts.get(target, 0)
            self._tool_call_counts[target] = (
                prev if isinstance(prev, int) and not isinstance(prev, bool) and prev >= 0 else 0
            ) + 1
        if len(self._tool_call_counts) > self._MAX_TOOL_USAGE_KEYS:
            victims = sorted(
                self._tool_call_counts.items(),
                key=lambda item: self._non_neg_int(item[1]),
            )
            for victim_key, _ in victims[: len(self._tool_call_counts) - self._MAX_TOOL_USAGE_KEYS]:
                if victim_key not in targets:
                    self._tool_call_counts.pop(victim_key, None)
                    self._tool_last_called.pop(victim_key, None)
        if len(self._tool_last_called) > self._MAX_TOOL_USAGE_KEYS:
            for victim_key in list(self._tool_last_called):
                if len(self._tool_last_called) <= self._MAX_TOOL_USAGE_KEYS:
                    break
                if victim_key not in targets and victim_key not in self._tool_call_counts:
                    self._tool_last_called.pop(victim_key, None)
        for cfg in self.iter_tool_approval_configs():
            for rule in cfg.get("rules", []):
                if isinstance(rule, dict):
                    tname = str(rule.get("tool") or "").strip()
                    if tname in targets:
                        rule["lastCalled"] = now_label
                        rule["callCount"] = self._tool_call_counts.get(tname, 1)

    def get_usage_summary(
        self,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        tz_offset_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Return a snapshot-safe copy of cumulative usage and daily trend (default 7d or explicit range).

        start_date/end_date 是查看者本地日历日：给定 tz_offset_minutes 时按查看者日界归集日桶
        （与 dashboard_metrics.resolve_date_range_bounds 的会话/通知/oplogs 口径一致），缺省按 UTC 日界。
        """
        stats = self._normalize_usage_stats_dict(getattr(self, "_ai_usage_stats", None))
        # 读路径复用写入侧的规范化缓存，避免每次概览请求全量重建日桶。
        daily = self._ensure_daily_activity()
        details = self._daily_details()
        tz = (
            timezone(timedelta(minutes=max(-840, min(840, tz_offset_minutes))))
            if tz_offset_minutes is not None
            else UTC
        )
        today = datetime.now(tz).date()
        has_range = start_date is not None or end_date is not None
        if has_range:
            eff_end = end_date or start_date or today
            eff_start = start_date or eff_end
            if eff_start > eff_end:
                eff_start, eff_end = eff_end, eff_start
            span_days = (eff_end - eff_start).days + 1
            if span_days > 366:
                eff_start = eff_end - timedelta(days=365)
                span_days = 366
            cross_year = eff_start.year != eff_end.year
            days_seq = [eff_start + timedelta(days=i) for i in range(span_days)]
        else:
            cross_year = False
            days_seq = [today - timedelta(days=offset) for offset in range(6, -1, -1)]

        # 单趟把存储桶归集到查看者本地日：15 分钟槽取槽起始时刻；旧日桶没有日内明细，
        # 取 UTC 正午锚点——即该 UTC 日多数小时所属的本地日（UTC 查看者下与原日桶一一对应）。
        # 日期前缀先做窗口粗筛（±1 天覆盖时区换算的日移），避免全年槽位逐个解析。
        # 极端合法日期（date.min/date.max）可直达这里：先判端点再 ±1 天并钳制，
        # 否则溢出把概览打成 500（WHTEST-778）；钳制不丢桶——日桶前缀不可能越出该边界。
        lo_day = days_seq[0]
        hi_day = days_seq[-1]
        window_lo = (lo_day - timedelta(days=1) if lo_day > date.min else lo_day).isoformat()
        window_hi = (hi_day + timedelta(days=1) if hi_day < date.max else hi_day).isoformat()
        local_buckets: dict[str, dict[str, Any]] = {}
        for key, bucket in daily.items():
            day_prefix = key[:10]
            if day_prefix < window_lo or day_prefix > window_hi:
                continue
            anchor = self._parse_activity_slot(key)
            if anchor is None:
                legacy_day = self._parse_iso_day(key)
                if legacy_day is None:
                    continue
                anchor = datetime(legacy_day.year, legacy_day.month, legacy_day.day, 12, tzinfo=UTC)
            local_key = anchor.astimezone(tz).date().isoformat()
            acc = local_buckets.setdefault(local_key, {field: 0 for field in _DAILY_ACTIVITY_FIELDS})
            for field in _DAILY_ACTIVITY_FIELDS:
                acc[field] += self._non_neg_int(bucket.get(field, 0))

        # 工具/模型分项（旁路属性）按 UTC 日键独立归集到查看者本地日，与旧日桶同用 UTC 正午
        # 锚点，区间排行/分布才能与区间总数同口径。日界附近总数按槽精确切日、分项随其 UTC 日
        # 整体归属——边界日存在少量归属误差，WHTEST-790 用它换取分项键基数不随槽数放大。
        for key, detail in details.items():
            detail_day = self._parse_iso_day(key)
            if detail_day is None or key < window_lo or key > window_hi:
                continue
            anchor = datetime(detail_day.year, detail_day.month, detail_day.day, 12, tzinfo=UTC)
            local_key = anchor.astimezone(tz).date().isoformat()
            acc = local_buckets.setdefault(local_key, {field: 0 for field in _DAILY_ACTIVITY_FIELDS})
            self._merge_daily_detail(acc, detail)

        daily_trend: list[dict[str, Any]] = []
        for day in days_seq:
            day_key = day.isoformat()
            bucket = local_buckets.get(day_key) or {}
            daily_trend.append(
                {
                    "date": day_key,
                    "label": day.strftime("%y-%m-%d") if cross_year else day.strftime("%m-%d"),
                    "aiCalls": self._non_neg_int(bucket.get("aiCalls", 0)),
                    "chatCalls": self._non_neg_int(bucket.get("chatCalls", 0)),
                    "summaryCalls": self._non_neg_int(bucket.get("summaryCalls", 0)),
                    "toolCalls": self._non_neg_int(bucket.get("toolCalls", 0)),
                    "tokens": self._non_neg_int(bucket.get("tokens", 0)),
                    "inputTokens": self._non_neg_int(bucket.get("inputTokens", 0)),
                    "outputTokens": self._non_neg_int(bucket.get("outputTokens", 0)),
                    "cacheReadTokens": self._non_neg_int(bucket.get("cacheReadTokens", 0)),
                    "cacheWriteTokens": self._non_neg_int(bucket.get("cacheWriteTokens", 0)),
                }
            )

        range_summary: dict[str, Any] | None = None
        if has_range and days_seq:
            # 区间分项只累加区间内（查看者本地日）归集桶，保证排行/模型分布与区间总数同口径
            # （旧日桶无分项时计 0）。
            range_tool_counts: dict[str, int] = {}
            range_model_usage: dict[str, dict[str, int]] = {}
            for day in days_seq:
                bucket = local_buckets.get(day.isoformat()) or {}
                day_tools = bucket.get("toolCounts")
                if isinstance(day_tools, dict):
                    for t_key, t_cnt in day_tools.items():
                        range_tool_counts[t_key] = range_tool_counts.get(t_key, 0) + self._non_neg_int(t_cnt)
                day_models = bucket.get("modelUsage")
                if isinstance(day_models, dict):
                    for m_key, m_bucket in day_models.items():
                        if not isinstance(m_bucket, dict):
                            continue
                        agg = range_model_usage.setdefault(m_key, {field: 0 for field in _MODEL_USAGE_FIELDS})
                        for field in _MODEL_USAGE_FIELDS:
                            agg[field] = self._non_neg_int(agg.get(field, 0)) + self._non_neg_int(
                                m_bucket.get(field, 0)
                            )
            range_summary = {
                "startDate": days_seq[0].isoformat(),
                "endDate": days_seq[-1].isoformat(),
                "days": len(daily_trend),
                "aiCalls": sum(d["aiCalls"] for d in daily_trend),
                "chatCalls": sum(d["chatCalls"] for d in daily_trend),
                "summaryCalls": sum(d["summaryCalls"] for d in daily_trend),
                "toolCalls": sum(d["toolCalls"] for d in daily_trend),
                "tokens": sum(d["tokens"] for d in daily_trend),
                "inputTokens": sum(d["inputTokens"] for d in daily_trend),
                "outputTokens": sum(d["outputTokens"] for d in daily_trend),
                "cacheReadTokens": sum(d["cacheReadTokens"] for d in daily_trend),
                "cacheWriteTokens": sum(d["cacheWriteTokens"] for d in daily_trend),
                "toolCounts": range_tool_counts,
                "modelUsage": range_model_usage,
                # 历史日桶无分项时明细之和小于总数：显式标记覆盖缺口，由概览/前端降级提示，
                # 不再静默呈现「总数非零、明细为空」的矛盾（WHTEST-782）。
                "toolCountsIncomplete": sum(range_tool_counts.values())
                < sum(d["toolCalls"] for d in daily_trend),
                "modelUsageIncomplete": sum(m["calls"] for m in range_model_usage.values())
                < sum(d["aiCalls"] for d in daily_trend),
            }

        return {
            "toolTotalCalls": self._non_neg_int(getattr(self, "_tool_total_calls", 0)),
            "totalCalls": stats["totalCalls"],
            "callsByModule": dict(stats["callsByModule"]),
            "totalTokens": stats["totalTokens"],
            "inputTokens": stats["inputTokens"],
            "outputTokens": stats["outputTokens"],
            "cacheReadTokens": stats["cacheReadTokens"],
            "cacheWriteTokens": stats["cacheWriteTokens"],
            "modelUsage": {k: dict(v) for k, v in stats["modelUsage"].items()},
            "dailyTrend": daily_trend,
            "rangeSummary": range_summary,
        }

    # ------------------------------------------------------------------
    # 2. Module Model Routing（基座仅两个模块）
    # ------------------------------------------------------------------
    def get_module_routing(self) -> dict[str, Any]:
        models_info = self.list_models()
        # 模型池为空时不留空白单元格，也不编造模型名：明确告诉用户"未配置模型"。
        default_chat = models_info["defaultChatModel"] or MODULE_ROUTING_UNCONFIGURED
        default_embed = models_info["defaultEmbeddingModel"] or MODULE_ROUTING_UNCONFIGURED

        rows: list[dict[str, Any]] = []
        independent = 0
        inherited = 0
        for item in self._module_routing.values():
            selected = item["selectedModel"]
            if selected:
                independent += 1
                source = "独立配置"
                # 路由值是记录 ID（同名模型并存时）或旧数据里的模型名：对外回显一律是模型名，不露出记录 ID。
                effective = _routing_display_name(selected, models_info["items"])
            else:
                inherited += 1
                source = "继承默认"
                effective = default_embed if item["vector"] else default_chat
            rows.append(
                {
                    **item,
                    "source": source,
                    "effectiveModel": effective,
                    # 同名并存的存量路由（WHTEST-1293）：绑定已按记录 ID 固化不漂移，但页面要提示管理员确认归属。
                    "ambiguous": _module_route_ambiguous(selected, models_info["items"]),
                }
            )
        return {
            "items": rows,
            "total": len(rows),
            "independentCount": independent,
            "inheritedCount": inherited,
            "summaryText": f"{independent} 个独立配置 · {inherited} 个继承默认",
        }

    def update_module_routing(self, assignments: dict[str, str | None]) -> dict[str, Any]:
        for mod_key, model_name in assignments.items():
            if mod_key not in self._module_routing:
                raise ServiceError("module_not_found", f"Unknown AI module: {mod_key!r}", http_status=404)
            cleaned = None if not model_name or model_name.startswith("跟随默认") else model_name
            self._module_routing[mod_key]["selectedModel"] = cleaned
        return self.get_module_routing()


def _routing_display_name(selected: str, items: list[dict[str, Any]]) -> str:
    """独立路由的对外回显：路由值是记录 ID 时换成它那条记录的模型名，其余（旧数据里的模型名）原样返回。

    同名 / 同模型 ID 的模型可以挂在不同服务商下并存（WHTEST-1242），路由值因此可能是记录 ID；页面上
    一律显示模型名，不露出记录 ID。按记录 ID 精确解析，解析不到（模型已删除）时原样返回、不编造名字。
    响应里的 ``selectedModel`` 仍是原样的路由值（前端据此还原下拉选项），只有 ``effectiveModel`` 是展示名。
    """
    key = str(selected or "").strip().lower()
    if not key:
        return selected
    for item in items:
        if str(item.get("id", "")).lower() == key:
            return str(item.get("name") or selected)
    return selected


def _module_route_ambiguous(selected: Any, items: list[dict[str, Any]]) -> bool:
    """模块路由是否处于「同名模型并存」状态（WHTEST-1293，页面据此提示重新选择）。

    - 路由已按记录 ID 固化（含固化后的存量名称路由）：池里还存在与它同名的其它记录时为歧义——
      页面只回显模型名，分不出这条路由绑定的是哪一家服务商，需要管理员确认归属；
    - 路由仍是名称 / 上游模型 ID（固化前的那一拍）：同名命中多条记录即为歧义。
    """
    key = str(selected or "").strip().lower()
    if not key:
        return False
    by_id = [m for m in items if str(m.get("id", "")).lower() == key]
    if by_id:
        name = str(by_id[0].get("name") or "").strip().lower()
        if not name:
            return False
        same_name = {
            str(m.get("id")) for m in items if str(m.get("name") or "").strip().lower() == name
        }
        return len(same_name) > 1
    matched = {
        str(m.get("id"))
        for m in items
        if str(m.get("name", "")).lower() == key or str(m.get("modelId", "")).lower() == key
    }
    return len(matched) > 1
