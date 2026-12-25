/**
 * 全局命令搜索面板的零依赖纯逻辑与账号级最近访问存储（可被 node:test 直接驱动）：
 * - 前缀解析：`>` 命令、`@` 项目、`/` 页面、`#` 会话、`?` 直达 AI 问答；
 * - 关键词高亮切分：区间合并、零正则转义风险、零 innerHTML；
 * - 最近访问记录：按账号 id 分键存 localStorage，由宿主接线在账号变化时调用 clearRecentMemoryCache()。
 */

export type SearchScope = 'all' | 'pages' | 'projects' | 'sessions' | 'ai' | 'commands';

export const SEARCH_SCOPES: readonly SearchScope[] = [
  'all',
  'pages',
  'projects',
  'sessions',
  'ai',
  'commands',
] as const;

export type SearchPrefixChar = '>' | '@' | '/' | '#' | '?';

export interface ParsedSearchQuery {
  effectiveScope: SearchScope;
  prefix: SearchPrefixChar | null;
  prefixLocked: boolean;
  isAskPrefix: boolean;
  searchText: string;
  tokens: string[];
}

const PREFIX_TO_SCOPE: Readonly<Record<Exclude<SearchPrefixChar, '?'>, SearchScope>> = {
  '>': 'commands',
  '@': 'projects',
  '/': 'pages',
  '#': 'sessions',
};

export function parseSearchQuery(raw: string, manualScope: SearchScope): ParsedSearchQuery {
  const trimmedStart = raw.trimStart();
  const first = trimmedStart[0] as SearchPrefixChar | undefined;
  if (first === '?') {
    const searchText = trimmedStart.slice(1).trim();
    return {
      effectiveScope: 'all',
      prefix: '?',
      prefixLocked: true,
      isAskPrefix: true,
      searchText,
      tokens: tokenizeQuery(searchText),
    };
  }
  if (first === '>' || first === '@' || first === '/' || first === '#') {
    const searchText = trimmedStart.slice(1).trim();
    return {
      effectiveScope: PREFIX_TO_SCOPE[first],
      prefix: first,
      prefixLocked: true,
      isAskPrefix: false,
      searchText,
      tokens: tokenizeQuery(searchText),
    };
  }
  const searchText = raw.trim();
  return {
    effectiveScope: manualScope,
    prefix: null,
    prefixLocked: false,
    isAskPrefix: false,
    searchText,
    tokens: tokenizeQuery(searchText),
  };
}

export function tokenizeQuery(text: string): string[] {
  return text
    .trim()
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean);
}

export function cycleSearchScope(
  current: SearchScope,
  delta: 1 | -1,
  availableScopes: readonly SearchScope[] = SEARCH_SCOPES,
): SearchScope {
  if (availableScopes.length === 0) return 'all';
  const idx = availableScopes.indexOf(current);
  const start = idx >= 0 ? idx : 0;
  return availableScopes[(start + delta + availableScopes.length) % availableScopes.length];
}

export interface HighlightSegment {
  text: string;
  match: boolean;
}

/**
 * 将文本按命中词拆分为普通 / 高亮片段（忽略大小写、合并重叠区间），安全供 JSX `<mark>` 渲染。
 */
export function splitHighlightSegments(
  text: string,
  tokens: readonly string[],
): HighlightSegment[] {
  if (!text) return [];
  const cleanTokens = Array.from(
    new Set(tokens.map((tok) => tok.trim().toLowerCase()).filter(Boolean)),
  );
  if (cleanTokens.length === 0) {
    return [{ text, match: false }];
  }

  const lower = text.toLowerCase();
  const ranges: Array<[number, number]> = [];
  for (const tok of cleanTokens) {
    let from = 0;
    while (from < lower.length) {
      const pos = lower.indexOf(tok, from);
      if (pos === -1) break;
      ranges.push([pos, pos + tok.length]);
      from = pos + tok.length;
    }
  }
  if (ranges.length === 0) {
    return [{ text, match: false }];
  }

  ranges.sort((a, b) => a[0] - b[0] || b[1] - a[1]);
  const merged: Array<[number, number]> = [];
  for (const [start, end] of ranges) {
    const prev = merged[merged.length - 1];
    if (prev && start <= prev[1]) {
      prev[1] = Math.max(prev[1], end);
    } else {
      merged.push([start, end]);
    }
  }

  const segments: HighlightSegment[] = [];
  let cursor = 0;
  for (const [start, end] of merged) {
    if (start > cursor) {
      segments.push({ text: text.slice(cursor, start), match: false });
    }
    segments.push({ text: text.slice(start, end), match: true });
    cursor = end;
  }
  if (cursor < text.length) {
    segments.push({ text: text.slice(cursor), match: false });
  }
  return segments;
}

export function scoreTextMatch(
  tokens: readonly string[],
  primary: string,
  secondary: string,
): number {
  if (tokens.length === 0) return 1;
  const labelLower = primary.toLowerCase();
  const haystack = `${labelLower} ${secondary.toLowerCase()}`;
  for (const token of tokens) {
    if (!haystack.includes(token)) return 0;
  }
  const full = tokens.join(' ');
  if (labelLower === full) return 100;
  if (labelLower.startsWith(full)) return 80;
  if (labelLower.includes(full)) return 60;
  if (tokens.every((token) => labelLower.includes(token))) return 45;
  return 20;
}

// ---------- 服务端统一搜索响应类型（对齐 GET /api/v1/search） ----------

export interface SearchProjectHit {
  id: string;
  name: string;
  description: string;
  status: string;
  isCurrent: boolean;
}

export interface SearchSessionHit {
  id: string;
  title: string;
  updatedAt: string;
  updatedAtTs?: number | null;
  projectId: string | null;
  projectName: string | null;
  layer: string;
  sopMode: boolean;
}

export interface SearchModelHit {
  id: string;
  name: string;
  provider: string;
  modelId: string;
  modelType: string;
  enabled: boolean;
  isDefault: boolean;
}

export interface SearchMcpHit {
  id: string;
  name: string;
  transport: string;
  status: string;
  enabled: boolean;
  toolsCount: number;
}

export interface SearchSkillHit {
  id: string;
  name: string;
  description: string;
  category: string;
  enabled: boolean;
}

export interface SearchSopHit {
  id: string;
  name: string;
  nameEn: string;
  description: string;
  descriptionEn: string;
  stepCount: number;
  isDefault: boolean;
}

export interface SearchNodeHit {
  id: string;
  name: string;
  status: string;
  platform: string;
}

export interface SearchPluginHit {
  id: string;
  name: string;
  version: string;
  state: string;
  kind: string;
}

export interface SearchVersionHit {
  id: string;
  name: string;
  note: string;
  status: string;
}

export interface SearchRepoHit {
  id: string;
  name: string;
  syncStatus: string;
  description: string;
}

export interface GlobalSearchResponse {
  query: string;
  projects: SearchProjectHit[];
  sessions: SearchSessionHit[];
  models: SearchModelHit[];
  mcpServers: SearchMcpHit[];
  skills: SearchSkillHit[];
  sops: SearchSopHit[];
  nodes: SearchNodeHit[];
  plugins: SearchPluginHit[];
  versions: SearchVersionHit[];
  repos: SearchRepoHit[];
}

export const EMPTY_GLOBAL_SEARCH: GlobalSearchResponse = {
  query: '',
  projects: [],
  sessions: [],
  models: [],
  mcpServers: [],
  skills: [],
  sops: [],
  nodes: [],
  plugins: [],
  versions: [],
  repos: [],
};

// ---------- 按账号隔离的最近访问存储（LRU，最多 6 条） ----------

export type RecentVisitKind = 'route' | 'project' | 'session';

export interface RecentVisitItem {
  id: string;
  kind: RecentVisitKind;
  label: string;
  subtitle?: string;
  icon: string;
  path?: string;
  projectId?: string;
  sessionId?: string;
  visitedAt: number;
}

export interface RecentStorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

const RECENTS_KEY_PREFIX = 'wharttest.cmdk.recents.v1:';
const MAX_RECENT_VISITS = 6;

const memoryCache = new Map<string, RecentVisitItem[]>();
let recentsGeneration = 0;

function defaultStorage(): RecentStorageLike | null {
  if (typeof window === 'undefined') return null;
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

export function recentVisitsKey(userId: string): string {
  return `${RECENTS_KEY_PREFIX}${userId}`;
}

export function clearRecentMemoryCache(): void {
  memoryCache.clear();
  recentsGeneration += 1;
}

export function recentCacheGeneration(): number {
  return recentsGeneration;
}

function sanitizeRecentItems(raw: unknown): RecentVisitItem[] {
  if (!Array.isArray(raw)) return [];
  const seen = new Set<string>();
  const out: RecentVisitItem[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const rec = item as Partial<RecentVisitItem>;
    if (
      typeof rec.id !== 'string' ||
      !rec.id ||
      typeof rec.label !== 'string' ||
      !rec.label ||
      typeof rec.icon !== 'string' ||
      (rec.kind !== 'route' && rec.kind !== 'project' && rec.kind !== 'session')
    ) {
      continue;
    }
    if (seen.has(rec.id)) continue;
    seen.add(rec.id);
    out.push({
      id: rec.id,
      kind: rec.kind,
      label: rec.label,
      subtitle: typeof rec.subtitle === 'string' && rec.subtitle ? rec.subtitle : undefined,
      icon: rec.icon,
      path: typeof rec.path === 'string' && rec.path ? rec.path : undefined,
      projectId: typeof rec.projectId === 'string' && rec.projectId ? rec.projectId : undefined,
      sessionId: typeof rec.sessionId === 'string' && rec.sessionId ? rec.sessionId : undefined,
      visitedAt: typeof rec.visitedAt === 'number' && Number.isFinite(rec.visitedAt) ? rec.visitedAt : 0,
    });
    if (out.length >= MAX_RECENT_VISITS) break;
  }
  return out;
}

export function readRecentVisits(
  userId: string | null | undefined,
  storage: RecentStorageLike | null = defaultStorage(),
): RecentVisitItem[] {
  const uid = (userId ?? '').trim();
  if (!uid) return [];
  const cached = memoryCache.get(uid);
  if (cached) return cached;
  if (!storage) return [];
  try {
    const raw = storage.getItem(recentVisitsKey(uid));
    if (!raw) {
      memoryCache.set(uid, []);
      return [];
    }
    const items = sanitizeRecentItems(JSON.parse(raw));
    memoryCache.set(uid, items);
    return items;
  } catch {
    return [];
  }
}

export function recordRecentVisit(
  userId: string | null | undefined,
  entry: Omit<RecentVisitItem, 'visitedAt'>,
  storage: RecentStorageLike | null = defaultStorage(),
  now = Date.now(),
): RecentVisitItem[] {
  const uid = (userId ?? '').trim();
  if (!uid || !entry.id || !entry.label) return [];
  const existing = readRecentVisits(uid, storage);
  const next: RecentVisitItem[] = [
    { ...entry, visitedAt: now },
    ...existing.filter((item) => item.id !== entry.id),
  ].slice(0, MAX_RECENT_VISITS);
  memoryCache.set(uid, next);
  if (storage) {
    try {
      storage.setItem(recentVisitsKey(uid), JSON.stringify(next));
    } catch {
      /* 存储配额满时保留内存态即可 */
    }
  }
  return next;
}

export function clearRecentVisits(
  userId: string | null | undefined,
  storage: RecentStorageLike | null = defaultStorage(),
): void {
  const uid = (userId ?? '').trim();
  if (!uid) return;
  memoryCache.set(uid, []);
  if (storage) {
    try {
      storage.removeItem(recentVisitsKey(uid));
    } catch {
      /* ignore */
    }
  }
}
