/**
 * 通用数字与 Token 用量紧凑格式化工具。
 */

const COMPACT_STEPS = [
  { unit: 'K', tenthStep: 100 },
  { unit: 'M', tenthStep: 100_000 },
  { unit: 'B', tenthStep: 100_000_000 },
  { unit: 'T', tenthStep: 100_000_000_000 },
] as const;

/**
 * 将非负计数按千进制自动进位为紧凑口径（< 1000 原样整数，>= 1000 依次进位至 K / M / B / T）。
 * 最多保留 1 位小数并省去末尾 `.0`；若四舍五入进位到 1000（如 999,950），自动进到下一级单位（1M）。
 */
export function formatCompactCount(count: number): string {
  if (!Number.isFinite(count) || count <= 0) return '0';
  const safe = Math.round(count);
  if (safe < 1000) return String(safe);

  for (let i = 0; i < COMPACT_STEPS.length; i += 1) {
    const { unit, tenthStep } = COMPACT_STEPS[i];
    const tenths = Math.round(safe / tenthStep);
    if (tenths < 10_000 || i === COMPACT_STEPS.length - 1) {
      const whole = Math.floor(tenths / 10);
      const frac = tenths % 10;
      return frac === 0 ? `${whole}${unit}` : `${whole}.${frac}${unit}`;
    }
  }

  return String(safe);
}

export interface TokenUsageDisplay {
  /** 紧凑展示文案，如 "523 tokens" / "19.1K tokens" / "1.3M tokens"。 */
  label: string;
  /** 发生进位省略时提供完整千分位数值作 hover 提示（< 1000 时省略）。 */
  title?: string;
}

/**
 * 项目等业务时间戳的统一渲染口径：后端一律写带时区的 ISO-8601（UTC 存储即可），
 * 前端按查看者本地时区渲染。绝不把后端的原始字符串直接当本地时间显示——
 * 那会把 UTC 的 "12-17 05:35" 原样展示给东八区用户（WHTEST 项目卡片创建时间差 8 小时的根因）。
 */

/** 历史存量格式：旧版直接把 UTC 时刻 strftime 成 "MM-DD HH:MM" 展示串（丢年份），按最近一次过去的该时刻补全。 */
const LEGACY_SHORT_TIME_RE = /^(\d{2})-(\d{2}) (\d{2}):(\d{2})$/;

/** 解析为真实时刻：旧版 "MM-DD HH:MM"（UTC 墙钟）优先识别；否则按标准解析（ISO 优先）。返回 null 表示无法解读。 */
function parseTimestamp(raw: string): Date | null {
  const text = raw.trim();
  if (!text) return null;
  // 必须先识别旧版紧凑串：V8 的宽容解析会把 "12-17 05:35" 解读成 2001-12-17，得到一个错误但合法的时刻。
  const match = LEGACY_SHORT_TIME_RE.exec(text);
  if (match) {
    const month = Number(match[1]) - 1;
    const day = Number(match[2]);
    const hour = Number(match[3]);
    const minute = Number(match[4]);
    const nowYear = new Date().getUTCFullYear();
    for (const year of [nowYear, nowYear - 1]) {
      const ts = Date.UTC(year, month, day, hour, minute);
      if (ts <= Date.now()) return new Date(ts);
    }
    return new Date(Date.UTC(nowYear, month, day, hour, minute));
  }
  const parsed = Date.parse(text);
  if (!Number.isNaN(parsed)) return new Date(parsed);
  return null;
}

function renderTimestampParts(date: Date, withYear: boolean, timeZone?: string): string {
  const parts = new Intl.DateTimeFormat('en-US', {
    ...(withYear ? { year: 'numeric' as const } : {}),
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
    ...(timeZone ? { timeZone } : {}),
  }).formatToParts(date);
  const pick = (type: Intl.DateTimeFormatPartTypes): string =>
    parts.find((part) => part.type === type)?.value ?? '';
  const clock = `${pick('month')}-${pick('day')} ${pick('hour')}:${pick('minute')}`;
  return withYear ? `${pick('year')}-${clock}` : clock;
}

function formatTimestamp(raw: string, withYear: boolean, timeZone?: string): string {
  const text = (raw ?? '').trim();
  if (!text) return '—';
  const date = parseTimestamp(text);
  if (!date || Number.isNaN(date.getTime())) return text;
  return renderTimestampParts(date, withYear, timeZone);
}

/** 时间戳 → 本地时区 "MM-DD HH:mm" 紧凑文案；空值回 "—"，无法解读原样返回。 */
export function formatShortTimestamp(raw: string, timeZone?: string): string {
  return formatTimestamp(raw, false, timeZone);
}

/** 时间戳 → 本地时区 "YYYY-MM-DD HH:mm" 完整文案（卡片 hover 提示用）；空值回 "—"，无法解读原样返回。 */
export function formatFullTimestamp(raw: string, timeZone?: string): string {
  return formatTimestamp(raw, true, timeZone);
}

/**
 * 格式化单条消息的 Token 消耗文案；无效或 <= 0 返回 null。
 */
export function formatTokenUsage(count: unknown): TokenUsageDisplay | null {
  const raw = Number(count);
  if (!Number.isFinite(raw)) return null;
  const safe = Math.round(raw);
  if (safe <= 0) return null;
  const unit = safe === 1 ? 'token' : 'tokens';
  return {
    label: `${formatCompactCount(safe)} ${unit}`,
    title: safe >= 1000 ? `${safe.toLocaleString()} tokens` : undefined,
  };
}
