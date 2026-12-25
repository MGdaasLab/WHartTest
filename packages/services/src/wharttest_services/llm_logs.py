"""L1 大模型请求明细日志服务（系统管理 · 模型请求，权限点 `llmlog.read`）。

设计对齐 `CoreOperationLogService`：
- 直写 PostgreSQL 16 规范化表 `core_llm_request_logs`，不进 `DatabasePersistenceManager.SERVICE_NAMES` pickle 快照；
- `record(...)` 永不抛错、永不阻塞对话流；异步路径经 `record_async(...)` / `asyncio.to_thread` 执行同步 PG IO；
- `WHARTTEST_MEMORY_ONLY=1` 下退回有界内存缓冲（默认 1,000 条），与 PG 查询 / 聚合 / CSV 导出保持完全一致口径；
- PG 健康时 analytics（KPI / 分布 / 趋势 / 筛选项）下推 SQL 聚合，与分页列表 COUNT(*) 同一 WHERE，
  不再按拉行上限静默截断（WHTEST-775）；聚合按时间分段执行（每段一条 GROUPING SETS 查询、
  段间 Python 相加），任意数据量下单条查询都只扫一段数据、不再全窗口扫表超时（WHTEST-796），
  且每段查询单独持锁，聚合期间不再长时间阻塞日志写入与列表；
- PG 失败才降级内存缓冲口径并置 degraded；聚合单条查询超时（socket TimeoutError 与服务端
  statement_timeout 取消 SQLSTATE 57014）只退避 analytics 自身、且退避键按归一化筛选窗口
  （租户 + 全部过滤参数）区分——只降级触发超时的窗口本身，不牵连列表，也不连带其他用户
  本可精确聚合的窄窗口（WHTEST-796/1007/1013）；分段触顶的规模防护不置任何退避；
  分段按行数探针封顶、坏 ts 边界有兜底锚点，任意密度 / 坏行下不再退回全窗口单查（WHTEST-1008/1009）；
- 筛选项下拉与 KPI / 分布同口径：PG 健康路径直接由全窗口 GROUPING SETS 聚合的键集派生
  （含推理强度分组集），不再按最近 5 万行截断去重，老模型 / 项目不会从下拉静默消失
  （WHTEST-1010）；有界拉行去重仅用于内存 / 降级近似路径；
- 读路径复用同一条持久 PG 连接、每条查询单独持锁，不按请求新建短连接（WHTEST-1014 口径）；
- 错误文本入库前强制做凭据脱敏与长度截断，端点剥离查询串，CSV 导出防护公式注入。
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from .oplogs import _filter_text, _normalize_ts, _text_field
from .page_scan import opposite_dir, page_scan_plan
from .pg_driver import PostgresQueryCanceledError, PostgresWireConnection

logger = logging.getLogger("wharttest.llm_logs")

MEMORY_BUFFER_LIMIT = 1000
MAX_PAGE = 10_000
MAX_PAGE_SIZE = 100
EXPORT_ROW_LIMIT = 10_000
# 拉行窗口上限：只约束内存 / 降级近似路径的聚合与筛选项去重取数；analytics 主聚合已按时间
# 分段下推 SQL，不经此上限拉行（WHTEST-775 口径 + WHTEST-796 规模防护）；PG 健康路径的筛选项
# 直接由全窗口聚合键集派生，同样不受此上限截断（WHTEST-1010）。
ANALYTICS_SCAN_LIMIT = 50_000

# 连接建立 / socket 读写超时。socket 超时必须大于 statement_timeout（3500ms），让服务端取消
# 先于客户端断连生效，否则长查询总是以 TimeoutError 断连收场（WHTEST-796 超时阈值匹配）。
_PG_SOCKET_TIMEOUT = 4.0
_PG_RETRY_BACKOFF_SECONDS = 30.0
_PG_STATEMENT_TIMEOUT_MS = 3500
_DEFAULT_RETENTION_DAYS = 90
# analytics 超时退避按筛选窗口分键（WHTEST-1013）：字典只保留在退避期内的窗口，
# 上限防大量不同窗口把字典撑大；触顶按最早到期淘汰。
_ANALYTICS_BACKOFF_MAX_WINDOWS = 256
# 项目名逐键索引探针的数量上限（WHTEST-1010 筛选项需全量项目键）：超出的键仍完整列入
# 下拉（可过滤），仅展示名回落为 id，避免病态多项目时逐键探针无界放大。
_PROJECT_NAME_LOOKUP_LIMIT = 200

# analytics 聚合分段参数（WHTEST-796 规模防护 + WHTEST-1008 按行数封顶）：每段先做一次
# COUNT(*) 探针，按实测行数把段宽收窄到目标 _AGG_TARGET_SEGMENT_ROWS 行以内再聚合——首段
# 不再固定 24 小时、密段可缩到 1 秒级，任意数据密度下单条段查询都远低于 statement_timeout。
# 空段逐步加倍跨步跳过空窗，段宽上限 3 天；最多 _AGG_MAX_SEGMENTS 段，触顶说明窗口行数超出
# 精确聚合预算，转有界近似口径（degraded）而非再跑必超时的不封顶尾段。
_AGG_TARGET_SEGMENT_ROWS = 150_000
_AGG_INIT_SEGMENT = timedelta(hours=1)
_AGG_MIN_SEGMENT = timedelta(seconds=1)
_AGG_MAX_SEGMENT = timedelta(days=3)
_AGG_MAX_SEGMENTS = 64


class _AnalyticsScaleLimit(Exception):
    """分段数触顶：窗口行数超出精确聚合预算（WHTEST-1008）。

    不是 PG 故障——库健康、列表照常；仅本请求转有界近似口径（degraded=True），
    不置任何退避，避免不封顶尾段必超时后反复把统计打回退避。
    """

_SECRET_INLINE_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._~+/=-]{8,}|sk-[A-Za-z0-9_-]{8,}|"
    r"(?:api[_-]?key|token|secret|password)\s*[=:]\s*['\"]?[^\s,'\";]{6,}['\"]?)",
    re.IGNORECASE,
)

_SORT_COLUMNS: dict[str, str] = {
    "ts": "ts",
    "model": "model_name",
    "reasoning": "reasoning_level",
    "endpoint": "endpoint",
    "source": "source",
    "actorProject": "COALESCE(NULLIF(actor_name, ''), actor)",
    "stream": "stream",
    "status": "status",
    "totalTokens": "total_tokens",
    "durationMs": "duration_ms",
    "ttftMs": "COALESCE(ttft_ms, 0)",
    "outputTps": "output_tps",
}

_SOURCE_LABELS: dict[str, dict[str, str]] = {
    "zh": {
        "llm_chat": "LLM 对话",
        # team_chat / team_member 为旧版智能团队引擎的来源，与 sop_step 同口径保留，
        # 升级前的历史日志在页面与 CSV 导出仍显示中文名而非裸 key（WHTEST-978）。
        "team_chat": "智能团队",
        "team_member": "团队成员",
        # sop_step / sop_verifier 为旧版硬流程引擎的来源，保留以便历史日志仍可显示。
        "sop_step": "流程步骤",
        "sop_verifier": "步骤验收",
        "sop_reference": "流程参考",
        "subagent": "子智能体",
        "plugin_builder": "插件开发",
        "change_doc": "版本差异说明",
        "approval_judge": "审批判断",
        "one_shot": "单次生成",
        "title_summary": "标题摘要",
        "context_summary": "上下文压缩",
        "ai_call": "AI 调用",
    },
    "en": {
        "llm_chat": "LLM Chat",
        "team_chat": "Agent Team",
        "team_member": "Team Member",
        "sop_step": "SOP Step",
        "sop_verifier": "SOP Verifier",
        "sop_reference": "SOP Reference",
        "subagent": "Subagent",
        "plugin_builder": "Plugin Builder",
        "change_doc": "Release Diff",
        "approval_judge": "Approval Judge",
        "one_shot": "One-shot",
        "title_summary": "Title Summary",
        "context_summary": "Context Summary",
        "ai_call": "AI Call",
    },
}

_INSERT_SQL = (
    "INSERT INTO core_llm_request_logs ("
    "id, tenant_id, ts, model_name, model_id, provider, reasoning_level, endpoint, "
    "stream, source, actor, actor_name, project_id, project_name, session_id, reply_id, "
    "agent_name, status, finish_reason, error_message, "
    "input_tokens, uncached_input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
    "total_tokens, ttft_ms, duration_ms, output_tps"
    ") VALUES ("
    "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
    ") ON CONFLICT (id) DO NOTHING"
)

_SELECT_COLS = (
    "id, tenant_id, ts, model_name, model_id, provider, reasoning_level, endpoint, "
    "stream, source, actor, actor_name, project_id, project_name, session_id, reply_id, "
    "agent_name, status, finish_reason, error_message, "
    "input_tokens, uncached_input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
    "total_tokens, ttft_ms, duration_ms, output_tps"
)


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def _safe_opt_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num >= 0 else None


def _safe_nonneg_float(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    return round(num, 2) if num > 0 else 0.0


def _sanitize_endpoint(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return "/v1/chat/completions"
    if "://" in text:
        parsed = urlsplit(text)
        path = parsed.path or "/v1/chat/completions"
    else:
        path = text.split("?", 1)[0].split("#", 1)[0]
    path = path.strip()
    if not path.startswith("/"):
        path = f"/{path}"
    return _text_field(path, 160)


def _sanitize_error(raw: str) -> str:
    text = _text_field(raw, 600)
    if not text:
        return ""
    return _SECRET_INLINE_RE.sub("[REDACTED]", text)[:500]


def _csv_safe(value: Any) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def _parse_iso_utc(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        # OverflowError：0001/9999 年边界叠加字符串自带的非 UTC 偏移，换算到 UTC 时越出 datetime 范围
        return None


def _viewer_tz(tz_offset_minutes: int | None) -> timezone:
    if tz_offset_minutes is None:
        return UTC
    clamped = max(-840, min(840, int(tz_offset_minutes)))
    return timezone(timedelta(minutes=clamped))


def _astimezone_clamped(dt: datetime, tz: timezone) -> datetime:
    """astimezone 的极端日期兜底（WHTEST-793）。

    0001/9999 年边界叠加非 UTC 偏移会越出 datetime 可表示范围抛 OverflowError；钳制到该时区下
    最近的边界，补桶判定便与 UTC 视图同样因跨度太大不回填，而不是把整个统计打成 500。
    """
    try:
        return dt.astimezone(tz)
    except OverflowError:
        offset = tz.utcoffset(None) or timedelta(0)
        bound = datetime.min if offset < timedelta(0) else datetime.max
        return bound.replace(tzinfo=tz)


def _normalize_bound(value: str | None) -> str | None:
    """时间边界归一；沿用 oplogs 的尽力而为口径：极端日期叠加字符串自带偏移溢出时同样原样返回。"""
    if not value:
        return None
    try:
        return _normalize_ts(value)
    except OverflowError:
        return value


def _format_local_ts(ts_iso: str, tz_offset_minutes: int | None) -> str:
    dt = _parse_iso_utc(ts_iso)
    if dt is None:
        return ts_iso
    # 极端 ts（0001/9999 年）换算到查看者时区溢出时钳制到可表示边界（WHTEST-802），
    # 导出不因单行极端 ts 整体打 500。
    return _astimezone_clamped(dt, _viewer_tz(tz_offset_minutes)).strftime("%Y/%m/%d %H:%M:%S")


def _row_to_api(row: dict[str, Any]) -> dict[str, Any]:
    """将数据库/内部行转为统一对外 camelCase DTO。"""
    in_tok = _safe_nonneg_int(row.get("input_tokens"))
    cache_read = _safe_nonneg_int(row.get("cache_read_tokens"))
    uncached = _safe_nonneg_int(row.get("uncached_input_tokens"))
    if uncached == 0 and in_tok > cache_read:
        uncached = max(0, in_tok - cache_read)
    out_tok = _safe_nonneg_int(row.get("output_tokens"))
    cache_write = _safe_nonneg_int(row.get("cache_write_tokens"))
    total_tok = max(_safe_nonneg_int(row.get("total_tokens")), in_tok + out_tok)
    dur_ms = _safe_nonneg_int(row.get("duration_ms"))
    ttft_ms = _safe_opt_nonneg_int(row.get("ttft_ms"))
    tps = _safe_nonneg_float(row.get("output_tps"))
    if tps == 0.0 and out_tok > 0 and dur_ms > 0:
        tps = round(out_tok / (dur_ms / 1000.0), 1)
    cache_hit_rate = round((cache_read / in_tok) * 100.0, 1) if in_tok > 0 else 0.0
    stream_raw = row.get("stream")
    is_stream = bool(int(stream_raw)) if isinstance(stream_raw, (int, str)) and str(stream_raw).isdigit() else bool(stream_raw)

    return {
        "id": str(row.get("id") or ""),
        "tenantId": str(row.get("tenant_id") or "t-1"),
        "ts": str(row.get("ts") or ""),
        "modelName": str(row.get("model_name") or ""),
        "modelId": str(row.get("model_id") or ""),
        "provider": str(row.get("provider") or ""),
        "reasoningLevel": str(row.get("reasoning_level") or ""),
        "endpoint": str(row.get("endpoint") or "/v1/chat/completions"),
        "stream": is_stream,
        "source": str(row.get("source") or "llm_chat"),
        "actor": str(row.get("actor") or ""),
        "actorName": str(row.get("actor_name") or ""),
        "projectId": str(row.get("project_id") or ""),
        "projectName": str(row.get("project_name") or ""),
        "sessionId": str(row.get("session_id") or ""),
        "replyId": str(row.get("reply_id") or ""),
        "agentName": str(row.get("agent_name") or ""),
        "status": "error" if str(row.get("status") or "ok") == "error" else "ok",
        "finishReason": str(row.get("finish_reason") or ""),
        "errorMessage": str(row.get("error_message") or ""),
        "inputTokens": in_tok,
        "uncachedInputTokens": uncached,
        "outputTokens": out_tok,
        "cacheReadTokens": cache_read,
        "cacheWriteTokens": cache_write,
        "totalTokens": total_tok,
        "cacheHitRate": cache_hit_rate,
        "ttftMs": ttft_ms,
        "durationMs": dur_ms,
        "outputTps": tps,
    }


def _row_to_params(row: dict[str, Any]) -> tuple[Any, ...]:
    return (
        row["id"],
        row["tenant_id"],
        row["ts"],
        row["model_name"],
        row["model_id"],
        row["provider"],
        row["reasoning_level"],
        row["endpoint"],
        1 if row["stream"] else 0,
        row["source"],
        row["actor"],
        row["actor_name"],
        row["project_id"],
        row["project_name"],
        row["session_id"],
        row["reply_id"],
        row["agent_name"],
        row["status"],
        row["finish_reason"],
        row["error_message"],
        row["input_tokens"],
        row["uncached_input_tokens"],
        row["output_tokens"],
        row["cache_read_tokens"],
        row["cache_write_tokens"],
        row["total_tokens"],
        row["ttft_ms"],
        row["duration_ms"],
        row["output_tps"],
    )


def _finalize_dist(bucket_map: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """分布桶统一收尾：按总 Token 降序取 Top 12，补缓存命中率与平均耗时。"""
    items = list(bucket_map.values())
    items.sort(key=lambda b: (-b["totalTokens"], -b["requests"], b["key"]))
    out: list[dict[str, Any]] = []
    for b in items[:12]:
        reqs = b["requests"]
        in_t = b["inputTokens"]
        out.append(
            {
                "key": b["key"],
                "label": b["label"],
                "requests": reqs,
                "totalTokens": b["totalTokens"],
                "inputTokens": in_t,
                "outputTokens": b["outputTokens"],
                "cacheReadTokens": b["cacheReadTokens"],
                "cacheHitRate": round((b["cacheReadTokens"] / in_t) * 100.0, 1) if in_t > 0 else 0.0,
                "avgDurationMs": int(round(b["_durSum"] / reqs)) if reqs > 0 else 0,
            }
        )
    return out


def _fill_trend_buckets(
    trend_map: dict[str, dict[str, Any]],
    flt: dict[str, Any],
    gran: str,
    tz: timezone,
) -> list[dict[str, Any]]:
    """补齐时间桶，让趋势折线连续可读（按小时最多回填 48 桶，按天最多回填 31 桶）。"""
    trend_out: list[dict[str, Any]] = []
    now_local = datetime.now(UTC).astimezone(tz)
    # 坏时间参数尽力而为：解析失败的边界不参与补桶（过滤侧仍按原始串比较，与 oplogs/query 口径一致），
    # 不得对 None 调 astimezone；解析成功但换算到查看者时区溢出的极端日期（0001/9999 年，WHTEST-793）
    # 钳制到可表示边界。只有「未传 end」才回落 now；坏 end 若也回落 now，过滤已按坏串排除全部记录
    # 而补桶却画出 start→now 的零趋势线，同一响应里统计与趋势口径分裂（WHTEST-794）。
    start_parsed = _parse_iso_utc(flt["start"]) if flt["start"] else None
    end_parsed = _parse_iso_utc(flt["end"]) if flt["end"] else None
    start_dt = _astimezone_clamped(start_parsed, tz) if start_parsed is not None else None
    end_dt: datetime | None
    if flt["end"]:
        end_dt = _astimezone_clamped(end_parsed, tz) if end_parsed is not None else None
    else:
        end_dt = now_local
    if start_dt is not None and end_dt is not None and start_dt <= end_dt:
        # 桶按索引从起点取、不在末尾自增：终点（查看者时区）落在 9999-12-31 的窄窗口跨度在回填范围内，
        # 末桶再 +1h / +1d 会越过 datetime 上界抛 OverflowError；PG 路径下会被当作数据库故障置 30s 读退避（WHTEST-820）。
        if gran == "hour":
            span_hours = int((end_dt - start_dt).total_seconds() // 3600) + 1
            if 1 <= span_hours <= 72:
                base = start_dt.replace(minute=0, second=0, microsecond=0)
                limit_dt = end_dt.replace(minute=0, second=0, microsecond=0)
                for i in range(int((limit_dt - base).total_seconds() // 3600) + 1):
                    cursor = base + timedelta(hours=i)
                    b_key = cursor.strftime("%Y-%m-%d %H:00")
                    if b_key not in trend_map:
                        trend_map[b_key] = {
                            "bucket": b_key,
                            "label": cursor.strftime("%m-%d %H:00"),
                            "requests": 0,
                            "inputTokens": 0,
                            "uncachedInputTokens": 0,
                            "outputTokens": 0,
                            "cacheReadTokens": 0,
                            "cacheWriteTokens": 0,
                            "totalTokens": 0,
                        }
        else:
            span_days = (end_dt.date() - start_dt.date()).days + 1
            if 1 <= span_days <= 62:
                base_d = start_dt.date()
                end_d = end_dt.date()
                for i in range((end_d - base_d).days + 1):
                    cursor_d = base_d + timedelta(days=i)
                    b_key = cursor_d.strftime("%Y-%m-%d")
                    if b_key not in trend_map:
                        trend_map[b_key] = {
                            "bucket": b_key,
                            "label": cursor_d.strftime("%m-%d"),
                            "requests": 0,
                            "inputTokens": 0,
                            "uncachedInputTokens": 0,
                            "outputTokens": 0,
                            "cacheReadTokens": 0,
                            "cacheWriteTokens": 0,
                            "totalTokens": 0,
                        }

    for b_key in sorted(trend_map.keys()):
        tb = trend_map[b_key]
        in_t = tb["inputTokens"]
        tb["cacheHitRate"] = round((tb["cacheReadTokens"] / in_t) * 100.0, 1) if in_t > 0 else 0.0
        trend_out.append(tb)
    return trend_out


def _build_filter_options(opt_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """内存 / 降级近似路径的筛选项：按传入行（同租户时间窗、至多最近 ANALYTICS_SCAN_LIMIT 行）去重。

    只服务有界口径（degraded=True，UI 有横幅提示）；PG 健康路径的筛选项由 _analytics_sql
    的全窗口聚合键集直接派生（WHTEST-1010），与本函数无关、不受 5 万行截断。
    传入行不带筛选条件（opt_flt 只含租户 + 时间窗），避免选中某模型后下拉里只剩它自己。
    """
    models_set: set[str] = set()
    sources_set: set[str] = set()
    projects_opt: dict[str, str] = {}
    efforts_set: set[str] = set()
    endpoints_set: set[str] = set()
    for raw in opt_rows:
        m = str(raw.get("model_name") or raw.get("model_id") or "").strip()
        if m:
            models_set.add(m)
        s = str(raw.get("source") or "").strip()
        if s:
            sources_set.add(s)
        pid = str(raw.get("project_id") or "").strip()
        pname = str(raw.get("project_name") or pid).strip()
        if pid:
            projects_opt[pid] = pname
        rl = str(raw.get("reasoning_level") or "").strip()
        if rl:
            efforts_set.add(rl)
        ep = str(raw.get("endpoint") or "").strip()
        if ep:
            endpoints_set.add(ep)
    return {
        "models": sorted(models_set),
        "sources": sorted(sources_set),
        "projects": [
            {"id": pid, "name": pname}
            for pid, pname in sorted(projects_opt.items(), key=lambda kv: kv[1])
        ],
        "reasoningLevels": sorted(efforts_set),
        "endpoints": sorted(endpoints_set),
    }


# SQL 聚合与 _row_to_api 同一套防御性归一：负值归零、未缓存输入 / 总 Token / TPS 按写入侧同规则
# 派生、负 TTFT 视为缺失，保证 PG 全窗口统计与明细列表、内存降级路径口径一致。
_NORM_COLS_SQL = (
    "GREATEST(input_tokens, 0) AS in_t, "
    "GREATEST(output_tokens, 0) AS out_t, "
    "GREATEST(cache_read_tokens, 0) AS cr_t, "
    "GREATEST(cache_write_tokens, 0) AS cw_t, "
    "GREATEST(GREATEST(total_tokens, 0), GREATEST(input_tokens, 0) + GREATEST(output_tokens, 0)) AS tot_t, "
    "GREATEST(duration_ms, 0) AS dur, "
    "CASE WHEN GREATEST(uncached_input_tokens, 0) = 0 "
    "AND GREATEST(input_tokens, 0) > GREATEST(cache_read_tokens, 0) "
    "THEN GREATEST(input_tokens, 0) - GREATEST(cache_read_tokens, 0) "
    "ELSE GREATEST(uncached_input_tokens, 0) END AS unc_t, "
    "CASE WHEN ttft_ms >= 0 THEN ttft_ms ELSE NULL END AS ttft, "
    "CASE WHEN ROUND(GREATEST(output_tps, 0)::numeric, 2) > 0 "
    "THEN ROUND(GREATEST(output_tps, 0)::numeric, 2) "
    "WHEN GREATEST(output_tokens, 0) > 0 AND GREATEST(duration_ms, 0) > 0 "
    "THEN ROUND(GREATEST(output_tokens, 0) / (GREATEST(duration_ms, 0) / 1000.0), 1) "
    "ELSE 0 END AS tps"
)

# ts 以 UTC ISO 文本入库；只对形如日期且 PG 能真正解析的值做 cast，坏时间戳不进趋势桶但仍计入 KPI，
# 与内存路径 _parse_iso_utc 返回 None 的跳过行为一致，避免一条坏行让整个聚合报错。
# 形状正则拦不住 2026-12-32 / 2026-02-30 这类日期非法的值，直接 ::timestamptz 会抛 out of range
# 并把整个 _analytics_sql 拖进读退避（WHTEST-795）；pg_input_is_valid（PG16 基线）不抛错地校验。
_TS_CAST_SQL = (
    "CASE WHEN ts ~ '^\\d{4}-\\d{2}-\\d{2}' AND pg_input_is_valid(ts, 'timestamptz') "
    "THEN ts::timestamptz ELSE NULL END"
)

# 分段聚合的主查询用 GROUPING SETS 同时产出 summary / 四个分布 / 推理强度键集（WHTEST-796；
# 趋势桶逐行 date_trunc 较贵，单独一条查询）。推理强度分组集只为筛选项下拉补全量去重值
# （WHTEST-1010），基数极小（off/low/medium/high…），不另扫一遍窗口。
# GROUPING(模型, 来源, 项目, 端点, 推理强度) 的位序：最右参数是最低位，键被聚合掉
# （不在当前分组集）记 1；靠该位掩码区分行归属，不依赖键值是否为 NULL。
_GSET_SUMMARY = 31  # 11111：所有键都被聚合掉（总口径）
_GSET_MODEL = 15  # 01111：仅模型键在分组集
_GSET_SOURCE = 23  # 10111：仅来源键在分组集
_GSET_PROJECT = 27  # 11011：仅项目键在分组集
_GSET_ENDPOINT = 29  # 11101：仅端点键在分组集
_GSET_REASONING = 30  # 11110：仅推理强度键在分组集（筛选项用，不进分布）
_GSET_DIST_KEY_COL = {
    _GSET_MODEL: "g_model",
    _GSET_SOURCE: "g_source",
    _GSET_PROJECT: "g_project",
    _GSET_ENDPOINT: "g_endpoint",
    _GSET_REASONING: "g_reasoning",
}


def _analytics_window_key(flt: dict[str, Any]) -> tuple[tuple[str, Any], ...]:
    """analytics 超时退避键 = 归一化筛选窗口（租户 + 全部过滤参数，WHTEST-1013）。

    _clean_filters 的输出值只有 str / bool / None，按键排序后的元组可哈希且同窗口恒同键：
    宽窗口聚合超时只退避它自己，其他用户的窄窗口照常走 PG 精确聚合。
    """
    return tuple(sorted(flt.items()))


class CoreLlmLogService:
    """L1 大模型请求明细日志服务（直写 PG 表 `core_llm_request_logs`，不进 L1 pickle 快照）。"""

    def __init__(self, *, buffer_limit: int = MEMORY_BUFFER_LIMIT) -> None:
        self._dsn: str | None = None
        self._buffer: list[dict[str, Any]] = []
        self._buffer_limit = max(1, int(buffer_limit))
        self._write_retry_after: float = 0.0
        self._read_retry_after: float = 0.0
        # analytics 自身的查询退避（WHTEST-796/1013）：聚合单条查询超时只退避统计模块，
        # 不置共享读退避——列表 COUNT/分页在大表上仍然可用，不能被拖成 30 秒 total=0。
        # 键为归一化筛选窗口（_analytics_window_key）：只退避触发超时的窗口本身，
        # 不连带其他用户本可精确聚合的窄窗口（WHTEST-1013）。
        self._analytics_backoff: dict[tuple[tuple[str, Any], ...], float] = {}
        self._retention_days = _DEFAULT_RETENTION_DAYS
        self._retention_provider: Callable[[], int | None] | None = None
        self._lock = threading.Lock()
        self._conn: PostgresWireConnection | None = None
        self._conn_dsn: str | None = None
        self._last_purge_at: float = 0.0

    @property
    def needs_io(self) -> bool:
        return bool(self._dsn)

    def bind_persistence(self, manager: Any) -> None:
        dsn = getattr(manager, "dsn", None)
        if getattr(manager, "memory_only", False):
            dsn = None
        dsn = dsn if isinstance(dsn, str) and dsn else None
        with self._lock:
            if dsn != self._dsn:
                self._close_connection()
                self._write_retry_after = 0.0
                self._read_retry_after = 0.0
                self._analytics_backoff.clear()
            self._dsn = dsn

    def bind_retention_provider(self, provider: Callable[[], int | None] | None) -> None:
        self._retention_provider = provider

    def _current_retention_days(self) -> int:
        env_raw = os.environ.get("WHARTTEST_LLM_LOG_RETENTION_DAYS", "").strip()
        if env_raw:
            try:
                val = int(env_raw)
                if val > 0:
                    return val
            except ValueError:
                pass
        if self._retention_provider is not None:
            try:
                val = self._retention_provider()
                if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    return val
            except Exception:  # noqa: BLE001
                pass
        return self._retention_days

    def _close_connection(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None
            self._conn_dsn = None

    def _get_connection(self) -> PostgresWireConnection:
        assert self._dsn
        if self._conn is None or self._conn_dsn != self._dsn:
            self._close_connection()
            self._conn = PostgresWireConnection(self._dsn, timeout=_PG_SOCKET_TIMEOUT)
            self._conn_dsn = self._dsn
        return self._conn

    def _exec_locked(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        """共享连接上执行一条只读查询（WHTEST-796 锁拆分）。

        只在单条查询期间持 self._lock：analytics 的分段聚合在两段之间释放锁，
        record() 写入与 query() 列表可即时插入执行，不再被整轮聚合锁死数秒。
        每条查询前重设 statement_timeout，避免连接被其他路径改写后失去兜底。
        """
        with self._lock:
            conn = self._get_connection()
            conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
            return conn.execute(sql, params)

    def _analytics_backoff_active_locked(self, flt: dict[str, Any]) -> bool:
        """本筛选窗口是否处于 analytics 超时退避期（WHTEST-1013，调用方须持 self._lock）。"""
        until = self._analytics_backoff.get(_analytics_window_key(flt))
        return until is not None and time.monotonic() < until

    def _set_analytics_backoff_locked(self, flt: dict[str, Any]) -> None:
        """只给触发超时的筛选窗口置 30s 退避（WHTEST-1013，调用方须持 self._lock）。

        顺带清理过期键并按上限淘汰最早到期者，字典不随不同窗口数无界增长。
        """
        now = time.monotonic()
        self._analytics_backoff[_analytics_window_key(flt)] = now + _PG_RETRY_BACKOFF_SECONDS
        if len(self._analytics_backoff) <= _ANALYTICS_BACKOFF_MAX_WINDOWS:
            return
        for key in [k for k, v in self._analytics_backoff.items() if v <= now]:
            del self._analytics_backoff[key]
        overflow = len(self._analytics_backoff) - _ANALYTICS_BACKOFF_MAX_WINDOWS
        if overflow > 0:
            by_expiry = sorted(self._analytics_backoff.items(), key=lambda kv: kv[1])
            for key, _ in by_expiry[:overflow]:
                del self._analytics_backoff[key]

    def close(self) -> None:
        with self._lock:
            try:
                if self._dsn and self._buffer:
                    self._drain_buffer_locked()
            except Exception as exc:  # noqa: BLE001
                logger.warning("大模型请求日志停机补写失败：%s", type(exc).__name__)
            finally:
                self._close_connection()

    def reset(self) -> None:
        with self._lock:
            self._buffer.clear()
            self._write_retry_after = 0.0
            self._read_retry_after = 0.0
            self._analytics_backoff.clear()

    def _append_buffer_locked(self, row: dict[str, Any]) -> None:
        self._buffer.append(row)
        if len(self._buffer) > self._buffer_limit:
            del self._buffer[: len(self._buffer) - self._buffer_limit]

    def _drain_buffer_locked(self) -> None:
        if not self._dsn or not self._buffer:
            return
        conn = self._get_connection()
        remaining: list[dict[str, Any]] = []
        for idx, row in enumerate(self._buffer):
            try:
                conn.execute(_INSERT_SQL, _row_to_params(row))
            except Exception:  # noqa: BLE001
                remaining = self._buffer[idx:]
                self._close_connection()
                raise
        self._buffer = remaining

    def _maybe_purge_locked(self, conn: PostgresWireConnection) -> None:
        now = time.monotonic()
        if now - self._last_purge_at < 3600.0:
            return
        self._last_purge_at = now
        days = self._current_retention_days()
        if days <= 0:
            return
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        try:
            conn.execute("DELETE FROM core_llm_request_logs WHERE ts < ?", (cutoff,))
        except Exception as exc:  # noqa: BLE001
            logger.debug("大模型请求日志过期清理跳过：%s", type(exc).__name__)

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def _build_row(self, payload: dict[str, Any]) -> dict[str, Any]:
        ts = _normalize_ts(payload.get("ts")) or datetime.now(UTC).isoformat()
        in_tok = _safe_nonneg_int(payload.get("inputTokens") or payload.get("input_tokens"))
        out_tok = _safe_nonneg_int(payload.get("outputTokens") or payload.get("output_tokens"))
        cache_read = _safe_nonneg_int(payload.get("cacheReadTokens") or payload.get("cache_read_tokens"))
        cache_write = _safe_nonneg_int(payload.get("cacheWriteTokens") or payload.get("cache_write_tokens"))
        uncached = _safe_nonneg_int(
            payload.get("uncachedInputTokens") or payload.get("uncached_input_tokens")
        )
        if uncached == 0 and in_tok > 0:
            uncached = max(0, in_tok - cache_read)
        total_tok = max(
            _safe_nonneg_int(payload.get("totalTokens") or payload.get("total_tokens")),
            in_tok + out_tok,
        )
        duration_ms = _safe_nonneg_int(payload.get("durationMs") or payload.get("duration_ms"))
        ttft_ms = _safe_opt_nonneg_int(
            payload.get("ttftMs") if "ttftMs" in payload else payload.get("ttft_ms")
        )
        output_tps = _safe_nonneg_float(payload.get("outputTps") or payload.get("output_tps"))
        if output_tps == 0.0 and out_tok > 0 and duration_ms > 0:
            output_tps = round(out_tok / (duration_ms / 1000.0), 1)
        status_raw = str(payload.get("status") or "ok").strip().lower()
        status = "error" if status_raw in ("error", "failed", "failure") else "ok"

        model_name = _text_field(payload.get("modelName") or payload.get("model_name") or "", 160)
        model_id = _text_field(payload.get("modelId") or payload.get("model_id") or "", 160)
        if not model_name:
            model_name = model_id or "unknown"

        return {
            "id": f"llm-{uuid4().hex}",
            "tenant_id": _text_field(payload.get("tenantId") or payload.get("tenant_id") or "t-1", 64) or "t-1",
            "ts": ts,
            "model_name": model_name,
            "model_id": model_id or model_name,
            "provider": _text_field(payload.get("provider") or "", 80),
            "reasoning_level": _text_field(
                payload.get("reasoningLevel") or payload.get("reasoning_level") or "", 32
            ),
            "endpoint": _sanitize_endpoint(str(payload.get("endpoint") or "")),
            "stream": bool(payload.get("stream", True)),
            "source": _text_field(payload.get("source") or "llm_chat", 48) or "llm_chat",
            "actor": _text_field(payload.get("actor") or "", 120),
            "actor_name": _text_field(payload.get("actorName") or payload.get("actor_name") or "", 120),
            "project_id": _text_field(payload.get("projectId") or payload.get("project_id") or "", 120),
            "project_name": _text_field(payload.get("projectName") or payload.get("project_name") or "", 160),
            "session_id": _text_field(payload.get("sessionId") or payload.get("session_id") or "", 120),
            "reply_id": _text_field(payload.get("replyId") or payload.get("reply_id") or "", 120),
            "agent_name": _text_field(payload.get("agentName") or payload.get("agent_name") or "", 120),
            "status": status,
            "finish_reason": _text_field(payload.get("finishReason") or payload.get("finish_reason") or "", 64),
            "error_message": _sanitize_error(str(payload.get("errorMessage") or payload.get("error_message") or "")),
            "input_tokens": in_tok,
            "uncached_input_tokens": uncached,
            "output_tokens": out_tok,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "total_tokens": total_tok,
            "ttft_ms": ttft_ms,
            "duration_ms": duration_ms,
            "output_tps": output_tps,
        }

    def record(self, payload: dict[str, Any]) -> dict[str, Any]:
        """同步追加一条大模型请求记录（永不抛错）。事件循环上请走 `record_async`。"""
        try:
            row = self._build_row(payload)
        except Exception as exc:  # noqa: BLE001
            logger.warning("构造大模型请求日志失败：%s", type(exc).__name__)
            return {}

        with self._lock:
            if not self._dsn:
                self._append_buffer_locked(row)
                return _row_to_api(row)

            now = time.monotonic()
            if now < self._write_retry_after:
                self._append_buffer_locked(row)
                return _row_to_api(row)

            try:
                conn = self._get_connection()
                if self._buffer:
                    self._drain_buffer_locked()
                conn.execute(_INSERT_SQL, _row_to_params(row))
                self._maybe_purge_locked(conn)
            except Exception as exc:  # noqa: BLE001
                self._close_connection()
                self._write_retry_after = time.monotonic() + _PG_RETRY_BACKOFF_SECONDS
                self._append_buffer_locked(row)
                logger.warning("大模型请求日志写 PG 失败，已缓冲降级：%s", type(exc).__name__)
        return _row_to_api(row)

    async def record_async(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.needs_io:
            return self.record(payload)
        return await asyncio.to_thread(self.record, payload)

    # ------------------------------------------------------------------
    # 过滤条件构建（PG 与内存共用）
    # ------------------------------------------------------------------
    def _clean_filters(
        self,
        *,
        tenant_id: str | None = None,
        model: str | None = None,
        source: str | None = None,
        project_id: str | None = None,
        reasoning_level: str | None = None,
        stream: str | None = None,
        status: str | None = None,
        endpoint: str | None = None,
        keyword: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        stream_val: bool | None = None
        s_clean = str(stream or "").strip().lower()
        if s_clean in ("true", "1", "stream"):
            stream_val = True
        elif s_clean in ("false", "0", "non_stream", "sync"):
            stream_val = False

        status_clean = str(status or "").strip().lower()
        if status_clean not in ("ok", "error"):
            status_clean = ""

        return {
            "tenant_id": _filter_text(tenant_id, 64),
            "model": _filter_text(model, 160),
            "source": _filter_text(source, 48),
            "project_id": _filter_text(project_id, 120),
            "reasoning_level": _filter_text(reasoning_level, 32),
            "stream": stream_val,
            "status": status_clean,
            "endpoint": _filter_text(endpoint, 160),
            "keyword": _filter_text(keyword, 200),
            "start": _normalize_bound(start),
            "end": _normalize_bound(end),
        }

    def _build_where(self, flt: dict[str, Any]) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if flt["tenant_id"]:
            clauses.append("tenant_id = ?")
            params.append(flt["tenant_id"])
        if flt["model"]:
            clauses.append("(model_name = ? OR model_id = ?)")
            params.extend([flt["model"], flt["model"]])
        if flt["source"]:
            clauses.append("source = ?")
            params.append(flt["source"])
        if flt["project_id"]:
            if flt["project_id"] == "__platform__":
                clauses.append("project_id = ''")
            else:
                clauses.append("project_id = ?")
                params.append(flt["project_id"])
        if flt["reasoning_level"]:
            if flt["reasoning_level"] == "__none__":
                clauses.append("(reasoning_level = '' OR lower(reasoning_level) = 'off')")
            else:
                clauses.append("lower(reasoning_level) = lower(?)")
                params.append(flt["reasoning_level"])
        if flt["stream"] is not None:
            clauses.append("stream = ?")
            params.append(1 if flt["stream"] else 0)
        if flt["status"]:
            clauses.append("status = ?")
            params.append(flt["status"])
        if flt["endpoint"]:
            clauses.append("endpoint = ?")
            params.append(flt["endpoint"])
        if flt["start"]:
            clauses.append("ts >= ?")
            params.append(flt["start"])
        if flt["end"]:
            clauses.append("ts <= ?")
            params.append(flt["end"])
        if flt["keyword"]:
            like = f"%{flt['keyword']}%"
            clauses.append(
                "(model_name ILIKE ? OR model_id ILIKE ? OR provider ILIKE ? "
                "OR actor_name ILIKE ? OR actor ILIKE ? OR project_name ILIKE ? "
                "OR session_id ILIKE ? OR error_message ILIKE ?)"
            )
            params.extend([like] * 8)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    def _matches_memory(self, row: dict[str, Any], flt: dict[str, Any]) -> bool:
        if flt["tenant_id"] and row["tenant_id"] != flt["tenant_id"]:
            return False
        if flt["model"] and row["model_name"] != flt["model"] and row["model_id"] != flt["model"]:
            return False
        if flt["source"] and row["source"] != flt["source"]:
            return False
        if flt["project_id"]:
            if flt["project_id"] == "__platform__":
                if row["project_id"]:
                    return False
            elif row["project_id"] != flt["project_id"]:
                return False
        if flt["reasoning_level"]:
            rl = (row["reasoning_level"] or "").lower()
            if flt["reasoning_level"] == "__none__":
                if rl not in ("", "off"):
                    return False
            elif rl != flt["reasoning_level"].lower():
                return False
        if flt["stream"] is not None and bool(row["stream"]) != flt["stream"]:
            return False
        if flt["status"] and row["status"] != flt["status"]:
            return False
        if flt["endpoint"] and row["endpoint"] != flt["endpoint"]:
            return False
        if flt["start"] and row["ts"] < flt["start"]:
            return False
        if flt["end"] and row["ts"] > flt["end"]:
            return False
        if flt["keyword"]:
            kw = flt["keyword"].lower()
            hay = " ".join(
                (
                    row["model_name"],
                    row["model_id"],
                    row["provider"],
                    row["actor_name"],
                    row["actor"],
                    row["project_name"],
                    row["session_id"],
                    row["error_message"],
                )
            ).lower()
            if kw not in hay:
                return False
        return True

    def _fetch_rows_for_analytics(self, flt: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        """analytics 的降级取数：PG 可用则拉最近 ANALYTICS_SCAN_LIMIT 行（有界），否则用内存缓冲。

        degraded 语义：PG 不可用（共享读退避）或 analytics 自身处于查询超时退避（WHTEST-796）
        时置 True——此时统计是「最近一批行」的近似口径，UI 需横幅提示；正常健康路径不置。
        """
        with self._lock:
            analytics_backoff = self._analytics_backoff_active_locked(flt)
            if not self._dsn:
                return [r for r in self._buffer if self._matches_memory(r, flt)], analytics_backoff
            if time.monotonic() < self._read_retry_after:
                return [r for r in self._buffer if self._matches_memory(r, flt)], True

        where_sql, params = self._build_where(flt)
        sql = (
            f"SELECT {_SELECT_COLS} FROM core_llm_request_logs "
            f"{where_sql} ORDER BY ts DESC LIMIT ?"
        )
        try:
            with self._lock:
                conn = self._get_connection()
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(sql, (*params, ANALYTICS_SCAN_LIMIT))
                return rows, analytics_backoff
        except (TimeoutError, PostgresQueryCanceledError) as exc:
            # 降级取数也是 analytics 自己的查询：超时 / 服务端取消（57014）只退避统计自身
            # 且只退避本筛选窗口，不置共享读退避牵连列表（WHTEST-1007/1013 同源）。
            with self._lock:
                self._close_connection()
                self._set_analytics_backoff_locked(flt)
                buf = [r for r in self._buffer if self._matches_memory(r, flt)]
            logger.warning("大模型请求日志聚合取数超时，统计降级（列表不受影响）：%s", type(exc).__name__)
            return buf, True
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._close_connection()
                self._read_retry_after = time.monotonic() + _PG_RETRY_BACKOFF_SECONDS
                buf = [r for r in self._buffer if self._matches_memory(r, flt)]
            logger.warning("大模型请求日志聚合查询失败，已降级：%s", type(exc).__name__)
            return buf, True

    # ------------------------------------------------------------------
    # 分页查询
    # ------------------------------------------------------------------
    def query(
        self,
        *,
        tenant_id: str | None = None,
        model: str | None = None,
        source: str | None = None,
        project_id: str | None = None,
        reasoning_level: str | None = None,
        stream: str | None = None,
        status: str | None = None,
        endpoint: str | None = None,
        keyword: str | None = None,
        start: str | None = None,
        end: str | None = None,
        sort_by: str = "ts",
        sort_dir: str = "desc",
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        page = max(1, min(int(page or 1), MAX_PAGE))
        page_size = max(1, min(int(page_size or 20), MAX_PAGE_SIZE))
        sort_key = sort_by if sort_by in _SORT_COLUMNS else "ts"
        sort_order = "ASC" if str(sort_dir or "").strip().lower() == "asc" else "DESC"
        flt = self._clean_filters(
            tenant_id=tenant_id,
            model=model,
            source=source,
            project_id=project_id,
            reasoning_level=reasoning_level,
            stream=stream,
            status=status,
            endpoint=endpoint,
            keyword=keyword,
            start=start,
            end=end,
        )

        with self._lock:
            use_memory = not self._dsn or time.monotonic() < self._read_retry_after
            degraded = bool(self._dsn) and use_memory
            if use_memory:
                matched = [r for r in self._buffer if self._matches_memory(r, flt)]
                reverse = sort_order == "DESC"
                py_key_map: dict[str, Callable[[dict[str, Any]], Any]] = {
                    "ts": lambda r: r["ts"],
                    "model": lambda r: (r["model_name"].lower(), r["ts"]),
                    "reasoning": lambda r: (str(r["reasoning_level"] or "").lower(), r["ts"]),
                    "endpoint": lambda r: (r["endpoint"], r["ts"]),
                    "source": lambda r: (r["source"], r["ts"]),
                    "actorProject": lambda r: (r["actor_name"] or r["actor"] or "", r["ts"]),
                    "stream": lambda r: (bool(r["stream"]), r["ts"]),
                    "status": lambda r: (r["status"], r["ts"]),
                    "totalTokens": lambda r: (r["total_tokens"], r["ts"]),
                    "durationMs": lambda r: (r["duration_ms"], r["ts"]),
                    "ttftMs": lambda r: (r["ttft_ms"] or 0, r["ts"]),
                    "outputTps": lambda r: (r["output_tps"], r["ts"]),
                }
                matched.sort(key=py_key_map[sort_key], reverse=reverse)
                total = len(matched)
                offset = (page - 1) * page_size
                sliced = [_row_to_api(r) for r in matched[offset : offset + page_size]]
                return {
                    "items": sliced,
                    "total": total,
                    "page": page,
                    "pageSize": page_size,
                    "degraded": degraded,
                }

        where_sql, params = self._build_where(flt)
        order_col = _SORT_COLUMNS[sort_key]
        # 页内排序（forward）与它的严格反序（backward，供最老端扫描用）：两个方向互为逆序，
        # 从最老端取回 [offset, offset+limit) 再反转，与最新端同一页的窗口逐行一致。
        forward_order = f"{order_col} {sort_order}, ts DESC"
        backward_order = f"{order_col} {opposite_dir(sort_order)}, ts ASC"
        try:
            with self._lock:
                conn = self._get_connection()
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                cnt_rows = conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM core_llm_request_logs {where_sql}",
                    tuple(params),
                )
                total = int(cnt_rows[0]["cnt"]) if cnt_rows else 0
                # 深翻页从跳过行数更少的一端扫描：OFFSET 深翻页要逐行跳过 ≈ 全表行数，最后
                # 一页在大表上必然撞语句超时、整页降级（WHTEST-2581，同操作日志 page_scan_plan）。
                from_oldest, limit, offset = page_scan_plan(total, page, page_size)
                data_rows = conn.execute(
                    f"SELECT {_SELECT_COLS} FROM core_llm_request_logs {where_sql} "
                    f"ORDER BY {backward_order if from_oldest else forward_order} LIMIT ? OFFSET ?",
                    (*params, limit, offset),
                )
            items = [_row_to_api(r) for r in data_rows]
            if from_oldest:
                # 最老端扫描取回的是正序窗口，反转成与最新端一致的页内倒序。
                items.reverse()
            return {
                "items": items,
                "total": total,
                "page": page,
                "pageSize": page_size,
                "degraded": False,
            }
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._close_connection()
                self._read_retry_after = time.monotonic() + _PG_RETRY_BACKOFF_SECONDS
            logger.warning("大模型请求日志查询失败：%s", type(exc).__name__)
            return {
                "items": [],
                "total": 0,
                "page": page,
                "pageSize": page_size,
                "degraded": True,
            }

    # ------------------------------------------------------------------
    # 统计聚合（KPI + 模型/来源/项目/端点分布 + 按小时/按天趋势 + 筛选项）
    # ------------------------------------------------------------------
    def _retention_lower_iso(self) -> str:
        """留存期下界锚点（默认 90 天前）：坏 ts 行撑坏边界且探不到可解析边界时的强制分段兜底。"""
        return (datetime.now(UTC) - timedelta(days=self._current_retention_days())).isoformat()

    def _probe_parseable_bounds(
        self, tenant_where: str, probe_params: tuple[Any, ...]
    ) -> tuple[str | None, str | None]:
        """只取可解析 ts 的 min/max（WHTEST-1009）：跳过坏格式行，仍走 (tenant_id, ts) 索引。

        用与趋势聚合相同的 _TS_CAST_SQL 判定可解析（形状正则 + pg_input_is_valid），按 ts
        升 / 降序各取第一条；坏行占据文本排序极端时被跳过，索引扫描到首个可解析行即停。
        """
        parseable = f"({_TS_CAST_SQL}) IS NOT NULL"
        where = f"{tenant_where} AND {parseable}" if tenant_where else f"WHERE {parseable}"
        lo_rows = self._exec_locked(
            f"SELECT ts FROM core_llm_request_logs {where} ORDER BY ts ASC LIMIT 1", probe_params
        )
        hi_rows = self._exec_locked(
            f"SELECT ts FROM core_llm_request_logs {where} ORDER BY ts DESC LIMIT 1", probe_params
        )
        fb_min = str(lo_rows[0]["ts"]) if lo_rows else None
        fb_max = str(hi_rows[0]["ts"]) if hi_rows else None
        return fb_min, fb_max

    def _analytics_walk_bounds(self, flt: dict[str, Any]) -> tuple[datetime, datetime] | None:
        """自适应分段的起止锚点：(步进下界, 步进上界)；None = 单条全窗口查询（仅库内无数据等场景）。

        WHTEST-796 规模防护的段规划：有 tenant 时 MIN/MAX(ts) 走 (tenant_id, ts DESC) 索引
        （O(log n)），段只覆盖实际数据跨度。坏格式 ts 行撑出的 min/max 解析不出时刻时
        （WHTEST-1009），不再整体退回全窗口单查，而是改用可解析边界探针 / 留存期锚点强制分段；
        分段首段开放下界、尾段开放上界，文本排序落在锚点之外的坏 ts 行仍计入 KPI（口径不漏）。
        """
        if flt["start"] and flt["end"]:
            lower_dt = _parse_iso_utc(str(flt["start"]))
            upper_dt = _parse_iso_utc(str(flt["end"]))
            if lower_dt is None or upper_dt is None:
                return None
            return (lower_dt, upper_dt)
        # 「全部」预设等无界 / 半无界窗口：探一遍数据的真实 min/max ts 再分段
        tenant_where = "WHERE tenant_id = ?" if flt["tenant_id"] else ""
        probe_params: tuple[Any, ...] = (flt["tenant_id"],) if flt["tenant_id"] else ()
        rows = self._exec_locked(
            "SELECT MIN(ts) AS min_ts, MAX(ts) AS max_ts "
            f"FROM core_llm_request_logs {tenant_where}",
            probe_params,
        )
        r = rows[0] if rows else {}
        data_min = str(r.get("min_ts") or "") or None
        data_max = str(r.get("max_ts") or "") or None
        if data_min is None and data_max is None and not flt["start"] and not flt["end"]:
            return None  # 库内无数据：单条全窗口（空）查询，成本可控
        lower_raw = flt["start"] or data_min
        upper_raw = flt["end"] or data_max or datetime.now(UTC).isoformat()
        lower_dt = _parse_iso_utc(lower_raw) if lower_raw else None
        upper_dt = _parse_iso_utc(upper_raw) if upper_raw else None
        if lower_dt is None or upper_dt is None:
            fb_min, fb_max = self._probe_parseable_bounds(tenant_where, probe_params)
            # 逐级取首个「Python 侧真正可解析」的锚点：探针边界仍可能不可解析（如 PG 接受但
            # fromisoformat 拒绝的 0000 年），最终兜到留存期下界 / 当前时刻（恒可解析），绝不退回 None。
            if lower_dt is None:
                for cand in (flt["start"], fb_min, self._retention_lower_iso()):
                    lower_dt = _parse_iso_utc(cand) if cand else None
                    if lower_dt is not None:
                        break
            if upper_dt is None:
                for cand in (flt["end"], fb_max, datetime.now(UTC).isoformat()):
                    upper_dt = _parse_iso_utc(cand) if cand else None
                    if upper_dt is not None:
                        break
        if lower_dt is None or upper_dt is None:
            return None
        if lower_dt > upper_dt:
            lower_dt, upper_dt = upper_dt, lower_dt
        return (lower_dt, upper_dt)

    def _analytics_sql(
        self,
        flt: dict[str, Any],
        gran: str,
        tz: timezone,
    ) -> dict[str, Any]:
        """PG 健康路径：按时间自适应分段的 SQL 聚合（WHTEST-775 口径 + WHTEST-796 规模防护）。

        summary / 四个分布 / 推理强度键集合并为一条 GROUPING SETS 查询、趋势单独一条
        （date_trunc 逐行换算较贵），都按时间分段执行，与分页列表 COUNT(*) 共用同一 WHERE，
        KPI 与列表真实总数完全一致；段宽按上一段实际行数自适应（目标 _AGG_TARGET_SEGMENT_ROWS
        行），任意数据量下单条查询都只扫一段数据、不再全窗口扫表拖到超时。每段查询单独持锁
        （_exec_locked），聚合全程不再长时间阻塞日志写入与列表。项目名在合并后逐键取最新一条
        （走项目索引，探针数封顶）；筛选项直接由全窗口聚合键集派生（WHTEST-1010），与 KPI /
        分布完全同口径，不再按最近 5 万行截断去重、也不额外拉行。
        """
        where_sql, params = self._build_where(flt)
        tz_minutes = int(tz.utcoffset(None).total_seconds() // 60)

        model_key = "COALESCE(NULLIF(model_name, ''), NULLIF(model_id, ''), 'unknown')"
        source_key = "COALESCE(NULLIF(source, ''), 'llm_chat')"
        project_key = "COALESCE(NULLIF(project_id, ''), '__platform__')"
        endpoint_key = "COALESCE(NULLIF(endpoint, ''), '/v1/chat/completions')"

        # 时间桶下推数据库：ts 转 UTC 后加查看者时区偏移再 date_trunc，与内存路径
        # astimezone(tz) + strftime 的桶键完全同形；gran 只取 hour/day，偏移为钳制后的整数。
        if gran == "hour":
            bucket_out = "to_char(g_bucket, 'YYYY-MM-DD HH24') || ':00'"
            label_out = "to_char(g_bucket, 'MM-DD HH24') || ':00'"
        else:
            bucket_out = "to_char(g_bucket, 'YYYY-MM-DD')"
            label_out = "to_char(g_bucket, 'MM-DD')"

        # 每段两条查询：主聚合 5 个分组集（summary + 四分布，由 GROUPING 位掩码区分，见
        # _GSET_* 常量）；趋势 1 条按桶分组。AVG 拆成 SUM/COUNT（ttft、tps>0）以便跨段精确合并。
        # 不在段内逐行算项目名数组（MAX(ARRAY[ts, name]) 每行建数组开销大），项目名合并后取。
        agg_sql = (
            "SELECT GROUPING(g_model, g_source, g_project, g_endpoint, g_reasoning) AS gset, "
            "g_model, g_source, g_project, g_endpoint, g_reasoning, "
            "COUNT(*) AS cnt, "
            "COALESCE(SUM(err_c), 0) AS err_cnt, "
            "COALESCE(SUM(in_t), 0) AS sum_in, "
            "COALESCE(SUM(unc_t), 0) AS sum_unc, "
            "COALESCE(SUM(out_t), 0) AS sum_out, "
            "COALESCE(SUM(cr_t), 0) AS sum_cr, "
            "COALESCE(SUM(cw_t), 0) AS sum_cw, "
            "COALESCE(SUM(tot_t), 0) AS sum_tot, "
            "COALESCE(SUM(dur), 0) AS sum_dur, "
            "COALESCE(SUM(ttft), 0) AS ttft_sum, "
            "COUNT(ttft) AS ttft_cnt, "
            "COALESCE(SUM(CASE WHEN tps > 0 THEN tps END), 0) AS tps_sum, "
            "COUNT(CASE WHEN tps > 0 THEN tps END) AS tps_cnt "
            "FROM (SELECT {_NORM_COLS_SQL}, "
            "CASE WHEN status = 'error' THEN 1 ELSE 0 END AS err_c, "
            f"{model_key} AS g_model, "
            f"{source_key} AS g_source, "
            f"{project_key} AS g_project, "
            f"{endpoint_key} AS g_endpoint, "
            "COALESCE(reasoning_level, '') AS g_reasoning "
            "FROM core_llm_request_logs {seg_where}) n "
            "GROUP BY GROUPING SETS ((g_model), (g_source), (g_project), (g_endpoint), (g_reasoning), ())"
        )
        trend_sql = (
            f"SELECT {bucket_out} AS bucket_key, {label_out} AS bucket_label, "
            "COUNT(*) AS cnt, "
            "COALESCE(SUM(in_t), 0) AS sum_in, "
            "COALESCE(SUM(unc_t), 0) AS sum_unc, "
            "COALESCE(SUM(out_t), 0) AS sum_out, "
            "COALESCE(SUM(cr_t), 0) AS sum_cr, "
            "COALESCE(SUM(cw_t), 0) AS sum_cw, "
            "COALESCE(SUM(tot_t), 0) AS sum_tot "
            # ts_cast 经 format 字段注入：_TS_CAST_SQL 内含正则 {n} 花括号，f-string 直拼会被
            # str.format 误当成替换字段（IndexError）。
            "FROM (SELECT {_NORM_COLS_SQL}, "
            "date_trunc('{gran}', ({ts_cast} AT TIME ZONE 'UTC') "
            "+ make_interval(mins => {tz_minutes})) AS g_bucket "
            "FROM core_llm_request_logs {seg_where}) n "
            "WHERE g_bucket IS NOT NULL GROUP BY g_bucket"
        )

        def _seg_where(lo: str | None, hi: str | None) -> tuple[str, tuple[Any, ...]]:
            sql = where_sql
            vals = tuple(params)
            if lo is not None:
                sql = f"{sql} AND ts >= ?" if sql else "WHERE ts >= ?"
                vals = (*vals, lo)
            if hi is not None:
                sql = f"{sql} AND ts < ?" if sql else "WHERE ts < ?"
                vals = (*vals, hi)
            return sql, vals

        total = {
            "cnt": 0,
            "err": 0,
            "in": 0,
            "unc": 0,
            "out": 0,
            "cr": 0,
            "cw": 0,
            "tot": 0,
            "dur": 0,
            "ttft": 0,
            "ttft_n": 0,
            "tps": 0.0,
            "tps_n": 0,
        }
        # 分布 / 趋势桶按段相加：[请求, 输入, 输出, 缓存读, 总Token, 平均耗时基数] / 趋势另存未缓存与缓存写
        by_model: dict[str, list[int]] = {}
        by_source: dict[str, list[int]] = {}
        by_project: dict[str, list[int]] = {}
        by_endpoint: dict[str, list[int]] = {}
        # 推理强度键集只为筛选项下拉服务（WHTEST-1010），不进分布、不参与 Top12。
        by_reasoning: dict[str, list[int]] = {}
        trend_acc: dict[str, list[int]] = {}
        trend_labels: dict[str, str] = {}

        def _merge_agg_rows(rows: list[dict[str, Any]]) -> int:
            """合并主聚合的分组集行，返回本段 KPI 行数（供段宽自适应）。"""
            seg_cnt = 0
            for r in rows:
                gset = int(r.get("gset") or 0)
                if gset == _GSET_SUMMARY:
                    seg_cnt = int(r.get("cnt") or 0)
                    total["cnt"] += seg_cnt
                    total["err"] += int(r.get("err_cnt") or 0)
                    total["in"] += int(r.get("sum_in") or 0)
                    total["unc"] += int(r.get("sum_unc") or 0)
                    total["out"] += int(r.get("sum_out") or 0)
                    total["cr"] += int(r.get("sum_cr") or 0)
                    total["cw"] += int(r.get("sum_cw") or 0)
                    total["tot"] += int(r.get("sum_tot") or 0)
                    total["dur"] += int(r.get("sum_dur") or 0)
                    total["ttft"] += int(r.get("ttft_sum") or 0)
                    total["ttft_n"] += int(r.get("ttft_cnt") or 0)
                    total["tps"] += float(r.get("tps_sum") or 0.0)
                    total["tps_n"] += int(r.get("tps_cnt") or 0)
                else:
                    key_col = _GSET_DIST_KEY_COL.get(gset)
                    if key_col is None:
                        continue
                    acc = {
                        _GSET_MODEL: by_model,
                        _GSET_SOURCE: by_source,
                        _GSET_PROJECT: by_project,
                        _GSET_ENDPOINT: by_endpoint,
                        _GSET_REASONING: by_reasoning,
                    }[gset]
                    key = str(r.get(key_col) or "")
                    db = acc.setdefault(key, [0, 0, 0, 0, 0, 0])
                    db[0] += int(r.get("cnt") or 0)
                    db[1] += int(r.get("sum_in") or 0)
                    db[2] += int(r.get("sum_out") or 0)
                    db[3] += int(r.get("sum_cr") or 0)
                    db[4] += int(r.get("sum_tot") or 0)
                    db[5] += int(r.get("sum_dur") or 0)
            return seg_cnt

        def _merge_trend_rows(rows: list[dict[str, Any]]) -> None:
            for r in rows:
                b_key = str(r.get("bucket_key") or "")
                if not b_key:
                    # 坏 ts 行不进趋势桶（与内存口径一致）；该行已计入主聚合 KPI
                    continue
                tb = trend_acc.setdefault(b_key, [0, 0, 0, 0, 0, 0, 0])
                trend_labels.setdefault(b_key, str(r.get("bucket_label") or ""))
                tb[0] += int(r.get("cnt") or 0)
                tb[1] += int(r.get("sum_in") or 0)
                tb[2] += int(r.get("sum_unc") or 0)
                tb[3] += int(r.get("sum_out") or 0)
                tb[4] += int(r.get("sum_cr") or 0)
                tb[5] += int(r.get("sum_cw") or 0)
                tb[6] += int(r.get("sum_tot") or 0)

        def _run_main(seg_where_sql: str, seg_vals: tuple[Any, ...]) -> int:
            return _merge_agg_rows(
                self._exec_locked(
                    agg_sql.format(_NORM_COLS_SQL=_NORM_COLS_SQL, seg_where=seg_where_sql), seg_vals
                )
            )

        def _run_trend(seg_where_sql: str, seg_vals: tuple[Any, ...]) -> None:
            _merge_trend_rows(
                self._exec_locked(
                    trend_sql.format(
                        _NORM_COLS_SQL=_NORM_COLS_SQL,
                        bucket_out=bucket_out,
                        label_out=label_out,
                        gran=gran,
                        ts_cast=_TS_CAST_SQL,
                        tz_minutes=tz_minutes,
                        seg_where=seg_where_sql,
                    ),
                    seg_vals,
                )
            )

        def _probe_count(lo: datetime | None, hi: datetime | None) -> int:
            # 段行数探针（WHTEST-1008）：COUNT(*) 远比 GROUPING SETS / date_trunc 聚合便宜，
            # 聚合前先按实测行数把段宽封顶，任意密度下单条聚合都只扫 ≤ 目标行数的数据。
            w, v = _seg_where(
                lo.isoformat() if lo is not None else None,
                hi.isoformat() if hi is not None else None,
            )
            rows = self._exec_locked(f"SELECT COUNT(*) AS cnt FROM core_llm_request_logs {w}", v)
            return int(rows[0]["cnt"]) if rows else 0

        bounds = self._analytics_walk_bounds(flt)
        if bounds is None:
            # 库内无数据 / 用户边界不可解析：单条全窗口查询（空窗或窄窗，成本可控）
            full_where_sql, full_vals = _seg_where(None, None)
            _run_main(full_where_sql, full_vals)
            _run_trend(full_where_sql, full_vals)
        else:
            lower_dt, upper_anchor = bounds
            cursor = lower_dt
            try:
                seg_span = min(_AGG_INIT_SEGMENT, max(upper_anchor - cursor, _AGG_MIN_SEGMENT))
            except (OverflowError, ValueError):
                seg_span = _AGG_MAX_SEGMENT
            seg_no = 0
            while True:
                if seg_no >= _AGG_MAX_SEGMENTS:
                    # 分段触顶：窗口行数超出精确聚合预算，转有界近似口径（degraded），不再跑
                    # 必超时的不封顶尾段（WHTEST-1008）；库健康、不置退避，列表不受影响。
                    raise _AnalyticsScaleLimit
                try:
                    hi_dt = cursor + seg_span
                except (OverflowError, ValueError):
                    # 极端日期窗口（0001/9999 年，WHTEST-793/820 同源）：越出可表示范围退到上界锚点
                    hi_dt = None
                # 首段开放下界：文本排序落在锚点之前的坏 ts 行仍计入 KPI（WHTEST-1009，口径不漏）
                probe_lo = None if seg_no == 0 else cursor
                probe_lo_iso = probe_lo.isoformat() if probe_lo is not None else None
                probe_hi = hi_dt if hi_dt is not None else (upper_anchor if upper_anchor > cursor else None)
                if probe_hi is None:
                    # 游标已在 datetime 上界、无法构造有限探针：开放尾段兜底（极端单行场景）
                    tail_where_sql, tail_vals = _seg_where(probe_lo_iso, None)
                    _run_main(tail_where_sql, tail_vals)
                    _run_trend(tail_where_sql, tail_vals)
                    break
                seg_cnt = _probe_count(probe_lo, probe_hi)
                # 按行数封顶：候选段超目标行数则按比例收窄再探，至少减半保证收敛，触底（1 秒）即停
                while seg_cnt > _AGG_TARGET_SEGMENT_ROWS and (probe_hi - cursor) > _AGG_MIN_SEGMENT:
                    span_sec = (probe_hi - cursor).total_seconds()
                    shrink_sec = span_sec * (_AGG_TARGET_SEGMENT_ROWS / seg_cnt)
                    shrink_sec = max(min(shrink_sec, span_sec / 2), _AGG_MIN_SEGMENT.total_seconds())
                    probe_hi = cursor + timedelta(seconds=shrink_sec)
                    seg_cnt = _probe_count(probe_lo, probe_hi)
                if probe_hi >= upper_anchor and seg_cnt <= _AGG_TARGET_SEGMENT_ROWS:
                    # 尾段开放上界：含 upper_anchor 当刻行与文本排序其后的坏 ts 行；探针已确认剩余
                    # 行数在预算内，且窗口外无数据，开放上界不会超扫（WHTEST-1008 尾段不再不封顶）。
                    tail_where_sql, tail_vals = _seg_where(probe_lo_iso, None)
                    _run_main(tail_where_sql, tail_vals)
                    _run_trend(tail_where_sql, tail_vals)
                    break
                seg_where_sql, seg_vals = _seg_where(probe_lo_iso, probe_hi.isoformat())
                _run_main(seg_where_sql, seg_vals)
                _run_trend(seg_where_sql, seg_vals)
                seg_no += 1
                # 段宽自适应：按探针实测行数折算下一段——密段缩到目标行数（钳制 ≤3 天），空段加倍
                # 快进且不设上限（指数跨越空窗，极端 0001→9999 窗口也在段数预算内，WHTEST-793）。
                factor = (_AGG_TARGET_SEGMENT_ROWS / seg_cnt) if seg_cnt > 0 else 2.0
                next_sec = (probe_hi - cursor).total_seconds() * factor
                if seg_cnt > 0:
                    next_sec = min(next_sec, _AGG_MAX_SEGMENT.total_seconds())
                next_sec = max(next_sec, _AGG_MIN_SEGMENT.total_seconds())
                cursor = probe_hi
                seg_span = timedelta(seconds=next_sec)

        # 项目名：沿用旧口径取该项目时间最新一条。分布 Top12 与筛选项下拉（WHTEST-1010 需
        # 全量项目键）共用同一份名字表：每键一条走 (tenant_id, project_id, ts DESC) 索引的最新行
        # 查询（毫秒级）；探针数封顶 _PROJECT_NAME_LOOKUP_LIMIT，超出的键在下拉里以 id 作展示名
        # （仍完整可过滤），病态多项目时逐键探针不无界放大。
        project_names: dict[str, str] = {}
        project_keys_by_weight = sorted(by_project, key=lambda k: (-by_project[k][4], -by_project[k][0], k))
        for p_key in project_keys_by_weight[:_PROJECT_NAME_LOOKUP_LIMIT]:
            if p_key == "__platform__":
                proj_where_sql = f"{where_sql} AND project_id = ''" if where_sql else "WHERE project_id = ''"
                proj_vals: tuple[Any, ...] = tuple(params)
            else:
                proj_where_sql = f"{where_sql} AND project_id = ?" if where_sql else "WHERE project_id = ?"
                proj_vals = (*params, p_key)
            label_rows = self._exec_locked(
                "SELECT COALESCE(NULLIF(project_name, ''), NULLIF(project_id, ''), '') AS label "
                f"FROM core_llm_request_logs {proj_where_sql} ORDER BY ts DESC LIMIT 1",
                proj_vals,
            )
            project_names[p_key] = str(label_rows[0].get("label") or "") if label_rows else ""

        # 筛选项（WHTEST-1010）：直接由全窗口聚合键集派生，与 KPI / 分布完全同口径——
        # 只出现在较老行中的模型 / 来源 / 项目 / 端点 / 推理强度不再从下拉静默消失，也不额外
        # 拉行（键集是分段聚合的既有产物）。项目排除 '__platform__'：前端下拉固定渲染平台层
        # 选项，后端再给会重复；展示名取逐键最新一条，缺失回落 id（与旧去重口径一致）。
        project_options = [
            {"id": k, "name": project_names.get(k) or k}
            for k in by_project
            if k != "__platform__"
        ]
        project_options.sort(key=lambda p: (p["name"], p["id"]))
        filter_options = {
            "models": sorted(k for k in by_model if k),
            "sources": sorted(k for k in by_source if k),
            "projects": project_options,
            "reasoningLevels": sorted(k for k in by_reasoning if k),
            "endpoints": sorted(k for k in by_endpoint if k),
        }

        def dist_map(acc: dict[str, list[int]], label_of: Callable[[str], str]) -> dict[str, dict[str, Any]]:
            return {
                key: {
                    "key": key,
                    "label": label_of(key),
                    "requests": v[0],
                    "inputTokens": v[1],
                    "outputTokens": v[2],
                    "cacheReadTokens": v[3],
                    "totalTokens": v[4],
                    "_durSum": v[5],
                }
                for key, v in acc.items()
            }

        trend_map: dict[str, dict[str, Any]] = {}
        for b_key, v in trend_acc.items():
            trend_map[b_key] = {
                "bucket": b_key,
                "label": trend_labels.get(b_key, b_key),
                "requests": v[0],
                "inputTokens": v[1],
                "uncachedInputTokens": v[2],
                "outputTokens": v[3],
                "cacheReadTokens": v[4],
                "cacheWriteTokens": v[5],
                "totalTokens": v[6],
            }

        total_reqs = total["cnt"]
        err_reqs = total["err"]
        avg_ttft = (total["ttft"] / total["ttft_n"]) if total["ttft_n"] > 0 else None
        avg_tps = (total["tps"] / total["tps_n"]) if total["tps_n"] > 0 else 0.0
        return {
            "summary": {
                "totalRequests": total_reqs,
                "okRequests": total_reqs - err_reqs,
                "errorRequests": err_reqs,
                "totalTokens": total["tot"],
                "inputTokens": total["in"],
                "uncachedInputTokens": total["unc"],
                "outputTokens": total["out"],
                "cacheReadTokens": total["cr"],
                "cacheWriteTokens": total["cw"],
                "cacheHitRate": round((total["cr"] / total["in"]) * 100.0, 1) if total["in"] > 0 else 0.0,
                "avgDurationMs": int(round(total["dur"] / total_reqs)) if total_reqs > 0 else 0,
                "avgTtftMs": int(round(avg_ttft)) if avg_ttft is not None else None,
                "avgOutputTps": round(avg_tps, 1),
            },
            "byModel": _finalize_dist(dist_map(by_model, lambda k: k)),
            "bySource": _finalize_dist(dist_map(by_source, lambda k: k)),
            "byProject": _finalize_dist(dist_map(by_project, lambda k: project_names.get(k, ""))),
            "byEndpoint": _finalize_dist(dist_map(by_endpoint, lambda k: k)),
            "trend": _fill_trend_buckets(trend_map, flt, gran, tz),
            "granularity": gran,
            "filterOptions": filter_options,
            "degraded": False,
        }

    def analytics(
        self,
        *,
        tenant_id: str | None = None,
        model: str | None = None,
        source: str | None = None,
        project_id: str | None = None,
        reasoning_level: str | None = None,
        stream: str | None = None,
        status: str | None = None,
        endpoint: str | None = None,
        keyword: str | None = None,
        start: str | None = None,
        end: str | None = None,
        granularity: str = "hour",
        tz_offset_minutes: int | None = None,
    ) -> dict[str, Any]:
        gran = "day" if str(granularity or "").strip().lower() == "day" else "hour"
        tz = _viewer_tz(tz_offset_minutes)

        flt = self._clean_filters(
            tenant_id=tenant_id,
            model=model,
            source=source,
            project_id=project_id,
            reasoning_level=reasoning_level,
            stream=stream,
            status=status,
            endpoint=endpoint,
            keyword=keyword,
            start=start,
            end=end,
        )
        opt_flt = self._clean_filters(tenant_id=tenant_id, start=start, end=end)

        # PG 健康路径走分段 SQL 聚合（WHTEST-775 口径 + WHTEST-796 规模防护），KPI 与列表
        # COUNT(*) 同一 WHERE；失败则降级到下方内存缓冲口径（degraded=True，UI 已有横幅提示）。
        with self._lock:
            use_pg = (
                bool(self._dsn)
                and time.monotonic() >= self._read_retry_after
                and not self._analytics_backoff_active_locked(flt)
            )
        scale_capped = False
        if use_pg:
            try:
                return self._analytics_sql(flt, gran, tz)
            except (OverflowError, ValueError) as exc:
                # 参数缺陷（极端日期换算等）不是 PG 故障：不得断连、不得置共享读退避（WHTEST-802），
                # 否则一次畸形请求会让全体用户的列表与 KPI 降级归零 30 秒；仅本请求降入下方内存口径尽力而为。
                logger.warning("大模型请求日志聚合参数缺陷（非 PG 故障）：%s", type(exc).__name__)
            except (TimeoutError, PostgresQueryCanceledError) as exc:
                # 单条聚合查询超时不是 PG 故障（WHTEST-796/1007）：socket 超时抛 TimeoutError，
                # 服务端 statement_timeout 取消（SQLSTATE 57014，先于 socket 超时触发）抛
                # PostgresQueryCanceledError——两者都只退避 analytics 自身、且只退避触发
                # 超时的筛选窗口（WHTEST-1013）。库本身健康，列表 COUNT / 分页照样可用，
                # 不得断连后置共享读退避把列表拖成 30 秒 total=0；其他用户的窄窗口也不受
                # 本窗口退避连带；连接丢弃重建（取消后服务端事务状态已废）。
                with self._lock:
                    self._close_connection()
                    self._set_analytics_backoff_locked(flt)
                logger.warning("大模型请求日志聚合查询超时，统计降级（列表不受影响）：%s", type(exc).__name__)
            except _AnalyticsScaleLimit:
                # 分段触顶（WHTEST-1008）：窗口行数超出精确聚合预算。库健康、不置任何退避，
                # 仅本请求转下方有界近似口径并置 degraded，避免不封顶尾段必超时反复退避。
                scale_capped = True
                logger.warning("大模型请求日志聚合分段触顶，转有界近似口径（列表不受影响）")
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._close_connection()
                    self._read_retry_after = time.monotonic() + _PG_RETRY_BACKOFF_SECONDS
                logger.warning("大模型请求日志聚合查询失败，已降级：%s", type(exc).__name__)

        rows, degraded = self._fetch_rows_for_analytics(flt)
        if scale_capped:
            degraded = True

        # 筛选项列表按同租户时间窗获取，避免选中某模型后下拉里只剩它自己
        opt_rows = rows if (
            not flt["model"]
            and not flt["source"]
            and not flt["project_id"]
            and not flt["reasoning_level"]
            and flt["stream"] is None
            and not flt["status"]
            and not flt["endpoint"]
            and not flt["keyword"]
        ) else self._fetch_rows_for_analytics(opt_flt)[0]

        total_reqs = len(rows)
        ok_reqs = 0
        err_reqs = 0
        sum_in = 0
        sum_uncached = 0
        sum_out = 0
        sum_cache_read = 0
        sum_cache_write = 0
        sum_total = 0
        sum_dur = 0
        ttft_values: list[int] = []
        tps_values: list[float] = []

        by_model_map: dict[str, dict[str, Any]] = {}
        by_source_map: dict[str, dict[str, Any]] = {}
        by_project_map: dict[str, dict[str, Any]] = {}
        by_endpoint_map: dict[str, dict[str, Any]] = {}
        trend_map: dict[str, dict[str, Any]] = {}

        def _acc(
            bucket_map: dict[str, dict[str, Any]],
            key: str,
            label: str,
            *,
            in_t: int,
            out_t: int,
            cr_t: int,
            tot_t: int,
            dur: int,
        ) -> None:
            b = bucket_map.get(key)
            if b is None:
                b = {
                    "key": key,
                    "label": label,
                    "requests": 0,
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "cacheReadTokens": 0,
                    "totalTokens": 0,
                    "_durSum": 0,
                }
                bucket_map[key] = b
            b["requests"] += 1
            b["inputTokens"] += in_t
            b["outputTokens"] += out_t
            b["cacheReadTokens"] += cr_t
            b["totalTokens"] += tot_t
            b["_durSum"] += dur

        for raw in rows:
            item = _row_to_api(raw)
            if item["status"] == "error":
                err_reqs += 1
            else:
                ok_reqs += 1
            in_t = item["inputTokens"]
            unc_t = item["uncachedInputTokens"]
            out_t = item["outputTokens"]
            cr_t = item["cacheReadTokens"]
            cw_t = item["cacheWriteTokens"]
            tot_t = item["totalTokens"]
            dur = item["durationMs"]

            sum_in += in_t
            sum_uncached += unc_t
            sum_out += out_t
            sum_cache_read += cr_t
            sum_cache_write += cw_t
            sum_total += tot_t
            sum_dur += dur
            if item["ttftMs"] is not None:
                ttft_values.append(item["ttftMs"])
            if item["outputTps"] > 0:
                tps_values.append(item["outputTps"])

            m_key = item["modelName"] or item["modelId"] or "unknown"
            _acc(by_model_map, m_key, m_key, in_t=in_t, out_t=out_t, cr_t=cr_t, tot_t=tot_t, dur=dur)

            s_key = item["source"] or "llm_chat"
            _acc(by_source_map, s_key, s_key, in_t=in_t, out_t=out_t, cr_t=cr_t, tot_t=tot_t, dur=dur)

            p_key = item["projectId"] or "__platform__"
            p_label = item["projectName"] or item["projectId"] or ""
            _acc(by_project_map, p_key, p_label, in_t=in_t, out_t=out_t, cr_t=cr_t, tot_t=tot_t, dur=dur)

            ep_key = item["endpoint"] or "/v1/chat/completions"
            _acc(by_endpoint_map, ep_key, ep_key, in_t=in_t, out_t=out_t, cr_t=cr_t, tot_t=tot_t, dur=dur)

            dt_utc = _parse_iso_utc(item["ts"])
            if dt_utc is not None:
                # 极端 ts（0001/9999 年）换算到查看者时区会溢出（WHTEST-802 内存降级路径同源），
                # 钳制到可表示边界：行仍计入趋势桶，与 PG 路径 date_trunc 的口径一致。
                local_dt = _astimezone_clamped(dt_utc, tz)
                if gran == "hour":
                    b_key = local_dt.strftime("%Y-%m-%d %H:00")
                    b_label = local_dt.strftime("%m-%d %H:00")
                else:
                    b_key = local_dt.strftime("%Y-%m-%d")
                    b_label = local_dt.strftime("%m-%d")
                tb = trend_map.get(b_key)
                if tb is None:
                    tb = {
                        "bucket": b_key,
                        "label": b_label,
                        "requests": 0,
                        "inputTokens": 0,
                        "uncachedInputTokens": 0,
                        "outputTokens": 0,
                        "cacheReadTokens": 0,
                        "cacheWriteTokens": 0,
                        "totalTokens": 0,
                    }
                    trend_map[b_key] = tb
                tb["requests"] += 1
                tb["inputTokens"] += in_t
                tb["uncachedInputTokens"] += unc_t
                tb["outputTokens"] += out_t
                tb["cacheReadTokens"] += cr_t
                tb["cacheWriteTokens"] += cw_t
                tb["totalTokens"] += tot_t

        trend_out = _fill_trend_buckets(trend_map, flt, gran, tz)
        filter_options = _build_filter_options(opt_rows)

        return {
            "summary": {
                "totalRequests": total_reqs,
                "okRequests": ok_reqs,
                "errorRequests": err_reqs,
                "totalTokens": sum_total,
                "inputTokens": sum_in,
                "uncachedInputTokens": sum_uncached,
                "outputTokens": sum_out,
                "cacheReadTokens": sum_cache_read,
                "cacheWriteTokens": sum_cache_write,
                "cacheHitRate": round((sum_cache_read / sum_in) * 100.0, 1) if sum_in > 0 else 0.0,
                "avgDurationMs": int(round(sum_dur / total_reqs)) if total_reqs > 0 else 0,
                "avgTtftMs": int(round(sum(ttft_values) / len(ttft_values))) if ttft_values else None,
                "avgOutputTps": round(sum(tps_values) / len(tps_values), 1) if tps_values else 0.0,
            },
            "byModel": _finalize_dist(by_model_map),
            "bySource": _finalize_dist(by_source_map),
            "byProject": _finalize_dist(by_project_map),
            "byEndpoint": _finalize_dist(by_endpoint_map),
            "trend": trend_out,
            "granularity": gran,
            "filterOptions": filter_options,
            "degraded": degraded,
        }

    # ------------------------------------------------------------------
    # 单会话运行遥测（上下文进度环悬浮卡：缓存命中 / 输出速度 / 首字延迟 / Token 明细）
    # ------------------------------------------------------------------
    @staticmethod
    def _format_last_call(raw: dict[str, Any] | None) -> dict[str, Any] | None:
        if raw is None:
            return None
        item = _row_to_api(raw)
        return {
            "ts": item["ts"],
            "modelName": item["modelName"],
            "status": item["status"],
            "inputTokens": item["inputTokens"],
            "uncachedInputTokens": item["uncachedInputTokens"],
            "outputTokens": item["outputTokens"],
            "cacheReadTokens": item["cacheReadTokens"],
            "cacheWriteTokens": item["cacheWriteTokens"],
            "totalTokens": item["totalTokens"],
            "cacheHitRate": item["cacheHitRate"],
            "ttftMs": item["ttftMs"],
            "durationMs": item["durationMs"],
            "outputTps": item["outputTps"] if item["outputTps"] > 0 else None,
        }

    def _session_telemetry_from_memory(
        self, *, tenant_id: str, session_id: str
    ) -> dict[str, Any] | None:
        with self._lock:
            matched = [
                r
                for r in self._buffer
                if r.get("session_id") == session_id
                and (not tenant_id or r.get("tenant_id") == tenant_id)
            ]
        if not matched:
            return None
        total_reqs = len(matched)
        err_reqs = 0
        sum_in = 0
        sum_unc = 0
        sum_out = 0
        sum_cr = 0
        sum_cw = 0
        sum_tot = 0
        sum_dur = 0
        ttft_values: list[int] = []
        tps_values: list[float] = []
        latest_ok: dict[str, Any] | None = None
        latest_any: dict[str, Any] | None = None

        for raw in matched:
            item = _row_to_api(raw)
            if item["status"] == "error":
                err_reqs += 1
            sum_in += item["inputTokens"]
            sum_unc += item["uncachedInputTokens"]
            sum_out += item["outputTokens"]
            sum_cr += item["cacheReadTokens"]
            sum_cw += item["cacheWriteTokens"]
            sum_tot += item["totalTokens"]
            sum_dur += item["durationMs"]
            if item["ttftMs"] is not None:
                ttft_values.append(item["ttftMs"])
            if item["outputTps"] > 0:
                tps_values.append(item["outputTps"])
            if latest_any is None or str(raw.get("ts") or "") >= str(latest_any.get("ts") or ""):
                latest_any = raw
            if item["status"] == "ok" and (
                latest_ok is None or str(raw.get("ts") or "") >= str(latest_ok.get("ts") or "")
            ):
                latest_ok = raw

        return {
            "requests": total_reqs,
            "okRequests": total_reqs - err_reqs,
            "errorRequests": err_reqs,
            "inputTokens": sum_in,
            "uncachedInputTokens": sum_unc,
            "outputTokens": sum_out,
            "cacheReadTokens": sum_cr,
            "cacheWriteTokens": sum_cw,
            "totalTokens": sum_tot,
            "cacheHitRate": round((sum_cr / sum_in) * 100.0, 1) if sum_in > 0 else 0.0,
            "avgDurationMs": int(round(sum_dur / total_reqs)) if total_reqs > 0 else None,
            "avgTtftMs": int(round(sum(ttft_values) / len(ttft_values))) if ttft_values else None,
            "avgOutputTps": round(sum(tps_values) / len(tps_values), 1) if tps_values else None,
            "lastCall": self._format_last_call(latest_ok or latest_any),
        }

    def get_session_telemetry(
        self,
        *,
        tenant_id: str | None = None,
        session_id: str,
    ) -> dict[str, Any] | None:
        """按租户与会话 ID 汇总真实 LLM 调用遥测（PG 下推 SQL，不可用/内存模式降级缓冲）。"""
        sid = _filter_text(session_id, 120)
        if not sid:
            return None
        tid = _filter_text(tenant_id, 64)

        with self._lock:
            use_pg = bool(self._dsn) and time.monotonic() >= self._read_retry_after
        if not use_pg:
            return self._session_telemetry_from_memory(tenant_id=tid, session_id=sid)

        clauses = ["session_id = ?"]
        params: list[Any] = [sid]
        if tid:
            clauses.append("tenant_id = ?")
            params.append(tid)
        where_sql = f"WHERE {' AND '.join(clauses)}"
        summary_sql = (
            "SELECT COUNT(*) AS total_reqs, "
            "COALESCE(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END), 0) AS err_reqs, "
            "COALESCE(SUM(in_t), 0) AS sum_in, "
            "COALESCE(SUM(unc_t), 0) AS sum_unc, "
            "COALESCE(SUM(out_t), 0) AS sum_out, "
            "COALESCE(SUM(cr_t), 0) AS sum_cr, "
            "COALESCE(SUM(cw_t), 0) AS sum_cw, "
            "COALESCE(SUM(tot_t), 0) AS sum_tot, "
            "COALESCE(SUM(dur), 0) AS sum_dur, "
            "AVG(ttft) AS avg_ttft, "
            "AVG(CASE WHEN tps > 0 THEN tps END) AS avg_tps "
            f"FROM (SELECT {_NORM_COLS_SQL}, status FROM core_llm_request_logs {where_sql}) n"
        )
        latest_sql = (
            f"SELECT {_SELECT_COLS} FROM core_llm_request_logs {where_sql} "
            "ORDER BY (CASE WHEN status = 'ok' THEN 0 ELSE 1 END) ASC, ts DESC LIMIT 1"
        )
        try:
            with self._lock:
                conn = self._get_connection()
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                sum_rows = conn.execute(summary_sql, tuple(params))
                total_reqs = int((sum_rows[0].get("total_reqs") if sum_rows else 0) or 0)
                latest_rows = (
                    conn.execute(latest_sql, tuple(params)) if total_reqs > 0 else []
                )
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._close_connection()
                self._read_retry_after = time.monotonic() + _PG_RETRY_BACKOFF_SECONDS
            logger.warning("大模型会话遥测查询失败，已降级缓冲：%s", type(exc).__name__)
            return self._session_telemetry_from_memory(tenant_id=tid, session_id=sid)

        if total_reqs <= 0:
            return self._session_telemetry_from_memory(tenant_id=tid, session_id=sid)

        s = sum_rows[0]
        err_reqs = int(s.get("err_reqs") or 0)
        sum_in = int(s.get("sum_in") or 0)
        sum_unc = int(s.get("sum_unc") or 0)
        sum_out = int(s.get("sum_out") or 0)
        sum_cr = int(s.get("sum_cr") or 0)
        sum_cw = int(s.get("sum_cw") or 0)
        sum_tot = int(s.get("sum_tot") or 0)
        sum_dur = int(s.get("sum_dur") or 0)
        avg_ttft_raw = s.get("avg_ttft")
        avg_tps_raw = s.get("avg_tps")

        return {
            "requests": total_reqs,
            "okRequests": total_reqs - err_reqs,
            "errorRequests": err_reqs,
            "inputTokens": sum_in,
            "uncachedInputTokens": sum_unc,
            "outputTokens": sum_out,
            "cacheReadTokens": sum_cr,
            "cacheWriteTokens": sum_cw,
            "totalTokens": sum_tot,
            "cacheHitRate": round((sum_cr / sum_in) * 100.0, 1) if sum_in > 0 else 0.0,
            "avgDurationMs": int(round(sum_dur / total_reqs)) if total_reqs > 0 else None,
            "avgTtftMs": int(round(float(avg_ttft_raw))) if avg_ttft_raw is not None else None,
            "avgOutputTps": round(float(avg_tps_raw), 1) if avg_tps_raw is not None else None,
            "lastCall": self._format_last_call(latest_rows[0] if latest_rows else None),
        }

    async def get_session_telemetry_async(
        self,
        *,
        tenant_id: str | None = None,
        session_id: str,
    ) -> dict[str, Any] | None:
        if not self.needs_io:
            return self.get_session_telemetry(tenant_id=tenant_id, session_id=session_id)
        return await asyncio.to_thread(
            self.get_session_telemetry, tenant_id=tenant_id, session_id=session_id
        )

    # ------------------------------------------------------------------
    # CSV 导出
    # ------------------------------------------------------------------
    def export_csv(
        self,
        *,
        tenant_id: str | None = None,
        language: str = "zh",
        tz_offset_minutes: int | None = None,
        filters: dict[str, Any] | None = None,
    ) -> str:
        lang = "en" if str(language or "").lower().startswith("en") else "zh"
        f = filters or {}
        flt = self._clean_filters(
            tenant_id=tenant_id,
            model=f.get("model"),
            source=f.get("source"),
            project_id=f.get("project_id"),
            reasoning_level=f.get("reasoning_level"),
            stream=f.get("stream"),
            status=f.get("status"),
            endpoint=f.get("endpoint"),
            keyword=f.get("keyword"),
            start=f.get("start"),
            end=f.get("end"),
        )
        rows_raw, _ = self._fetch_rows_for_analytics(flt)
        items = [_row_to_api(r) for r in rows_raw[:EXPORT_ROW_LIMIT]]

        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        if lang == "en":
            writer.writerow(
                [
                    "Time",
                    "Model",
                    "Provider",
                    "Reasoning",
                    "Endpoint",
                    "Source",
                    "Type",
                    "Status",
                    "Actor",
                    "Project",
                    "Uncached Input",
                    "Output",
                    "Cache Read",
                    "Cache Write",
                    "Total Tokens",
                    "Cache Hit %",
                    "TTFT (ms)",
                    "Duration (ms)",
                    "Output TPS",
                    "Error",
                ]
            )
        else:
            writer.writerow(
                [
                    "时间",
                    "模型",
                    "厂商",
                    "推理强度",
                    "端点",
                    "调用来源",
                    "类型",
                    "状态",
                    "操作人",
                    "所属项目",
                    "未缓存输入 Token",
                    "输出 Token",
                    "缓存命中 Token",
                    "缓存写入 Token",
                    "总 Token",
                    "缓存命中率(%)",
                    "首字延迟(ms)",
                    "总耗时(ms)",
                    "输出 TPS(tok/s)",
                    "错误信息",
                ]
            )
        src_labels = _SOURCE_LABELS[lang]
        for item in items:
            stream_lbl = ("Stream" if item["stream"] else "Sync") if lang == "en" else ("流式" if item["stream"] else "非流式")
            status_lbl = ("Success" if item["status"] == "ok" else "Failed") if lang == "en" else ("成功" if item["status"] == "ok" else "失败")
            writer.writerow(
                [
                    _csv_safe(_format_local_ts(item["ts"], tz_offset_minutes)),
                    _csv_safe(item["modelName"]),
                    _csv_safe(item["provider"]),
                    _csv_safe(item["reasoningLevel"] or "-"),
                    _csv_safe(item["endpoint"]),
                    _csv_safe(src_labels.get(item["source"], item["source"])),
                    stream_lbl,
                    status_lbl,
                    _csv_safe(item["actorName"] or item["actor"] or "-"),
                    _csv_safe(item["projectName"] or item["projectId"] or ("Platform" if lang == "en" else "平台层")),
                    item["uncachedInputTokens"],
                    item["outputTokens"],
                    item["cacheReadTokens"],
                    item["cacheWriteTokens"],
                    item["totalTokens"],
                    item["cacheHitRate"],
                    "" if item["ttftMs"] is None else item["ttftMs"],
                    item["durationMs"],
                    item["outputTps"],
                    _csv_safe(item["errorMessage"]),
                ]
            )
        return buf.getvalue()
