/**
 * 会话更新时间分档排序与折叠状态工具。
 * 时间文案由服务端按查看者时区从真实更新时间派生（WHTEST-737），出站会话只带 group/updatedAt；
 * 这里把文案映射为稳定分档键，旧版「更早」等缺省分组按文案中的日期/天数精确还原。
 */
import type { Language } from '../../host/ThemeProvider';

export type SessionGroupKey = 'today' | 'yesterday' | 'last7days' | 'last30days' | 'overMonth';

export const SESSION_GROUP_ORDER: readonly SessionGroupKey[] = [
  'today',
  'yesterday',
  'last7days',
  'last30days',
  'overMonth',
];

export interface ChatSessionTimeSource {
  group?: string;
  updatedAt?: string;
}

export interface SessionTimeDisplay {
  label: string;
  title?: string;
  groupKey: SessionGroupKey;
}

export interface ChatSessionGroup<T> {
  key: SessionGroupKey;
  label: string;
  defaultCollapsed: boolean;
  items: T[];
}

export interface SessionGroupCollapseState {
  /** 非搜索态的用户显式展开/收起覆写（未记录则按分档默认态展示）。 */
  overrides: Partial<Record<SessionGroupKey, boolean>>;
  /** 搜索态下用户手动收起的分组（清空或修改搜索词时重置）。 */
  searchCollapsed: Partial<Record<SessionGroupKey, boolean>>;
}

const FULL_DATE_RE = /^(\d{4})-(\d{2})-(\d{2})(?:\s+\d{2}:\d{2})?$/;
const MONTH_DAY_RE = /^(\d{2})-(\d{2})(?:\s+\d{2}:\d{2})?$/;
const DAYS_AGO_ZH_RE = /^(\d+)\s*天前$/;
const DAYS_AGO_EN_RE = /^(\d+)\s*(?:d|day|days)\s*ago$/i;

function localDayDiff(year: number, month: number, day: number, nowMs?: number): number | null {
  if (month < 1 || month > 12 || day < 1 || day > 31) return null;
  const candidate = new Date(year, month - 1, day);
  if (
    candidate.getFullYear() !== year ||
    candidate.getMonth() !== month - 1 ||
    candidate.getDate() !== day
  ) {
    return null;
  }
  const nowDate = new Date(typeof nowMs === 'number' && Number.isFinite(nowMs) ? nowMs : Date.now());
  const nowDayStart = new Date(nowDate.getFullYear(), nowDate.getMonth(), nowDate.getDate()).getTime();
  return Math.round((nowDayStart - candidate.getTime()) / 86_400_000);
}

function inferDayDiffFromLabel(rawUpdated?: string, nowMs?: number): number | null {
  const text = (rawUpdated || '').trim();
  if (!text) return null;

  const fullMatch = FULL_DATE_RE.exec(text);
  if (fullMatch) {
    return localDayDiff(Number(fullMatch[1]), Number(fullMatch[2]), Number(fullMatch[3]), nowMs);
  }

  const mdMatch = MONTH_DAY_RE.exec(text);
  if (mdMatch) {
    const nowDate = new Date(typeof nowMs === 'number' && Number.isFinite(nowMs) ? nowMs : Date.now());
    const month = Number(mdMatch[1]);
    const day = Number(mdMatch[2]);
    const thisYear = nowDate.getFullYear();
    const diffThisYear = localDayDiff(thisYear, month, day, nowMs);
    if (diffThisYear !== null && diffThisYear >= 0) return diffThisYear;
    return localDayDiff(thisYear - 1, month, day, nowMs);
  }

  const zhDays = DAYS_AGO_ZH_RE.exec(text);
  if (zhDays) return Number(zhDays[1]);

  const enDays = DAYS_AGO_EN_RE.exec(text);
  if (enDays) return Number(enDays[1]);

  return null;
}

export function isSessionGroupCollapsedByDefault(groupKey: SessionGroupKey): boolean {
  return groupKey === 'overMonth';
}

function groupKeyFromDayDiff(dayDiff: number): SessionGroupKey {
  if (dayDiff <= 0) return 'today';
  if (dayDiff === 1) return 'yesterday';
  if (dayDiff <= 7) return 'last7days';
  if (dayDiff <= 30) return 'last30days';
  return 'overMonth';
}

function groupKeyFromRaw(
  rawGroup?: string,
  rawUpdated?: string,
  nowMs?: number,
): SessionGroupKey {
  const g = (rawGroup || '').trim();
  if (g === '今天' || g === 'Today') return 'today';
  if (g === '昨天' || g === 'Yesterday') return 'yesterday';
  if (
    g === '近 7 天' ||
    g === '过去 7 天' ||
    g === '上周' ||
    g === 'Last 7 days' ||
    g === 'Previous 7 days' ||
    g === 'Last week'
  ) {
    return 'last7days';
  }
  if (
    g === '近 30 天' ||
    g === '过去 30 天' ||
    g === 'Last 30 days' ||
    g === 'Previous 30 days'
  ) {
    return 'last30days';
  }
  if (g === '一个月前' || g === 'Over a month ago' || g === 'Older than 30 days') {
    return 'overMonth';
  }
  // 兼容旧版「更早」/缺省分组：若 updatedAt 带明确日期或天数则精确还原分档，否则归入「一个月前」。
  const inferred = inferDayDiffFromLabel(rawUpdated, nowMs);
  if (inferred !== null) return groupKeyFromDayDiff(inferred);
  return 'overMonth';
}

export function formatSessionGroupLabel(
  groupKey: SessionGroupKey,
  language: Language,
): string {
  if (language === 'en') {
    if (groupKey === 'today') return 'Today';
    if (groupKey === 'yesterday') return 'Yesterday';
    if (groupKey === 'last7days') return 'Last 7 days';
    if (groupKey === 'last30days') return 'Last 30 days';
    return 'Over a month ago';
  }
  if (groupKey === 'today') return '今天';
  if (groupKey === 'yesterday') return '昨天';
  if (groupKey === 'last7days') return '近 7 天';
  if (groupKey === 'last30days') return '近 30 天';
  return '一个月前';
}

export function formatChatSessionTime(
  session: ChatSessionTimeSource,
  language: Language,
  nowMs?: number,
): SessionTimeDisplay {
  // 出站文案已是查看者时区的最终展示（WHTEST-737），这里只做英文适配与分档映射，不二次派生时间。
  const raw = (session.updatedAt || '').trim();
  const zhDaysMatch = language === 'en' ? DAYS_AGO_ZH_RE.exec(raw) : null;
  const label =
    language === 'en' && raw === '刚刚'
      ? 'Just now'
      : language === 'en' && raw.startsWith('昨天 ')
        ? `Yesterday ${raw.slice(3)}`
        : zhDaysMatch
          ? `${zhDaysMatch[1]}d ago`
          : raw;
  return {
    label,
    groupKey: groupKeyFromRaw(session.group, raw, nowMs),
  };
}

/**
 * 按由近到远的固定时间分档（今天 → 昨天 → 近 7 天 → 近 30 天 → 一个月前）归组，
 * 避免相邻合并导致的重复分组头或时间倒序；组内保留输入顺序。
 */
export function groupChatSessions<T extends ChatSessionTimeSource>(
  sessions: readonly T[],
  language: Language,
  nowMs?: number,
): ChatSessionGroup<T>[] {
  const buckets = new Map<SessionGroupKey, T[]>();
  for (const session of sessions) {
    const { groupKey } = formatChatSessionTime(session, language, nowMs);
    const list = buckets.get(groupKey);
    if (list) list.push(session);
    else buckets.set(groupKey, [session]);
  }
  const groups: ChatSessionGroup<T>[] = [];
  for (const key of SESSION_GROUP_ORDER) {
    const items = buckets.get(key);
    if (!items || items.length === 0) continue;
    groups.push({
      key,
      label: formatSessionGroupLabel(key, language),
      defaultCollapsed: isSessionGroupCollapsedByDefault(key),
      items,
    });
  }
  return groups;
}

export function createSessionGroupCollapseState(): SessionGroupCollapseState {
  return { overrides: {}, searchCollapsed: {} };
}

export function isSessionGroupOpen(
  groupKey: SessionGroupKey,
  state: SessionGroupCollapseState,
  isSearching: boolean,
): boolean {
  if (isSearching) {
    return state.searchCollapsed[groupKey] !== true;
  }
  const override = state.overrides[groupKey];
  if (typeof override === 'boolean') return override;
  return !isSessionGroupCollapsedByDefault(groupKey);
}

export function setSessionGroupOpen(
  state: SessionGroupCollapseState,
  groupKey: SessionGroupKey,
  nextOpen: boolean,
  isSearching: boolean,
): SessionGroupCollapseState {
  if (isSearching) {
    const prevCollapsed = state.searchCollapsed[groupKey] === true;
    const nextCollapsed = !nextOpen;
    if (prevCollapsed === nextCollapsed) return state;
    const nextSearch = { ...state.searchCollapsed };
    if (nextCollapsed) nextSearch[groupKey] = true;
    else delete nextSearch[groupKey];
    return { ...state, searchCollapsed: nextSearch };
  }
  if (state.overrides[groupKey] === nextOpen) return state;
  return {
    ...state,
    overrides: { ...state.overrides, [groupKey]: nextOpen },
  };
}

export function clearSearchSessionGroupCollapse(
  state: SessionGroupCollapseState,
): SessionGroupCollapseState {
  if (Object.keys(state.searchCollapsed).length === 0) return state;
  return { ...state, searchCollapsed: {} };
}
