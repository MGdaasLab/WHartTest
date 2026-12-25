/**
 * API 密钥页的类型、响应归一化与范围树的纯逻辑。零运行时依赖：apps/web/tests/apiKeyScopes.test.ts 用 node 直接跑。
 * 字段名与 `/api/v1/api-keys`、`/api/v1/api-keys/scopes` 的 camelCase 响应一致。
 */

/**
 * revoked 只剩旧版本留下的墓碑行：撤销现在直接删行，服务端列表不下发它，页面上见不到。
 */
export type ApikeyStatus = 'active' | 'revoked' | 'expired';

export interface ApikeyRecord {
  id: string;
  name: string;
  /** 令牌前缀掩码（`wtk_live_xxxxxx...`）；列表只渲染它，明文永不出现在这里。 */
  prefix: string;
  scopes: string[];
  createdBy: string;
  createdAt: string;
  expiresAt: string;
  lastUsedAt: string | null;
  status: ApikeyStatus;
}

/** 创建响应：明文 `rawToken` 只在这里出现一次，弹窗关闭即清空。 */
export interface ApikeyCreated {
  record: ApikeyRecord;
  rawToken: string;
}

/** 可授予范围目录的一项：`point` 就是权限点，`menu` 是角色权限树同一套的侧栏菜单分组。 */
export interface ApikeyScope {
  point: string;
  domain: string;
  menu: string;
}

export interface ApikeyScopeGroup {
  menu: string;
  rows: ApikeyScope[];
}

export interface ApikeyDraft {
  name: string;
  scopes: string[];
  expiresDays: number;
}

/** 有效期选项（天）；服务端接受 1–365，这里只给固定的几档。 */
export const APIKEY_EXPIRY_OPTIONS: readonly number[] = [7, 30, 60, 90, 365];
export const APIKEY_DEFAULT_EXPIRY_DAYS = 90;

/** 只认表里的自有键：按服务端下发的码 / 点查文案时，`constructor` / `__proto__` 这类键取不到东西。 */
export function ownValue<T>(table: Readonly<Record<string, T>>, key: string): T | undefined {
  return Object.prototype.hasOwnProperty.call(table, key) ? table[key] : undefined;
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

function asString(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

function asStringArray(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];
}

function asOptionalString(value: unknown): string | null {
  return typeof value === 'string' && value ? value : null;
}

function asStatus(value: unknown): ApikeyStatus {
  return value === 'revoked' || value === 'expired' ? value : 'active';
}

export function normalizeApikeyRecord(raw: unknown): ApikeyRecord {
  const item = asRecord(raw);
  return {
    id: asString(item.id),
    name: asString(item.name, asString(item.id)),
    prefix: asString(item.prefix),
    scopes: asStringArray(item.scopes),
    createdBy: asString(item.createdBy),
    createdAt: asString(item.createdAt),
    expiresAt: asString(item.expiresAt),
    lastUsedAt: asOptionalString(item.lastUsedAt),
    status: asStatus(item.status),
  };
}

/** `GET /api/v1/api-keys` → `{ items, total }`；只取 items，没有 id 的行丢弃（拿它做 React key）。 */
export function normalizeApikeyList(raw: unknown): ApikeyRecord[] {
  const items = asRecord(raw).items;
  if (!Array.isArray(items)) return [];
  return items.map(normalizeApikeyRecord).filter((item) => item.id);
}

/** `POST /api/v1/api-keys` → `{ record, rawToken }`。 */
export function normalizeApikeyCreated(raw: unknown): ApikeyCreated {
  const item = asRecord(raw);
  return { record: normalizeApikeyRecord(item.record), rawToken: asString(item.rawToken) };
}

/** `GET /api/v1/api-keys/scopes` → `{ scopes: [{ point, domain, menu }] }`；没有 point 的项丢弃。 */
export function normalizeApikeyScopes(raw: unknown): ApikeyScope[] {
  const items = asRecord(raw).scopes;
  if (!Array.isArray(items)) return [];
  const scopes: ApikeyScope[] = [];
  for (const entry of items) {
    const item = asRecord(entry);
    const point = asString(item.point);
    if (!point) continue;
    scopes.push({ point, domain: asString(item.domain), menu: asString(item.menu) });
  }
  return scopes;
}

/** 按服务端下发顺序以 menu 聚组，不重排、不合并（menu 为空的项归入空键一组，照常展示）。 */
export function groupApikeyScopes(scopes: ApikeyScope[]): ApikeyScopeGroup[] {
  const groups: ApikeyScopeGroup[] = [];
  const index = new Map<string, ApikeyScopeGroup>();
  for (const scope of scopes) {
    let group = index.get(scope.menu);
    if (!group) {
      group = { menu: scope.menu, rows: [] };
      index.set(scope.menu, group);
      groups.push(group);
    }
    group.rows.push(scope);
  }
  return groups;
}

/** 叶子单选：已有则移除，没有则追加；返回新数组，保持原顺序。 */
export function toggleApikeyScope(selected: readonly string[], point: string): string[] {
  return selected.includes(point)
    ? selected.filter((item) => item !== point)
    : [...selected, point];
}

/** 组头（或根节点）全选 / 半选：整组已选则整组移除，否则整组加入；组外的选择原样保留。 */
export function toggleApikeyScopeGroup(
  selected: readonly string[],
  points: readonly string[],
): string[] {
  if (points.length === 0) return [...selected];
  const allChecked = points.every((point) => selected.includes(point));
  if (allChecked) {
    const drop = new Set(points);
    return selected.filter((item) => !drop.has(item));
  }
  return Array.from(new Set([...selected, ...points]));
}

export interface ApikeyGroupState {
  all: boolean;
  some: boolean;
  count: number;
}

export function apikeyGroupState(
  selected: readonly string[],
  points: readonly string[],
): ApikeyGroupState {
  const count = points.filter((point) => selected.includes(point)).length;
  return { all: points.length > 0 && count === points.length, some: count > 0 && count < points.length, count };
}

/**
 * 列表上的状态：有效 = 未撤销且尚未过期。服务端把过期写成 `expired` 要等到这把密钥下次被使用，
 * 列表里按时间判才能把「已过期但仍标 active」的行显示对；过期时间解析不了时交给服务端口径。
 */
export function apikeyDisplayStatus(record: ApikeyRecord, now: number = Date.now()): ApikeyStatus {
  if (record.status !== 'active') return record.status;
  const expires = Date.parse(record.expiresAt);
  return Number.isFinite(expires) && expires <= now ? 'expired' : 'active';
}
