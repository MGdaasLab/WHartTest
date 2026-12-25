/**
 * 宿主外壳文案（zh / en）。
 *
 * 范围：只覆盖宿主壳层（侧栏分组名 / 页面名 / 顶栏 / 按钮 / 空态提示 / 项目层门控态），
 * 业务页面内部的文案由各页面自行负责（不改 src/pages/**）。
 * 页面名以 routes.ts 的 id 为键、中文 label 为兜底，避免与路由顺序耦合。
 */
import type { PLATFORM_NAV_GROUPS, PLUGIN_NAV_GROUP_LABEL, ROUTES } from '../routes';
import type { PROJECT_MODULE_IDS, PROJECT_NAV_GROUPS } from '../projectRoutes';

export type Language = 'zh' | 'en';

/**
 * 三张英文表的键由路由表 / 分组表的字面量类型派生（平台层 routes.ts 与项目层 projectRoutes.ts
 * 都用 `as const satisfies` 声明）：漏配任何一个路由 id 或分组名的英文即编译错误，不会静默回落中文。
 */
type RouteIdKey = (typeof ROUTES)[number]['id'] | (typeof PROJECT_MODULE_IDS)[number];
type GroupLabelKey =
  | (typeof PLATFORM_NAV_GROUPS)[number]['label']
  | typeof PLUGIN_NAV_GROUP_LABEL
  | (typeof PROJECT_NAV_GROUPS)[number]['label'];

const ROUTE_LABELS_EN: Record<string, string> & Record<RouteIdKey, string> = {
  dashboard: 'Dashboard',
  projects: 'Projects',
  'langgraph-chat': 'AI chat',
  'plugin-market': 'Marketplace',
  notifications: 'Notifications',
  nodes: 'Nodes',
  'settings-users': 'Users',
  'settings-orgs': 'Organizations',
  'settings-roles': 'Roles & permissions',
  'settings-apikeys': 'API keys',
  'settings-models': 'Model config',
  'settings-mcp': 'MCP',
  'settings-mcp-server': 'MCP Server',
  'settings-skills': 'Skills',
  'settings-approvals': 'Tool permissions',
  'settings-sops': 'Workflows',
  'settings-quickchat': 'Chat avatar',
  'settings-appearance': 'Appearance',
  'settings-storage': 'Storage',
  'settings-runtime': 'Runtime',
  // 子菜单列宽固定 144px（AGENTS.md §4），英文标签必须放得下：'Operation logs' 会差 5px 被截成省略号。
  'security-oplogs': 'Activity',
  'security-llmlogs': 'Model logs',
  'oauth-authorize': 'MCP Authorization',
  login: 'Sign in',
  // ---- 项目层（右列可用标签宽约 89px，英文取短词） ----
  'project-overview': 'Overview',
  'project-versions': 'Versions',
  'project-repos': 'Repositories',
  'project-secrets': 'Credentials',
  'project-environments': 'Environments',
  // 「项目配置」下按能力位显隐的三项：基本信息 / 成员与角色 / 策略配置。基本信息不译作 Settings——那是分组名
  // （项目配置 → Settings），同一条侧栏里上下同名会让人分不清；抽屉里同一分栏的英文也是 Basic。
  'project-settings': 'Basic info',
  'project-members': 'Members',
  // 策略配置拆出的四个子页（英文短词）：tools / models / outbound 三条目已随菜单改名
  // （MCP与skill / 模型控制 / 访问名单），en 取 MCP & Skills / Model Control / Access List；
  // plugins 保持短词 Plugins（弹框页签已同步这四个名字：MCP & Skills / Plugins / Model Control / Access List）；
  // 旧的 /policy 单页条目只服务深链重定向，不再出现在侧栏。
  'project-policy-tools': 'MCP & Skills',
  'project-policy-plugins': 'Plugins',
  'project-policy-models': 'Model Control',
  'project-policy-outbound': 'Access List',
  'project-policy': 'Policy',
};

/**
 * 侧栏分组：中文 label 作为稳定键（与 routes.ts 的 PLATFORM_NAV_GROUPS、
 * projectRoutes.ts 的 PROJECT_NAV_GROUPS 一致）。
 * 左列可用标签宽约 72px，所以项目层「项目配置」用 Settings 而不是 Project settings。
 */
const GROUP_LABELS_EN: Record<string, string> & Record<GroupLabelKey, string> = {
  仪表盘: 'Dashboard',
  项目管理: 'Projects',
  智能中心: 'AI Hub',
  执行节点: 'Nodes',
  插件市场: 'Marketplace',
  用户管理: 'Users & groups',
  通知管理: 'Notifications',
  系统管理: 'System',
  用户与权限: 'Users & Permissions',
  运维管理: 'Ops Management',
  插件: 'Plugins',
  // ---- 项目层 ----
  项目概览: 'Overview',
  项目配置: 'Settings',
  环境: 'Environments',
  // 右列子菜单的展示型小节标题（projectRoutes 的 sections；纯视觉父级）。
  研发配置: 'Development',
  策略配置: 'Policy',
};

type GroupShortLabel = { zh: string; en: string };

/**
 * 58px 图标 rail 下的分组短标（可用宽约 44px）。
 * 项目层「项目概览」是进入项目后的默认落点，英文短标取 Home（Overview 放不下）。
 */
const GROUP_LABELS_SHORT: Record<string, GroupShortLabel> & Record<GroupLabelKey, GroupShortLabel> = {
  仪表盘: { zh: '概览', en: 'Dash' },
  项目管理: { zh: '项目', en: 'Prj' },
  智能中心: { zh: '智能', en: 'AI' },
  执行节点: { zh: '节点', en: 'Nodes' },
  插件市场: { zh: '插件', en: 'Plugins' },
  用户管理: { zh: '用户', en: 'Users' },
  通知管理: { zh: '通知', en: 'Notify' },
  系统管理: { zh: '系统', en: 'Sys' },
  插件: { zh: '插件', en: 'Plugin' },
  // ---- 项目层 ----
  项目概览: { zh: '概览', en: 'Home' },
  项目配置: { zh: '配置', en: 'Config' },
  环境: { zh: '环境', en: 'Env' },
};

export function routeLabel(language: Language, id: string, fallback: string): string {
  return language === 'en' ? ROUTE_LABELS_EN[id] ?? fallback : fallback;
}

export function groupLabel(language: Language, fallback: string): string {
  return language === 'en' ? GROUP_LABELS_EN[fallback] ?? fallback : fallback;
}

export function groupShortLabel(language: Language, fallback: string): string {
  const short = GROUP_LABELS_SHORT[fallback];
  if (!short) return fallback.slice(0, language === 'en' ? 4 : 2);
  return short[language];
}

export interface ShellCopy {
  brandAria: string;
  navAria: string;
  subnavAria: string;
  resizeSubnav: string;
  collapseSubnav: string;
  expandSubnav: string;
  accountMenuAria: string;
  logout: string;
  loading: string;
  notFoundTitle: string;
  backToPlatform: string;
  pluginDisabledTitle: string;
  openPluginMarket: string;
  retry: string;
  draggableGroupAria: string;
  /** 右列子菜单条目：可拖动 / Alt+↑↓ 换序的 aria-roledescription。 */
  draggableItemAria: string;
  /** 项目层：不可用页的「返回项目管理」按钮。 */
  backToProjects: string;
  /** 项目层顶栏的项目切换器（ProjectSwitcher.tsx）。 */
  switchProject: string;
  projectListFailed: string;
  /** 切换器：同步服务端当前项目失败，留在当前项目（参数是失败原因）。 */
  projectSwitchFailed: (reason: string) => string;
  /** 项目层侧栏底部的「平台层」返回链接（title 是带动作的说明）。 */
  platformLayer: string;
  returnToPlatform: string;
  /** 项目层侧栏底部的节点页图标入口（title / aria-label）。 */
  returnToNodes: string;
  /** 项目层侧栏底部节点入口的在线状态浮层（有在线节点时替代直接跳转）。 */
  nodesOnlineTitle: (online: number) => string;
  /** 触发器 aria-label：绿点是纯状态指示，在线数量写在这里。 */
  nodesStatusAria: (online: number) => string;
  nodesStatusSummary: (online: number, total: number) => string;
  nodesStatusOnline: string;
  nodesStatusOffline: string;
  manageNodes: string;
  projectLoading: string;
  projectNotFound: string;
  /** 项目层：403（缺 project.view）的不可用页，不提供重试。 */
  projectForbidden: string;
  projectLoadFailed: string;
  projectPluginUnavailableTitle: string;
  backToProjectOverview: string;
  /** 侧栏列宽拖拽越过阈值时的行为说明（navLayout.showDragGuide 的标签）。 */
  dragHintHide: string;
  /** 顶栏用户名兜底：会话与 composition 都没有显示名时显示。 */
  account: string;
  /** 用户下拉菜单（对齐原型个人账户菜单：主题/语言切换、账号设置、关于/更新、退出）。 */
  themeLabel: string;
  themeLight: string;
  themeDark: string;
  languageLabel: string;
  langZhShort: string;
  langEnShort: string;
  roleAdmin: string;
  /** 账户菜单唯一的入口「账号设置」：打开居中的账号设置弹窗（外观与语言 / 对话形象 / 通知设置 /
   *  修改密码 / API 密钥 / MCP 服务器 / 工具默认权限都收容在里面）。 */
  accountSettings: string;
  aboutProduct: string;
  logoutConfirmDesc: string;
  aboutSummary: string;
  aboutVersionLabel: string;
  changePassword: string;
  currentPassword: string;
  newPassword: string;
  confirmPassword: string;
  passwordMinLength: string;
  passwordMismatch: string;
  passwordChanged: string;
  passwordChangeFailed: string;
  close: string;
  maximizeDialog: string;
  restoreDialog: string;
  dragDialogTitle: string;
  dragDialogAria: string;
  dialogMoved: string;
  cancel: string;
  save: string;
  saving: string;
  /** 顶栏通知中心（铃铛）文案：个人收件箱对所有登录成员开放。 */
  notificationsAria: (unread: number) => string;
  notificationsTitle: string;
  officialSite: string;
  notificationsUnread: (count: number) => string;
  notificationsAll: string;
  notificationsUnreadOnly: string;
  markAllRead: string;
  noNotifications: string;
  noUnreadNotifications: string;
  notificationsLoading: string;
  notificationRepeated: (count: number) => string;
  /** 版本状态的短标签：版本控制页的状态列与顶栏切换器共用同一份（设计稿 §8.1），不从 pages/ 引入类型。 */
  versionStatus: Record<'active' | 'locked' | 'released' | 'archived', string>;
  /** 项目层顶栏的版本切换器（VersionSwitcher.tsx）：下拉的 group 名与按钮的 title。 */
  switchVersion: string;
  /** 顶栏版本切换器的「全部版本」：默认范围，跟随最新的非归档版本（VersionSwitcher.tsx）；命令面板的同名条目也在 CommandPalette.copy.ts。 */
  allVersions: string;
  /** 没有版本时按钮的弱化文案。 */
  noVersions: string;
  /** 零版本时下拉里唯一的动作，点了跳版本控制页。 */
  newVersion: string;
  /** 版本列表拿不到时按钮的弱化文案，也是下拉里的提示。 */
  versionListFailed: string;
  versionLoading: string;
}

const COPY: Record<Language, ShellCopy> = {
  zh: {
    brandAria: 'WHartTest',
    navAria: '主导航',
    subnavAria: '当前分组的子菜单',
    resizeSubnav: '拖动调整子菜单宽度，←/→ 微调，双击复位',
    collapseSubnav: '收起子菜单',
    expandSubnav: '展开子菜单',
    accountMenuAria: '账号菜单',
    logout: '退出登录',
    loading: '正在加载工作台…',
    notFoundTitle: '页面不存在',
    backToPlatform: '回到首页',
    pluginDisabledTitle: '该页面所属插件已停用',
    openPluginMarket: '打开插件市场',
    retry: '重新加载',
    draggableGroupAria: '可拖动排序的分组',
    draggableItemAria: '可拖动排序的菜单项',
    backToProjects: '返回项目管理',
    switchProject: '切换项目',
    projectListFailed: '项目列表加载失败',
    projectSwitchFailed: (reason) => `切换项目失败：${reason}`,
    platformLayer: '平台层',
    returnToPlatform: '返回平台层',
    returnToNodes: '返回节点页',
    nodesOnlineTitle: (online) => `${online} 个节点在线`,
    nodesStatusAria: (online) => `节点，${online} 个在线`,
    nodesStatusSummary: (online, total) => `${online}/${total} 在线`,
    nodesStatusOnline: '在线',
    nodesStatusOffline: '离线',
    manageNodes: '管理节点',
    projectLoading: '正在加载项目…',
    projectNotFound: '项目不存在或无权访问',
    projectForbidden: '无权访问该项目',
    projectLoadFailed: '项目信息加载失败',
    projectPluginUnavailableTitle: '该插件未在当前项目启用',
    backToProjectOverview: '返回项目概览',
    dragHintHide: '自动隐藏',
    account: '账户',
    themeLabel: '主题',
    themeLight: '浅色',
    themeDark: '深色',
    languageLabel: '语言',
    langZhShort: '中',
    langEnShort: 'EN',
    roleAdmin: '系统管理员',
    accountSettings: '账号设置',
    aboutProduct: '关于 WHartTest',
    logoutConfirmDesc: '确认退出当前登录账号吗？',
    aboutSummary: '面向研发全流程的 AI 智能验证与质量保障平台',
    aboutVersionLabel: '当前版本',
    changePassword: '修改密码',
    currentPassword: '当前密码',
    newPassword: '新密码',
    confirmPassword: '确认新密码',
    passwordMinLength: '新密码长度至少需要 8 位',
    passwordMismatch: '两次输入的新密码不一致',
    passwordChanged: '密码已更新',
    passwordChangeFailed: '修改密码失败',
    close: '关闭',
    maximizeDialog: '最大化全屏',
    restoreDialog: '还原窗口大小',
    dragDialogTitle: '按住拖动位置（方向键可微调）',
    dragDialogAria: '移动弹窗手柄，聚焦后可使用方向键移动位置',
    dialogMoved: '弹窗位置已移动',
    cancel: '取消',
    save: '保存',
    saving: '保存中…',
    notificationsAria: (unread) => (unread > 0 ? `通知，${unread} 条未读` : '通知'),
    notificationsTitle: '通知',
    officialSite: '官网',
    notificationsUnread: (count) => `${count} 条未读`,
    notificationsAll: '全部',
    notificationsUnreadOnly: '未读',
    markAllRead: '全部已读',
    noNotifications: '暂无通知',
    noUnreadNotifications: '没有未读通知',
    notificationsLoading: '加载中…',
    notificationRepeated: (count) => `重复 ${count} 次`,
    versionStatus: { active: '进行中', locked: '已封版', released: '已发布', archived: '已归档' },
    switchVersion: '切换版本',
    allVersions: '全部版本',
    noVersions: '暂无版本',
    newVersion: '新建版本',
    versionListFailed: '版本加载失败',
    versionLoading: '正在加载版本…',
  },
  en: {
    brandAria: 'WHartTest',
    navAria: 'Main navigation',
    subnavAria: 'Items in the current group',
    resizeSubnav: 'Drag to resize submenu, ←/→ to fine-tune, double-click to reset',
    collapseSubnav: 'Collapse submenu',
    expandSubnav: 'Expand submenu',
    accountMenuAria: 'Account menu',
    logout: 'Sign out',
    loading: 'Loading workspace…',
    notFoundTitle: 'Page not found',
    backToPlatform: 'Back to home',
    pluginDisabledTitle: 'Plugin for this page is disabled',
    openPluginMarket: 'Open Marketplace',
    retry: 'Reload',
    draggableGroupAria: 'Reorderable group',
    draggableItemAria: 'Reorderable menu item',
    backToProjects: 'Back to projects',
    switchProject: 'Switch project',
    projectListFailed: "Couldn't load projects",
    projectSwitchFailed: (reason) => `Couldn't switch project: ${reason}`,
    platformLayer: 'Platform',
    returnToPlatform: 'Back to platform',
    returnToNodes: 'Back to nodes',
    nodesOnlineTitle: (online) => `${online} node${online === 1 ? '' : 's'} online`,
    nodesStatusAria: (online) => `Nodes, ${online} online`,
    nodesStatusSummary: (online, total) => `${online}/${total} online`,
    nodesStatusOnline: 'Online',
    nodesStatusOffline: 'Offline',
    manageNodes: 'Manage nodes',
    projectLoading: 'Loading project…',
    projectNotFound: 'Project not found or no access',
    projectForbidden: 'No access to this project',
    projectLoadFailed: 'Failed to load project',
    projectPluginUnavailableTitle: 'Plugin not enabled in this project',
    backToProjectOverview: 'Back to overview',
    dragHintHide: 'Auto hide',
    account: 'Account',
    themeLabel: 'Theme',
    themeLight: 'Light',
    themeDark: 'Dark',
    languageLabel: 'Language',
    langZhShort: '中',
    langEnShort: 'EN',
    roleAdmin: 'System Admin',
    accountSettings: 'Account settings',
    aboutProduct: 'About WHartTest',
    logoutConfirmDesc: 'Are you sure you want to sign out of this account?',
    aboutSummary: 'AI-powered verification and quality assurance platform for the full R&D lifecycle.',
    aboutVersionLabel: 'Version',
    changePassword: 'Change password',
    currentPassword: 'Current password',
    newPassword: 'New password',
    confirmPassword: 'Confirm new password',
    passwordMinLength: 'New password must be at least 8 characters',
    passwordMismatch: 'New passwords do not match',
    passwordChanged: 'Password updated',
    passwordChangeFailed: 'Failed to update password',
    close: 'Close',
    maximizeDialog: 'Maximize to fullscreen',
    restoreDialog: 'Restore window size',
    dragDialogTitle: 'Drag to move (or use arrow keys)',
    dragDialogAria: 'Dialog move handle. Use arrow keys to move.',
    dialogMoved: 'Dialog moved',
    cancel: 'Cancel',
    save: 'Save',
    saving: 'Saving…',
    notificationsAria: (unread) => (unread > 0 ? `Notifications, ${unread} unread` : 'Notifications'),
    notificationsTitle: 'Notifications',
    officialSite: 'Website',
    notificationsUnread: (count) => `${count} unread`,
    notificationsAll: 'All',
    notificationsUnreadOnly: 'Unread',
    markAllRead: 'Mark all as read',
    noNotifications: 'No notifications',
    noUnreadNotifications: 'No unread notifications',
    notificationsLoading: 'Loading…',
    notificationRepeated: (count) => `×${count}`,
    versionStatus: { active: 'Active', locked: 'Frozen', released: 'Released', archived: 'Archived' },
    switchVersion: 'Switch version',
    allVersions: 'All versions',
    noVersions: 'No versions',
    newVersion: 'New version',
    versionListFailed: "Couldn't load versions",
    versionLoading: 'Loading versions…',
  },
};

export function shellCopy(language: Language): ShellCopy {
  return COPY[language] ?? COPY.zh;
}
