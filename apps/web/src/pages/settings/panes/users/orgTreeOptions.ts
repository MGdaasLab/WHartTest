/**
 * WHTEST-748：用户「所属组织」下拉要展示组织树结构。
 *
 * 原生 <select> 画不了真树，这里把组织按树序（根组织置顶、子组织按 parentId
 * 深度优先挂在上级下方）排列并给出层级深度，选项文案按深度缩进表达父子关系；
 * 选项值仍是组织名，接口契约与选择行为不变。
 *
 * 树口径与组织管理页 orgs/orgUtils.buildOrgTree 一致：上级缺失 / 自环 / 成环的
 * 组织提升为顶层兜底，超过 6 层的组织同样回到顶层，保证每个组织恰好出现一次。
 * 新建用户弹窗先经 InviteUserDialog.orgOptions 过滤停用组织再排树；编辑成员
 * 弹窗直接用完整列表（存量成员仍可能挂在停用组织下）。
 */

/** 排树所需的最小组织字段（与 usersApi.OrganizationRecord 结构兼容）。 */
export interface OrgTreeLike {
  id: string;
  /** 旧快照可能把父组织编码写进 parentId；编码可唯一时作为兼容索引。 */
  code?: string;
  name: string;
  parentId: string | null;
  isRoot: boolean;
}

export interface OrgTreeOption<T extends OrgTreeLike> {
  org: T;
  /** 距根组织的层级，根为 0。 */
  depth: number;
}

/** 树序展开：根组织在前，子组织紧随其上级；环状 / 孤立数据兜底到顶层。 */
export function orgTreeOptions<T extends OrgTreeLike>(items: T[]): OrgTreeOption<T>[] {
  const byId = new Map<string, T>();
  const byCode = new Map<string, T>();
  for (const org of items) {
    if (!byId.has(org.id)) byId.set(org.id, org);
    const codeKey = (org.code ?? '').toUpperCase();
    if (codeKey && !byCode.has(codeKey)) byCode.set(codeKey, org);
  }

  const findParent = (parentId: string) =>
    byId.get(parentId) ?? byCode.get(parentId.toUpperCase());

  const childrenOf = new Map<string, T[]>();
  const roots: T[] = [];
  for (const org of items) {
    const parent = org.isRoot ? undefined : org.parentId ? findParent(org.parentId) : undefined;
    if (!parent || parent.id === org.id) {
      roots.push(org);
      continue;
    }
    const list = childrenOf.get(parent.id) ?? [];
    list.push(org);
    childrenOf.set(parent.id, list);
  }

  const options: OrgTreeOption<T>[] = [];
  const seen = new Set<string>();
  const visit = (org: T, depth: number): void => {
    if (seen.has(org.id)) return;
    seen.add(org.id);
    options.push({ org, depth });
    if (depth >= 6) return;
    for (const child of childrenOf.get(org.id) ?? []) visit(child, depth + 1);
  };
  for (const root of roots) visit(root, 0);
  // 环状或孤立数据兜底：与 buildOrgTree 一致，未上树的组织按原顺序补到顶层，
  // 确保每个组织都能出现在选项里且只出现一次。
  for (const org of items) {
    if (!seen.has(org.id)) {
      seen.add(org.id);
      options.push({ org, depth: 0 });
    }
  }
  return options;
}

/** 每层缩进 4 个不换行空格（普通空格会被浏览器折叠，层级看不出来）。 */
const INDENT = '\u00A0\u00A0\u00A0\u00A0';

/**
 * 下拉选项文案：层级缩进 + 组织名。displayLabel 传入时替代存储名（内置种子组织
 * 在英文界面由调用方经 builtinOrgName 映射后再传进来），选项值仍是组织名，契约不变。
 * 本模块保持零依赖叶子（node --test 直接加载，源码相对导入不带扩展名）。
 */
export function orgOptionLabel(option: OrgTreeOption<OrgTreeLike>, displayLabel?: string): string {
  return INDENT.repeat(option.depth) + (displayLabel ?? option.org.name);
}
