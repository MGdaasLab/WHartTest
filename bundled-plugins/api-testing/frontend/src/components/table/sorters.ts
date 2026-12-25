/** 数据表格列头排序的本地比较器（AppTable sorter 用）：空值不参与主序、时间按真实时刻、文本按拼音/数字自然序。 */

const TEXT_COLLATOR = new Intl.Collator('zh-CN', { numeric: true, sensitivity: 'base' });

function isBlank(value: unknown): boolean {
  return value === null || value === undefined || value === '';
}

/** 文本比较：统一转字符串后按中文拼音 + 数字自然序；空串视为最小。 */
export function compareSortText(a: unknown, b: unknown): number {
  const left = isBlank(a) ? '' : String(a);
  const right = isBlank(b) ? '' : String(b);
  return TEXT_COLLATOR.compare(left, right);
}

function toSortNumber(value: unknown): number | null {
  if (isBlank(value) || typeof value === 'boolean') return value === true ? 1 : value === false ? 0 : null;
  const num = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(num) ? num : null;
}

/** 数值比较：无法解析的值排在有值之后；同值回 0。 */
export function compareSortNumber(a: unknown, b: unknown): number {
  const left = toSortNumber(a);
  const right = toSortNumber(b);
  if (left === null && right === null) return 0;
  if (left === null) return 1;
  if (right === null) return -1;
  return left - right;
}

function toSortTimestamp(value: unknown): number | null {
  if (isBlank(value)) return null;
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  const parsed = Date.parse(String(value));
  return Number.isNaN(parsed) ? null : parsed;
}

/** 时间比较：接受 ISO 字符串、时间戳数字或 Date 文本；解析失败按无值处理。 */
export function compareSortTimestamp(a: unknown, b: unknown): number {
  const left = toSortTimestamp(a);
  const right = toSortTimestamp(b);
  if (left === null && right === null) return 0;
  if (left === null) return 1;
  if (right === null) return -1;
  return left - right;
}

/** 按取值函数生成 antd sorter 比较函数。 */
export function textSorter<T>(get: (row: T) => unknown): (a: T, b: T) => number {
  return (a, b) => compareSortText(get(a), get(b));
}

export function numberSorter<T>(get: (row: T) => unknown): (a: T, b: T) => number {
  return (a, b) => compareSortNumber(get(a), get(b));
}

export function timestampSorter<T>(get: (row: T) => unknown): (a: T, b: T) => number {
  return (a, b) => compareSortTimestamp(get(a), get(b));
}

export type SortDir = 'asc' | 'desc';

/** Controlled server-side sort state: an empty key means the endpoint's default order. */
export interface TableSortState {
  key: string;
  dir: SortDir;
}

export const DEFAULT_TABLE_SORT: TableSortState = { key: '', dir: 'asc' };

/** Column props for a controlled server-sorted column (antd sortOrder + whitelisted key). */
export function serverSorter(key: string, sort: TableSortState) {
  const sortOrder: 'ascend' | 'descend' | null =
    sort.key === key ? (sort.dir === 'desc' ? 'descend' : 'ascend') : null;
  return {
    key,
    sorter: true as const,
    sortDirections: ['ascend', 'descend'] as ('ascend' | 'descend')[],
    sortOrder,
  };
}

/** Translate an antd table sorter change into the next controlled server sort state. */
export function tableSortFromChange(sorter: unknown): TableSortState {
  const first = Array.isArray(sorter) ? sorter[0] : sorter;
  const record =
    first && typeof first === 'object' ? (first as Record<string, unknown>) : {};
  const order = record.order;
  if (order !== 'ascend' && order !== 'descend') return DEFAULT_TABLE_SORT;
  const rawKey = record.columnKey ?? record.field;
  const key = typeof rawKey === 'string' ? rawKey : '';
  if (!key) return DEFAULT_TABLE_SORT;
  return { key, dir: order === 'descend' ? 'desc' : 'asc' };
}

/** Query payload params for the active server sort; empty when the default order applies. */
export function sortParams(sort: TableSortState): { sortBy?: string; sortDir?: SortDir } {
  return sort.key ? { sortBy: sort.key, sortDir: sort.dir } : {};
}
