/*
 * 用例页签切片的局部通道封装（t-1122 转交对话执行后收窄）：
 * - 目录树（左侧树 / 目录下拉 / 路径展示共用的层级组装）；
 * - 弹窗「执行节点」下拉默认选中值的推荐纯函数（转交参数来源之一）；
 * - 跨插件导入来源（test-cases）的可用性探测与一次拉全：
   host.plugin.listAvailable 探测提供方、host.plugin.call 自动翻页拉到穷尽（200→50→25→10 降档），
   清单经弹窗勾选后组装参考摘要随 goal 转交对话工具生成。
 */

import { errMsg, getVersionId, isCurrentScope } from '../../../api';
import { requirementNameMaps } from '@wharttest/plugin-frontend-kit';
import type {
  ImportTreeDocGroup,
  ImportTreeModuleGroup,
  InteropCoords,
  InteropItem,
} from '../../../types';

/* ---------- 模块树（t-1242 层级化） ---------- */

/** 「全部用例」根节点的树 key（目录节点 key = `mod:${id}`，避免与目录 id 撞名）。 */
export const ALL_MODULES_KEY = '__all__';

/** 模块树节点： CasesTab 再把 ModuleItem 投影（名称 / 计数 / 行内操作）挂到 title 上。 */
export interface ModuleTreeNode {
  key: string;
  moduleId: string;
  children?: ModuleTreeNode[];
}

interface FlatModule {
  id: string;
  parentId?: string;
}

/**
 * 把平铺模块行（parentId 空串 = 顶级）组装成树；兄弟顺序保持入参顺序（后端按 sort 升序返回）。
 * 防御性：父行不存在的孤儿按顶级挂载；历史脏数据成环时跳过已在祖先链上的节点，不死循环。
 */
export function buildModuleTree(modules: FlatModule[]): ModuleTreeNode[] {
  const known = new Set(modules.map((m) => String(m.id || '')).filter(Boolean));
  const childrenOf = new Map<string, FlatModule[]>();
  const roots: FlatModule[] = [];
  for (const m of modules) {
    const id = String(m.id || '');
    if (!id) continue;
    const pid = String(m.parentId || '');
    if (pid && pid !== id && known.has(pid)) {
      const list = childrenOf.get(pid) || [];
      list.push(m);
      childrenOf.set(pid, list);
    } else {
      roots.push(m);
    }
  }
  const visited = new Set<string>();
  const build = (item: FlatModule, ancestors: Set<string>): ModuleTreeNode => {
    visited.add(item.id);
    const node: ModuleTreeNode = { key: `mod:${item.id}`, moduleId: item.id };
    const kids = (childrenOf.get(item.id) || []).filter((k) => !ancestors.has(k.id));
    if (kids.length > 0) {
      const nextAncestors = new Set(ancestors);
      nextAncestors.add(item.id);
      node.children = kids.map((k) => build(k, nextAncestors));
    }
    return node;
  };
  const tree = roots.map((r) => build(r, new Set()));
  // 历史脏数据成环（整环都不挂在任何顶级下）：环内节点按入参顺序兜底挂为顶级，
  // 环边被祖先链保护截断——模块不丢失、渲染不死循环。
  for (const m of modules) {
    const id = String(m.id || '');
    if (id && !visited.has(id)) tree.push(build(m, new Set()));
  }
  return tree;
}

/** 目录树组装的入参：目录实体（带 name）。 */
export type FlatModuleWithName = FlatModule & { name?: string };

/** 目录下拉（antd TreeSelect）的节点：value = 目录 id，path = 完整路径（选中后输入框显示它）。 */
export interface DirectorySelectNode {
  value: string;
  title: string;
  path: string;
  children?: DirectorySelectNode[];
}

/**
 * 把平铺目录行组装成目录下拉数据（与左侧目录树同一层级：复用 buildModuleTree 的防环与
 * 孤儿兜底）。每级都能选（父目录也是合法的归属），所以没有不可选的分类行。
 */
export function buildDirectoryTree(modules: FlatModuleWithName[]): DirectorySelectNode[] {
  const nameById = new Map(modules.map((m) => [String(m.id || ''), String(m.name || '')]));
  const toNode = (node: ModuleTreeNode, parentPath: string): DirectorySelectNode => {
    const title = nameById.get(node.moduleId) || node.moduleId;
    const path = parentPath ? `${parentPath} / ${title}` : title;
    return {
      value: node.moduleId,
      title,
      path,
      ...(node.children?.length
        ? { children: node.children.map((child) => toNode(child, path)) }
        : {}),
    };
  };
  return buildModuleTree(modules).map((node) => toNode(node, ''));
}

/** 目录 id → 完整路径（列表「模块」列展示；不在目录树里的 id 不出现）。 */
export function directoryPaths(modules: FlatModuleWithName[]): Map<string, string> {
  const paths = new Map<string, string>();
  const walk = (nodes: DirectorySelectNode[]) => {
    for (const node of nodes) {
      paths.set(node.value, node.path);
      if (node.children) walk(node.children);
    }
  };
  walk(buildDirectoryTree(modules));
  return paths;
}

/**
 * 目录下拉的搜索过滤：自身路径或任一子孙的路径命中即保留（祖先行留着，缩进不丢上下文）。
 * 名称只在同级唯一，同名目录靠完整路径区分，所以按路径匹配而不是只按末级名。
 */
export function directoryNodeMatches(node: DirectorySelectNode, query: string): boolean {
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  if (node.path.toLowerCase().includes(needle)) return true;
  return (node.children || []).some((child) => directoryNodeMatches(child, needle));
}

/* ---------- 需求目录（页面经 requirements.list@1 全量拉取：导入清单的文档 / 模块名兜底）。 ---------- */

export const REQ_PLUGIN_ID = 'com.wharttest.requirements';
export const REQ_LIST_EXPORT = 'requirements.list@1';
/** 分页阶梯（response_too_large 沿阶梯降档，参照 test-cases 同款）。 */
const REQ_PAGE_LADDER = [50, 25, 10];
/** 前端目录拉取上限（只用于清单里的名称兜底，展示足够）。 */
export const REQ_CATALOG_MAX = 1000;

export interface RequirementCatalogEntry {
  id: string;
  code: string;
  title: string;
  documentId: string;
  documentName: string;
  moduleId: string;
  moduleName: string;
}

export type InteropCaller = (
  pluginId: string,
  exportName: string,
  params?: Record<string, unknown>,
  timeoutMs?: number,
) => Promise<unknown>;

async function fetchReqPage(
  call: InteropCaller,
  page: number,
  sizeIdx: number,
  versionId: string | undefined,
): Promise<{ items: Record<string, unknown>[]; total: number; pageSize: number }> {
  while (sizeIdx < REQ_PAGE_LADDER.length) {
    try {
      const res = (await call(REQ_PLUGIN_ID, REQ_LIST_EXPORT, {
        archived: false,
        page,
        pageSize: REQ_PAGE_LADDER[sizeIdx],
        ...(versionId ? { projectVersionId: versionId } : {}),
      })) as { items?: unknown; total?: unknown } | null | undefined;
      const items = Array.isArray(res?.items) ? (res?.items as Record<string, unknown>[]) : [];
      return { items, total: Number(res?.total) || 0, pageSize: REQ_PAGE_LADDER[sizeIdx] };
    } catch (err) {
      if (errMsg(err).includes('response_too_large') && sizeIdx + 1 < REQ_PAGE_LADDER.length) {
        sizeIdx += 1;
        continue;
      }
      throw err;
    }
  }
  return { items: [], total: 0, pageSize: REQ_PAGE_LADDER[REQ_PAGE_LADDER.length - 1] };
}

/**
 * 全量需求目录：requirements.list@1 分页拉满（去重、上限 REQ_CATALOG_MAX 条）；
 * 任何失败都抛给调用方（调用方按「无目录」降级——导入清单的组名回落快照或 id）。
 */
export async function loadRequirementCatalog(
  call: InteropCaller,
  versionId: string | undefined,
): Promise<RequirementCatalogEntry[]> {
  const out: RequirementCatalogEntry[] = [];
  const seen = new Set<string>();
  let page = 1;
  while (out.length < REQ_CATALOG_MAX) {
    const { items, total, pageSize } = await fetchReqPage(call, page, 0, versionId);
    for (const raw of items) {
      if (!raw || typeof raw !== 'object') continue;
      const entry = raw as Record<string, unknown>;
      const id = String(entry.id ?? '').trim();
      if (!id || seen.has(id)) continue;
      seen.add(id);
      out.push({
        id,
        code: String(entry.code ?? ''),
        title: String(entry.title ?? ''),
        documentId: String(entry.documentId ?? ''),
        documentName: String(entry.documentName ?? ''),
        moduleId: String(entry.moduleId ?? ''),
        moduleName: String(entry.moduleName ?? ''),
      });
      if (out.length >= REQ_CATALOG_MAX) break;
    }
    if (items.length < pageSize) break;
    if (total > 0 && out.length >= total) break;
    page += 1;
  }
  return out;
}

/* ---------- 跨插件导入来源（互操作声明见 wharttest.plugin.yaml optionalConsumes） ---------- */

export const TC_PLUGIN_ID = 'com.wharttest.test-cases';
export const EXPORT_CASES_LIST = 'cases.list@1';
export const EXPORT_CASES_GET = 'cases.get@1';
/**
 * 单次拉取的每页预算（条）：首页直接按提供方的单页上限（MAX_PAGE_SIZE=200）取，把
 * 「一次拉全」的往返次数压到 ceil(总量/200)；提供方拒绝大页（互操作网关 1 MiB 响应上限）
 * 时按 200 → 50 → 25 → 10 逐档降级重试同一页。
 */
export const IMPORT_PAGE_BUDGETS = [200, 50, 25, 10];
/** 防御性翻页上限（页）：诚实提供方到不了（短页 / 总量 / 零新增都会先停），只兜异常源持续给新数据的情形。 */
const IMPORT_MAX_PAGES = 1000;

export interface InteropAvail {
  cases: boolean;
  caseGet: boolean;
}

export async function probeInterop(
  listAvailable: (pluginId?: string, timeoutMs?: number) => Promise<{ pluginId?: string; export?: string; available?: boolean }[]>,
): Promise<InteropAvail> {
  const avail: InteropAvail = { cases: false, caseGet: false };
  try {
    const items = await listAvailable();
    for (const it of items || []) {
      if (!it || !it.available) continue;
      if (it.pluginId === TC_PLUGIN_ID && it.export === EXPORT_CASES_LIST) avail.cases = true;
      if (it.pluginId === TC_PLUGIN_ID && it.export === EXPORT_CASES_GET) avail.caseGet = true;
    }
  } catch {
    /* optional interop stays unavailable */
  }
  return avail;
}

/** 一次「拉全」的翻页游标（两条通道各自的页码 / 预算档位与提供方总量），只在函数内部演进。 */
interface InteropLoaderState {
  /** 已成功翻过的页数（下一页 = pagesDone + 1）。 */
  pagesDone: number;
  /** 当前预算档位下标（IMPORT_PAGE_BUDGETS）。 */
  budgetIdx: number;
  /** 提供方回报的总量；缺省回落为已加载数（不再续拉）。 */
  total: number | null;
  /**
   * 「未关联需求」专项通道（WHTEST-2398）：与主通道分开翻页 / 降档，先于主通道执行，
   * 兜底组不随主通道的编号顺序沉底饿死；不写 `total`（那是全量口径）。
   */
  unlinkedPagesDone: number;
  unlinkedBudgetIdx: number;
  /** 专项通道翻完 / 触底降档失败后置位。 */
  unlinkedExhausted: boolean;
}

function freshLoaderState(): InteropLoaderState {
  return { pagesDone: 0, budgetIdx: 0, total: null, unlinkedPagesDone: 0, unlinkedBudgetIdx: 0, unlinkedExhausted: false };
}

export interface LoadInteropOptions {
  source: 'cases';
  call: (pluginId: string, exportName: string, params?: Record<string, unknown>, timeoutMs?: number) => Promise<unknown>;
  /** 每页落定后的进度回调：items 是累计清单的副本、total 是提供方总量（弹窗实时显示「已加载 X / N 条」）。 */
  onProgress?: (items: InteropItem[], total: number) => void;
}

export interface LoadInteropResult {
  items: InteropItem[];
  total: number;
  /** 最低预算档仍失败时保留已加载部分并把错误带出（弹窗内展示）。 */
  error: unknown;
}

/**
 * 一次拉全导入来源清单：自动逐页翻到穷尽（无 300 条上限，也没有手动「拉取列表 / 加载更多」），
 * 按 id 去重、每页落定即回调 onProgress；单页请求失败先降档（200→50→25→10）重试同一页，
 * 最低档仍失败才收口为部分加载。翻页终止：短页、达到提供方总量、整页零新增（提供方原地
 * 打转时不再空转）或触及防御性页数上限。
 *
 * 清单先跑「未关联需求」专项通道（`requirementUnlinked: true`，WHTEST-2398）再跑主通道：
 * 主通道按用例编号升序翻页，只翻前几页时编号靠后的未关联用例会沉底，专项通道先把它拉齐。
 * 旧提供方不认识该参数时会整份返回、由按 id 去重兜住，不产生重复条目（首见整页零新增即停）。
 * 专项通道失败只记错误并停掉自己，主通道照常。
 */
export async function loadInteropItems(opts: LoadInteropOptions): Promise<LoadInteropResult> {
  const { source, call, onProgress } = opts;
  const providerId = TC_PLUGIN_ID;
  const exportName = EXPORT_CASES_LIST;
  const collected: InteropItem[] = [];
  const seen = new Set<string>();
  const state = freshLoaderState();
  // 拉回一页并按 id 去重累计；返回「本页新增条数」（整页零新增说明提供方在原地打转）。
  const merge = (rawItems: unknown[]): number => {
    let fresh = 0;
    for (const entry of rawItems) {
      if (!entry || typeof entry !== 'object') continue;
      const item = entry as InteropItem;
      const id = String(item.id ?? '');
      if (!id || seen.has(id)) continue;
      seen.add(id);
      collected.push(item);
      fresh += 1;
    }
    return fresh;
  };
  const emit = () => onProgress?.([...collected], state.total === null ? collected.length : state.total);
  let error: unknown = null;
  // 「未关联需求」专项通道（先于主通道）：同样的预算阶梯与版本作用域，翻完即止；不写 total。
  while (!state.unlinkedExhausted && state.unlinkedPagesDone < IMPORT_MAX_PAGES) {
    const pageSize = IMPORT_PAGE_BUDGETS[Math.min(state.unlinkedBudgetIdx, IMPORT_PAGE_BUDGETS.length - 1)];
    const params: Record<string, unknown> = {
      page: state.unlinkedPagesDone + 1,
      pageSize,
      requirementUnlinked: true,
    };
    if (isCurrentScope()) params.projectVersionId = getVersionId();
    let res: unknown;
    try {
      res = await call(providerId, exportName, params);
    } catch (err) {
      if (state.unlinkedBudgetIdx < IMPORT_PAGE_BUDGETS.length - 1) {
        state.unlinkedBudgetIdx += 1;
        continue;
      }
      error = err;
      state.unlinkedExhausted = true;
      break;
    }
    const raw = res as { items?: unknown } | null | undefined;
    const rawItems = Array.isArray(raw?.items) ? (raw?.items as unknown[]) : [];
    const fresh = merge(rawItems);
    state.unlinkedPagesDone += 1;
    emit();
    if (rawItems.length < pageSize || fresh === 0) state.unlinkedExhausted = true;
  }
  while (state.pagesDone < IMPORT_MAX_PAGES) {
    const pageSize = IMPORT_PAGE_BUDGETS[Math.min(state.budgetIdx, IMPORT_PAGE_BUDGETS.length - 1)];
    const params: Record<string, unknown> = { page: state.pagesDone + 1, pageSize };
    if (isCurrentScope()) params.projectVersionId = getVersionId();
    let res: unknown;
    try {
      res = await call(providerId, exportName, params);
    } catch (err) {
      if (state.budgetIdx < IMPORT_PAGE_BUDGETS.length - 1) {
        state.budgetIdx += 1;
        continue;
      }
      error = err;
      break;
    }
    const raw = res as { items?: unknown; total?: unknown } | null | undefined;
    const rawItems = Array.isArray(raw?.items) ? (raw?.items as unknown[]) : [];
    const fresh = merge(rawItems);
    state.pagesDone += 1;
    const rawTotal = Number(raw?.total);
    if (Number.isFinite(rawTotal) && rawTotal >= 0) state.total = rawTotal;
    else if (state.total === null) state.total = collected.length;
    emit();
    if (rawItems.length < pageSize) break;
    if (state.total !== null && collected.length >= state.total) break;
    if (fresh === 0) break;
  }
  return { items: collected, total: state.total === null ? collected.length : state.total, error };
}

/* ---------- 导入清单树（AiGenerateDialog：文档 → 模块两级分组） ---------- */

/** buildImportTree 的兜底组名（i18n 由调用方传入，保持纯函数）。 */
export interface ImportTreeFallbackLabels {
  /** documentId 为空的条目落的兜底文档组名（「未关联文档」）。 */
  noDocument: string;
  /** 有文档无模块条目落的兜底模块组名（「未分配」）。 */
  unassigned: string;
}

/** buildImportTree 的目录名映射（需求目录 requirements.list@1 的当前名称）。 */
export interface ImportTreeNameMaps {
  documentNames: ReadonlyMap<string, string>;
  moduleNames: ReadonlyMap<string, string>;
}

/**
 * 从需求目录（loadRequirementCatalog 的条目）提炼 documentId / moduleId → 当前名称：
 * 实现在共享套件（@wharttest/plugin-frontend-kit）里，与 test-cases / api-testing 的
 * 名称映射同一份逻辑（同 id 首个非空名称生效）。用例上的关联需求快照只在保存时带过
 * 坐标才有名称，旧快照常常只有 id——buildImportTree 用这份映射兜底展示，文档 / 模块
 * 改名后也按当前名称显示。
 */
export function importTreeNameMaps(catalog: RequirementCatalogEntry[]): ImportTreeNameMaps {
  return requirementNameMaps(catalog);
}

/** 互操作条目的层级坐标：条目顶层字段优先（空串 / 空白视为无归属）。 */
function topLevelCoords(item: InteropItem): InteropCoords {
  const read = (value: unknown): string => String(value ?? '').trim();
  return {
    documentId: read(item.documentId),
    documentName: read(item.documentName),
    moduleId: read(item.moduleId),
    moduleName: read(item.moduleName),
  };
}

/**
 * 读一条互操作条目的 documentId/documentName/moduleId/moduleName 坐标：条目顶层字段优先；
 * 顶层没有时回退关联需求快照（cases.list@1 条目的坐标在 requirements[] 快照上，第一条带
 * 文档或模块坐标的快照即归属；旧快照无坐标按无归属处理）。空串一律视为无归属。
 */
export function interopCoords(item: InteropItem): InteropCoords {
  const coords = topLevelCoords(item);
  if (coords.documentId || coords.moduleId) return coords;
  const refs = Array.isArray(item.requirements) ? item.requirements : [];
  for (const ref of refs) {
    if (!ref || typeof ref !== 'object') continue;
    const source = ref as Record<string, unknown>;
    const read = (value: unknown): string => String(value ?? '').trim();
    const documentId = read(source.documentId);
    const moduleId = read(source.moduleId);
    if (documentId || moduleId) {
      return { documentId, documentName: read(source.documentName), moduleId, moduleName: read(source.moduleName) };
    }
  }
  return coords;
}

const importDocKey = (documentId: string): string => 'doc:' + documentId;
const importModKey = (docKey: string, moduleId: string): string => docKey + '#mod:' + moduleId;

/**
 * 把互操作条目按 documentId → moduleId 组装成两级树：
 * - 分组按首见顺序；「未分配」兜底模块组固定在该文档组垫底，「未关联文档」兜底文档组固定整树垫底；
 * - 无文档条目直接落兜底文档组的 items（不再分模块层）；有文档无模块落该文档的「未分配」组；
 * - 字段空串 / 空白视为无归属；名称按「目录映射 → 快照 → id」兜底（快照只在保存时带过坐标才有
 *   名称，旧快照只有 id 时按需求目录的当前名称展示），首见条目只带 id 且目录也没有时先以 id
 *   兜底展示，后续条目带名称时升级；
 * - 条目不重排不丢失：叶顺序保持入参顺序（清单按 id 去重累计的加载顺序）。
 */
export function buildImportTree(
  items: InteropItem[],
  labels: ImportTreeFallbackLabels,
  names?: ImportTreeNameMaps,
): ImportTreeDocGroup[] {
  const docName = (documentId: string, snapshot: string): string =>
    names?.documentNames.get(documentId) || snapshot || documentId;
  const modName = (moduleId: string, snapshot: string): string =>
    names?.moduleNames.get(moduleId) || snapshot || moduleId;
  interface DocBuild {
    doc: ImportTreeDocGroup;
    moduleKeys: Map<string, ImportTreeModuleGroup>;
    unassigned: InteropItem[];
  }
  const ordered: DocBuild[] = [];
  const docIndex = new Map<string, DocBuild>();
  const fallbackDoc: ImportTreeDocGroup = {
    key: importDocKey(''),
    documentId: '',
    documentName: labels.noDocument,
    modules: [],
    items: [],
  };
  for (const item of items) {
    const coords = interopCoords(item);
    // 无文档归属（documentId 空串）：直接进兜底文档组，模块信息不再分层。
    if (!coords.documentId) {
      fallbackDoc.items.push(item);
      continue;
    }
    let build = docIndex.get(importDocKey(coords.documentId));
    if (!build) {
      build = {
        doc: {
          key: importDocKey(coords.documentId),
          documentId: coords.documentId,
          documentName: docName(coords.documentId, coords.documentName),
          modules: [],
          items: [],
        },
        moduleKeys: new Map(),
        unassigned: [],
      };
      docIndex.set(build.doc.key, build);
      ordered.push(build);
    } else if (coords.documentName && build.doc.documentName === build.doc.documentId) {
      build.doc.documentName = coords.documentName;
    }
    // 有文档无模块（moduleId 空串）：先进暂存，组装时落「未分配」组并垫底。
    if (!coords.moduleId) {
      build.unassigned.push(item);
      continue;
    }
    const modKey = importModKey(build.doc.key, coords.moduleId);
    let group = build.moduleKeys.get(modKey);
    if (!group) {
      group = { key: modKey, moduleId: coords.moduleId, moduleName: modName(coords.moduleId, coords.moduleName), items: [] };
      build.moduleKeys.set(modKey, group);
      build.doc.modules.push(group);
    } else if (coords.moduleName && group.moduleName === group.moduleId) {
      group.moduleName = coords.moduleName;
    }
    group.items.push(item);
  }
  const tree = ordered.map((build) => {
    if (build.unassigned.length) {
      build.doc.modules.push({
        key: importModKey(build.doc.key, ''),
        moduleId: '',
        moduleName: labels.unassigned,
        items: build.unassigned,
      });
    }
    return build.doc;
  });
  // 兜底文档组（「未关联文档」）固定整树垫底；空清单不产出兜底组。
  if (fallbackDoc.items.length) tree.push(fallbackDoc);
  return tree;
}

/** 文档分组的已加载条目数（组内全部叶子，含「未分配」兜底组与直挂的兜底叶）。 */
export function importTreeDocCount(doc: ImportTreeDocGroup): number {
  return doc.items.length + doc.modules.reduce((sum, mod) => sum + mod.items.length, 0);
}
/** 决策探页节点只读这三项；结构化入参方便单测，壳的 nodes state 天然满足。 */
export interface ProbeNodeSource {
  online(): { nodeId: string }[];
  selectedId: string;
  isOnline(nodeId: string): boolean;
}

/**
 * 推荐 AI 生成弹窗「执行节点」下拉的默认选中值（转交参数缺省时给默认）：唯一在线节点直接用；
 * 否则用 prefs 记忆的在线节点（壳按「记忆在线 → 首个在线」恢复的 selectedId）；否则回落首个
 * 在线节点；没有任何在线节点返回空串，调用方据此禁用转交按钮且不发任何请求。
 */
export function decideProbeNodeId(nodes: ProbeNodeSource): string {
  const online = (nodes.online() || []).filter((node) => Boolean(node && node.nodeId));
  if (online.length === 1) return online[0].nodeId;
  const remembered = nodes.selectedId;
  if (remembered && nodes.isOnline(remembered)) return remembered;
  return online[0]?.nodeId || '';
}

/** AI 转交批次大小缺省值（与宿主注入的 _host.aiLimits.concurrency 同一缺省口径）。 */
export const DEFAULT_AI_CONCURRENCY = 8;

/**
 * 全部版本范围可跨版本勾选（版本范围挑选口径）：转交批次按源用例自身项目版本分组、组内再按
 * 模型并发切片——每批一个版本，落库版本跟随源用例；行内无版本的条目回退生效版本。
 * 批次顺序 = 版本首见顺序 × 组内切片顺序（单一版本下与纯并发切分逐条一致）；concurrency
 * 非法 / 缺省回落 8，钳制 [1, 1024]。
 */
export function batchBySourceVersion(
  caseIds: string[],
  items: InteropItem[],
  concurrency: number,
  fallbackVersionId: string,
): Array<{ versionId: string; caseIds: string[] }> {
  const versionOf = new Map<string, string>();
  for (const item of items) {
    const id = String(item.id ?? '');
    if (id && !versionOf.has(id)) versionOf.set(id, String(item.versionId ?? '').trim());
  }
  const groups = new Map<string, string[]>();
  for (const id of caseIds) {
    const version = versionOf.get(id) || fallbackVersionId;
    const list = groups.get(version);
    if (list) list.push(id);
    else groups.set(version, [id]);
  }
  const out: Array<{ versionId: string; caseIds: string[] }> = [];
  const raw = Number(concurrency);
  const size = Number.isFinite(raw) && raw >= 1 ? Math.min(1024, Math.floor(raw)) : DEFAULT_AI_CONCURRENCY;
  for (const [version, ids] of groups) {
    for (let index = 0; index < ids.length; index += size) {
      out.push({ versionId: version, caseIds: ids.slice(index, index + size) });
    }
  }
  return out;
}
