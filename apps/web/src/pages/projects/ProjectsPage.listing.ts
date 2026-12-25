/**
 * 项目管理页「排序 + 前端分页」的轻量规定。
 *
 * 服务端 GET /api/v1/projects 只支持 status / keyword 过滤、全量返回，本模块按仓库轻量口径在前端做
 * 排序与切片：排序键与方向是白名单内的纯函数（不信任列定义外的输入），默认是 t-1319 的复合排序
 * （状态优先：进行中在前、已归档垫底，再创建时间倒序）；分页在排序之后切片，页码越界自动回落。两视图（卡片 / 列表）共用同一份页码，页大小按视图分开，
 * 状态迁移规则与 React 接线在 ProjectsPage.tsx，apps/web/tests 用 node:test 直接驱动本模块。
 *
 * 零运行时依赖的叶子模块：与 ProjectsPage.viewPreference 同一模式，不 import 页面 / 组件模块。
 * 「按用户的排序偏好」存储（t-1317）也收口在本叶子：白名单与默认值就在这里，偏好解析 / 回落复用
 * normalizeProjectSort（apps/web/tests 直接 import 本文件驱动，运行时跨模块相对导入在 node 下解析不了）。
 * t-1319 默认排序改复合：状态优先（进行中在前、已归档垫底）→ 创建时间倒序 → id 收尾，见 DEFAULT_PROJECT_SORT。
 */

import type { ProjectStatus } from './ProjectsPage.types';

/** 可排序的列（白名单）：只放列表视图表头真正可点的那三列（t-1319 加创建时间）。 */
export type ProjectSortKey = 'createdAt' | 'updatedAt' | 'name';

/** 排序方向：asc = 升序，desc = 降序。 */
export type ProjectSortDir = 'asc' | 'desc';

export interface ProjectSort {
  key: ProjectSortKey;
  dir: ProjectSortDir;
}

/**
 * 参与排序比较的最小行形状：Project 满足该结构，测试夹具也只需这几个字段。
 * status（t-1319）参与固定的状态分层：进行中在前、已归档垫底，与排序方向无关。
 * ProjectStatus 是 type-only 导入（strip-types 会整句擦除），本模块仍是零运行时依赖。
 */
export interface ProjectSortRow {
  id: string;
  name: string;
  createdAt: string;
  updatedAt: string;
  status: ProjectStatus;
}

/** 合法键与方向清单：解析与回落都以它为准。 */
export const PROJECT_SORT_KEYS: readonly ProjectSortKey[] = ['createdAt', 'updatedAt', 'name'];
export const PROJECT_SORT_DIRECTIONS: readonly ProjectSortDir[] = ['asc', 'desc'];

/** 默认每页条数（排序后前端切片的缺省口径；页面分页下拉由全局分页封装提供统一选项）。 */
export const PROJECT_PAGE_SIZE = 20;

/** 项目管理卡片流的每页条数：按卡片高度单独取一组更大间距选项，默认 15。 */
export const PROJECT_CARD_PAGE_SIZE = 15;
/** 卡片流专属页大小选项；列表继续走通用分页封装的 PAGE_SIZE_OPTIONS。 */
export const PROJECT_CARD_PAGE_SIZE_OPTIONS: number[] = [9, 15, 30, 60, 90];

/**
 * 默认排序（t-1319）：复合排序 = 状态优先（进行中在前、已归档垫底）→ 创建时间倒序 → id 升序收尾。
 * created_at 已补进数据链路（契约 Project.createdAt、identity.create_project 创建时写入、
 * core_projects 加列并对存量行回填 updated_at），「新增时间倒序」按真实创建时刻排；
 * ProjectSwitcher 只列进行中项目，这层状态分层对它恒为恒等；DEFAULT 用 { createdAt, desc } 表达
 * 复合里可被表头操控的那一段，排序状态形状与偏好存储不变。
 */
export const DEFAULT_PROJECT_SORT: ProjectSort = { key: 'createdAt', dir: 'desc' };

/**
 * 白名单复核一份排序状态：key 不在列定义内、dir 非法或形状不符 → 整体回默认。
 * 排序状态不经任何外部输入落库，这里防御的是把任意对象当排序状态传入的调用方。
 */
export function normalizeProjectSort(input: unknown): ProjectSort {
  if (typeof input !== 'object' || input === null) return DEFAULT_PROJECT_SORT;
  const key = (input as { key?: unknown }).key;
  const dir = (input as { dir?: unknown }).dir;
  const keyOk = PROJECT_SORT_KEYS.some((candidate) => candidate === key);
  const dirOk = PROJECT_SORT_DIRECTIONS.some((candidate) => candidate === dir);
  if (keyOk && dirOk) return { key: key as ProjectSortKey, dir: dir as ProjectSortDir };
  return DEFAULT_PROJECT_SORT;
}

/**
 * antd 表头点击结果 → 本页排序状态：ascend / descend 映射为 asc / desc；
 * order 缺失（清除排序）或列在白名单外 → 回默认。只信 antd 交给 onChange 的那两个字段。
 */
export function projectSortFromTableSorter(field: unknown, order: unknown): ProjectSort {
  const dir = order === 'ascend' ? 'asc' : order === 'descend' ? 'desc' : undefined;
  if (!dir) return DEFAULT_PROJECT_SORT;
  return normalizeProjectSort({ key: field, dir });
}

/** 文本按 Unicode 码点字典序：不依赖 ICU 的 localeCompare，任何运行环境结果一致；同串回 0。 */
function compareText(a: string, b: string): number {
  if (a === b) return 0;
  return a < b ? -1 : 1;
}

/** 时间按 Date.parse 比较（ISO 带时区偏移也能正确比先后）；解析失败视为最旧（0）。 */
function compareTimestamp(a: string, b: string): number {
  const av = Date.parse(a);
  const bv = Date.parse(b);
  const at = Number.isNaN(av) ? 0 : av;
  const bt = Number.isNaN(bv) ? 0 : bv;
  if (at === bt) return 0;
  return at < bt ? -1 : 1;
}

/**
 * 主键比较：name 按码点字典序 / createdAt 与 updatedAt 按时间序
 * （不含 id 收尾，方向翻转只作用于这一段）。
 */
function comparePrimary(a: ProjectSortRow, b: ProjectSortRow, key: ProjectSortKey): number {
  if (key === 'name') return compareText(a.name, b.name);
  if (key === 'createdAt') return compareTimestamp(a.createdAt, b.createdAt);
  return compareTimestamp(a.updatedAt, b.updatedAt);
}

/**
 * 状态分层（t-1319）：已归档垫底、其余在前。仅 'archived' 记 1，status 缺失 / 异常值防御性按
 * 进行中处理（归一化保证契约里只有 active / archived）；这层固定生效、不受排序方向与用户所选列
 * 影响——已归档项目在任何列排序下都沉底。
 */
function statusRank(row: ProjectSortRow): number {
  return row.status === 'archived' ? 1 : 0;
}

/** 状态层差异：非 0 即先比状态（进行中优先），0 才落到主键段。 */
function compareStatusLayer(a: ProjectSortRow, b: ProjectSortRow): number {
  return statusRank(a) - statusRank(b);
}

/**
 * 单对项目的排序比较（升序方向的全序）：先状态层（t-1319：进行中在前、已归档垫底，方向无关），
 * 主键按 sort（name 码点序 / updatedAt 时间序），同值按 id 升序收尾——id 唯一，整体构成确定的全序，
 * 输入顺序不影响结果。
 */
export function compareProjects(a: ProjectSortRow, b: ProjectSortRow, sort: ProjectSort): number {
  const rank = compareStatusLayer(a, b);
  if (rank !== 0) return rank;
  const base = comparePrimary(a, b, sort.key);
  return base !== 0 ? base : compareText(a.id, b.id);
}

/**
 * 排序：返回新数组（不修改入参）。状态层恒定生效（进行中在前、已归档垫底，t-1319）；
 * 主键按 sort 方向生效；id 收尾恒为升序（方向无关的稳定次序），
 * 因此同名 / 同刻的项目在任何方向下都按同一相对顺序排列。
 */
export function sortProjects<T extends ProjectSortRow>(items: readonly T[], sort: ProjectSort): T[] {
  const validated = normalizeProjectSort(sort);
  return [...items].sort((a, b) => {
    const rank = compareStatusLayer(a, b);
    if (rank !== 0) return rank;
    const base = comparePrimary(a, b, validated.key);
    if (base !== 0) return validated.dir === 'asc' ? base : -base;
    return compareText(a.id, b.id);
  });
}

/** 把请求页码夹进有效范围：非法 / 越界分别回落第 1 页与最后一页，空列表恒为第 1 页。 */
export function resolveSafePage(page: number, total: number, pageSize: number = PROJECT_PAGE_SIZE): number {
  const pageCount = Math.max(1, Math.ceil(total / pageSize));
  if (!Number.isFinite(page) || page < 1) return 1;
  return Math.min(Math.floor(page), pageCount);
}

export interface ProjectPageResult<T> {
  /** 当前页切片（已排序的全量数组上切）。 */
  items: T[];
  /** 全量条数（分页统计条的总数口径，与工具条的 全部 / 进行中 / 已归档 数字无关）。 */
  total: number;
  /** 夹紧后的当前页码：1 起；直接喂给分页控件，越界请求不会渲染出空页。 */
  page: number;
  pageSize: number;
  pageCount: number;
}

/** 分页：在「已排序」的全量数组上切片；页码先夹紧再切，越界请求回落到最后一页。 */
export function paginateProjects<T>(
  items: readonly T[],
  page: number,
  pageSize: number = PROJECT_PAGE_SIZE,
): ProjectPageResult<T> {
  const total = items.length;
  const safePage = resolveSafePage(page, total, pageSize);
  const start = (safePage - 1) * pageSize;
  return {
    items: items.slice(start, start + pageSize),
    total,
    page: safePage,
    pageSize,
    pageCount: Math.max(1, Math.ceil(total / pageSize)),
  };
}

/* ---------------- 按用户的排序偏好（localStorage 本地，t-1317） ----------------
 * 项目管理列表切了排序，顶栏项目选择器（host/ProjectSwitcher.tsx）下拉跟随同序：
 * 双方都读这份按账号的本地偏好、都经上面的 sortProjects / normalizeProjectSort 排序与复核。
 * 只做本地、不写服务端——排序是页面内的轻量视图状态（存储形状同 viewPreference，无服务端同步）。
 */

/**
 * localStorage 键：JSON 对象，形如 { "<userId>": { "key": "updatedAt|name", "dir": "asc|desc" } }。
 * t-1319 起升到 v2：v1 存的偏好语义对应旧默认（updatedAt 降序、无状态分层），若继续读会用旧值遮蔽
 * 新默认复合排序——v1 不读、不写、不迁移，存量用户全部重置为新默认（再次自定义时写 v2）；
 * 旧 v1 键留在 localStorage 不清理（不是本页的事实源，也避免触碰无关存储）。
 */
export const PROJECT_SORT_PREFERENCE_KEY = 'wharttest.projects.sort.v2';

/** localStorage 的键由账号 id 拼成：同一浏览器多个账号互不覆盖（还没拿到账号时归到空键）。 */
export function projectSortKey(userId: string | null | undefined): string {
  return userId ?? '';
}

/** 白名单复核一份存储值：key 在列定义内且 dir 合法才算存过；白名单只认上面 PROJECT_SORT_* 两个常量。 */
function isStoredProjectSort(value: unknown): value is ProjectSort {
  if (typeof value !== 'object' || value === null) return false;
  const key = (value as { key?: unknown }).key;
  const dir = (value as { dir?: unknown }).dir;
  return (
    PROJECT_SORT_KEYS.some((candidate) => candidate === key) &&
    PROJECT_SORT_DIRECTIONS.some((candidate) => candidate === dir)
  );
}

/** 解析本地偏好原文：JSON 损坏或形状不符（不是对象、值不在白名单内）→ 该项视为空。 */
export function parseProjectSortPreferences(raw: string | null): Record<string, ProjectSort> {
  if (!raw) return {};
  try {
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) return {};
    const result: Record<string, ProjectSort> = {};
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (isStoredProjectSort(value)) result[key] = normalizeProjectSort(value);
    }
    return result;
  } catch {
    return {};
  }
}

/** 生效排序：没存过 / 存的值白名单外 → 默认（t-1319 复合排序：状态优先 + 创建时间倒序，见 DEFAULT_PROJECT_SORT）。这里再复核一次，不信任调用方给的表。 */
export function resolveProjectSort(prefs: Record<string, ProjectSort>, key: string): ProjectSort {
  return normalizeProjectSort(prefs[key]);
}

/**
 * 「读最新 → 改一键」的纯部分：在最新整表上只改这一个键——别的标签页刚写的项原样保留，同一个键后写者胜。
 * 原文损坏或形状不符按空表起算（parseProjectSortPreferences）；写入值先过白名单归一。
 */
export function withProjectSort(
  raw: string | null,
  key: string,
  sort: ProjectSort,
): Record<string, ProjectSort> {
  return { ...parseProjectSortPreferences(raw), [key]: normalizeProjectSort(sort) };
}

/** 读当前账号的排序偏好。读取失败（禁用站点数据 / 隐私模式 / 没有 localStorage）→ 默认排序。 */
export function readProjectSort(userId: string | null | undefined): ProjectSort {
  try {
    return resolveProjectSort(
      parseProjectSortPreferences(localStorage.getItem(PROJECT_SORT_PREFERENCE_KEY)),
      projectSortKey(userId),
    );
  } catch {
    return DEFAULT_PROJECT_SORT;
  }
}

/**
 * 用户切换排序：同一个同步块里「重读 localStorage 的最新整表 → 只改这一个键 → 写回」，
 * 不以内存缓存为写入基准——别的标签页刚写的项不能被盖掉。写失败（配额 / 隐私模式 / 没有 localStorage）
 * 不抛：调用方的 setState 已让本次会话内生效。
 */
export function writeProjectSort(userId: string | null | undefined, sort: ProjectSort): void {
  try {
    const next = withProjectSort(
      localStorage.getItem(PROJECT_SORT_PREFERENCE_KEY),
      projectSortKey(userId),
      sort,
    );
    localStorage.setItem(PROJECT_SORT_PREFERENCE_KEY, JSON.stringify(next));
  } catch {
    // storage 不可用：仅本次会话内生效
  }
}