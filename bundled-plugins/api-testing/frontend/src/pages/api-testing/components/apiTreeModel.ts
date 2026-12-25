/**
 * 接口树的目录模型与行模型，逐语义移植自原生 `ui/apis.js`：目录路径用 / 分隔
 * （api_modules 注册的目录 + 接口上的 module 去重，含还没挂接口的空目录），接口按目录分组、
 * 展开后一次拿全接口名下的接口用例（`tests/list` 全量取数 + 展开缓存，错误行可重试）。
 * 接口用例必须挂在接口下：树上没有「独立用例」分组，也没有「加载更多」。
 * 计数徽标（目录 = 子树内用例数、接口 = 名下用例数）取自 `apis/list` 每行的 `itemCount`，
 * 不依赖展开。
 */

/** 移动接口对话框里「新建目录…」选项的固定值。 */
export const NEW_DIR = '__new__';

export interface ApiRow {
  id: string;
  name?: string;
  method?: string;
  path?: string;
  module?: string;
  status?: string;
  versionId?: string;
  code?: string;
  source?: string;
  updatedAt?: string;
  [key: string]: unknown;
}

export interface ApiCaseRow {
  id: string;
  name?: string;
  versionId?: string;
  apiId?: string;
  [key: string]: unknown;
}

export function strText(value: unknown): string {
  return value === null || value === undefined ? '' : String(value);
}

export function normalizeItems(raw: unknown): ApiRow[] {
  return (Array.isArray(raw) ? raw : []).filter(
    (item): item is ApiRow => Boolean(item) && typeof item === 'object' && strText((item as ApiRow).id) !== '',
  );
}

export function normalizeModules(raw: unknown): string[] {
  return [...new Set((Array.isArray(raw) ? raw : []).map((name) => normalizeDirPath(name)).filter(Boolean))];
}

/** 目录路径归一：与后端同一口径（/ 分隔，逐段去空白，反斜杠归一，空段丢弃）。 */
export function normalizeDirPath(raw: unknown): string {
  return strText(raw)
    .trim()
    .replace(/\\/g, '/')
    .split('/')
    .map((part) => part.trim())
    .filter(Boolean)
    .join('/');
}

/** 目录键：完整路径 URL 编码后加前缀，避免与接口 id / 特殊键撞车。 */
export function encodeDir(path: string): string {
  return `e${encodeURIComponent(path)}`;
}

export function decodeDir(node: string): string {
  try {
    return decodeURIComponent(strText(node).slice(1));
  } catch {
    return '';
  }
}

export interface DirNode {
  path: string;
  name: string;
  depth: number;
  children: Map<string, DirNode>;
  items: ApiRow[];
}

export function buildDirectoryTree(
  items: ApiRow[],
  modules: string[],
  keyword: string,
): { root: DirNode; ungrouped: ApiRow[] } {
  const root: DirNode = { path: '', name: '', depth: -1, children: new Map(), items: [] };
  const ensurePath = (path: string): DirNode => {
    let parent = root;
    let acc = '';
    for (const part of path.split('/')) {
      acc = acc ? `${acc}/${part}` : part;
      let node = parent.children.get(part);
      if (!node) {
        node = { path: acc, name: part, depth: parent.depth + 1, children: new Map(), items: [] };
        parent.children.set(part, node);
      }
      parent = node;
    }
    return parent;
  };
  // 搜索时只按命中接口的目录摊开：注册表里的空目录不参与
  if (!keyword) {
    for (const name of modules) {
      if (!name) continue;
      ensurePath(name);
    }
  }
  const ungrouped: ApiRow[] = [];
  for (const item of items) {
    const path = normalizeDirPath(item.module);
    if (!path) {
      ungrouped.push(item);
      continue;
    }
    ensurePath(path).items.push(item);
  }
  return { root, ungrouped };
}

const collators = new Map<string, Intl.Collator>();

function collatorFor(lang: string): Intl.Collator {
  const locale = lang === 'en' ? 'en' : 'zh-Hans-CN';
  let collator = collators.get(locale);
  if (!collator) {
    collator = new Intl.Collator(locale);
    collators.set(locale, collator);
  }
  return collator;
}

/** 全部目录路径（含祖先段）：注册目录 ∪ 接口上的目录，去重后按语言排序。 */
export function directoryPaths(items: ApiRow[], modules: string[], lang: string): string[] {
  const paths = new Set<string>();
  const addPath = (raw: unknown) => {
    const path = normalizeDirPath(raw);
    if (!path) return;
    let acc = '';
    for (const part of path.split('/')) {
      acc = acc ? `${acc}/${part}` : part;
      paths.add(acc);
    }
  };
  for (const name of modules) addPath(name);
  for (const item of items) addPath(item.module);
  const collator = collatorFor(lang);
  return [...paths].sort((a, b) => collator.compare(a, b));
}

/** 目录子树内的条目数（`node.items` 的行数，含子目录）：选择器树在用；接口页主树的徽标用 subtreeCaseCount。 */
export function subtreeCount(node: DirNode): number {
  let count = node.items.length;
  for (const child of node.children.values()) count += subtreeCount(child);
  return count;
}

/** 接口名下的接口用例数：`apis/list` 每行带的 itemCount（与展开行的版本口径一致）；缺失或非法按 0。 */
export function caseCountOf(item: ApiRow): number {
  const count = Number(item.itemCount);
  return Number.isFinite(count) && count > 0 ? Math.trunc(count) : 0;
}

/** 目录子树内的接口用例数：各接口名下用例数之和（含子目录；搜索态只含命中的接口）。 */
export function subtreeCaseCount(node: DirNode): number {
  let count = node.items.reduce((sum, item) => sum + caseCountOf(item), 0);
  for (const child of node.children.values()) count += subtreeCaseCount(child);
  return count;
}

export function compareDirs(a: string, b: string, lang: string): number {
  return collatorFor(lang).compare(a, b);
}

/** 一组接口用例的取数状态（展开缓存 Map 的值）：全量取数；total 用于触顶提示。 */
export interface CaseGroupState {
  items: ApiCaseRow[];
  /** 服务端命中的总数：items.length < total 说明触顶（MAX_LIST_ALL）。 */
  total: number;
  loading: boolean;
  loaded: boolean;
  error: unknown;
  seq: number;
}

export function newCaseGroupState(): CaseGroupState {
  return { items: [], total: 0, loading: false, loaded: false, error: null, seq: 0 };
}

/** 树的行模型：多级目录 → 接口行（展开时接用例行与提示行）。 */
export type TreeRow =
  | { kind: 'dir'; key: string; node: string; path: string; name: string; depth: number; count: number }
  | { kind: 'api'; key: string; node: string; item: ApiRow; depth: number }
  | { kind: 'dir-empty'; key: string; depth: number; path: string }
  | { kind: 'case'; key: string; node: string; item: ApiCaseRow; depth: number }
  | { kind: 'hint'; key: string; node: string; depth: number }
  | { kind: 'error'; key: string; node: string; depth: number; error: unknown }
  | { kind: 'truncated'; key: string; depth: number; total: number }
  | { kind: 'add'; key: string; node: string; depth: number };

export interface TreeRowsOptions {
  items: ApiRow[];
  /** 服务端命中的总数：全量取数触顶（MAX_LIST_ALL=2000）时 items.length < total。 */
  total: number;
  keyword: string;
  modules: string[];
  collapsed: ReadonlySet<string>;
  expanded: ReadonlySet<string>;
  cases: ReadonlyMap<string, CaseGroupState>;
  lang: string;
}

export function buildTreeRows(options: TreeRowsOptions): TreeRow[] {
  const { items, total, keyword, modules, collapsed, expanded, cases, lang } = options;
  const rows: TreeRow[] = [];
  const { root, ungrouped } = buildDirectoryTree(items, modules, keyword);
  const dirOpen = (path: string) => (keyword ? true : !collapsed.has(path));
  const appendDir = (node: DirNode) => {
    const open = dirOpen(node.path);
    const count = subtreeCount(node);
    rows.push({
      kind: 'dir',
      key: `dir/${encodeDir(node.path)}`,
      node: encodeDir(node.path),
      path: node.path,
      name: node.name,
      depth: node.depth,
      count,
    });
    if (!open) return;
    const children = [...node.children.values()].sort((a, b) => compareDirs(a.name, b.name, lang));
    for (const child of children) appendDir(child);
    for (const item of node.items) {
      rows.push({ kind: 'api', key: `api/${item.id}`, node: item.id, item, depth: node.depth });
      if (expanded.has(item.id)) rows.push(...caseRows(item.id, node.depth));
    }
    if (!children.length && !node.items.length) {
      rows.push({ kind: 'dir-empty', key: `dir-empty/${encodeDir(node.path)}`, depth: node.depth, path: node.path });
    }
  };
  for (const node of [...root.children.values()].sort((a, b) => compareDirs(a.name, b.name, lang))) {
    appendDir(node);
  }
  if (ungrouped.length) {
    const open = dirOpen('');
    rows.push({
      kind: 'dir',
      key: `dir/${encodeDir('')}`,
      node: encodeDir(''),
      path: '',
      name: '',
      depth: 0,
      count: ungrouped.length,
    });
    if (open) {
      for (const item of ungrouped) {
        rows.push({ kind: 'api', key: `api/${item.id}`, node: item.id, item, depth: 0 });
        if (expanded.has(item.id)) rows.push(...caseRows(item.id, 0));
      }
    }
  }
  if (items.length < total) {
    // 全量取数触顶（2000）：尾部数据不能静默消失（搜索态同样适用，WHTEST-1909），
    // 明示总数并请用户收窄范围。
    rows.push({ kind: 'truncated', key: 'truncated/root', depth: 0, total });
  }
  return rows;

  function caseRows(key: string, depth: number): TreeRow[] {
    const out: TreeRow[] = [];
    const cs = cases.get(key);
    if (!cs || (!cs.loaded && !cs.loading) || (cs.loading && !cs.loaded)) {
      out.push({ kind: 'hint', key: `hint/${key}/loading`, node: key, depth });
      return out;
    }
    for (const item of cs.items) {
      out.push({ kind: 'case', key: `case/${key}/${item.id}`, node: key, item, depth });
    }
    if (cs.error && !cs.items.length) out.push({ kind: 'error', key: `hint/${key}/error`, node: key, depth, error: cs.error });
    else if (cs.items.length < cs.total) {
      // 接口名下的用例触顶（2000）同样不静默（WHTEST-1910）。
      out.push({ kind: 'truncated', key: `truncated/${key}`, depth, total: cs.total });
    }
    out.push({ kind: 'add', key: `add/${key}`, node: key, depth });
    return out;
  }
}
