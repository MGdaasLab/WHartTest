"""零依赖标准 5 段 Cron 解析器、时区换算与静默时段判定。

支持标准 5 段表达式 ``<minute> <hour> <day-of-month> <month> <day-of-week>``：
- 范围：分钟 0-59、小时 0-23、日 1-31、月 1-12、星期 0-7（0 与 7 均代表周日）
- 语法：``*``、``*/step``、``a``、``a-b``、``a-b/step`` 及逗号分隔列表
- DOM 与 DOW 语义遵循 POSIX cron：若两者均受限取并集，若任一为 ``*`` 取交集。
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from wharttest_contracts import ServiceError

DEFAULT_TIMEZONE = "Asia/Shanghai"
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


@dataclass(frozen=True)
class CronSpec:
    expr: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0=Sun, 1=Mon, ..., 6=Sat
    dom_wildcard: bool
    dow_wildcard: bool


def validate_timezone(tz_name: str | None) -> ZoneInfo:
    name = str(tz_name or "").strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ServiceError(
            "invalid_timezone",
            f"不支持的时区：{name}",
            http_status=400,
        ) from exc


def validate_hhmm(value: str | None, *, field: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if not _HHMM_RE.match(raw):
        raise ServiceError(
            "invalid_quiet_hours",
            f"{field} 必须为 HH:MM（24 小时制，例如 23:00）",
            http_status=400,
        )
    return raw


def _parse_field(
    token: str,
    *,
    min_val: int,
    max_val: int,
    is_dow: bool = False,
) -> tuple[frozenset[int], bool]:
    raw = token.strip()
    if not raw:
        raise ValueError("empty field")
    wildcard = raw == "*"
    out: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            raise ValueError("empty list item")
        if "/" in part:
            base, step_raw = part.split("/", 1)
            if not step_raw.isdigit():
                raise ValueError(f"invalid step: {step_raw}")
            step = int(step_raw)
            if step <= 0:
                raise ValueError("step must be positive")
        else:
            base, step = part, 1

        if base == "*":
            lo, hi = min_val, max_val
        elif "-" in base:
            lo_raw, hi_raw = base.split("-", 1)
            if not (lo_raw.isdigit() and hi_raw.isdigit()):
                raise ValueError(f"invalid range: {base}")
            lo, hi = int(lo_raw), int(hi_raw)
            if lo < min_val or hi > max_val or lo > hi:
                raise ValueError(f"range out of bounds: {base}")
        else:
            if not base.isdigit():
                raise ValueError(f"invalid value: {base}")
            val = int(base)
            if val < min_val or val > max_val:
                raise ValueError(f"value out of bounds: {base}")
            if "/" in part:
                lo, hi = val, max_val
            else:
                lo, hi = val, val

        for v in range(lo, hi + 1, step):
            out.add(0 if (is_dow and v == 7) else v)

    if not out:
        raise ValueError("field resolved to empty set")
    return frozenset(out), wildcard


def parse_cron(expr: str) -> CronSpec:
    raw = " ".join(str(expr or "").strip().split())
    parts = raw.split(" ") if raw else []
    if len(parts) != 5:
        raise ServiceError(
            "invalid_cron_expr",
            "Cron 表达式必须包含 5 段（分 时 日 月 周），例如 0 9 * * 1-5",
            http_status=400,
        )
    try:
        minutes, _ = _parse_field(parts[0], min_val=0, max_val=59)
        hours, _ = _parse_field(parts[1], min_val=0, max_val=23)
        days, dom_wild = _parse_field(parts[2], min_val=1, max_val=31)
        months, _ = _parse_field(parts[3], min_val=1, max_val=12)
        weekdays, dow_wild = _parse_field(parts[4], min_val=0, max_val=7, is_dow=True)
    except ValueError as exc:
        raise ServiceError(
            "invalid_cron_expr",
            f"Cron 表达式格式无效（{raw}）：{exc}",
            http_status=400,
        ) from exc
    return CronSpec(
        expr=raw,
        minutes=minutes,
        hours=hours,
        days=days,
        months=months,
        weekdays=weekdays,
        dom_wildcard=dom_wild,
        dow_wildcard=dow_wild,
    )


def _day_matches(spec: CronSpec, year: int, month: int, day: int) -> bool:
    dom_ok = day in spec.days
    # Python weekday(): Monday=0 .. Sunday=6 -> cron: Sunday=0, Monday=1 .. Saturday=6
    py_wd = datetime(year, month, day).weekday()
    cron_wd = (py_wd + 1) % 7
    dow_ok = cron_wd in spec.weekdays
    if spec.dom_wildcard and spec.dow_wildcard:
        return True
    if spec.dom_wildcard:
        return dow_ok
    if spec.dow_wildcard:
        return dom_ok
    return dom_ok or dow_ok


def next_cron_run(
    expr: str,
    tz_name: str = DEFAULT_TIMEZONE,
    *,
    after: datetime | None = None,
) -> datetime:
    """返回 ``after`` 之后最近一次触发时间（UTC aware datetime）。"""
    spec = parse_cron(expr)
    tz = validate_timezone(tz_name)
    base_utc = (after or datetime.now(UTC)).astimezone(UTC)
    local = base_utc.astimezone(tz).replace(second=0, microsecond=0) + timedelta(minutes=1)

    sorted_months = sorted(spec.months)
    sorted_hours = sorted(spec.hours)
    sorted_minutes = sorted(spec.minutes)
    max_year = local.year + 5

    year = local.year
    month = local.month
    day = local.day
    hour = local.hour
    minute = local.minute

    while year <= max_year:
        if month not in spec.months:
            nxt_months = [m for m in sorted_months if m > month]
            if nxt_months:
                month = nxt_months[0]
            else:
                year += 1
                month = sorted_months[0]
            day = 1
            hour = sorted_hours[0]
            minute = sorted_minutes[0]
            continue

        days_in_month = calendar.monthrange(year, month)[1]
        if day > days_in_month or not _day_matches(spec, year, month, day):
            day += 1
            if day > days_in_month:
                month += 1
                if month > 12:
                    year += 1
                    month = 1
                day = 1
            hour = sorted_hours[0]
            minute = sorted_minutes[0]
            continue

        if hour not in spec.hours:
            nxt_hours = [h for h in sorted_hours if h > hour]
            if nxt_hours:
                hour = nxt_hours[0]
                minute = sorted_minutes[0]
            else:
                day += 1
                hour = sorted_hours[0]
                minute = sorted_minutes[0]
            continue

        if minute not in spec.minutes:
            nxt_mins = [m for m in sorted_minutes if m > minute]
            if nxt_mins:
                minute = nxt_mins[0]
            else:
                hour += 1
                if hour > 23:
                    day += 1
                    hour = sorted_hours[0]
                minute = sorted_minutes[0]
            continue

        candidate = datetime(year, month, day, hour, minute, tzinfo=tz)
        candidate_utc = candidate.astimezone(UTC)
        if candidate_utc > base_utc:
            return candidate_utc
        # 夏令时回拨导致同一本地墙钟时间映射到更早 UTC：推进一分钟继续找
        minute += 1
        if minute > 59:
            hour += 1
            minute = 0
            if hour > 23:
                day += 1
                hour = 0

    raise ServiceError(
        "invalid_cron_expr",
        f"Cron 表达式在未来 5 年内没有可执行时间：{spec.expr}",
        http_status=400,
    )


def is_in_quiet_hours(
    now: datetime,
    tz_name: str,
    quiet_start: str,
    quiet_end: str,
) -> bool:
    """判定 ``now`` 在目标时区下是否落入静默时段（支持跨午夜，如 23:00–08:00）。"""
    if not quiet_start or not quiet_end:
        return False
    m_start = _HHMM_RE.match(quiet_start)
    m_end = _HHMM_RE.match(quiet_end)
    if not m_start or not m_end:
        return False
    tz = validate_timezone(tz_name)
    local = now.astimezone(tz)
    cur = local.hour * 60 + local.minute
    start = int(m_start.group(1)) * 60 + int(m_start.group(2))
    end = int(m_end.group(1)) * 60 + int(m_end.group(2))
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end
