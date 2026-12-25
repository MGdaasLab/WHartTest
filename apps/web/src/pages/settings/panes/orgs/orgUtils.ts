import type { Language } from '../../../../host/ThemeProvider';
import type { OrgMember, Organization, OrgStatus } from './orgApi';

/** 表单值：新建与编辑共用（提交前的原始输入）。 */
export interface OrgFormValues {
  name: string;
  code: string;
  parentId: string;
  leader: string;
  description: string;
}

export interface OrgBranch {
  org: Organization;
  children: OrgBranch[];
}

/**
 * 组织树：根组织置顶，子组织按 parentId 挂载。
 * 上级被搜索 / 筛选掉时该组织提升为顶层，保证筛选结果仍可见。
 */
export function buildOrgTree(items: Organization[]): OrgBranch[] {
  // parentId 的主口径是父组织 ID；旧数据可能存父组织编码，编码可唯一时作为兼容索引。
  const byId = new Map<string, Organization>();
  const byCode = new Map<string, Organization>();
  for (const org of items) {
    if (!byId.has(org.id)) byId.set(org.id, org);
    const codeKey = (org.code ?? '').toUpperCase();
    if (codeKey && !byCode.has(codeKey)) byCode.set(codeKey, org);
  }

  const findParent = (parentId: string) =>
    byId.get(parentId) ?? byCode.get(parentId.toUpperCase());

  const childrenOf = new Map<string, Organization[]>();
  const roots: Organization[] = [];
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

  const build = (org: Organization, depth: number): OrgBranch => ({
    org,
    children: depth >= 6 ? [] : (childrenOf.get(org.id) ?? []).map((child) => build(child, depth + 1)),
  });

  const branches = roots.map((root) => build(root, 0));
  const seen = new Set<string>();
  const mark = (branch: OrgBranch) => {
    seen.add(branch.org.id);
    branch.children.forEach(mark);
  };
  branches.forEach(mark);
  // 环状或孤立数据兜底：确保每个组织都能出现在树上
  for (const org of items) {
    if (!seen.has(org.id)) branches.push({ org, children: [] });
  }
  return branches;
}

/** 账号按组织分组统计（GET /api/v1/users 的 orgId）。 */
export function countAccountsByOrg(members: OrgMember[]): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const member of members) {
    const key = member.orgId || member.orgName || 'unknown';
    counts[key] = (counts[key] ?? 0) + 1;
  }
  return counts;
}

export function orgStatusModifier(status: OrgStatus): string {
  return status === '停用' ? 'status--default' : 'status--success';
}

export interface OrgFieldChange {
  label: string;
  from: string;
  to: string;
}

const DIFF_LABELS: Record<
  Language,
  { name: string; code: string; leader: string; description: string; parent: string }
> = {
  zh: {
    name: '组织名称',
    code: '组织编码',
    leader: '负责人',
    description: '组织说明',
    parent: '上级组织',
  },
  en: {
    name: 'Name',
    code: 'Code',
    leader: 'Leader',
    description: 'Description',
    parent: 'Parent Organization',
  },
};

/** 编辑保存前展示的字段级变更清单（空数组表示没有实际修改）。 */
export function diffOrganization(
  org: Organization,
  values: OrgFormValues,
  nextParentId: string,
  language: Language = 'zh',
): OrgFieldChange[] {
  const labels = DIFF_LABELS[language];
  const changes: OrgFieldChange[] = [];
  const push = (label: string, from: string, to: string) => {
    const before = from.trim();
    const after = to.trim();
    if (before !== after) changes.push({ label, from: before || '—', to: after || '—' });
  };
  push(labels.name, org.name, values.name);
  push(labels.code, org.code, values.code);
  push(labels.leader, org.leader, values.leader);
  push(labels.description, org.description, values.description);
  if (!org.isRoot) push(labels.parent, org.parentId ?? '', nextParentId);
  return changes;
}
