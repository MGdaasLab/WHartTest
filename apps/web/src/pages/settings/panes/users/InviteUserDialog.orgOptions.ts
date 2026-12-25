/**
 * WHTEST-742：「新建用户」所属组织选项——只保留真正可用的组织。
 *
 * 组织自身被停用，或任一上级组织被停用，都算不可用：后端停用组织会级联禁止
 * 整棵子树的登录（identity/base.py `_is_user_org_disabled`），但子组织自身的
 * status 仍是「启用」，所以必须沿 parentId 向上核对，不能只看自身状态。
 * 上级在列表里找不到或 parentId 成环时按可用兜底，与后端同口径。
 * 用户列表的组织筛选与编辑成员弹窗不走这里：存量成员仍可能挂在停用组织下。
 */

/** 判定所需的最小组织字段（与 usersApi.OrganizationRecord 结构兼容）。 */
export interface InviteOrgLike {
  id: string;
  name: string;
  parentId: string | null;
  status: string;
}

/** 过滤掉自身或任一上级被停用的组织，保留原有顺序。 */
export function selectableInviteOrganizations<T extends InviteOrgLike>(items: T[]): T[] {
  const byId = new Map<string, T>();
  for (const org of items) {
    if (!byId.has(org.id)) byId.set(org.id, org);
  }

  const effectivelyDisabled = (org: T): boolean => {
    const seen = new Set<string>();
    let current: T | undefined = org;
    while (current && !seen.has(current.id)) {
      seen.add(current.id);
      if (current.status === '停用') return true;
      const parentId = (current.parentId ?? '').trim();
      current = parentId ? byId.get(parentId) : undefined;
    }
    return false;
  };

  return items.filter((org) => !effectivelyDisabled(org));
}
