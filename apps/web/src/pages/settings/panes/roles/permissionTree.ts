/**
 * 角色权限树的三级视图模型与勾选模型（零依赖叶子，apps/web/tests 可直接 import）。
 *
 * 结构遵循 docs/PERMISSION-ACTIONS.md §1：menu → resource → actions，只收操作级点。
 * 旧模块级过渡别名（带 replacedBy）与未归入菜单的点不进树：前者服务端在角色加载 / 保存时
 * 已换算成操作级点，后者只是不在树上出现、角色已持有的授权照常保留。
 */
import type { PermissionRow } from './types';

export interface PermissionActionNode {
  point: string;
  /** 注册表 description 原文（中文界面展示；单一事实源）。 */
  description: string;
  /** 注册表 descriptionEn 原文（英文界面展示）；老后端未下发时为空串，展示回落 description。 */
  descriptionEn: string;
}

/**
 * 叶子说明按界面语言取：英文界面用注册表 descriptionEn，未登记（空白）或中文界面回落 description、再回落 point。
 */
export function actionDescription(
  action: Pick<PermissionActionNode, 'point' | 'description' | 'descriptionEn'>,
  language: 'zh' | 'en',
): string {
  if (language === 'en' && action.descriptionEn.trim()) return action.descriptionEn;
  return action.description || action.point;
}

export interface PermissionResourceNode {
  /** 稳定键 `<menu>/<resource>`，作 React key。 */
  key: string;
  /** 注册表 resource，可带命名空间（project.repo / ai.model）；展示时经 resourceLabel 取双语标签。 */
  resource: string;
  actions: PermissionActionNode[];
}

export interface PermissionMenuNode {
  /** 稳定键 `menu:<menu>`。 */
  key: string;
  /** 侧栏主菜单分组 id，展示时经 menuLabel 取双语标签。 */
  menu: string;
  resources: PermissionResourceNode[];
}

/** 旧模块级过渡别名：带 replacedBy 的权限点（PERMISSION-ACTIONS.md §3 的 15 个），权限树不单独渲染。 */
export function isLegacyAlias(row: Pick<PermissionRow, 'replacedBy'>): boolean {
  return Array.isArray(row.replacedBy) && row.replacedBy.length > 0;
}

/** 资源名：优先注册表下发的 resource；老后端缺省时取 point 最后一个点号之前的部分。 */
function resourceOf(row: PermissionRow): string {
  if (row.resource) return row.resource;
  const cut = row.point.lastIndexOf('.');
  return cut > 0 ? row.point.slice(0, cut) : row.point;
}

/**
 * 按服务端下发顺序聚合三级树（菜单按侧栏顺序、组内保持注册表顺序，不重排、不合并权限）。
 * menu 为 null 的点与过渡别名跳过。
 */
export function buildPermissionTree(rows: PermissionRow[]): PermissionMenuNode[] {
  const menus: PermissionMenuNode[] = [];
  const byMenu = new Map<string, PermissionMenuNode>();
  const byResource = new Map<string, PermissionResourceNode>();
  for (const row of rows) {
    const menu = row.menu;
    if (!menu || isLegacyAlias(row)) continue;
    let menuNode = byMenu.get(menu);
    if (!menuNode) {
      menuNode = { key: `menu:${menu}`, menu, resources: [] };
      byMenu.set(menu, menuNode);
      menus.push(menuNode);
    }
    const resource = resourceOf(row);
    const key = `${menu}/${resource}`;
    let resourceNode = byResource.get(key);
    if (!resourceNode) {
      resourceNode = { key, resource, actions: [] };
      byResource.set(key, resourceNode);
      menuNode.resources.push(resourceNode);
    }
    resourceNode.actions.push({
      point: row.point,
      description: row.description,
      descriptionEn: row.descriptionEn ?? '',
    });
  }
  return menus;
}

/** 树上的全部操作级点（按菜单 → 资源 → 操作的顺序）；别名与未归入菜单的点不在其中。 */
export function treePoints(tree: PermissionMenuNode[]): string[] {
  return tree.flatMap((menu) =>
    menu.resources.flatMap((resource) => resource.actions.map((action) => action.point)),
  );
}

export type TreeKeyScope =
  | { kind: 'leaf'; point: string }
  | { kind: 'group'; points: string[] };

/**
 * 树节点 key 的归属（AntD Tree 的 onCheck 只给得出被点的那个节点的 key）：
 * 叶子是单个操作级点；菜单 / 资源是其下全部点的三态节点；不在树上的 key 返回 null。
 */
export function treeKeyScope(tree: PermissionMenuNode[], key: string): TreeKeyScope | null {
  for (const menu of tree) {
    if (menu.key === key) {
      return { kind: 'group', points: treePoints([menu]) };
    }
    for (const resource of menu.resources) {
      if (resource.key === key) {
        return { kind: 'group', points: resource.actions.map((action) => action.point) };
      }
      if (resource.actions.some((action) => action.point === key)) {
        return { kind: 'leaf', point: key };
      }
    }
  }
  return null;
}

export interface CheckState {
  checked: boolean;
  /** 半选：部分选中且未全选。 */
  indeterminate: boolean;
  count: number;
  total: number;
}

/** 一组点的三态勾选态；空组恒为未选（不出现「全选」的空节点）。 */
export function checkState(selected: ReadonlySet<string>, points: readonly string[]): CheckState {
  let count = 0;
  for (const point of points) {
    if (selected.has(point)) count += 1;
  }
  const checked = points.length > 0 && count === points.length;
  return { checked, indeterminate: count > 0 && !checked, count, total: points.length };
}

/** 勾 / 取消单个操作级点。 */
export function togglePoint(selected: readonly string[], point: string): string[] {
  return selected.includes(point) ? selected.filter((item) => item !== point) : [...selected, point];
}

/**
 * 全选 / 清空一组点（资源、菜单或全部权限节点）：只增删这组点，
 * 其余已持有的点（不在树上的隐藏点等）原样保留；全选不产生重复。
 */
export function setPoints(selected: readonly string[], points: readonly string[], checked: boolean): string[] {
  if (!checked) {
    const drop = new Set(points);
    return selected.filter((item) => !drop.has(item));
  }
  const held = new Set(selected);
  const next = [...selected];
  for (const point of points) {
    if (!held.has(point)) {
      held.add(point);
      next.push(point);
    }
  }
  return next;
}
