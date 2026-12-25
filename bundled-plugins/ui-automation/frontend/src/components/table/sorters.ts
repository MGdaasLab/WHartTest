/** 数据表格列头排序的公共比较器（AppTable sorter 用）：空值不参与主序、时间按真实时刻、文本按拼音/数字自然序。 */

export type TableSortDir = 'asc' | 'desc';

/** 受控服务端排序统一只给升 / 降两档（不提供第三次点击清除后的无序态）。 */
export const TABLE_SORT_DIRECTIONS: ('ascend' | 'descend')[] = ['ascend', 'descend'];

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

/** antd onChange 的 sorter.order → 服务端排序方向；清除排序返回 null。 */
export function sortDirFromTableOrder(order: unknown): TableSortDir | null {
  if (order === 'ascend') return 'asc';
  if (order === 'descend') return 'desc';
  return null;
}

/** 受控排序列的 sortOrder：仅当前列显示方向箭头。 */
export function tableSortOrder(
  key: string,
  currentKey: string,
  dir: TableSortDir,
): 'ascend' | 'descend' | null {
  if (key !== currentKey) return null;
  return dir === 'asc' ? 'ascend' : 'descend';
}

/** antd 表头排序回调 → 服务端 sortBy / sortDir；列名经白名单映射，未命中返回 null。 */
export function sorterChange(
  sorter: unknown,
  keys: Record<string, string>,
): { sortBy: string; sortDir: TableSortDir } | null {
  const entry = Array.isArray(sorter) ? sorter[0] : sorter;
  if (!entry || typeof entry !== 'object') return null;
  const record = entry as Record<string, unknown>;
  const sortDir = sortDirFromTableOrder(record.order);
  if (!sortDir) return null;
  const column =
    record.column && typeof record.column === 'object'
      ? (record.column as Record<string, unknown>)
      : null;
  const candidates = [record.columnKey, record.field, column?.key, column?.dataIndex];
  for (const candidate of candidates) {
    const raw = Array.isArray(candidate) ? candidate.join('.') : candidate;
    if (typeof raw !== 'string') continue;
    const key = keys[raw];
    if (key) return { sortBy: key, sortDir };
  }
  return null;
}
