/**
 * 仪表盘日期筛选纯函数工具（零 React 依赖）。
 * 优先使用 Temporal.PlainDate 进行无时区漂移的日历日期计算，不支持时安全降级到本地日历 Date。
 */

export type DashboardDatePreset = 'all' | 'today' | '7d' | '30d' | 'custom';

export interface DashboardDateFilter {
  preset: DashboardDatePreset;
  startDate: string;
  endDate: string;
}

interface TemporalPlainDateLike {
  readonly year: number;
  readonly month: number;
  readonly day: number;
  toString(): string;
  subtract(duration: { days: number }): TemporalPlainDateLike;
  add(duration: { days: number }): TemporalPlainDateLike;
  since(other: TemporalPlainDateLike, options?: { largestUnit?: string }): { days: number };
}

interface TemporalPlainLike {
  Now: {
    plainDateISO(): TemporalPlainDateLike;
  };
  PlainDate: {
    from(item: string): TemporalPlainDateLike;
    compare(a: TemporalPlainDateLike, b: TemporalPlainDateLike): number;
  };
}

const ISO_DAY_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
export const MAX_DASHBOARD_RANGE_DAYS = 366;

function getTemporalPlain(): TemporalPlainLike | null {
  const g = globalThis as { Temporal?: Partial<TemporalPlainLike> };
  const t = g.Temporal;
  if (
    t &&
    typeof t.Now?.plainDateISO === 'function' &&
    typeof t.PlainDate?.from === 'function' &&
    typeof t.PlainDate?.compare === 'function'
  ) {
    return t as TemporalPlainLike;
  }
  return null;
}

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

function formatLocalDate(d: Date): string {
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
}

export function isValidIsoDay(value: string): boolean {
  const text = value.trim();
  const m = ISO_DAY_RE.exec(text);
  if (!m) return false;
  const temporal = getTemporalPlain();
  if (temporal) {
    try {
      return temporal.PlainDate.from(text).toString() === text;
    } catch {
      return false;
    }
  }
  const y = Number(m[1]);
  const mo = Number(m[2]);
  const day = Number(m[3]);
  const probe = new Date(y, mo - 1, day);
  return probe.getFullYear() === y && probe.getMonth() === mo - 1 && probe.getDate() === day;
}

export function todayIsoDay(now?: Date): string {
  if (!now) {
    const temporal = getTemporalPlain();
    if (temporal) {
      return temporal.Now.plainDateISO().toString();
    }
    return formatLocalDate(new Date());
  }
  return formatLocalDate(now);
}

export function shiftIsoDay(isoDay: string, deltaDays: number): string {
  const clean = isoDay.trim();
  const temporal = getTemporalPlain();
  if (temporal) {
    const pd = temporal.PlainDate.from(clean);
    const shifted = deltaDays < 0 ? pd.subtract({ days: -deltaDays }) : pd.add({ days: deltaDays });
    return shifted.toString();
  }
  const m = ISO_DAY_RE.exec(clean);
  if (!m) return clean;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  d.setDate(d.getDate() + deltaDays);
  return formatLocalDate(d);
}

export function diffIsoDaysInclusive(startIso: string, endIso: string): number {
  const temporal = getTemporalPlain();
  if (temporal) {
    const s = temporal.PlainDate.from(startIso);
    const e = temporal.PlainDate.from(endIso);
    return e.since(s, { largestUnit: 'day' }).days + 1;
  }
  const sm = ISO_DAY_RE.exec(startIso);
  const em = ISO_DAY_RE.exec(endIso);
  if (!sm || !em) return 1;
  const startUtc = Date.UTC(Number(sm[1]), Number(sm[2]) - 1, Number(sm[3]));
  const endUtc = Date.UTC(Number(em[1]), Number(em[2]) - 1, Number(em[3]));
  return Math.round((endUtc - startUtc) / 86_400_000) + 1;
}

export function compareIsoDays(a: string, b: string): number {
  const temporal = getTemporalPlain();
  if (temporal) {
    return temporal.PlainDate.compare(temporal.PlainDate.from(a), temporal.PlainDate.from(b));
  }
  return a < b ? -1 : a > b ? 1 : 0;
}

export function buildPresetDateFilter(
  preset: Exclude<DashboardDatePreset, 'custom'>,
  todayIso: string = todayIsoDay(),
): DashboardDateFilter {
  if (preset === 'all') {
    return { preset: 'all', startDate: '', endDate: '' };
  }
  if (preset === 'today') {
    return { preset: 'today', startDate: todayIso, endDate: todayIso };
  }
  if (preset === '7d') {
    return { preset: '7d', startDate: shiftIsoDay(todayIso, -6), endDate: todayIso };
  }
  return { preset: '30d', startDate: shiftIsoDay(todayIso, -29), endDate: todayIso };
}

export function normalizeCustomDateFilter(
  startInput: string,
  endInput: string,
  todayIso: string = todayIsoDay(),
): DashboardDateFilter {
  const sValid = isValidIsoDay(startInput) ? startInput.trim() : '';
  const eValid = isValidIsoDay(endInput) ? endInput.trim() : '';
  if (!sValid && !eValid) {
    return { preset: 'all', startDate: '', endDate: '' };
  }
  let start = sValid || eValid;
  let end = eValid || sValid;
  if (compareIsoDays(start, end) > 0) {
    [start, end] = [end, start];
  }
  if (compareIsoDays(end, todayIso) > 0) {
    end = todayIso;
    if (compareIsoDays(start, end) > 0) {
      start = end;
    }
  }
  if (diffIsoDaysInclusive(start, end) > MAX_DASHBOARD_RANGE_DAYS) {
    start = shiftIsoDay(end, -(MAX_DASHBOARD_RANGE_DAYS - 1));
  }
  if (start === todayIso && end === todayIso) {
    return { preset: 'today', startDate: start, endDate: end };
  }
  if (end === todayIso && start === shiftIsoDay(todayIso, -6)) {
    return { preset: '7d', startDate: start, endDate: end };
  }
  if (end === todayIso && start === shiftIsoDay(todayIso, -29)) {
    return { preset: '30d', startDate: start, endDate: end };
  }
  return { preset: 'custom', startDate: start, endDate: end };
}
