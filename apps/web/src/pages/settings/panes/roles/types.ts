import type { Language } from '../../../../host';

/** 角色权限页的接口数据类型与展示映射。字段名与后端 /api/v1/roles、/permissions/matrix、/role-bindings 返回保持一致。 */

export type RoleType = '内置' | '自定义';

export interface RoleRecord {
  id: string;
  code: string;
  name: string;
  roleType: RoleType;
  dataScope: string;
  approvalScope: string[];
  memberCount: number;
  permissions: string[];
  moduleTags: string[];
  /** 后端仍返回该字段，前端已不参与任何展示、过滤或提交逻辑。 */
  assignable: boolean;
  description: string;
}

export interface RoleListResponse {
  items: RoleRecord[];
  total: number;
  totalMembers: number;
}

export interface PermissionRow {
  point: string;
  domain: string;
  /** 侧栏主菜单分组；后端按菜单聚合下发，未归入菜单的权限点为 null。 */
  menu?: string | null;
  description: string;
  /** 注册表的英文说明（descriptionEn）：英文界面的角色权限树用它，老后端未下发时回落 description。 */
  descriptionEn?: string;
  owner: string;
  grants: Record<string, boolean>;
  /** 操作级拆分的资源名（PERMISSION-ACTIONS.md §1），可带命名空间（project.repo / ai.model）；老后端不下发时取 point 前缀。 */
  resource?: string;
  /** 操作名（view / create / edit / delete / archive / install / manage / test / exec / decide / export / read）；缺省取 point 末段。 */
  action?: string;
  /** 非空即旧模块级过渡别名（§3）：能力已拆成这些操作级点、服务端加载与保存时自动换算，权限树不单独渲染。 */
  replacedBy?: string[];
}

/**
 * 服务端另下发 tree（menu → resource → actions，只收操作级点）；前端不另接一份结构，
 * 统一由平铺 permissions 按同一规则在本地聚合（buildPermissionTree），老后端同样可渲染。
 */
export interface PermissionMatrixResponse {
  roles: RoleRecord[];
  permissions: PermissionRow[];
  totalPermissions: number;
}

export interface RoleAdminData {
  roles: RoleRecord[];
  permissions: PermissionRow[];
}

/** 角色元信息弹窗提交值（新建 / 编辑基本信息）。 */
export interface RoleMetaSubmit {
  name: string;
  code: string;
  /** 角色说明已不在界面维护；后端仍保留该字段（新建时按名称生成默认值）。 */
  description?: string;
}

/** 角色完整表单提交值；编辑时 code 不提交（后端不允许改编码）。 */
export interface RoleFormSubmit {
  name: string;
  code: string;
  dataScope: string;
  description?: string;
  approvalScope: string[];
  permissions: string[];
  moduleTags: string[];
}

export type RoleCreatePayload = RoleFormSubmit;
export type RoleUpdatePayload = Partial<Omit<RoleFormSubmit, 'code'>>;

/**
 * 项目可见性不再由角色配置：统一规则是「自己创建的项目，或自己是成员的项目」
 * （平台管理员除外）。角色记录上的 dataScope 字段仅为兼容旧数据保留。
 */

/** 老后端按 domain 分组的展示名；新契约优先使用 MENU_LABELS，domain 仅作回退。 */
export const DOMAIN_LABELS: Record<string, Record<Language, string>> = {
  project: { zh: '项目管理', en: 'Projects' },
  identity: { zh: '用户与组织', en: 'Identity & Orgs' },
  approval: { zh: '审批中心', en: 'Approvals' },
  platform: { zh: '平台治理', en: 'Platform' },
  case: { zh: '对话采纳', en: 'Chat Adoption' },
};

/** 侧栏主菜单分组，与后端 permission.menu 取值及侧栏导航分组一一对应。 */
export const MENU_LABELS: Record<string, Record<Language, string>> = {
  'project-management': { zh: '项目管理', en: 'Projects' },
  ai: { zh: '智能中心', en: 'AI Hub' },
  nodes: { zh: '执行节点', en: 'Nodes' },
  'plugin-market': { zh: '插件市场', en: 'Plugin Market' },
  'user-management': { zh: '用户管理', en: 'Users' },
  notifications: { zh: '通知管理', en: 'Notifications' },
  'system-management': { zh: '系统管理', en: 'System' },
};

export function menuLabel(menu: string, language: Language = 'zh'): string {
  return MENU_LABELS[menu]?.[language] ?? menu;
}

/**
 * 资源节点（权限树第二级）的双语标签，键为注册表 resource（PERMISSION-ACTIONS.md §2 的 27 个资源）；
 * 同一菜单下资源标签不与菜单标签同名（如 nodes 菜单下的 node 资源），避免父子行读起来无法区分。
 * 叶子节点（操作级点）的说明直接展示注册表 description / descriptionEn（单一事实源，不在前端另译一份）。
 */
export const RESOURCE_LABELS: Record<string, Record<Language, string>> = {
  project: { zh: '项目', en: 'Project' },
  'project.member': { zh: '项目成员', en: 'Project members' },
  'project.policy': { zh: '项目策略', en: 'Project policies' },
  'project.repo': { zh: '项目仓库', en: 'Project repositories' },
  'project.secret': { zh: '项目密钥', en: 'Project secrets' },
  'project.version': { zh: '项目版本', en: 'Project versions' },
  'project.environment': { zh: '项目环境', en: 'Project environments' },
  'project.overview': { zh: '项目概览', en: 'Project overview' },
  'plugin.data': { zh: '插件数据', en: 'Plugin data' },
  approval: { zh: '审批', en: 'Approvals' },
  'ai.model': { zh: '模型配置', en: 'Model config' },
  'ai.mcp': { zh: 'MCP 服务', en: 'MCP servers' },
  'ai.mcp.grant': { zh: 'MCP 授权', en: 'MCP grants' },
  'ai.skill': { zh: '技能', en: 'Skills' },
  // ai.approval（工具审批规则）已于 2026-12-23 退役：审批偏好登录即可，角色树不再提供该资源。
  sop: { zh: '标准流程', en: 'Workflows' },
  'chat.prompt': { zh: '提示词库', en: 'Prompt library' },
  node: { zh: '节点', en: 'Execution nodes' },
  'node.package': { zh: '节点安装包', en: 'Node packages' },
  plugin: { zh: '插件', en: 'Plugins' },
  license: { zh: '插件授权', en: 'Plugin licenses' },
  user: { zh: '成员', en: 'Members' },
  org: { zh: '组织', en: 'Organizations' },
  role: { zh: '角色', en: 'Roles' },
  // apikey（访问密钥）已于 2026-12-23 退役：API Key 是个人凭据，登录即可，角色树不再提供该资源。
  notification: { zh: '通知', en: 'Notification settings' },
  audit: { zh: '审计日志', en: 'Audit logs' },
  oplog: { zh: '操作日志', en: 'Activity logs' },
  llmlog: { zh: '模型请求日志', en: 'Model request logs' },
  sso: { zh: '单点登录', en: 'Single sign-on' },
  'system.config': { zh: '系统配置', en: 'System configuration' },
};

export function resourceLabel(resource: string, language: Language = 'zh'): string {
  return RESOURCE_LABELS[resource]?.[language] ?? resource;
}

export function domainLabel(domain: string, language: Language = 'zh'): string {
  return DOMAIN_LABELS[domain]?.[language] ?? domain;
}

export function roleInitial(name: string): string {
  return name.trim().slice(0, 1) || 'R';
}

/** 平台管理员固定拥有全部权限（服务端以 * 表示），矩阵中锁定。 */
export function isLockedRole(role: Pick<RoleRecord, 'permissions'>): boolean {
  return role.permissions.includes('*');
}

/** 后端是否已按菜单下发（存在非空 menu 值）；否则回退按 domain 分组以兼容老后端。 */
function isMenuAware(rows: PermissionRow[]): boolean {
  return rows.some((row) => typeof row.menu === 'string' && row.menu.length > 0);
}

/** 解析权限点所属分组；menu 为 null 的权限点不归入任何分组（即不展示）。 */
function groupKeyLabel(
  row: PermissionRow,
  menuAware: boolean,
  language: Language,
): { key: string; label: string } | null {
  if (menuAware) {
    if (!row.menu) return null;
    return { key: `menu:${row.menu}`, label: menuLabel(row.menu, language) };
  }
  return { key: `domain:${row.domain}`, label: domainLabel(row.domain, language) };
}

/** 权限概览标签由所选权限点所属菜单推导（保存稳定中文键，展示层再按语言映射）。 */
export function deriveModuleTags(points: string[], rows: PermissionRow[]): string[] {
  if (points.includes('*')) return ['全部权限'];
  const menuAware = isMenuAware(rows);
  const selected = new Set(points);
  const tags: string[] = [];
  for (const row of rows) {
    if (!selected.has(row.point)) continue;
    const meta = groupKeyLabel(row, menuAware, 'zh');
    if (!meta) continue;
    if (!tags.includes(meta.label)) tags.push(meta.label);
  }
  return tags;
}

/**
 * 保存载荷（PERMISSION-ACTIONS.md §1）：提交的就是权限树上的操作级点，外加角色原本持有、不在树上的点
 * （menu 为 null 的保留点）——清空 / 全选只动树上的点，不清掉这些授权；平台管理员恒为 *。
 */
export function permissionSavePayload(
  permissions: readonly string[],
  role: Pick<RoleRecord, 'permissions'>,
  rows: PermissionRow[],
): RoleUpdatePayload {
  if (isLockedRole(role)) {
    return { permissions: ['*'], moduleTags: ['全部权限'] };
  }
  return { permissions: [...permissions], moduleTags: deriveModuleTags([...permissions], rows) };
}
