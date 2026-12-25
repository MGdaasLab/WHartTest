/**
 * 会话列表视图的零依赖纯逻辑：筛选 → 排序 → 分组，外加分组折叠状态与本地偏好解析。
 *
 * - 输入恒为「不含主会话」的会话摘要：主会话始终置顶，不参与分组 / 排序 / 筛选（用户拍板）；
 * - 只从 chatTime 复用按时间分档（chatTime 本身只有类型导入），apps/web/tests 用 node:test 直接驱动。
 */
import type { Language } from '../../host/ThemeProvider';
import type { ChatSessionOrigin } from './ChatPage.types';
import { groupChatSessions } from './chatTime';

export type SessionGroupBy = 'time' | 'project' | 'origin' | 'none';
export type SessionSortBy = 'updated' | 'created';
export type SessionFilter = 'all' | 'user' | 'system';

export interface SessionViewPreference {
  groupBy: SessionGroupBy;
  sortBy: SessionSortBy;
  filter: SessionFilter;
  /**
   * 项目筛选：值是项目名的快照，与「按项目」分组的组键同一口径（名称 → 缺名回落 projectId），
   * 所以筛出来的恰好是按项目分组下的整组；空串 = 全部项目。
   * 旧偏好没有这个字段时回落空串，升级后不会被筛空。
   */
  projectFilter: string;
}

export const DEFAULT_SESSION_VIEW_PREFERENCE: Readonly<SessionViewPreference> = {
  groupBy: 'project',
  sortBy: 'updated',
  filter: 'all',
  projectFilter: '',
};

/** localStorage 键前缀：完整键 = 前缀 + ':' + 账号 id，视图偏好按人记在本地（WHTEST-973，AGENTS §1；对齐 versionPreference 的分键口径）。
 * 前缀本身是旧版浏览器级单键：升级后首个加载的账号一次性继承它（见 loadSessionViewPreference），之后各账号互不覆盖。 */
export const SESSION_VIEW_PREFERENCE_KEY = 'wharttest.chat.sessionView.v1';

/** 账号 id 并入键内：同一浏览器多账号各自一份偏好，换账号读不到也改不到上一个账号的值。 */
export function sessionViewPreferenceKey(userId: string | null | undefined): string {
  return `${SESSION_VIEW_PREFERENCE_KEY}:${(userId ?? '').trim()}`;
}

export interface SessionViewStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  /** 仅迁移旧键时用；最小实现可不提供（旧键留着不影响按账号读写）。 */
  removeItem?(key: string): void;
}

const GROUP_BY_VALUES: readonly SessionGroupBy[] = ['time', 'project', 'origin', 'none'];
const SORT_BY_VALUES: readonly SessionSortBy[] = ['updated', 'created'];
const FILTER_VALUES: readonly SessionFilter[] = ['all', 'user', 'system'];

function pickEnum<T extends string>(raw: unknown, allowed: readonly T[], fallback: T): T {
  return typeof raw === 'string' && (allowed as readonly string[]).includes(raw) ? (raw as T) : fallback;
}

/** 文字字段（项目名没有可校验的枚举）：去首尾空白；缺失 / 非字符串按空串。 */
function pickText(raw: unknown): string {
  return typeof raw === 'string' ? raw.trim() : '';
}

/** 任一字段缺失 / 越界都回落默认值，其余字段保留：旧版本写下的偏好不会整份作废。 */
export function normalizeSessionViewPreference(raw: unknown): SessionViewPreference {
  const obj = typeof raw === 'object' && raw !== null && !Array.isArray(raw) ? (raw as Record<string, unknown>) : {};
  return {
    groupBy: pickEnum(obj.groupBy, GROUP_BY_VALUES, DEFAULT_SESSION_VIEW_PREFERENCE.groupBy),
    sortBy: pickEnum(obj.sortBy, SORT_BY_VALUES, DEFAULT_SESSION_VIEW_PREFERENCE.sortBy),
    filter: pickEnum(obj.filter, FILTER_VALUES, DEFAULT_SESSION_VIEW_PREFERENCE.filter),
    projectFilter: pickText(obj.projectFilter),
  };
}

/** localStorage 原文 → 偏好：空 / 非 JSON / 形状不符一律按默认。 */
export function parseSessionViewPreference(raw: string | null | undefined): SessionViewPreference {
  if (!raw) return { ...DEFAULT_SESSION_VIEW_PREFERENCE };
  try {
    return normalizeSessionViewPreference(JSON.parse(raw));
  } catch {
    return { ...DEFAULT_SESSION_VIEW_PREFERENCE };
  }
}

function resolveStorage(storage?: SessionViewStorage | null): SessionViewStorage | null {
  if (storage) return storage;
  return typeof localStorage === 'undefined' ? null : localStorage;
}

/** 读取失败（禁用站点数据 / 隐私模式抛错）按默认偏好，不抛。
 * 账号键还没有值且旧版浏览器级单键仍在 → 一次性迁移：当前账号继承旧偏好并删掉旧键，之后登录的账号从默认开始（WHTEST-973）。 */
export function loadSessionViewPreference(userId: string | null | undefined, storage?: SessionViewStorage | null): SessionViewPreference {
  try {
    const store = resolveStorage(storage);
    if (!store) return { ...DEFAULT_SESSION_VIEW_PREFERENCE };
    const key = sessionViewPreferenceKey(userId);
    const raw = store.getItem(key);
    if (raw !== null) return parseSessionViewPreference(raw);
    const legacy = store.getItem(SESSION_VIEW_PREFERENCE_KEY);
    if (legacy === null) return { ...DEFAULT_SESSION_VIEW_PREFERENCE };
    const migrated = parseSessionViewPreference(legacy);
    try {
      store.setItem(key, JSON.stringify(migrated));
      store.removeItem?.(SESSION_VIEW_PREFERENCE_KEY);
    } catch {
      /* 迁移写失败不抛：本次仍按旧偏好生效，下次加载再试 */
    }
    return migrated;
  } catch {
    return { ...DEFAULT_SESSION_VIEW_PREFERENCE };
  }
}

/** 写失败（配额 / 隐私模式）不抛：本次会话内仍然生效。只写当前账号自己的键，不碰别的账号。 */
export function saveSessionViewPreference(preference: SessionViewPreference, userId: string | null | undefined, storage?: SessionViewStorage | null): void {
  try {
    resolveStorage(storage)?.setItem(sessionViewPreferenceKey(userId), JSON.stringify(normalizeSessionViewPreference(preference)));
  } catch {
    /* storage 不可用：仅内存态生效 */
  }
}

/* ------------------------------------------------------------------ */
/* 分组 / 排序 / 筛选的输入形状：结构化最小字段，测试可直接传普通对象。  */
/* ------------------------------------------------------------------ */

export interface ChatSessionGroupSource {
  id: string;
  kind?: string | null;
  origin?: string | null;
  sourcePlugin?: string | null;
  projectId?: string | null;
  projectName?: string | null;
  createdAt?: string | number | null;
  updatedAt?: string;
  group?: string;
}

export interface ChatSessionListGroup<T> {
  /** 同一分组方式内唯一的稳定键（跨分组方式由调用方加前缀）。 */
  key: string;
  label: string;
  /** 不分组的唯一隐式组：不渲染分组头，也不可折叠。 */
  implicit: boolean;
  defaultCollapsed: boolean;
  items: T[];
}

/** 会话来源：主会话恒为 user；带 sourcePlugin 的插件会话与系统会话恒为 system；其余按 origin / kind 回落。 */
export function resolveSessionOrigin(
  session: Pick<ChatSessionGroupSource, 'origin' | 'kind' | 'sourcePlugin'> | null | undefined,
): ChatSessionOrigin {
  if (!session || session.kind === 'main') return 'user';
  if ((session.sourcePlugin ?? '').trim()) return 'system';
  const origin = (session.origin ?? '').trim();
  if (origin === 'system' || origin === 'user') return origin;
  return session.kind === 'system' ? 'system' : 'user';
}

export function isSystemSession(
  session: Pick<ChatSessionGroupSource, 'origin' | 'kind' | 'sourcePlugin'> | null | undefined,
): boolean {
  return resolveSessionOrigin(session) === 'system';
}

/** 项目名 → projectId 回落 → 平台层：没有项目的会话也要有可见的归属。 */
export function resolveSessionProjectLabel(
  session: Pick<ChatSessionGroupSource, 'projectId' | 'projectName'>,
  language: Language,
): string {
  const name = (session.projectName ?? '').trim();
  if (name) return name;
  const id = (session.projectId ?? '').trim();
  if (id) return id;
  return language === 'en' ? 'Platform' : '平台层';
}

/** 有项目归属：projectId 或名称快照任一非空。
 * 两者都空的会话归「平台层」——不产生项目筛选选项，也不显示项目标识。 */
export function hasSessionProject(
  session: Pick<ChatSessionGroupSource, 'projectId' | 'projectName'> | null | undefined,
): boolean {
  if (!session) return false;
  return (session.projectId ?? '').trim().length > 0 || (session.projectName ?? '').trim().length > 0;
}

/**
 * 会话行的项目标识：名称快照，缺名回落 projectId。
 * 按项目分组时组头已经是项目名，行内不再重复；没有项目归属的会话不显示——这两种情况都返回空串。
 */
export function resolveSessionProjectTag(
  session: Pick<ChatSessionGroupSource, 'projectId' | 'projectName'> | null | undefined,
  groupBy: SessionGroupBy,
): string {
  if (!session || groupBy === 'project' || !hasSessionProject(session)) return '';
  return (session.projectName ?? '').trim() || (session.projectId ?? '').trim();
}

export const SESSION_ORIGIN_GROUP_LABELS: Record<Language, Record<ChatSessionOrigin, string>> = {
  zh: { user: '用户对话', system: '系统执行' },
  en: { user: 'User chats', system: 'System runs' },
};

export const SESSION_ORIGIN_GROUP_ORDER: readonly ChatSessionOrigin[] = ['user', 'system'];

/**
 * 系统会话副标题的触发类型：与唤醒规则的四类触发对齐（一次性 / 周期都是「定时」），
 * 未知类型归「事件」；没有类型时返回空串（不显示）。
 */
export function formatWakeupTriggerLabel(triggerType: string | null | undefined, language: Language): string {
  const type = (triggerType ?? '').trim();
  if (!type) return '';
  const isEn = language === 'en';
  if (type === 'repo_sync') return isEn ? 'Repo sync' : '仓库同步';
  if (type === 'version_changeset') return isEn ? 'Version changeset' : '版本变更';
  if (type === 'once' || type === 'cron') return isEn ? 'Scheduled' : '定时';
  return isEn ? 'Event' : '事件';
}

/* ------------------------------------------------------------------ */
/* 排序                                                                */
/* ------------------------------------------------------------------ */

const LABEL_FULL_DATE_RE = /^(\d{4})-(\d{2})-(\d{2})(?:\s+(\d{1,2}):(\d{2}))?$/;
const LABEL_MONTH_DAY_RE = /^(\d{2})-(\d{2})(?:\s+(\d{1,2}):(\d{2}))?$/;
const LABEL_DAYS_AGO_ZH_RE = /^(\d+)\s*天前$/;
const LABEL_DAYS_AGO_EN_RE = /^(\d+)\s*(?:d|day|days)\s*ago$/i;
const LABEL_YESTERDAY_RE = /^(?:昨天|Yesterday)\s+(\d{1,2}):(\d{2})$/i;

const DAY_MS = 86_400_000;

/** ISO-8601 或 epoch 毫秒（数值 / 纯数字串）→ 毫秒；解析不了返回 null。 */
function parseTimestamp(raw: string | number | null | undefined): number | null {
  if (typeof raw === 'number') return Number.isFinite(raw) && raw > 0 ? raw : null;
  const text = (raw ?? '').trim();
  if (!text) return null;
  if (/^\d+$/.test(text)) {
    const epoch = Number(text);
    return epoch > 0 ? epoch : null;
  }
  const parsed = Date.parse(text);
  return Number.isNaN(parsed) ? null : parsed;
}

function startOfDay(ms: number): number {
  const date = new Date(ms);
  return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
}

/**
 * 出站 updatedAt 是查看者时区的最终展示文案（WHTEST-737），不是时间戳：
 * 按文案还原一个可比较的毫秒值（有时刻精确到分，只有日期落到当天 00:00），还原不了返回 null。
 */
function labelTimestamp(label: string | null | undefined, nowMs: number): number | null {
  const text = (label ?? '').trim();
  if (!text) return null;
  if (text === '刚刚' || /^just now$/i.test(text)) return nowMs;
  const now = new Date(nowMs);
  const yesterday = LABEL_YESTERDAY_RE.exec(text);
  if (yesterday) {
    return new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1, Number(yesterday[1]), Number(yesterday[2])).getTime();
  }
  const full = LABEL_FULL_DATE_RE.exec(text);
  if (full) {
    return new Date(Number(full[1]), Number(full[2]) - 1, Number(full[3]), Number(full[4] ?? 0), Number(full[5] ?? 0)).getTime();
  }
  const monthDay = LABEL_MONTH_DAY_RE.exec(text);
  if (monthDay) {
    const thisYear = new Date(now.getFullYear(), Number(monthDay[1]) - 1, Number(monthDay[2]), Number(monthDay[3] ?? 0), Number(monthDay[4] ?? 0));
    if (thisYear.getTime() <= nowMs) return thisYear.getTime();
    return new Date(now.getFullYear() - 1, Number(monthDay[1]) - 1, Number(monthDay[2]), Number(monthDay[3] ?? 0), Number(monthDay[4] ?? 0)).getTime();
  }
  const zhDays = LABEL_DAYS_AGO_ZH_RE.exec(text);
  if (zhDays) return startOfDay(nowMs) - Number(zhDays[1]) * DAY_MS;
  const enDays = LABEL_DAYS_AGO_EN_RE.exec(text);
  if (enDays) return startOfDay(nowMs) - Number(enDays[1]) * DAY_MS;
  return null;
}

/** 排序用时间：createdAt 优先，缺省回落 updatedAt 文案；都没有返回 null（排在最后，保留输入顺序）。 */
export function resolveSessionSortTime(
  session: Pick<ChatSessionGroupSource, 'createdAt' | 'updatedAt'>,
  nowMs: number,
): number | null {
  return parseTimestamp(session.createdAt) ?? labelTimestamp(session.updatedAt, nowMs);
}

function sortTimeNow(): number {
  return Date.now();
}

/**
 * 最近更新 = 服务端列表顺序（现状）；最近创建 = 按创建时间倒序，缺 createdAt 回落 updatedAt。
 * 解析不出时间的会话排在末尾并保持相对顺序，不抛不丢。
 */
export function sortChatSessions<T extends Pick<ChatSessionGroupSource, 'createdAt' | 'updatedAt'>>(
  sessions: readonly T[],
  sortBy: SessionSortBy,
  nowMs: number = sortTimeNow(),
): T[] {
  if (sortBy !== 'created') return [...sessions];
  return sessions
    .map((session, index) => ({ session, index, time: resolveSessionSortTime(session, nowMs) }))
    .sort((a, b) => {
      if (a.time === null || b.time === null) {
        if (a.time === b.time) return a.index - b.index;
        return a.time === null ? 1 : -1;
      }
      return b.time - a.time || a.index - b.index;
    })
    .map((entry) => entry.session);
}

/* ------------------------------------------------------------------ */
/* 筛选 → 分组                                                         */
/* ------------------------------------------------------------------ */

/** 筛选先于分组：system 只留系统执行会话，user 只留用户对话；all 原样复制。 */
export function filterChatSessions<T extends Pick<ChatSessionGroupSource, 'origin' | 'kind' | 'sourcePlugin'>>(
  sessions: readonly T[],
  filter: SessionFilter,
): T[] {
  if (filter === 'all') return [...sessions];
  const wantSystem = filter === 'system';
  return sessions.filter((session) => isSystemSession(session) === wantSystem);
}

/**
 * 项目筛选（同样先于分组）：只留项目名快照命中的会话，空串 = 全部项目（原样复制）。
 * 匹配键就是「按项目」分组的组键，筛出来的是整组；没有项目归属的会话只在「全部项目」下出现。
 * 选项来自会话自带的名称快照，所以项目已归档或已无权的会话照样能筛出来，不必另拉项目列表。
 */
export function filterChatSessionsByProject<T extends Pick<ChatSessionGroupSource, 'projectId' | 'projectName'>>(
  sessions: readonly T[],
  projectFilter: string | null | undefined,
  language: Language,
): T[] {
  const wanted = (projectFilter ?? '').trim();
  if (!wanted) return [...sessions];
  return sessions.filter(
    (session) => hasSessionProject(session) && resolveSessionProjectLabel(session, language) === wanted,
  );
}

function createCollator(language: Language): Intl.Collator {
  return new Intl.Collator(language === 'en' ? 'en' : 'zh', { sensitivity: 'base', numeric: true });
}

/**
 * 「项目」筛选的单选项：当前已加载的会话里出现过的项目，去重后按名称排序（顺序与按项目分组的组一致）；
 * 没有项目归属的会话不产生选项。不去拉项目列表。
 * active 是正在筛选、但当前已加载的会话里已经没有匹配的项目（比如被搜索词收窄掉了）：
 * 仍并进选项，浮层里才看得出正在按它筛选，也才切得回全部项目。
 */
export function collectSessionProjectOptions<T extends Pick<ChatSessionGroupSource, 'projectId' | 'projectName'>>(
  sessions: readonly T[],
  language: Language,
  active?: string | null,
): string[] {
  const labels = new Set<string>();
  const current = (active ?? '').trim();
  if (current) labels.add(current);
  for (const session of sessions) {
    if (hasSessionProject(session)) labels.add(resolveSessionProjectLabel(session, language));
  }
  const collator = createCollator(language);
  return [...labels].sort((a, b) => collator.compare(a, b) || (a < b ? -1 : a > b ? 1 : 0));
}

/**
 * 合并「会话派生的项目筛选选项」与「真实项目名单」为一份选项（t-913）：
 * - projectNames：进行中项目的名称（与顶栏项目切换器同源同口径拉取）——新建项目还没有会话也要出现在筛选里；
 * - sessionOptions：collectSessionProjectOptions 的结果（含正在筛选、会话里已无匹配的 active 项），原样保留；
 * 两者按名称去重后用同一 collator 口径排序，顺序与「按项目」分组的组头一致；
 * 分组 / 筛选语义不变（filterChatSessionsByProject 仍按名称匹配会话）。
 */
export function mergeChatProjectFilterOptions(
  sessionOptions: readonly string[],
  projectNames: readonly string[],
  language: Language,
): string[] {
  const labels = new Set<string>();
  for (const option of sessionOptions) {
    const label = (option ?? '').trim();
    if (label) labels.add(label);
  }
  for (const name of projectNames) {
    const label = (name ?? '').trim();
    if (label) labels.add(label);
  }
  const collator = createCollator(language);
  return [...labels].sort((a, b) => collator.compare(a, b) || (a < b ? -1 : a > b ? 1 : 0));
}

/**
 * 按分组方式输出分组（空组不输出）：
 * - time：复用 chatTime 的固定时间分档与文案；
 * - project：按项目名（缺名回落 projectId、无项目为「平台层」）归组，组按名排序；
 * - origin：固定两组「用户对话」/「系统执行」；
 * - none：单个隐式组（无分组头）。
 * 组内保持输入顺序（排序已在分组前完成）。
 */
export function groupChatSessionsBy<T extends ChatSessionGroupSource>(
  sessions: readonly T[],
  groupBy: SessionGroupBy,
  language: Language,
  nowMs?: number,
): ChatSessionListGroup<T>[] {
  if (sessions.length === 0) return [];

  if (groupBy === 'time') {
    return groupChatSessions(sessions, language, nowMs).map((group) => ({
      key: group.key,
      label: group.label,
      implicit: false,
      defaultCollapsed: group.defaultCollapsed,
      items: group.items,
    }));
  }

  if (groupBy === 'project') {
    const buckets = new Map<string, T[]>();
    for (const session of sessions) {
      const label = resolveSessionProjectLabel(session, language);
      const list = buckets.get(label);
      if (list) list.push(session);
      else buckets.set(label, [session]);
    }
    const collator = createCollator(language);
    return [...buckets.keys()]
      .sort((a, b) => collator.compare(a, b) || (a < b ? -1 : a > b ? 1 : 0))
      .map((label) => ({ key: label, label, implicit: false, defaultCollapsed: false, items: buckets.get(label) ?? [] }));
  }

  if (groupBy === 'origin') {
    const labels = SESSION_ORIGIN_GROUP_LABELS[language];
    return SESSION_ORIGIN_GROUP_ORDER.map((origin) => {
      const items = sessions.filter((session) => resolveSessionOrigin(session) === origin);
      return { key: origin, label: labels[origin], implicit: false, defaultCollapsed: false, items };
    }).filter((group) => group.items.length > 0);
  }

  return [{ key: 'all', label: '', implicit: true, defaultCollapsed: false, items: [...sessions] }];
}

/**
 * 列表视图的完整推导：筛选 → 排序 → 分组。
 * 触发方式筛选与项目筛选叠加（都先于分组）；搜索在这之上——入参的会话已经按关键字收窄过了。
 */
export function buildChatSessionGroups<T extends ChatSessionGroupSource>(
  sessions: readonly T[],
  preference: SessionViewPreference,
  language: Language,
  nowMs?: number,
): ChatSessionListGroup<T>[] {
  const visible = filterChatSessionsByProject(
    filterChatSessions(sessions, preference.filter),
    preference.projectFilter,
    language,
  );
  return groupChatSessionsBy(sortChatSessions(visible, preference.sortBy, nowMs), preference.groupBy, language, nowMs);
}

/* ------------------------------------------------------------------ */
/* 分组折叠状态                                                         */
/* ------------------------------------------------------------------ */

/**
 * 与 chatTime 的同名折叠工具语义完全一致（非搜索态覆写 / 搜索态单独记忆、换搜索词重置），
 * 区别只在键：这里是任意字符串，项目名、「用户对话 / 系统执行」等非时间分档的分组也能复用同一套状态；
 * 分组默认态由调用方按分组传入（chatTime 版本按时间分档键推导）。
 */
export interface SessionGroupCollapseState {
  /** 非搜索态的用户显式展开 / 收起覆写（未记录则按分组默认态）。 */
  overrides: Record<string, boolean>;
  /** 搜索态下用户手动收起的分组（清空或修改搜索词时重置）。 */
  searchCollapsed: Record<string, boolean>;
}

export function createSessionGroupCollapseState(): SessionGroupCollapseState {
  return { overrides: {}, searchCollapsed: {} };
}

export function isSessionGroupOpen(
  groupKey: string,
  state: SessionGroupCollapseState,
  isSearching: boolean,
  defaultCollapsed = false,
): boolean {
  if (isSearching) return state.searchCollapsed[groupKey] !== true;
  const override = state.overrides[groupKey];
  return typeof override === 'boolean' ? override : !defaultCollapsed;
}

export function setSessionGroupOpen(
  state: SessionGroupCollapseState,
  groupKey: string,
  nextOpen: boolean,
  isSearching: boolean,
  defaultCollapsed = false,
): SessionGroupCollapseState {
  if (isSessionGroupOpen(groupKey, state, isSearching, defaultCollapsed) === nextOpen) return state;
  if (isSearching) {
    const searchCollapsed = { ...state.searchCollapsed };
    if (nextOpen) delete searchCollapsed[groupKey];
    else searchCollapsed[groupKey] = true;
    return { ...state, searchCollapsed };
  }
  return { ...state, overrides: { ...state.overrides, [groupKey]: nextOpen } };
}

export function clearSearchSessionGroupCollapse(state: SessionGroupCollapseState): SessionGroupCollapseState {
  if (Object.keys(state.searchCollapsed).length === 0) return state;
  return { ...state, searchCollapsed: {} };
}
