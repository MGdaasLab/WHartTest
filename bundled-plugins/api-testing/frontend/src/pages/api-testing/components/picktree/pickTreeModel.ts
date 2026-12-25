/**
 * 选择器的目录树构建器（零 JSX，纯数据）：把接口 / 接口用例按 module 目录摊成 antd Tree
 * 的 nodes，供 AI 生成弹窗、套件挑选、场景添加步骤三处复用——同一套分组、级联映射、
 * 键位与截断提示，保证「选择都以树的形式展示」风格一致（WHTEST-2357）。
 *
 * 键位约定：目录 `d:<path>`、接口 `a:<id>`、接口用例 `c:<id>`、空目录占位
 * `empty:d:<path>`、全量触顶 `trunc:root`。级联勾选时 onCheck 回传含目录 / 接口键，
 * 调用方用 dirLeafIds / apiLeafIds 把父键展开成叶子 id。
 */
import type { DataNode } from 'antd/es/tree';
import { buildDirectoryTree, compareDirs, strText, subtreeCount, type ApiRow, type DirNode } from '../apiTreeModel';

/** 带 AppTree 内置搜索匹配文本的节点（antd DataNode 不含该字段，AppTree 按它优先匹配）。 */
export type PickDataNode = DataNode & { searchText?: string };

/** 接口用例行（tests/list brief 行的挑选所需字段；apiName 为空表示挂接的接口已不在）。 */
export interface PickCaseRow extends ApiRow {
  apiId?: string | null;
  apiName?: string;
}

export type PickNodeMeta =
  | { kind: 'dir'; path: string; name: string; count: number }
  | { kind: 'api'; item: ApiRow }
  | { kind: 'case'; item: PickCaseRow }
  | { kind: 'empty' }
  | { kind: 'truncated'; total: number };

export interface PickTreeBuild {
  nodes: PickDataNode[];
  meta: Map<string, PickNodeMeta>;
  /** 目录路径 → 子树内全部叶子 id（接口树=接口 id，用例树=用例 id）；未分组目录键为 ''。 */
  dirLeafIds: Map<string, string[]>;
  /** 接口 id → 其下全部用例 id（仅用例树有值；接口树为空 Map）。 */
  apiLeafIds: Map<string, string[]>;
  /** 全部目录键（`d:<path>`）：搜索态全展开用。 */
  allDirKeys: string[];
  /** 全部可展开键（目录键 ∪ 接口子组键）：默认展开 / 搜索态全展开用，消费方按它收放。 */
  allExpandableKeys: string[];
}

/** AppTree 内置搜索的匹配文本（节点 title 走 titleRender，标题本体是空串）。 */
function searchTextOf(parts: unknown[]): string {
  return parts.filter((part) => typeof part === 'string' && part.trim()).join(' ').toLowerCase();
}

/**
 * 挑选行版本标签（版本范围挑选口径）：只在「全部版本」范围标注每行数据所属的项目版本；
 * 行自带展示名优先，回退宿主版本映射与原始 id，无版本显示「未分配」。
 * `showAll` = 宿主处于全部版本范围；「当前版本」范围返回 ''（不标）。
 */
export function pickVersionLabel(
  showAll: boolean,
  versionNames: Record<string, string>,
  noVersionText: string,
  item: { versionId?: unknown; versionName?: unknown },
): string {
  if (!showAll) return '';
  const id = strText(item.versionId);
  return strText(item.versionName) || versionNames[id] || id || noVersionText;
}

/**
 * 目录 → 接口 的选择树（与 AiDialog 原内联构建同构）：目录按注册表 ∪ 接口目录摊开
 * （搜索态只按命中接口摊开），接口为叶子；未分组接口整组排在目录后；全量触顶尾部补提示行。
 */
export function buildApiPickTree(
  items: ApiRow[],
  modules: string[],
  keyword: string,
  lang: string,
  total: number,
): PickTreeBuild {
  const meta = new Map<string, PickNodeMeta>();
  const dirLeafIds = new Map<string, string[]>();
  const apiLeafIds = new Map<string, string[]>();
  const { root, ungrouped } = buildDirectoryTree(items, modules, keyword);

  const collectIds = (node: DirNode, out: string[]): void => {
    for (const item of node.items) out.push(String(item.id));
    for (const child of node.children.values()) collectIds(child, out);
  };

  const apiNode = (item: ApiRow): PickDataNode => {
    const key = `a:${String(item.id)}`;
    meta.set(key, { kind: 'api', item });
    return {
      key,
      title: '',
      isLeaf: true,
      searchText: searchTextOf([normalizeDirPathOf(item.module), item.name, item.method, item.path]),
    };
  };

  const dirNode = (node: DirNode): PickDataNode => {
    const key = `d:${node.path}`;
    const ids: string[] = [];
    collectIds(node, ids);
    dirLeafIds.set(node.path, ids);
    const children: PickDataNode[] = [...node.children.values()]
      .sort((a, b) => compareDirs(a.name, b.name, lang))
      .map(dirNode);
    for (const item of node.items) children.push(apiNode(item));
    if (!children.length) {
      const emptyKey = `empty:${key}`;
      meta.set(emptyKey, { kind: 'empty' });
      children.push({ key: emptyKey, title: '', isLeaf: true, selectable: false, checkable: false });
    }
    meta.set(key, { kind: 'dir', path: node.path, name: node.name, count: subtreeCount(node) });
    return { key, title: '', children, searchText: searchTextOf([node.path, node.name]) };
  };

  const nodes: PickDataNode[] = [...root.children.values()]
    .sort((a, b) => compareDirs(a.name, b.name, lang))
    .map(dirNode);
  // 无目录接口整组排在目录后（与接口页主树同构），勾选框同样作用于整组。
  if (ungrouped.length) {
    dirLeafIds.set('', ungrouped.map((item) => String(item.id)));
    meta.set('d:', { kind: 'dir', path: '', name: '', count: ungrouped.length });
    nodes.push({ key: 'd:', title: '', children: ungrouped.map(apiNode), searchText: '' });
  }
  // 全量取数触顶（2000）：尾部数据不能静默消失，明示总数请用户搜索缩小范围。
  if (items.length < total) {
    meta.set('trunc:root', { kind: 'truncated', total });
    nodes.push({ key: 'trunc:root', title: '', isLeaf: true, selectable: false, checkable: false });
  }
  return { nodes, meta, dirLeafIds, apiLeafIds, allDirKeys: [...dirLeafIds.keys()].map((path) => `d:${path}`), allExpandableKeys: [...dirLeafIds.keys()].map((path) => `d:${path}`) };
}

function normalizeDirPathOf(raw: unknown): string {
  return typeof raw === 'string' ? raw : '';
}

/**
 * 目录 → 接口 → 接口用例 的选择树：用例按 module 目录分组、目录内再按挂接接口分组；
 * 接口已不在（apiName 为空）或本就未挂接口的用例直接排在目录下，保证每条用例都可见可选。
 * 接口子组节点同样参与级联勾选（勾接口=勾它名下全部用例）。
 */
export function buildCasePickTree(
  items: PickCaseRow[],
  modules: string[],
  keyword: string,
  lang: string,
  total: number,
): PickTreeBuild {
  const meta = new Map<string, PickNodeMeta>();
  const dirLeafIds = new Map<string, string[]>();
  const apiLeafIds = new Map<string, string[]>();
  const { root, ungrouped } = buildDirectoryTree(items, modules, keyword);

  const caseNode = (item: PickCaseRow): PickDataNode => {
    const key = `c:${String(item.id)}`;
    meta.set(key, { kind: 'case', item });
    return {
      key,
      title: '',
      isLeaf: true,
      searchText: searchTextOf([item.apiName, item.name, item.method, item.path]),
    };
  };

  // 目录内按挂接接口分组：同接口的用例收进一个接口子组（首行的 apiName 作组名）。
  const groupApiChildren = (rows: PickCaseRow[]): { nodes: PickDataNode[]; ids: string[] } => {
    const groups = new Map<string, { name: string; rows: PickCaseRow[] }>();
    const loose: PickCaseRow[] = [];
    for (const row of rows) {
      const apiId = typeof row.apiId === 'string' && row.apiId ? row.apiId : '';
      const apiName = typeof row.apiName === 'string' ? row.apiName.trim() : '';
      if (apiId && apiName) {
        const group = groups.get(apiId);
        if (group) group.rows.push(row);
        else groups.set(apiId, { name: apiName, rows: [row] });
      } else {
        loose.push(row);
      }
    }
    const children: PickDataNode[] = [...groups.entries()]
      .sort((a, b) => compareDirs(a[1].name, b[1].name, lang))
      .map(([apiId, group]) => {
        const key = `a:${apiId}`;
        const ids = group.rows.map((row) => String(row.id));
        apiLeafIds.set(apiId, ids);
        meta.set(key, {
          kind: 'api',
          item: { id: apiId, name: group.name, module: rows[0]?.module },
        });
        return {
          key,
          title: '',
          children: group.rows.map(caseNode),
          searchText: searchTextOf([group.name, rows[0]?.module]),
        };
      });
    const ids = [...loose.map((row) => String(row.id))];
    for (const [, group] of groups) ids.push(...group.rows.map((row) => String(row.id)));
    return { nodes: children, ids };
  };

  const dirNode = (node: DirNode): PickDataNode => {
    const key = `d:${node.path}`;
    const children: PickDataNode[] = [...node.children.values()]
      .sort((a, b) => compareDirs(a.name, b.name, lang))
      .map(dirNode);
    const grouped = groupApiChildren(node.items as PickCaseRow[]);
    children.push(...grouped.nodes);
    for (const loose of node.items as PickCaseRow[]) {
      const apiId = typeof loose.apiId === 'string' && loose.apiId ? loose.apiId : '';
      const apiName = typeof loose.apiName === 'string' ? loose.apiName.trim() : '';
      if (!apiId || !apiName) children.push(caseNode(loose));
    }
    if (!children.length) {
      const emptyKey = `empty:${key}`;
      meta.set(emptyKey, { kind: 'empty' });
      children.push({ key: emptyKey, title: '', isLeaf: true, selectable: false, checkable: false });
    }
    dirLeafIds.set(node.path, grouped.ids);
    meta.set(key, { kind: 'dir', path: node.path, name: node.name, count: subtreeCount(node) });
    return { key, title: '', children, searchText: searchTextOf([node.path, node.name]) };
  };

  const nodes: PickDataNode[] = [...root.children.values()]
    .sort((a, b) => compareDirs(a.name, b.name, lang))
    .map(dirNode);
  if (ungrouped.length) {
    const grouped = groupApiChildren(ungrouped as PickCaseRow[]);
    const children: PickDataNode[] = [...grouped.nodes];
    for (const loose of ungrouped as PickCaseRow[]) {
      const apiId = typeof loose.apiId === 'string' && loose.apiId ? loose.apiId : '';
      const apiName = typeof loose.apiName === 'string' ? loose.apiName.trim() : '';
      if (!apiId || !apiName) children.push(caseNode(loose));
    }
    dirLeafIds.set('', grouped.ids);
    meta.set('d:', { kind: 'dir', path: '', name: '', count: grouped.ids.length });
    nodes.push({ key: 'd:', title: '', children, searchText: '' });
  }
  if (items.length < total) {
    meta.set('trunc:root', { kind: 'truncated', total });
    nodes.push({ key: 'trunc:root', title: '', isLeaf: true, selectable: false, checkable: false });
  }
  // 默认全展开要含接口子组键（a:<apiId>）：目录展开只露子组行，用例行在子组下一层。
  const dirKeys = [...dirLeafIds.keys()].map((path) => `d:${path}`);
  const apiKeys = [...apiLeafIds.keys()].map((id) => `a:${id}`);
  return { nodes, meta, dirLeafIds, apiLeafIds, allDirKeys: dirKeys, allExpandableKeys: [...dirKeys, ...apiKeys] };
}
