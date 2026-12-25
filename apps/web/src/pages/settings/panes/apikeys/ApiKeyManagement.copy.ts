/**
 * API 密钥页文案（zh / en）：强类型词典 `Record<Language, ApikeysCopy>`，两种语言的键由 TypeScript 保证完全对称。
 * 范围树的分组名与叶子说明沿用角色权限页的现成说法（pages/settings/panes/roles/types.ts 的菜单名与注册表描述）；
 * 接口只下发 point / domain / menu，不带描述，所以这里按 point 本地维护一份。
 * 零运行时依赖（只有 type import），node 测试直接加载。
 */
import type { Language } from '../../../../host/i18n';
import type { ApikeyStatus } from './ApiKeyManagement.types';

export interface ApikeysCopy {
  title: string;
  /** 页头与空态的主操作。 */
  create: string;
  listAria: string;
  loading: string;
  loadFailed: string;
  retry: string;
  emptyTitle: string;
  emptyDesc: string;
  /** 行卡 meta 行的短标签（创建 / 过期 / 最近使用）。 */
  meta: {
    created: string;
    expires: string;
    lastUsed: string;
  };
  /** 最近使用为空。 */
  never: string;
  status: Record<ApikeyStatus, string>;
  /** 行内唯一的动作：撤销即删除，行从列表里消失、令牌立刻失效。 */
  revoke: string;
  dialog: {
    createTitle: string;
    name: string;
    namePlaceholder: string;
    expiry: string;
    expiryOption: (days: number) => string;
    scopes: string;
    allScopes: string;
    treeAria: string;
    scopesLoadFailed: string;
    issuedTitle: string;
    /** 已签发态顶部的提示：明文只显示这一次。 */
    issuedNotice: string;
    tokenLabel: string;
    copy: string;
    copied: string;
    copyFailed: string;
    copyAria: string;
    expiresAt: (when: string) => string;
    done: string;
  };
  /** 本地必填校验（格式、范围合法性、数量上限以服务端为准，按错误码映射）。 */
  errors: {
    nameRequired: string;
    scopesRequired: string;
  };
  /** 撤销确认。 */
  remove: {
    title: string;
    desc: (name: string) => string;
    confirm: string;
  };
  created: (name: string) => string;
  revoked: (name: string) => string;
}

const zh: ApikeysCopy = {
  title: 'API 密钥',
  create: '新建令牌',
  listAria: 'API 密钥列表',
  loading: '正在加载 API 密钥',
  loadFailed: 'API 密钥加载失败',
  retry: '重试',
  emptyTitle: '还没有令牌',
  emptyDesc: '新建一个令牌，按范围授权后用 Bearer 方式访问平台与项目接口。',
  meta: {
    created: '创建',
    expires: '过期',
    lastUsed: '最近使用',
  },
  never: '从未使用',
  status: { active: '有效', revoked: '已撤销', expired: '已过期' },
  revoke: '撤销',
  dialog: {
    createTitle: '新建令牌',
    name: '名称',
    namePlaceholder: '例如：CI 调用',
    expiry: '有效期',
    expiryOption: (days) => `${days} 天`,
    scopes: '范围',
    allScopes: '全部范围',
    treeAria: '令牌范围树',
    scopesLoadFailed: '范围目录加载失败',
    issuedTitle: '令牌已签发',
    issuedNotice: '令牌只显示这一次，关闭后无法再查看；请立即复制保存。',
    tokenLabel: '访问令牌',
    copy: '复制',
    copied: '已复制',
    copyFailed: '复制失败，请手动选择复制',
    copyAria: '复制访问令牌',
    expiresAt: (when) => `有效期至 ${when}`,
    done: '我已保存，关闭',
  },
  errors: {
    nameRequired: '请填写名称',
    scopesRequired: '至少勾选一个范围',
  },
  remove: {
    title: '撤销令牌',
    desc: (name) => `撤销「${name}」后，使用该令牌的请求会立即被拒绝。此操作不可撤销。`,
    confirm: '撤销',
  },
  created: (name) => `令牌「${name}」已创建。`,
  revoked: (name) => `令牌「${name}」已撤销。`,
};

const en: ApikeysCopy = {
  title: 'API keys',
  create: 'New token',
  listAria: 'API key list',
  loading: 'Loading API keys',
  loadFailed: 'Failed to load API keys',
  retry: 'Retry',
  emptyTitle: 'No tokens yet',
  emptyDesc: 'Create a token, grant it scopes, and call platform and project APIs with it as a Bearer token.',
  meta: {
    created: 'Created',
    expires: 'Expires',
    lastUsed: 'Last used',
  },
  never: 'Never',
  status: { active: 'Active', revoked: 'Revoked', expired: 'Expired' },
  revoke: 'Revoke',
  dialog: {
    createTitle: 'New token',
    name: 'Name',
    namePlaceholder: 'e.g. CI calls',
    expiry: 'Validity',
    expiryOption: (days) => `${days} days`,
    scopes: 'Scopes',
    allScopes: 'All scopes',
    treeAria: 'Token scope tree',
    scopesLoadFailed: 'Failed to load scopes',
    issuedTitle: 'Token issued',
    issuedNotice: 'This token is shown only once and cannot be viewed again after you close the dialog. Copy it now.',
    tokenLabel: 'Access token',
    copy: 'Copy',
    copied: 'Copied',
    copyFailed: 'Copy failed. Select the token and copy it manually.',
    copyAria: 'Copy access token',
    expiresAt: (when) => `Valid until ${when}`,
    done: 'Saved, close',
  },
  errors: {
    nameRequired: 'Enter a name',
    scopesRequired: 'Select at least one scope',
  },
  remove: {
    title: 'Revoke token',
    desc: (name) => `Requests signed with "${name}" will be rejected immediately. This cannot be undone.`,
    confirm: 'Revoke',
  },
  created: (name) => `Token "${name}" created.`,
  revoked: (name) => `Token "${name}" revoked.`,
};

const COPY: Record<Language, ApikeysCopy> = { zh, en };

export function apikeysCopy(language: Language): ApikeysCopy {
  return COPY[language];
}

/** 范围分组名：与角色权限树的菜单分组同一套说法。 */
const SCOPE_MENU_LABELS: Record<string, Record<Language, string>> = {
  'project-management': { zh: '项目管理', en: 'Projects' },
  ai: { zh: '智能中心', en: 'AI Hub' },
  nodes: { zh: '执行节点', en: 'Nodes' },
  'plugin-market': { zh: '插件市场', en: 'Plugin Market' },
  'user-management': { zh: '用户管理', en: 'Users' },
  notifications: { zh: '通知管理', en: 'Notifications' },
  'system-management': { zh: '系统管理', en: 'System' },
};

/**
 * 叶子说明：与权限注册表的 description / descriptionEn（docs/PERMISSION-REGISTRY.yaml）同一说法，按按钮级权限点逐点给出；
 * 目录只含 API_KEY_GRANTABLE_SCOPES 里的操作级点，旧的模块级 project.write 已由它的换算结果取代。
 */
const SCOPE_DESCRIPTIONS: Record<string, Record<Language, string>> = {
  'project.view': {
    zh: '查看项目列表、详情与项目概览（只读；成员与配置模块随对应管理点开放）',
    en: 'View project list, details, and the project overview (read-only; members and configuration modules follow their own manage points)',
  },
  'project.create': {
    zh: '新建项目；请求体带成员 / 策略时仍需对应管理点',
    en: 'Create a project; members / policies in the request still require their own manage points',
  },
  'project.edit': {
    zh: '编辑项目基本信息；带成员 / 策略时仍需对应管理点',
    en: 'Edit basic project information; members / policies still require their own manage points',
  },
  'project.archive': { zh: '归档与恢复项目', en: 'Archive and restore projects' },
  'project.delete': {
    zh: '删除项目及其成员关系，并连带清空该项目的版本、代码仓库与凭据配置（均不可恢复）',
    en: 'Delete a project and its memberships, together with its versions, repositories, and credentials (cannot be undone)',
  },
  'project.repo.view': {
    zh: '查看项目代码仓库列表、引用与提交（只读）',
    en: 'View the project repository list, references, and commits (read-only)',
  },
  'project.repo.manage': {
    zh: '管理项目代码仓库（页面入口、仓库列表读与关联、编辑、同步、解除关联）',
    en: 'View and manage project repositories (page entry, repo lists, link, edit, sync and unlink)',
  },
  'project.secret.view': {
    zh: '查看凭据列表元数据（凭据值只写不读）',
    en: 'View credential list metadata (values are write-only)',
  },
  'project.version.manage': {
    zh: '管理项目版本（版本锚点、封版、发布、归档）',
    en: 'View and manage project versions and anchors',
  },
  'project.environment.view': {
    zh: '查看环境列表与详情（只读）',
    en: 'View the environment list and details (read-only)',
  },
  'project.environment.manage': {
    zh: '管理项目环境（全局变量与请求头、环境变量 / 请求头 / 函数与数据库凭据引用）',
    en: 'Manage project environments (global variables and headers, environment variables / headers / functions / database credential references)',
  },
  'project.version.view': {
    zh: '查看项目版本列表、详情与变更集（只读）',
    en: 'View project version list, details, and changesets (read-only)',
  },
  'project.member.view': {
    zh: '查看项目成员名单与成员数（只读）',
    en: 'View the project member roster and counts (read-only)',
  },
  'project.member.manage': {
    zh: '管理项目成员（增删改、移交所有者）',
    en: 'Manage project members (add / edit / remove, transfer ownership)',
  },
  'project.policy.view': {
    zh: '查看项目策略（模型 / MCP / 技能 / 插件可用范围，只读）',
    en: 'View the project policy (model / MCP / skill / plugin scope, read-only)',
  },
  'project.policy.manage': {
    zh: '管理项目策略（改策略、插件规则与项目模型池）',
    en: 'Manage the project policy (policy edits, plugin rules, project model pool)',
  },
  'chat.prompt.view': {
    zh: '查看对话提示词库（模板列表与当前生效提示词）',
    en: 'View the chat prompt library (template list and the active prompt)',
  },
  'chat.prompt.create': { zh: '新建 / 复制提示词模板', en: 'Create / duplicate prompt templates' },
  'chat.prompt.edit': { zh: '编辑提示词模板', en: 'Edit prompt templates' },
  'chat.prompt.delete': { zh: '删除提示词模板', en: 'Delete prompt templates' },
  'project.secret.manage': {
    zh: '管理项目凭据配置（页面入口、凭据列表读、令牌与数据库凭证的加密录入、轮换与删除）',
    en: 'View and manage project credentials (page entry, credential lists, encrypted Git tokens and database credentials)',
  },
  'node.exec': {
    zh: '在对话中指定在线执行节点运行工具',
    en: 'Target online execution nodes for tool execution in chat',
  },
  'approval.view': { zh: '查看审批单', en: 'View approval requests' },
  'audit.view': { zh: '查看平台与插件审计日志', en: 'View platform and plugin audit logs' },
  'oplog.read': { zh: '查看系统操作日志', en: 'View system operation logs' },
  'llmlog.read': { zh: '查看大模型请求日志与统计', en: 'View LLM model request logs and analytics' },
};

/** 未登记的分组 / 范围（服务端新增而前端没跟上）回落到原始键，不报错、不空白；只认自有键，原型成员取不到。 */
export function scopeMenuLabel(menu: string, language: Language): string {
  const labels = Object.prototype.hasOwnProperty.call(SCOPE_MENU_LABELS, menu)
    ? SCOPE_MENU_LABELS[menu]
    : undefined;
  return labels?.[language] ?? menu;
}

export function scopeDescription(point: string, language: Language): string {
  const labels = Object.prototype.hasOwnProperty.call(SCOPE_DESCRIPTIONS, point)
    ? SCOPE_DESCRIPTIONS[point]
    : undefined;
  return labels?.[language] ?? point;
}
